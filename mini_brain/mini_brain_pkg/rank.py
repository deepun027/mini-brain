"""词条打分与 FTS 召回（score_term/fts_candidates）。"""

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
from .config import ATOMIC_SUFFIX, NUMERIC_RE, _CJK_RE, _SINGLE_STOP
from .guard import _core_mismatch, _field, _kw_match, _numeric_conflict, _ordinal_conflict, _ordinal_suffix_conflict, _residue_conflict, _source_bonus, _suffix_number_conflict, _version_conflict
from .kb import _text_bigrams, bigrams, ngram_tokens
from .normalize import normalize, plain_norm


def score_term(q, row, bm25_bonus=0.0):
    qn = normalize(q)
    if len(qn) == 1 and (qn in _SINGLE_STOP or not _CJK_RE.match(qn)):
        return 0.0, ["单字虚词/非中文：拒答"]
    t = plain_norm(row["title"])
    kws = [plain_norm(k) for k in (row["keywords"] or "").replace("、", ",").split(",") if k.strip()]
    als = [plain_norm(k) for k in (_field(row, "aliases") or "").replace("、", ",").split(",") if k.strip()]
    body = plain_norm((row["features"] or "") + " " + (row["definition"] or ""))
    nums = NUMERIC_RE.findall(qn)
    num_conflict = _numeric_conflict(qn, row)
    ver_conflict = _version_conflict(qn, row)
    ord_conflict = _ordinal_conflict(qn, row)
    residue_conf = _residue_conflict(qn, t)
    ord_suffix = _ordinal_suffix_conflict(qn, row)
    hard_conflict = residue_conf or ord_suffix or _suffix_number_conflict(qn, row, t)
    core_gap = False
    s = 0.0
    reasons = []
    if qn and qn == t:
        s += 0.62
        reasons.append("标题精确匹配")
    elif qn and t and (qn in t or t in qn):
        if t in qn and residue_conf:
            s += 0.06
            reasons.append("标题包含但后缀数字/序号冲突")
        else:
            ratio = min(len(qn), len(t)) / max(len(qn), len(t))
            s += 0.20 + 0.35 * ratio
            reasons.append("标题包含")
    qt, tt = bigrams(qn), bigrams(t)
    jac = len(qt & tt) / len(qt | tt) if (qt | tt) else 0.0
    s += 0.25 * jac
    # 双向 bigram 高覆盖：容忍中文倒装 / 语序变化（如「引擎星弦」→「星弦引擎」）
    cov_q = len(qt & tt) / len(qt) if qt else 0.0
    cov_t = len(qt & tt) / len(tt) if tt else 0.0
    # 仅在两个短专名高度相似但首字不同时才判为近似干扰（如「蛟龙一号」vs「华龙一号」）
    core_gap = bool(_core_mismatch(qn, t) and len(qn) <= 12 and cov_q >= 0.4 and cov_t >= 0.4)
    if cov_q >= 0.5 and cov_t >= 0.5 and not core_gap:
        s += 0.18 * min(cov_q, cov_t)
        reasons.append("字符bigram双向覆盖%.0f%%" % (min(cov_q, cov_t) * 100))
    if qn and t:
        s += 0.20 * difflib.SequenceMatcher(None, qn, t).ratio()
    if qn and qn in als:
        s += 0.62
        reasons.append("别名精确匹配")
    for k in kws + als:
        if _kw_match(k, qn):
            s += 0.32
            reasons.append("关键词/别名命中:" + k)
            break
    # 单字兜底：只认标题或关键词/别名的字符命中，不拿长定义做证据，避免误命中
    if len(qn) == 1:
        if qn in t:
            s += 0.45
            reasons.append("单字命中标题")
        if qn in kws or qn in als:
            s += 0.35
            reasons.append("单字命中关键词/别名")
    fb = bigrams(body)
    qt_ev = _text_bigrams(qn)
    if qt_ev and len(qn) >= 4:
        ov_count = len(qt_ev & fb)
        overlap = ov_count / len(qt_ev)
        # 长问句仅靠 1 个 bigram 重叠不足以构成特征证据（如「九章算术」只共享「九章」）；
        # 数字 bigram 已剔除，避免「水2024年」靠数字片段匹配无关正文
        if overlap >= 0.25 and (ov_count >= 2 or len(qt_ev) < 3):
            if num_conflict or ord_conflict:
                w = 0.25
            elif core_gap:
                w = 0.10
            else:
                w = 1.0
            s += 0.55 * overlap * w
            if overlap >= 0.60 and w == 1.0:
                s += 0.15
            reasons.append("特征证据重叠%.0f%%%s" % (
                overlap * 100, "（冲突降权）" if w < 1.0 else ""))
    if num_conflict:
        s -= 0.10
        reasons.append("问句数字与词条冲突")
    elif nums and (qn == t or t in qn):
        # 问句里的年份/编号确实出现在该词条中（如「甲城2024年人口多少」）：作为事实证据加分
        s += 0.15
        reasons.append("问句数字与词条一致")
    if ord_conflict:
        s -= 0.12
        reasons.append("中文序号冲突")
    if core_gap:
        s -= 0.12
        reasons.append("核心专名不同")
    if ver_conflict:
        s -= 0.15
        reasons.append("版本年份冲突")
    if ATOMIC_SUFFIX in row["title"]:
        s -= 0.08  # 原子事实条目不抢占定义型主概念
    s += _source_bonus(row) + bm25_bonus
    if hard_conflict:
        # 标题被加编号后缀、或问句以「X号」指另一代实体：无论其它项如何叠加都不得过阈值
        s = min(s, 0.30)
        reasons.append("编号后缀冲突：按未知实体拒答")
    vu = ""
    try:
        vu = str(_field(row, "valid_until") or "")
    except Exception:
        vu = ""
    if vu:
        exp_ts = _parse_valid_date(vu)
        if exp_ts is not None and time.time() > exp_ts:
            # 知识保鲜：过有效期（valid_until 当天 24 点前仍有效）的词条整体降权并显式标注，
            # 仍可命中但会被内置/新词条挤出，回复的证据里可见「已过期」提示
            s *= 0.6
            reasons.append("该条目标注已过期(%s)：得分×0.6" % vu[:10])
    return min(1.0, max(0.0, s)), reasons


def _parse_valid_date(s):
    """解析 valid_from/valid_until 的日期（YYYY-MM-DD [HH:MM[:SS]] 或 ISO 日期）；
    valid_until 视为「有效期截止到该日 23:59:59」，返回 Unix 时间戳；解析失败返回 None。"""
    s = str(s or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            st = time.strptime(s[:19].strip(), fmt)
        except ValueError:
            continue
        ts = time.mktime(st)
        if fmt == "%Y-%m-%d":
            ts += 86399  # 纯日期：截止到当天 23:59:59
        return ts
    return None


def fts_candidates(con, qn, limit=200):
    """用预切 bigram OR 查询走倒排索引召回候选，返回 {rowid: bm25_bonus}。"""
    toks = ngram_tokens(qn)[:24]
    if not toks:
        return {}
    expr = " OR ".join('"' + t + '"' for t in toks)
    out = {}
    try:
        for r in con.execute(
            "SELECT rowid, bm25(terms_fts, 4.0, 1.0, 1.0, 2.0) AS b"
            " FROM terms_fts WHERE terms_fts MATCH ? ORDER BY b LIMIT ?",
            (expr, limit),
        ):
            out[r["rowid"]] = min(0.15, max(0.0, -float(r["b"]) * 0.03))
    except sqlite3.OperationalError:
        pass
    return out


