"""语义泛化层：拼音容错/语料同义/共现近邻（只读参考库）。"""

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
from .config import NUMERIC_RE, SEMANTIC_PATH, STOP_PHRASES
from .guard import _is_direct_hit
from .core import _ask_kb
from .kb import _BUILTIN_CORPUS_RE, _DEF_ASK_RE, _FACT_ASK_RE
from .normalize import normalize, plain_norm
from .sandbox import open_db_ro
from .vector import _hint_label


# ---------------- 语义泛化层（拼音容错 / 语料同义 / 共现近邻，只读参考库） ----------------
class SemanticKB:
    """data/semantic_kb.sqlite3 的只读封装：汉字拼音表、标题拼音键、语料同义别名、共现近邻。"""

    def __init__(self, path):
        self.path = pathlib.Path(path)
        self.con = open_db_ro(path)
        self._pinyin = None
        self._related_terms = None

    def pinyin_table(self):
        if self._pinyin is None:
            self._pinyin = {r["ch"]: r["py"] for r in self.con.execute("SELECT ch, py FROM pinyin")}
        return self._pinyin

    def related_terms(self):
        if self._related_terms is None:
            self._related_terms = [r[0] for r in self.con.execute("SELECT DISTINCT term FROM related")]
        return self._related_terms

    def close(self):
        try:
            self.con.close()
        except Exception:
            pass


def open_semantic(path=None):
    p = pathlib.Path(path) if path else SEMANTIC_PATH
    if not p.exists():
        return None
    return SemanticKB(p)


_SEM_NEAR_MIN_SYL = 3
_SEM_NEAR_MAX_SYL = 8




def _sem_py_syllables(sem, text):
    tbl = sem.pinyin_table()
    out = []
    for ch in text:
        p = tbl.get(ch)
        if not p:
            return None
        out.append(p)
    return out


def _syl_parts(syl):
    for ini in ("zh", "ch", "sh"):
        if syl.startswith(ini):
            return ini, syl[len(ini):]
    if syl and syl[0] in "bpmfdtnlgkhjqxrzcsyw":
        return syl[0], syl[1:]
    return "", syl


def _syl_confusable(a, b):
    """两个拼音音节是否像一个输入错别字：同韵母（j/q/x、平翘舌混淆）、同声母且仅前后鼻音之差、同长度/长度差一位。"""
    ia, fa = _syl_parts(a)
    ib, fb = _syl_parts(b)
    if fa and fa == fb:
        return True
    if ia and ia == ib:
        if fa == fb or fa + "g" == fb or fb + "g" == fa:
            return True
    if len(a) == len(b):
        return sum(1 for x, y in zip(a, b) if x != y) == 1
    s, l = (a, b) if len(a) < len(b) else (b, a)
    if len(l) - len(s) != 1:
        return False
    i = j = diff = 0
    while i < len(s) and j < len(l):
        if s[i] == l[j]:
            i += 1
            j += 1
        else:
            diff += 1
            j += 1
            if diff > 1:
                return False
    return True


def _sem_titles_at(sem, con, key, kind, limit=300):
    """按拼音键取候选标题，并只保留当前知识库里真实存在的标题。"""
    rows = sem.con.execute(
        "SELECT title, py FROM title_py WHERE key=? AND kind=? LIMIT ?", (key, kind, limit)).fetchall()
    if not rows:
        return []
    by_title = {}
    for r in rows:
        by_title.setdefault(r["title"], r["py"])
    titles = list(by_title)
    present = set()
    for i in range(0, len(titles), 50):
        chunk = titles[i:i + 50]
        marks = ",".join("?" * len(chunk))
        for r in con.execute("SELECT title FROM terms WHERE title IN (%s)" % marks, chunk):
            present.add(r["title"])
    return [(t, by_title[t]) for t in titles if t in present]


