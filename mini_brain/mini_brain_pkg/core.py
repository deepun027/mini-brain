"""问答检索内核 _ask_kb（纯 KB 召回+打分，无语义/向量依赖）。"""

import argparse
import ast
import builtins
import array
import difflib
import hmac
import html as html_lib
import io
import json
import math
import pathlib
import re
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from .config import ALIAS_MAP, FACT_CUE, HOMO_MAP
from .guard import _field, _source_rank
from .normalize import plain_norm
from .qa import _rank_facts, try_causal, try_compare, try_multihop
from .rank import fts_candidates, score_term


def _ask_kb(con, q, qn, threshold, t0, allow_ops=True, full_scan=True, preset_row=None):
    """在单个知识库内检索作答；内置只读库调用时 allow_ops=False（不做 compare/因果/多跳），
    full_scan=False（FTS 无候选时不再全表精排，避免 2 万条内置语料拒答路径变慢）。
    preset_row 直接给已定位的词条行（语义纠错命中标题时跳过召回与比较/因果/多跳）。"""
    def _ms():
        return round((time.perf_counter() - t0) * 1000.0, 2)
    if not con.execute("SELECT 1 FROM terms LIMIT 1").fetchone():
        return {"ok": False, "refused": True, "score": 0.0,
                "reason": "知识库为空，未收录该概念，不编造定义",
                "suggest": "用 --feed 或「知识导入」添加：概念：定义", "elapsed_ms": _ms()}
    if preset_row is not None:
        rows = [preset_row]
        fts_scores = {}
        s0, r0 = score_term(q, preset_row, 0.0)
        scored = [(s0, r0, preset_row)]
    else:
        if allow_ops:
            cmp_res = try_compare(con, q)
            if cmp_res is not None:
                return cmp_res
            mh_res = try_multihop(con, q)
            if mh_res is not None:
                return mh_res
            cau_res = try_causal(con, q)
            if cau_res is not None:
                return cau_res
        if len(qn) == 1:
            # 单字兜底：只从标题 / 关键词 / 别名含该字的词条中取候选，不用长定义做证据；
            # 标题以该字开头时只是复合词前缀（如「水」之于「水熊虫」），不算概念命中。
            # 先用 SQL LIKE 按「可能的原字/同音字/同义词片段」预筛（4 万条词典库免全表归一化），
            # 再用原条件精确复核，结果与全表扫描一致。
            fts_scores = {}
            rows = []
            needles = [qn]
            for k in list(HOMO_MAP) + list(ALIAS_MAP):
                if k != qn and qn in plain_norm(k):
                    needles.append(k)
            likes, args = [], []
            for nd in needles:
                pat = "%" + nd.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                likes.append("(title LIKE ? ESCAPE '\\' OR keywords LIKE ? ESCAPE '\\'"
                             " OR aliases LIKE ? ESCAPE '\\')")
                args.extend([pat, pat, pat])
            for r in con.execute("SELECT * FROM terms WHERE " + " OR ".join(likes), args).fetchall():
                d = dict(r)
                kws = [plain_norm(k) for k in (d["keywords"] or "").replace("、", ",").split(",") if k.strip()]
                als = [plain_norm(k) for k in (_field(d, "aliases") or "").replace("、", ",").split(",") if k.strip()]
                tn = plain_norm(d["title"])
                if (qn == tn or qn in kws or qn in als
                        or (qn in tn and not tn.startswith(qn))):
                    rows.append(d)
            if not rows:
                return {"ok": False, "refused": True, "score": 0.0,
                        "reason": "未收录该概念，不编造定义，也不输出无关联想",
                        "suggest": "告诉我准确意思，我马上记住（点下方「补充这条知识」）",
                        "elapsed_ms": _ms()}
        else:
            fts_scores = fts_candidates(con, qn, limit=(200 if full_scan else 100))
            if fts_scores:
                ids = list(fts_scores)
                marks = ",".join("?" for _ in ids)
                rows = [dict(r) for r in con.execute(
                    "SELECT * FROM terms WHERE id IN (%s)" % marks, ids)]
            elif full_scan:
                rows = [dict(r) for r in con.execute("SELECT * FROM terms").fetchall()]
            else:
                rows = []
        scored = []
        for r in rows:
            s, reasons = score_term(q, r, fts_scores.get(r["id"], 0.0))
            scored.append((s, reasons, r))
    scored.sort(key=lambda x: (-x[0], 0 if plain_norm(x[2]["title"]) == qn else 1))
    if not scored:
        return {"ok": False, "refused": True, "score": 0.0,
                "reason": "未收录该概念，不编造定义，也不输出无关联想",
                "suggest": "告诉我准确意思，我马上记住（点下方「补充这条知识」）",
                "elapsed_ms": _ms()}
    top_s, top_reasons, top = scored[0]
    elapsed = _ms()
    if top_s < threshold:
        return {"ok": False, "refused": True, "score": round(top_s, 3),
                "reason": "未收录该概念，不编造定义，也不输出无关联想",
                "suggest": "告诉我准确意思，我马上记住（点下方「补充这条知识」）",
                "elapsed_ms": elapsed}
    alts = [{"title": r["title"], "score": round(s, 3)} for s, _, r in scored[1:4] if s >= threshold * 0.7]
    intent = "fact" if FACT_CUE.search(q) else "definition"
    facts = _rank_facts(q, top) if intent == "fact" else []
    reply = "【%s · %s】%s" % (top["domain"], top["title"], top["definition"])
    if facts:
        reply += "\n补充事实：" + facts[0]
    return {
        "ok": True, "refused": False, "score": round(top_s, 3),
        "title": top["title"], "domain": top["domain"],
        "intent": intent, "facts": facts[:3],
        "reply": reply,
        "evidence": {
            "matched_by": top_reasons,
            "source": top["source"],
            "source_rank": _source_rank(top),
            "version": _field(top, "version"),
            "valid_from": _field(top, "valid_from"),
            "keywords": top["keywords"],
            "features": top["features"],
            "fts_candidates": len(fts_scores),
        },
        "alternatives": alts,
        "elapsed_ms": elapsed,
    }

