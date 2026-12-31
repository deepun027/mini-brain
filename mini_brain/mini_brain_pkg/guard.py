"""证据约束护栏：数值/版本/序号/残段/核心词冲突判定。"""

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
from .config import NUMERIC_RE, ORD_RE, ORD_SUFFIX_RE, RESIDUE_RE, SOURCE_RULES, YEAR_RE, _YEAR_FOLLOW_RE
from .normalize import plain_norm


def _field(row, key):
    return row[key] if key in row.keys() else ""


def _source_rank(row):
    s = str(_field(row, "source") or "").lower()
    for pat, rank in SOURCE_RULES:
        if re.search(pat, s):
            return rank
    return 3


def _source_bonus(row):
    """机构官网 +0.06 / 权威媒体 +0.04 / 百科科普 +0.02 / 用户导入 0。"""
    return 0.02 * (3 - _source_rank(row))


def _kw_match(k, qn):
    """关键词/别名在归一化问句中的边界安全匹配。"""
    if not k or not qn:
        return False
    if k == qn:
        return True
    if k.isascii() and any(c.isalnum() for c in k):
        # ASCII 缩写/代号要求字母数字边界，防止 c919 命中 c9190、fast 命中 fast9981
        return re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", qn) is not None
    if len(k) <= 2:
        # 中文短别名只认精确相等或几乎占满问句，避免「祝融」「九章」被长问句吸走；
        # 且要求问句不短于关键词，防止单字关键词反过来“覆盖”更短的虚词/单字问句
        return k in qn and len(qn) >= len(k) and len(k) / max(len(qn), 1) >= 0.7
    return k in qn


def _numeric_conflict(qn, row):
    """问句中出现但候选词条完全未提及的数字，通常是伪造概念的后缀。"""
    nums = NUMERIC_RE.findall(qn)
    if not nums:
        return False
    hay = plain_norm(" ".join(str(_field(row, k) or "") for k in
                     ("title", "keywords", "aliases", "definition", "features", "version")))
    return any(n not in hay for n in nums)


def _version_conflict(qn, row):
    """问句年份与词条 version 年份不一致（如 2020 年的「九章」vs 2026 年「九章四号」）。"""
    ver = str(_field(row, "version") or "")
    if not ver:
        return False
    vy, qy = set(YEAR_RE.findall(ver)), set(YEAR_RE.findall(qn))
    return bool(qy and vy and not (qy & vy))


def _residue_conflict(qn, t):
    """标题被包含时，若标题后紧跟数字/中文序号后缀（「X-9981 太空微波炉」「X2030」「X二号」），
    视为伪概念编号而非合法疑问；问句其它位置出现数字（「2025年诺贝尔奖」「误报率1%时」）不算，
    避免误伤正常事实问句。"""
    if not t or t not in qn or qn == t:
        return False
    idx = qn.find(t)
    before, after = qn[:idx], qn[idx + len(t):]
    residue = (before + after).strip()
    if RESIDUE_RE.match(after) or RESIDUE_RE.match(residue):
        return True
    # 「标题+年份+实质问句」（如「甲城2024年人口多少」）是合法事实问句，只按数字软降权；
    # 仅「标题+年份后缀」且后面没有实质内容（如「星弦引擎2030是什么」「水的化学式2030」）才判伪概念
    ym = re.match(r"^(\d{2,4})年(.*)$", after)
    if ym:
        rest = ym.group(2)
        # 只有后接明确的属性/事实问法（人口、数据、多少…）才算合法事实问句；
        # 「2027年最新研究」这类仍按伪造年份后缀拒答
        if len(rest) >= 2 and _YEAR_FOLLOW_RE.match(rest):
            return False
        return True
    return bool(re.match(r"(?:\d+|[一二三四五六七八九十零两]+号)", after))


def _ordinal_suffix_conflict(qn, row):
    """问句以中文序号结尾而标题无序号（「月亮二号」「TLS二号」）：指代另一代际实体。"""
    if not qn or not ORD_SUFFIX_RE.search(qn):
        return False
    return not ORD_RE.findall(plain_norm(row["title"]))


def _row_hay(row):
    return plain_norm(" ".join(str(_field(row, k) or "") for k in
                     ("title", "keywords", "aliases", "definition", "features", "version")))


def _suffix_number_conflict(qn, row, t):
    """问句以编号结尾而该编号不在词条任何字段里（「X2030」「X二号」）：在指代另一个具体编号的实体。"""
    m = re.search(r"(?:\d+|[一二三四五六七八九十零两]号)$", qn)
    if not m:
        return False
    tok = m.group(0)
    if tok.endswith("号") and not ORD_RE.findall(t):
        return True
    return tok not in _row_hay(row)


def _core_mismatch(qn, t):
    """首字不同且互不含对方首字：视为不同专名，抑制 bigram/正文重叠误加分。"""
    if not qn or not t or qn[0] == t[0]:
        return False
    return qn[0] not in t and t[0] not in qn


def _ordinal_conflict(qn, row):
    """中文序号不同（「嫦娥一号」vs「嫦娥五号」）：同名不同代，判为冲突。"""
    qo, to = set(ORD_RE.findall(qn)), set(ORD_RE.findall(plain_norm(row["title"])))
    return bool(qo and to and not (qo & to))




_SEM_DIRECT_REASONS = ("标题精确匹配", "标题包含", "别名精确匹配", "关键词/别名命中", "单字命中")


def _is_direct_hit(res):
    """命中理由里是否含标题/关键词/别名的直接证据（区别于仅靠正文 bigram 的间接命中）。"""
    reasons = (res.get("evidence") or {}).get("matched_by") or []
    return any(str(r).startswith(_SEM_DIRECT_REASONS) for r in reasons)


def _is_exact_hit(res):
    """问句与词条标题（或别名）完全一致：可信到不需要再做语义纠错。"""
    reasons = (res.get("evidence") or {}).get("matched_by") or []
    return any(str(r).startswith(("标题精确匹配", "别名精确匹配")) for r in reasons)