def _sem_pinyin_candidates(sem, con, qn):
    """同音（整词拼音一致）优先，其次单音节近音；歧义时宁可不纠。返回 [(mode, title)]。"""
    if len(qn) < 2 or not all("\u4e00" <= c <= "\u9fff" for c in qn):
        return []
    syl = _sem_py_syllables(sem, qn)
    if not syl:
        return []
    # 问句本身是任意库的已知词条标题（词典里查得到的真词），不当作错别字改写成同音词
    if sem.con.execute("SELECT 1 FROM title_py WHERE title=? LIMIT 1", (qn,)).fetchone():
        return []
    key = " ".join(syl)
    # 若候选标题在归一化后与问句一致（如 定→订 这类同音归一造成的表面差异），词法层本就会精确命中，
    # 不算错别字，避免把正常精确命中改标成「拼音纠错」并降分
    cand = [(t, py) for t, py in _sem_titles_at(sem, con, key, "exact") if normalize(t) != qn]
    if len(cand) == 1:
        return [("exact", cand[0][0])]
    if len(cand) > 1:
        return []
    if not (_SEM_NEAR_MIN_SYL <= len(syl) <= _SEM_NEAR_MAX_SYL):
        return []
    near = {}
    for i in range(len(syl)):
        k = " ".join(syl[:i] + ["*"] + syl[i + 1:])
        for title, py in _sem_titles_at(sem, con, k, "near", limit=120):
            cs = py.split(" ")
            if len(cs) != len(syl) or normalize(title) == qn:
                continue
            if all(cs[j] == syl[j] for j in range(len(syl)) if j != i) and _syl_confusable(syl[i], cs[i]):
                near[title] = py
    if len(near) == 1:
        return [("near", next(iter(near)))]
    return []


def _sem_alias_paths(sem, con, qn, max_depth=2, max_paths=6):
    """沿 alias 同义边做最多两跳 BFS，找能落到当前库标题上的路径。返回 [(score, path, kind)]。"""
    found = []
    visited = {qn}
    frontier = [(qn, [], 1.0)]
    for _depth in range(max_depth):
        nxt = []
        for skey, path, sc in frontier:
            try:
                rows = sem.con.execute(
                    "SELECT canonical, kind, score FROM alias WHERE skey=? ORDER BY score DESC LIMIT 8",
                    (skey,)).fetchall()
            except sqlite3.OperationalError:
                return []
            for r in rows:
                canon = r["canonical"]
                if canon in visited:
                    continue
                visited.add(canon)
                np = path + [canon]
                nsc = min(sc, float(r["score"])) - 0.05 * len(np)
                if con.execute("SELECT 1 FROM terms WHERE title=? LIMIT 1", (canon,)).fetchone():
                    found.append((nsc, np, r["kind"]))
                elif len(np) < max_depth:
                    nsk = normalize(canon) or plain_norm(canon)
                    if nsk and nsk not in visited:
                        nxt.append((nsk, np, nsc))
        frontier = nxt
        if len(found) >= max_paths:
            break
    found.sort(key=lambda x: (-x[0], len(x[1])))
    seen, out = set(), []
    for sc, p, kind in found:
        if p[-1] in seen:
            continue
        seen.add(p[-1])
        out.append((round(sc, 3), p, kind))
    return out[:max_paths]


def _sem_related_candidates(sem, con, qn, limit=3):
    """共现语义近邻：问句本身或其中占主导（≥60%）的已知词条的 Top 近邻，且近邻在当前库有词条。"""
    if len(qn) < 2 or len(qn) > 12 or NUMERIC_RE.search(qn):
        return []
    if not all("\u4e00" <= c <= "\u9fff" for c in qn):
        return []
    try:
        if sem.con.execute("SELECT 1 FROM related WHERE term=? LIMIT 1", (qn,)).fetchone():
            surfaces = [qn]
        else:
            cands = [t for t in sem.related_terms()
                     if len(t) >= 2 and t in qn and len(t) / len(qn) >= 0.6]
            cands.sort(key=len, reverse=True)
            surfaces = cands[:1]
    except sqlite3.OperationalError:
        return []
    out = []
    for t in surfaces:
        rows = sem.con.execute(
            "SELECT nbr, cooc, pmi FROM related WHERE term=? ORDER BY cooc DESC, pmi DESC LIMIT ?",
            (t, limit * 3)).fetchall()
        for r in rows:
            if con.execute("SELECT 1 FROM terms WHERE title=? LIMIT 1", (r["nbr"],)).fetchone():
                out.append((t, r["nbr"], int(r["cooc"]), float(r["pmi"])))
                if len(out) >= limit:
                    break
        if out:
            break
    return out


def _try_semantic(con, q, qn, threshold, t0, sem, allow_ops=True, full_scan=True,
                  allow_grounded=True, allow_related=True, intent_hint=None):
    """语义泛化回退：语料同义/别称 → 拼音同音/近音纠错 → 共现语义近邻。命中返回带标注的结果，否则 None。

    纠错命中标题时直接按该标题词条构造答案（preset_row），不再走召回与比较/因果/多跳。
    intent_hint（可选）：意图近邻提示，仅在高置信判定为释义/用途问法时放行被事实正则误拦的内置语料。
    """
    if sem is None:
        return None

    def _finish(res, typ, frm, to, label, cap, extra=None):
        ev = res.setdefault("evidence", {})
        ev["matched_by"] = [label] + list(ev.get("matched_by", []))
        sem_ev = {"type": typ, "from": frm, "to": to, "label": label}
        if extra:
            sem_ev.update(extra)
        ev["semantic"] = sem_ev
        res["semantic"] = sem_ev
        res["score"] = round(max(float(threshold), min(float(res.get("score", 0.0)), cap)), 3)
        return res

    def _builtin_blocked(res):
        # 内置百科/成语/诗词/典籍/教程只用于释义类问法；语义纠错不得绕过该门控
        bdom = str(res.get("domain") or "")
        return bool(_BUILTIN_CORPUS_RE.search(bdom) and _FACT_ASK_RE.search(q) and not _DEF_ASK_RE.search(q))

    def _answer_title(title):
        row = con.execute("SELECT * FROM terms WHERE title=? LIMIT 1", (title,)).fetchone()
        if not row:
            return None
        res = _ask_kb(con, title, normalize(title), threshold, t0, allow_ops=False, full_scan=False,
                      preset_row=dict(row))
        if not res.get("ok") or res.get("title") != title:
            return None
        if _builtin_blocked(res):
            # 意图近邻补位：高置信释义/用途问法被事实正则误拦时放行（附标注，可观测）
            if not intent_hint or float(intent_hint.get("margin") or 0.0) < 0.12 \
                    or intent_hint.get("intent") not in ("definition", "usage"):
                return None
            res.setdefault("evidence", {}).setdefault("matched_by", []).append(
                _hint_label(intent_hint) + ": 释义/用途问法放行内置语料")
        return res

    # 问句本身就是当前库的词条标题：直接由词法精确命中回答，不做同义/拼音改写
    is_exact_title = bool(con.execute("SELECT 1 FROM terms WHERE title=? LIMIT 1", (qn,)).fetchone())
    if allow_grounded and not is_exact_title:
        # 1) 语料学习的同义/别称（含两跳传递）
        for sc, path, kind in _sem_alias_paths(sem, con, qn):
            title = path[-1]
            if normalize(title) == qn:
                continue
            res = _answer_title(title)
            if res is None:
                continue
            label = "语义纠错(同义): %s → %s" % (qn, title)
            return _finish(res, "alias", qn, title, label, 0.90,
                           {"kind": kind, "path": path, "score": sc})

        # 2) 拼音同音（整词） / 单音节近音纠错
        for mode, title in _sem_pinyin_candidates(sem, con, qn):
            res = _answer_title(title)
            if res is None:
                continue
            label = "语义纠错(拼音): %s → %s" % (qn, title)
            return _finish(res, "pinyin_" + mode, qn, title, label, 0.90, {"mode": mode})

    # 3) 共现语义近邻（最后兜底：只在当前库没有任何可答结果时启用）
    if allow_related:
        for surface, nbr, cooc, pmi in _sem_related_candidates(sem, con, qn):
            res = _answer_title(nbr)
            if res is None or not _is_direct_hit(res):
                continue
            label = "语义近邻: %s ≈ %s（语料共现，非严格同义）" % (surface, nbr)
            res = _finish(res, "related", surface, nbr, label, 0.75,
                          {"surface": surface, "cooc": cooc, "pmi": round(pmi, 2),
                           "note": "共现关联，非严格同义"})
            res["reply"] = "（语义近邻：%s ≈ %s，语料共现相关，非严格同义）\n%s" % (
                surface, nbr, res.get("reply", ""))
            return res
    return None





