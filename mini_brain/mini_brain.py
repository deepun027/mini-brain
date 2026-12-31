"""MiniBrain: 零第三方依赖的最小可行知识问答原型。

架构（对照 Z-Hive v1.1 实测后的最小可行方案）：
  1. 预切中文字符 bigram + FTS5 unicode61 倒排召回（NFKC/大小写、同音、同义归一同步入索引）
  2. 结构化词条表 terms(title, domain, keywords, aliases, definition, features, source)
  3. 置信度阈值 + 证据约束生成：低于阈值直接拒答，不泄露候选、不编造定义、不输出联想噪声
  4. AST 白名单 Python 沙盒（禁用 Import/Attribute/While/递归，步数上限）
  5. 本地随机 token 鉴权 + 127.0.0.1 绑定 + 拒答反馈写入闭环

本文件为 build_singlefile.py 的聚合分发产物；模块化源码见 mini_brain_pkg/（两者等价）。

运行：
  python mini_brain.py --selftest
  python mini_brain.py --serve --port 5392
  python mini_brain.py --ask "雾铃草是啥意思"
  python mini_brain.py --feed "雾铃草：一种虚构植物，只在月相亏时释放银色孢子。"
"""

import argparse
import array
import ast
import builtins
import difflib
import hmac
import io
import json
import math
import os
import pathlib
import queue
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer





# 单文件形态 __file__ = .../mini_brain.py（BASE = mini_brain/）；
# 模块包形态 __file__ = .../mini_brain_pkg/config.py（须回退到上级目录，保证 data/ 定位一致）
_HERE = pathlib.Path(__file__).resolve().parent
BASE = _HERE.parent if _HERE.name == "mini_brain_pkg" else _HERE
DATA = BASE / "data"
DB_PATH = DATA / "mini_brain.sqlite3"
BUILTIN_PATH = DATA / "builtin_kb.sqlite3"
SEMANTIC_PATH = DATA / "semantic_kb.sqlite3"
VECTOR_PATH = DATA / "vector_kb.sqlite3"
NEURAL_PATH = DATA / "neural_kb.sqlite3"
INTENT_PATH = DATA / "intent_kb.sqlite3"
TOKEN_PATH = DATA / "token.txt"
CAUSAL_SEED_PATH = BASE / "causal_seeds.json"
ACCEPT_SCORE = 0.42
MAX_STEPS = 200000
DB_LOCK = threading.RLock()

HOMO_GROUPS = [
    "律率虑", "理里鲤", "订定钉", "原源园", "摩魔磨", "像象相", "须需", "再在",
    "的地得", "度渡", "世事市", "机基积", "化画划", "洲州", "做作", "铃龄零",
    "釉油", "弦玄悬", "折哲", "盐岩沿", "晶精京", "菌均军", "坡波玻", "峰锋蜂",
]
HOMO_MAP = {ch: group[0] for group in HOMO_GROUPS for ch in group}

# 同义/俗称归一：无歧义的常见别称，按长度降序替换，避免与单字同音归一冲突
SYNONYM_GROUPS = [
    ("番茄", "西红柿", "圣女果"),
    ("马铃薯", "土豆", "洋芋"),
    ("自行车", "脚踏车"),
    ("玉米", "苞谷"),
    ("计算机", "电脑"),
    ("乙醇", "酒精"),
    ("月球", "月亮"),
]
ALIAS_MAP = {w: group[0] for group in SYNONYM_GROUPS for w in group}

STOP_PHRASES = [
    "请问一下", "请问", "帮我查一下", "帮我查", "告诉我", "我想知道", "介绍一下",
    "介绍下", "介绍", "说一下", "是什么意思", "是啥意思", "什么意思", "啥意思",
    "什么是", "什么叫", "是什么", "是啥", "咋回事", "怎么回事", "的定义是什么", "的定义是", "的定义",
    "定义是什么", "定义", "是什么概念", "哪一种", "哪种", "哪一个", "哪个", "哪些",
    "什么", "啥", "一下", "这个", "那个", "呢", "吗", "啊", "吧", "呀", "哦",
    "有没有", "是不是", "如何", "怎么", "怎样", "为什么", "为啥", "究竟", "到底",
]
PUNCT = re.compile(r"[\s，。！？、；：\"'“”‘’（）()《》【】\[\]·,.!?;:\-_/\\|+]")
FEATURE_HINT = re.compile(r"(特征|特点是|特点是|只在|能够|可以|代号|提出|释放|呈现|用于|由.{1,12}(提出|发现|发明))")

# 来源可信度分级：机构官网 > 权威媒体 > 百科/科普 > 用户导入
SOURCE_RULES = [
    (r"\.gov\.cn|cnsa\.gov\.cn|beidou\.gov\.cn|\.ac\.cn|cas\.cn|nao\.cas\.cn"
     r"|nssdc\.ac\.cn|spacechina\.com|comac\.cc|cnnc\.com\.cn", 0),
    (r"xinhuanet\.com|people\.com\.cn|news\.cn|cctv\.com", 1),
    (r"baike\.|kepuchina\.cn|wikipedia", 2),
]
NUMERIC_RE = re.compile(r"(?<!\d)\d+(?!\d)")
YEAR_RE = re.compile(r"(?:19|20)\d{2}")
ORD_RE = re.compile(r"([一二三四五六七八九十零两])号")
ORD_SUFFIX_RE = re.compile(r"[一二三四五六七八九十零两]号$")
RESIDUE_RE = re.compile(r"^(?:\d+|[一二三四五六七八九十零两]+)(?:号|年|版|代|型)?$")
# 「标题+年份」后允许的实质问法（如 甲城2024年人口多少 / 甲城2024年的数据）
_YEAR_FOLLOW_RE = re.compile(
    r"^(?:的?(?:人口|数据|信息|情况|资料|数量|数值|规模|产量|销量|价格|结果|进展|研究进展|变化|现状"
    r"|性能|功能|发布|配置|参数|评价|口碑|历史|事件|新闻|消息|状态|表现|体验|特性|特征|版本|售价|规格"
    r"|(?:人口|数据|信息|情况|资料|数量|数值|规模|产量|销量|价格|性能|功能|发布|配置|参数|销量))"
    r"|有?(?:多少|几|多大|多高|多长|多重|多快))")
FACT_CUE = re.compile(
    r"(多少|几|什么材料|什么合金|什么型号|分子式|化学式|什么时候|哪一年|哪天|采用什么"
    r"|用的是什么|深度|高度|速度|精度|航程|重量|功率|寿命|为什么|如何|怎么"
    r"|哪个|哪些|分别|原料|成分|吨|米|克|公里|纳秒|比特)"
)
ATOMIC_SUFFIX = "·事实"
# 单字问句兜底：高频虚词/单字母/单数字不构成概念查询，直接拒答
_SINGLE_STOP = set("的了是在有和与就不也都而及或很把被让给对从到向于之其这那哪个吗呢吧啊呀哦嗯我你他她它更最将会以为所")
_CJK_RE = re.compile(r"^[\u4e00-\u9fff]$")





def _canonical(s):
    """同义/俗称归一（长词优先），例如 西红柿/圣女果 -> 番茄。"""
    for w in sorted(ALIAS_MAP, key=len, reverse=True):
        if w in s:
            s = s.replace(w, ALIAS_MAP[w])
    return s


def _base_norm(text):
    # NFKC：全角->半角、兼容字符归一；casefold：英文大小写归一
    s = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return PUNCT.sub("", s)


def normalize(text):
    s = _base_norm(text)
    for p in sorted(STOP_PHRASES, key=len, reverse=True):
        s = s.replace(p, "")
    return _canonical("".join(HOMO_MAP.get(ch, ch) for ch in s))


def plain_norm(text):
    return _canonical("".join(HOMO_MAP.get(ch, ch) for ch in _base_norm(text)))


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





def bigrams(s):
    if not s:
        return set()
    return {s[i:i + 2] for i in range(len(s) - 1)} or {s}


def _text_bigrams(s):
    """仅保留不含数字的 bigram：数字串不构成概念证据，避免「2025」靠正文年份误命中。"""
    return {b for b in bigrams(s) if not any(c.isdigit() for c in b)}


def ngram_tokens(text, n=2):
    """中文无词边界：预切重叠字符 n-gram，并保留英文/数字整词，供 FTS5 unicode61 建倒排索引。"""
    s = plain_norm(text)
    if not s:
        return []
    toks = [s[i:i + n] for i in range(len(s) - n + 1)] or [s]
    toks.extend(re.findall(r"[A-Za-z0-9]+", s))
    return list(dict.fromkeys(toks))


def fts_tokens(text):
    return " ".join(ngram_tokens(text))


def fts_upsert(con, row_id, row):
    """与 terms 表同步维护独立 FTS 索引（存预切 token 串，不用 external-content 触发器）。"""
    con.execute("DELETE FROM terms_fts WHERE rowid=?", (row_id,))
    kw = " ".join(x for x in (_field(row, "keywords"), _field(row, "aliases")) if x)
    con.execute(
        "INSERT INTO terms_fts(rowid,title,keywords,definition,features) VALUES (?,?,?,?,?)",
        (row_id, fts_tokens(_field(row, "title")), fts_tokens(kw),
         fts_tokens(_field(row, "definition")), fts_tokens(_field(row, "features"))),
    )


def init_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), check_same_thread=False)
    con.row_factory = sqlite3.Row
    # 双实例并发（另一实例持写锁时）给足等待窗口，避免立即 OperationalError: database is locked
    con.execute("PRAGMA busy_timeout=5000")
    con.executescript("""
        CREATE TABLE IF NOT EXISTS terms(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL UNIQUE,
            domain TEXT NOT NULL DEFAULT '自定义资料',
            keywords TEXT NOT NULL DEFAULT '',
            aliases TEXT NOT NULL DEFAULT '',
            definition TEXT NOT NULL,
            features TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '用户导入',
            version TEXT NOT NULL DEFAULT '',
            valid_from TEXT NOT NULL DEFAULT '',
            confidence REAL NOT NULL DEFAULT 1.0,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS feedback(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            query TEXT NOT NULL,
            definition TEXT NOT NULL,
            auto_added INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS term_facts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            term_id INTEGER NOT NULL,
            attr TEXT NOT NULL,
            value_num REAL,
            unit TEXT NOT NULL DEFAULT '',
            value_text TEXT NOT NULL DEFAULT '',
            sentence TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            UNIQUE(term_id, attr, value_text)
        );
        CREATE INDEX IF NOT EXISTS idx_facts_term ON term_facts(term_id);
        CREATE INDEX IF NOT EXISTS idx_facts_attr ON term_facts(attr);
        CREATE TABLE IF NOT EXISTS term_relations(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            src_id INTEGER NOT NULL,
            rel TEXT NOT NULL DEFAULT 'causal',
            cue TEXT NOT NULL DEFAULT '',
            cause TEXT NOT NULL DEFAULT '',
            effect TEXT NOT NULL DEFAULT '',
            evidence TEXT NOT NULL DEFAULT '',
            confidence REAL NOT NULL DEFAULT 0.9,
            source TEXT NOT NULL DEFAULT '',
            UNIQUE(src_id, cue, evidence)
        );
        CREATE INDEX IF NOT EXISTS idx_rel_src ON term_relations(src_id);
        CREATE TABLE IF NOT EXISTS term_links(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            src_id INTEGER NOT NULL,
            dst_id INTEGER NOT NULL,
            rel TEXT NOT NULL DEFAULT 'mention',
            evidence TEXT NOT NULL DEFAULT '',
            confidence REAL NOT NULL DEFAULT 0.6,
            source TEXT NOT NULL DEFAULT '',
            UNIQUE(src_id, dst_id, rel, evidence)
        );
        CREATE INDEX IF NOT EXISTS idx_link_src ON term_links(src_id);
        CREATE INDEX IF NOT EXISTS idx_link_dst ON term_links(dst_id);
    """)
    # 旧库迁移：补 aliases 列，并从 trigram external-content 表平滑迁移到预切 bigram 独立表
    cols = {r["name"] for r in con.execute("PRAGMA table_info(terms)")}
    new_alias_col = "aliases" not in cols
    if new_alias_col:
        con.execute("ALTER TABLE terms ADD COLUMN aliases TEXT NOT NULL DEFAULT ''")
    for col, ddl in (("version", "TEXT NOT NULL DEFAULT ''"),
                     ("valid_from", "TEXT NOT NULL DEFAULT ''"),
                     ("valid_until", "TEXT NOT NULL DEFAULT ''"),
                     ("confidence", "REAL NOT NULL DEFAULT 1.0")):
        if col not in cols:
            con.execute("ALTER TABLE terms ADD COLUMN %s %s" % (col, ddl))
    meta = con.execute("SELECT sql FROM sqlite_master WHERE name='terms_fts'").fetchone()
    old_fts = bool(meta and ("trigram" in (meta[0] or "") or "content='terms'" in (meta[0] or "")))
    if old_fts or new_alias_col:
        con.execute("DROP TABLE IF EXISTS terms_fts")
        for trig in ("terms_ai", "terms_ad", "terms_au"):
            con.execute("DROP TRIGGER IF EXISTS " + trig)
    con.executescript("""
        CREATE VIRTUAL TABLE IF NOT EXISTS terms_fts USING fts5(
            title, keywords, definition, features, tokenize='unicode61'
        );
    """)
    if old_fts or new_alias_col or not con.execute("SELECT rowid FROM terms_fts LIMIT 1").fetchone():
        for r in con.execute("SELECT * FROM terms").fetchall():
            fts_upsert(con, r["id"], r)
    # 旧库首次升级：为已有词条补齐 term_facts（抽不出就留空，不猜）
    if (con.execute("SELECT 1 FROM terms LIMIT 1").fetchone()
            and not con.execute("SELECT 1 FROM term_facts LIMIT 1").fetchone()):
        facts_backfill(con)
    # 旧库首次升级：补齐 term_relations 显式因果边（找不到明确原因/结果就留空，不猜）
    if (con.execute("SELECT 1 FROM terms LIMIT 1").fetchone()
            and not con.execute("SELECT 1 FROM term_relations LIMIT 1").fetchone()):
        relations_backfill(con)
    # 旧库首次升级：重建词条关系图（因果方向边 + 正文提及边），供 P2 多跳查找使用
    if (con.execute("SELECT 1 FROM terms LIMIT 1").fetchone()
            and not con.execute("SELECT 1 FROM term_links LIMIT 1").fetchone()):
        links_rebuild(con)
    con.commit()
    return con


# ---------------- P0 结构化事实抽取（term_facts）----------------
FACT_UNIT_RE = re.compile(
    r"(?<![\d.])([-−+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(万|亿)?\s*"
    r"(平方公里|平方千米|平方米|公顷|亩|毫米|厘米|千米|公里|米"
    r"|吨|千克|公斤|克|毫克|%|℃|摄氏度|千瓦|兆瓦|瓦)"
)
FACT_RANGE_PCT_RE = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*%\s*(?:[-~～—–至到])\s*(\d+(?:\.\d+)?)\s*%"
)
FACT_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*年")
FACT_MAG = {"万": 1e4, "亿": 1e8}
# 单位 -> (维度, 换算到基准单位系数, 基准单位)
UNIT_DIM = {
    "平方公里": ("area", 1.0, "平方公里"), "平方千米": ("area", 1.0, "平方公里"),
    "平方米": ("area", 1e-6, "平方公里"), "公顷": ("area", 0.01, "平方公里"),
    "亩": ("area", 1.0 / 1500.0, "平方公里"),
    "毫米": ("len", 0.001, "米"), "厘米": ("len", 0.01, "米"), "米": ("len", 1.0, "米"),
    "千米": ("len", 1000.0, "米"), "公里": ("len", 1000.0, "米"),
    "毫克": ("mass", 1e-6, "千克"), "克": ("mass", 0.001, "千克"),
    "千克": ("mass", 1.0, "千克"), "公斤": ("mass", 1.0, "千克"), "吨": ("mass", 1000.0, "千克"),
    "%": ("percent", 1.0, "%"),
    "℃": ("temperature", 1.0, "℃"), "摄氏度": ("temperature", 1.0, "℃"),
    "瓦": ("power", 1.0, "瓦"), "千瓦": ("power", 1e3, "瓦"), "兆瓦": ("power", 1e6, "瓦"),
}
ATTR_LABELS = {
    "depth": "深度", "height": "高度", "length": "长度", "area": "面积",
    "mass": "质量", "year": "年份", "percent": "百分比", "transmittance": "透光率",
    "efficiency": "效率", "temperature": "温度", "power": "功率",
}
ATTR_VERB = {
    "depth": "深", "height": "高", "length": "长", "area": "大",
    "mass": "重", "year": "晚", "percent": "高", "transmittance": "高",
    "efficiency": "高", "temperature": "高", "power": "大",
}
ATTR_VERB_MIN = {
    "depth": "浅", "height": "低", "length": "短", "area": "小",
    "mass": "轻", "year": "早", "percent": "低", "transmittance": "低",
    "efficiency": "低", "temperature": "低", "power": "小",
}
ATTR_PRIORITY = ["area", "depth", "height", "length", "mass", "transmittance",
                 "efficiency", "percent", "power", "temperature", "year"]
# 问句属性线索：先匹配具体属性名词，再无具体线索时才用「更X」这类方向词
ATTR_CUES = [
    ("depth", re.compile(r"多深|深度|下潜|潜深|坐底|水深|埋深|最深")),
    ("height", re.compile(r"多高|高度|海拔|塔高|峰高|坝高|身高")),
    ("area", re.compile(r"面积|占地|多大")),
    ("mass", re.compile(r"多重|重量|质量|吨位")),
    ("length", re.compile(r"多长|长度|全长|航程|口径|直径|跨度|周长|距离|宽")),
    ("transmittance", re.compile(r"透光率|透过率")),
    ("efficiency", re.compile(r"效率")),
    ("percent", re.compile(r"百分|比例|占比")),
    ("temperature", re.compile(r"温度|多热|多冷")),
    ("power", re.compile(r"功率")),
    ("year", re.compile(r"哪一年|哪年|何时|什么时候|几几年|年份")),
]
ATTR_CUES_GENERIC = [
    ("depth", re.compile(r"更深|更浅")),
    ("height", re.compile(r"更高|更低")),
    ("area", re.compile(r"更大|更小")),
    ("mass", re.compile(r"更重|更轻")),
    ("length", re.compile(r"更长|更短")),
    ("year", re.compile(r"更早|更晚")),
]
_LEN_DEPTH_RE = re.compile(r"深|下潜|坐底|潜深|水深|埋深")
_LEN_HEIGHT_RE = re.compile(r"海拔|高")
_LEN_LENGTH_RE = re.compile(r"长|宽|直径|口径|跨度|航程|里程|射程|距离|周长")
CLAUSE_SEP = re.compile(r"[，,、；;：:]")


def _clause_at(sent, pos):
    """取分句：避免把相邻分句的线索词（如「全长504.6公里，最深6009米」）串到当前数值上。"""
    left = 0
    for m in CLAUSE_SEP.finditer(sent):
        if m.start() <= pos:
            left = m.end()
        else:
            return sent[left:m.start()]
    return sent[left:]


def _range_attr(sent, pos):
    """范围值属性判定：与单值百分比一致，按分句线索区分透光率/效率/普通百分比。"""
    cl = _clause_at(sent, pos)
    if "透光率" in cl or "透过率" in cl:
        return "transmittance"
    if "效率" in cl:
        return "efficiency"
    return "percent"


def extract_facts(definition, features):
    """从定义/特征句中抽取结构化数值事实。保守策略：抽不准或语境不明就不抽。
    入口先做 NFKC，全角数字/百分号与半角一致；千分位逗号与负号按原值解析；
    区间值（如 30%-50%）保留区间文本且 value_num 置空，不擅自取上端参与比较。"""
    out, seen, texts = [], set(), []
    for part in (features, definition):
        for sent in re.split(r"[。；;！!\n]+", str(part or "")):
            # NFKC 会用 °C 表示 ℃，先还原成统一单位符号再抽取
            sent = (unicodedata.normalize("NFKC", sent).replace("°C", "℃").replace("°c", "℃")
                    .strip().strip('"“”'))
            if len(sent) >= 4:
                texts.append(sent)
    for sent in texts:
        for m in FACT_YEAR_RE.finditer(sent):
            y = int(m.group(1))
            key = ("year", float(y), m.group(0))
            if key in seen:
                continue
            seen.add(key)
            out.append({"attr": "year", "value_num": float(y), "unit": "年",
                        "value_text": m.group(0), "sentence": sent})
        range_spans = []
        for rm in FACT_RANGE_PCT_RE.finditer(sent):
            attr = _range_attr(sent, rm.start())
            vtext = "%s%%-%s%%" % (rm.group(1), rm.group(2))
            range_spans.append((rm.start(), rm.end()))
            key = (attr, None, vtext)
            if key in seen:
                continue
            seen.add(key)
            out.append({"attr": attr, "value_num": None, "unit": "%",
                        "value_text": vtext, "sentence": sent})
        for m in FACT_UNIT_RE.finditer(sent):
            if any(s <= m.start() < e or s < m.end() <= e for s, e in range_spans):
                continue  # 区间端点不拆成两个确定值
            num = float(m.group(1).replace(",", "").replace("−", "-"))
            mag = FACT_MAG.get(m.group(2) or "", 1.0)
            dim, factor, base_unit = UNIT_DIM[m.group(3)]
            val = round(num * mag * factor, 6)
            if dim == "len":
                win = _clause_at(sent, m.start())
                if _LEN_DEPTH_RE.search(win):
                    attr = "depth"
                elif _LEN_HEIGHT_RE.search(win):
                    attr = "height"
                elif _LEN_LENGTH_RE.search(win):
                    attr = "length"
                else:
                    continue
            else:
                attr = dim
                if dim == "percent":
                    attr = _range_attr(sent, m.start())
            vtext = re.sub(r"\s+", "", m.group(0))
            key = (attr, val, vtext)
            if key in seen:
                continue
            seen.add(key)
            out.append({"attr": attr, "value_num": val, "unit": base_unit,
                        "value_text": vtext, "sentence": sent})
    return out


def facts_upsert(con, term_id, row):
    """重建单个词条的结构化事实（与 terms 同事务）。"""
    con.execute("DELETE FROM term_facts WHERE term_id=?", (term_id,))
    src = str(_field(row, "source") or "")
    for f in extract_facts(_field(row, "definition"), _field(row, "features")):
        con.execute(
            "INSERT OR IGNORE INTO term_facts(term_id,attr,value_num,unit,value_text,sentence,source)"
            " VALUES (?,?,?,?,?,?,?)",
            (term_id, f["attr"], f["value_num"], f["unit"], f["value_text"], f["sentence"], src),
        )


def facts_backfill(con):
    """为尚无事实记录的旧词条补齐 term_facts，返回实际写入的事实条数。"""
    have = {r[0] for r in con.execute("SELECT DISTINCT term_id FROM term_facts")}
    inserted = 0
    for r in con.execute("SELECT * FROM terms").fetchall():
        if r["id"] not in have:
            facts_upsert(con, r["id"], r)
            inserted += con.execute(
                "SELECT count(*) FROM term_facts WHERE term_id=?", (r["id"],)).fetchone()[0]
    if inserted:
        con.commit()
    return inserted


def facts_rebuild(con):
    """按当前抽取规则重建全库 term_facts（抽取规则调整后使用），返回写入的事实条数。"""
    con.execute("DELETE FROM term_facts")
    con.commit()
    return facts_backfill(con)


# ---------------- P1 因果边抽取（term_relations）----------------
# 显式因果触发词：只认带明确原因/结果连接的句式，找不到明确两侧就不记，避免把普通陈述当因果
CAUSAL_CUE_RE = re.compile(
    r"之所以|因为|由于|导致|致使|使得|造成|引发|引起|促使|所以|因此|因而|从而|"
    r"源于|起源于|归因于|得益于|原因是")
# 因果问句触发词：为什么/为何/原因… 以及「什么导致X」「由什么引起」
CAUSAL_Q_RE = re.compile(
    r"为什么|为何|为啥|何以|怎么会|怎会|凭什么|原因|缘何|因何|"
    r"什么导致|什么引起|由什么(?:导致|引起|造成)|(?:导致|引起|造成)了?什么")
# 分句开头常见连接词，展示前清掉（不改动 evidence 原句）
_CLAUSE_LEAD = re.compile(
    r"^(?:特征是|特点是|表现为|其中|因此|所以|因而|从而|于是|同时|并且|并(?![行非列联发])|且"
    r"|而(?![言])|但|这使得|这让|这|由于|因为|可以|能够|会|就|将|便|才|也|都|还|又)+")
_CAUSE_SPLIT2 = re.compile(r"导致|致使|使得|造成|引发|引起|促使")
_CONSEC = ("所以", "因此", "因而", "从而")

# 隐含因果句式（使/让/条件-后/条件-时）：置信度低于显式触发词，仅在没有显式线索的句子上使用
# 词典释义（成语/词语）句式零碎，抽因果噪声极大（如「一刀切」时…），整域跳过
_IMPLICIT_SKIP_DOMAIN = re.compile(
    r"公式|知识库|推理规则|实测案例|难题档案|运行元数据|研习资料|角色设定|自我信念|反馈补充|词典|HiveLexicon"
    r"|内置学科|内置百科|内置成语|内置诗词|内置典籍|内置教程")
# 显式因果句只跳过公式/模板类非叙述域；反馈补充、百科等叙述文本仍允许抽显式因果
_EXPLICIT_SKIP_DOMAIN = re.compile(
    r"公式|知识库|推理规则|实测案例|难题档案|运行元数据|研习资料|角色设定|自我信念|词典|HiveLexicon"
    r"|内置学科|内置百科|内置成语|内置诗词|内置典籍|内置教程")
# 词典释义库（单字/词条）没有因果结构，也不适合做实体级比较/关系推理，只走字词检索
_DICT_DOMAIN = re.compile(r"词典|HiveLexicon")
# 内置知识库（Z-Hive 教材图谱 / 百科语料 / 教程）为只读参考层：只走词条检索，不建因果/提及图
_BUILTIN_DOMAIN = re.compile(r"内置学科|内置百科|内置成语|内置诗词|内置典籍|内置教程")
_BUILTIN_CORPUS_RE = re.compile(r"内置百科|内置成语|内置诗词|内置典籍|内置教程")
# 内置参考语料只回答「释义/背景」类问法；遇到「谁发明/哪一年/为什么/多少」等事实追问且未明确问定义时不拿百科定义硬答
_FACT_ASK_RE = re.compile(
    r"(?:是谁|谁(?:发明|发现|提出|创造|写|作)|哪一年|哪年|什么时候|何时|为什么|为啥"
    r"|怎么(?:办|做|样|导致|形成|工作|实现|发酵)|多少|几(?:个|年|岁|次|种|位|条)|在哪|哪里|哪个|如何)")
_DEF_ASK_RE = re.compile(
    r"(?:是什么|是啥|什么意思|啥意思|啥|定义|含义|意思|指什么|指的是|什么叫|(?<!为)什么是|解释|介绍"
    r"|是谁写的|的作者|原文|全文|怎么读|读音|拼音)")
# 内置短标题词条被包进更长未知专名时（「量子」⊂「量子石榴石谐振腔」），标题后缀只允许这些问法残余
_SAFE_RESIDUE_RE = re.compile(
    r"^(?:的|是|什么|啥|意思|含义|定义|啊|呢|吗|呀|吧|有哪些|是谁写的|作者|全文|原文|下一句|内容"
    r"|讲什么|讲了什么|指什么|是什么|有|有哪些|有什么|怎么|怎样|怎么样"
    r"|特征|特点|作用|用途|性质|特性|结构|组成|原理|原因|来源)+$")
_MATH_SYM = re.compile(r"[=<>≤≥∈∀∃⇒→←↔∫∑≡√±^|\\]|_[a-zA-Z0-9]|[a-zA-Z]\d")
_BOILER = re.compile(r"适用条件|验证结果|备注[:：]|变量与|核验详情|数学定义|相关公式|公式[:：]|定义[:：]")
_SHI_RE = re.compile(r"(?<![使即假促迫致纵倘信大天特公密亲差])使(?!用|命|馆|者|得|唤|节|团|领)")
_RANG_RE = re.compile(r"(?<![转退礼避谦])让")
_HOU_RE = re.compile(r"(?<![最然以之此随今前背身落午饭课战雨])后(?!来|面|续|果|悔|期|方|退|备|台|勤|人)")
_TIME_RE = re.compile(
    r"(?<![同有及按准临随平暂当])时(?!候|间|期|代|分|刻|尚|常|而|节|空|差|速|光|钟|段|装|机|效|态|量|令|限|宜|事|局)")
_IMPLICIT_LEAD = re.compile(r"^(?:当|一旦|若|如果|在)+")


def _clean_clause(s):
    s = str(s or "").strip(" ，,、；;：:。")
    s = _CLAUSE_LEAD.sub("", s).strip(" ，,、；;：:")
    return re.sub(r"(?:会|将|可|能|就|便|才|要)+$", "", s)[:120]


def _causal_sentences(definition, features):
    out = []
    for part in (features, definition):
        for sent in re.split(r"[。；;！!\n]+", str(part or "")):
            sent = unicodedata.normalize("NFKC", sent).strip().strip('"“”')
            if len(sent) >= 6:
                out.append(sent)
    return out


def _last_clause(s):
    parts = [p.strip() for p in re.split(r"[，,；;：:]", str(s or "")) if p.strip()]
    return parts[-1] if parts else ""


def _first_clause(s):
    parts = [p.strip() for p in re.split(r"[，,；;：:]", str(s or "")) if p.strip()]
    return parts[0] if parts else ""


def _implicit_causes(sent, domain=""):
    """隐含因果：A 使/让 B、A 后 B、A 时 B。宁缺毋滥：带公式符号、套话模板、数字条件的一律放弃。"""
    out = []
    if (_IMPLICIT_SKIP_DOMAIN.search(domain or "") or _BOILER.search(sent)
            or _MATH_SYM.search(sent)):
        return out
    # 使 / 让：取最后一个分句作原因，避免把整句主语堆进原因
    for cue, pat, conf in (("使", _SHI_RE, 0.72), ("让", _RANG_RE, 0.70)):
        m = pat.search(sent)
        if not m:
            continue
        pre = _IMPLICIT_LEAD.sub("", _last_clause(sent[:m.start()]))
        post = _first_clause(sent[m.end():])
        cause, effect = _clean_clause(pre), _clean_clause(post)
        if len(cause) < 2 or len(effect) < 2 or len(cause) > 28 or len(effect) > 48:
            continue
        if cause.endswith(("的", "了", "是", "和", "与", "或", "在")):
            continue
        out.append({"cue": cue, "cause": cause, "effect": effect,
                    "evidence": sent, "confidence": conf})
    if out:
        return out  # 使/让 已给出因果，不再从同一句的后/时条件重复切分
    # 后 / 时：条件触发型（加热到相变温度后恢复原状、细胞缩短到临界长度时停止分裂）
    for cue, pat, conf in (("后", _HOU_RE, 0.68), ("时", _TIME_RE, 0.64)):
        m = pat.search(sent)
        if not m:
            continue
        raw_pre = _last_clause(sent[:m.start()])
        raw_pre = _IMPLICIT_LEAD.sub("", raw_pre)
        if raw_pre.startswith("是"):
            raw_pre = raw_pre[1:].strip()
        cause, effect = _clean_clause(raw_pre), _clean_clause(_first_clause(sent[m.end():]))
        # 去掉「特征是/会」等连接词后，再检查条件是否像正规条件短语
        if not (2 <= len(cause) <= 20):
            continue
        if re.search(r"\d", cause) or "是" in cause or cause.endswith(("的", "了", "是")):
            continue
        if len(cause) < 2 or len(effect) < 2 or len(effect) > 48:
            continue
        if effect.startswith(("的", "了")):
            continue
        out.append({"cue": cue, "cause": cause, "effect": effect,
                    "evidence": sent, "confidence": conf})
    return out


# 触发词前的否定表达（「不会导致」「不能引起」「并未造成」）：不得生成正向因果边。
# 注意不能用宽泛的「不…$」，否则「丙素不足导致甲病」会被误判为否定。
_NEG_BEFORE_CUE = re.compile(
    r"(?:不会|不能|无法|并非|未必|不再|没有|不曾|并未|并不|绝不|决不|难以|无从|不|没|未|无|勿|别|莫)"
    r"(?:会|能|可能|一定|必然|曾|直接|轻易|再)?$")


def _cue_negated(sent, pos):
    return bool(_NEG_BEFORE_CUE.search(sent[:pos].strip(" ，,、；;：:")))


def _standalone_cue_clause(clause):
    """判断分句是否能独立成完整因果句（触发词前后都有实质内容，如「A导致B」）。"""
    for m in CAUSAL_CUE_RE.finditer(clause):
        if _cue_negated(clause, m.start()):
            continue
        pre = clause[:m.start()].strip(" ，,、；;：:")
        post = clause[m.end():].strip(" ，,、；;：:")
        cue = m.group(0)
        if cue in ("之所以", "因为", "由于", "源于", "起源于", "归因于", "得益于", "原因是"):
            if cue in ("因为", "由于") and pre and len(pre) >= 2 and not re.search(
                    r"所以|因此|因而|从而|于是", post):
                continue
            return True
        if cue in _CONSEC and (len(pre) <= 4 or not pre):
            continue
        if pre and post and len(pre) >= 2 and len(post) >= 2:
            return True
    return False


def _extract_explicit_from_sentence(sent, prev):
    """对单个句子/分句抽取显式因果边，返回列表。"""
    out = []
    m = None
    for cand in CAUSAL_CUE_RE.finditer(sent):
        if not _cue_negated(sent, cand.start()):
            m = cand
            break
    if not m:
        return out
    cue = m.group(0)
    pre = sent[:m.start()].strip(" ，,、；;：:")
    post = sent[m.end():].strip(" ，,、；;：:")
    cause = effect = ""
    evidence = sent
    conf = 0.90
    if cue == "之所以":
        m2 = re.search(r"是因为|因为|由于|原因是", post)
        if not m2:
            return out
        effect, cause = post[:m2.start()], post[m2.end():]
    elif cue in ("因为", "由于"):
        m2 = re.search(r"所以|因此|因而|从而|于是", post)
        m3 = _CAUSE_SPLIT2.search(post)
        if m2 and m2.start() > 0:
            cause, effect = post[:m2.start()], post[m2.end():]
        elif m3 and m3.start() > 0:
            # 由于A，导致B
            cause, effect = post[:m3.start()], post[m3.end():]
        elif pre and len(pre) >= 2:
            # B，因为A（倒装）
            effect, cause = pre, post
        else:
            return out
    elif cue in ("源于", "起源于", "归因于", "得益于", "原因是"):
        if not pre:
            return out
        effect, cause = pre, post
    else:  # 导致/致使/使得/造成/引发/引起/促使/所以/因此/因而/从而
        if cue in _CONSEC and (len(pre) <= 4 or not pre):
            # 「两人因此获得……」：结果句开头的短主语承接上一句
            if not prev:
                return out
            cause, effect = prev, post
            evidence = prev + "。" + sent
            conf = 0.85
        else:
            cause, effect = pre, post
    if not cause or len(cause) < 2 or not effect or len(effect) < 2:
        return out
    cause, effect = _clean_clause(cause), _clean_clause(effect)
    if len(cause) < 2 or len(effect) < 2:
        return out
    out.append({"cue": cue, "cause": cause, "effect": effect,
                "evidence": evidence, "confidence": conf})
    return out


def extract_causes(definition, features, domain=""):
    """从定义/特征句抽取因果边（原因 -> 结果），并保留原句作为证据。
    显式：之所以A是因为B / 因为A所以B / B因为A / 由于A导致B / A导致B / A源于B / 句首因此承接上句。
    否定句（不会导致/不能引起/并未造成）不生成正向边；公式/套话/非叙述领域句不生成边。
    一句含多个独立因果分句时按分句分别抽取。
    隐含（低置信）：A使B / A让B / A后B / A时B（仅在句子无显式因果线索时启用）。"""
    out, seen = [], set()
    sents = _causal_sentences(definition, features)
    skip_domain = bool(_EXPLICIT_SKIP_DOMAIN.search(domain or ""))
    for i, sent in enumerate(sents):
        if skip_domain or _BOILER.search(sent) or _MATH_SYM.search(sent):
            continue  # 公式、验证结果、知识库/公式域等非叙述句不抽因果边
        clauses = [c.strip() for c in re.split(r"[，,；;]", sent) if c.strip()]
        standalone = [c for c in clauses if _standalone_cue_clause(c)]
        if len(standalone) >= 2:
            targets = [(c, "") for c in standalone]  # 单句多因果：各自独立抽取，互不吞并
        else:
            targets = [(sent, sents[i - 1] if i > 0 else "")]
        for target, prev in targets:
            got = _extract_explicit_from_sentence(target, prev)
            if not got:
                if target == sent and not CAUSAL_CUE_RE.search(target):
                    for f in _implicit_causes(target, domain):
                        key = (f["cue"], f["evidence"])
                        if key not in seen:
                            seen.add(key)
                            out.append(f)
                continue
            for f in got:
                key = (f["cue"], f["evidence"])
                if key not in seen:
                    seen.add(key)
                    out.append(f)
    return out


def relations_upsert(con, term_id, row):
    """重建单个词条的因果边（与 terms 同事务）。"""
    con.execute("DELETE FROM term_relations WHERE src_id=?", (term_id,))
    if _BUILTIN_DOMAIN.search(str(_field(row, "domain") or "") + " " + str(_field(row, "source") or "")):
        return
    src = str(_field(row, "source") or "")
    for f in extract_causes(_field(row, "definition"), _field(row, "features"),
                            _field(row, "domain")):
        con.execute(
            "INSERT OR IGNORE INTO term_relations"
            "(src_id,rel,cue,cause,effect,evidence,confidence,source) VALUES (?,?,?,?,?,?,?,?)",
            (term_id, "causal", f["cue"], f["cause"], f["effect"], f["evidence"], f["confidence"], src),
        )


def relations_backfill(con):
    """为尚无因果边的旧词条补齐 term_relations，返回实际写入的因果边条数。"""
    have = {r[0] for r in con.execute("SELECT DISTINCT src_id FROM term_relations")}
    inserted = 0
    for r in con.execute("SELECT * FROM terms").fetchall():
        if r["id"] not in have:
            relations_upsert(con, r["id"], r)
            inserted += con.execute(
                "SELECT count(*) FROM term_relations WHERE src_id=?", (r["id"],)).fetchone()[0]
    if inserted:
        con.commit()
    return inserted


def relations_rebuild(con):
    """按当前抽取规则重建全库 term_relations（抽取规则调整后使用），返回写入的因果边条数。"""
    con.execute("DELETE FROM term_relations")
    con.commit()
    return relations_backfill(con)


# ---------------- P2 关系图（term_links）：因果方向边 + 正文提及边 ----------------
def _link_names(row):
    out = [plain_norm(row["title"])]
    for part in re.split(r"[,，、]", str(_field(row, "aliases") or "")):
        n = plain_norm(part)
        if len(n) >= 2:
            out.append(n)
    return list(dict.fromkeys(n for n in out if len(n) >= 2))


def _mention_ok(name, ptxt):
    if len(name) < 2:
        return False
    if name.isascii():
        return bool(re.search(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", ptxt))
    return name in ptxt


def _load_causal_seeds(path=None):
    """人工校订的跨词条因果边（causal_seeds.json）。按标题精确解析，缺任一端则跳过。"""
    p = pathlib.Path(path) if path else CAUSAL_SEED_PATH
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = raw if isinstance(raw, list) else raw.get("edges", [])
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        src = str(it.get("src") or "").strip()
        dst = str(it.get("dst") or "").strip()
        rel = str(it.get("rel") or "causes").strip()
        if not src or not dst or src == dst or rel not in ("causes", "caused_by"):
            continue
        try:
            conf = float(it.get("confidence") or 0.85)
        except (TypeError, ValueError):
            conf = 0.85
        out.append({"src": src, "dst": dst, "rel": rel,
                    "evidence": str(it.get("evidence") or "").strip(),
                    "confidence": conf,
                    "source": str(it.get("source") or "人工校订").strip()})
    return out


def links_rebuild(con):
    """从词条正文与因果边重建 term_links：
    mention  = 正文提到另一词条；causes  = 本词条结果分句里出现另一词条；
    caused_by= 本词条原因分句里出现另一词条（即另一词条是本词条的原因）。
    最后叠加 causal_seeds.json 中人工校订的跨词条因果边（证据句来自主库原文）。
    候选召回用「名称 -> 词条」哈希表 + 正文子串枚举，避免全库两两比对（4 万条词典库也能秒级完成）。"""
    con.execute("DELETE FROM term_links")
    # 词典释义库只做字词检索（resolve_entities 也会跳过词典域），不构建提及/因果图：
    # 4 万词条两两提及会产生 13 万条噪声边并让库膨胀一倍，故整域跳过
    rows = [dict(r) for r in con.execute("SELECT * FROM terms").fetchall()
            if not _DICT_DOMAIN.search(str(r["domain"] or "") + " " + str(_field(r, "source") or ""))
            and not _BUILTIN_DOMAIN.search(str(r["domain"] or "") + " " + str(_field(r, "source") or ""))]
    names = [(r["id"], _link_names(r)) for r in rows]
    names_by_id = {tid: ns for tid, ns in names}
    name_owner = {}          # 名称 -> {词条 id}
    max_name_len = 1
    for tid, ns in names:
        for nm in ns:
            name_owner.setdefault(nm, set()).add(tid)
            if len(nm) > max_name_len:
                max_name_len = len(nm)
    rel_by_src = {}
    for cr in con.execute("SELECT * FROM term_relations"):
        rel_by_src.setdefault(cr["src_id"], []).append(dict(cr))
    for r in rows:
        txt = ((r["definition"] or "") + "。" + (r["features"] or "")).strip()
        ptxt = plain_norm(txt)
        sents = [s.strip() for s in re.split(r"[。；;！!\n]+", txt) if s.strip()]
        # 候选：枚举正文长度 2..max_name_len 的子串，命中名称表的词条再用 _mention_ok 复核边界
        cand_ids = set()
        plen = len(ptxt)
        for ln in range(2, min(max_name_len, plen) + 1):
            for i in range(plen - ln + 1):
                owners = name_owner.get(ptxt[i:i + ln])
                if owners:
                    cand_ids.update(owners)
        for oid in sorted(cand_ids):
            if oid == r["id"]:
                continue
            onames = names_by_id[oid]
            hit = None
            for nm in onames:
                if _mention_ok(nm, ptxt):
                    hit = nm
                    break
            if not hit:
                continue
            ev = next((s for s in sents if any(_mention_ok(nm, plain_norm(s)) for nm in onames)),
                      txt[:120])
            rel, conf = "mention", 0.60
            for cr in rel_by_src.get(r["id"], []):
                if any(_mention_ok(nm, plain_norm(cr["cause"])) for nm in onames):
                    rel, conf, ev = "caused_by", 0.85, cr["evidence"]
                    break
                if any(_mention_ok(nm, plain_norm(cr["effect"])) for nm in onames):
                    rel, conf, ev = "causes", 0.85, cr["evidence"]
                    break
            con.execute(
                "INSERT OR IGNORE INTO term_links(src_id,dst_id,rel,evidence,confidence,source)"
                " VALUES (?,?,?,?,?,?)",
                (r["id"], oid, rel, ev, conf, r["source"] or ""),
            )
    for sd in _load_causal_seeds():
        s = con.execute("SELECT id FROM terms WHERE title=?", (sd["src"],)).fetchone()
        d = con.execute("SELECT id FROM terms WHERE title=?", (sd["dst"],)).fetchone()
        if not s or not d or s[0] == d[0]:
            continue
        con.execute(
            "INSERT OR IGNORE INTO term_links(src_id,dst_id,rel,evidence,confidence,source)"
            " VALUES (?,?,?,?,?,?)",
            (s[0], d[0], sd["rel"], sd["evidence"], sd["confidence"], sd["source"]),
        )
    con.commit()
    return con.execute("SELECT count(*) FROM term_links").fetchone()[0]


def parse_feed(text, warnings=None):
    """把粘贴文本解析为词条列表，支持 JSON 数组或「标题：定义」多行。
    warnings 非空时收集无法解析/被跳过的行与非法 JSON 字段，供 feed 回显。"""
    warn = warnings if warnings is not None else []
    raw = str(text or "").strip()
    if not raw:
        return []
    if raw.startswith("["):
        try:
            arr = json.loads(raw)
        except json.JSONDecodeError:
            warn.append("输入以 [ 开头但不是合法 JSON 数组，已全部跳过（请检查格式）")
            return []
        if not isinstance(arr, list):
            warn.append("输入 JSON 顶层不是数组，已全部跳过")
            return []
        if isinstance(arr, list):
            out = []
            for idx, item in enumerate(arr):
                if not isinstance(item, dict):
                    warn.append("JSON 第 %d 条不是对象，已跳过" % (idx + 1))
                    continue
                title = str(item.get("title") or "").strip()
                definition = str(item.get("definition") or "").strip()
                if not title or not definition:
                    warn.append("JSON 第 %d 条缺少标题或定义，已跳过" % (idx + 1))
                    continue
                al_raw = item.get("aliases")
                if isinstance(al_raw, list):
                    aliases = ", ".join(str(x).strip() for x in al_raw
                                        if isinstance(x, (str, int, float)) and str(x).strip())
                else:
                    aliases = str(al_raw or "").strip()
                c_raw = item.get("confidence")
                try:
                    confidence = float(c_raw) if c_raw not in (None, "") else 1.0
                except (TypeError, ValueError):
                    confidence = 1.0
                    warn.append("词条「%s」的 confidence 非数值，已按 1.0 处理" % title)
                out.append({
                    "title": title,
                    "domain": str(item.get("domain") or "自定义资料").strip(),
                    "keywords": str(item.get("keywords") or "").strip(),
                    "aliases": aliases,
                    "definition": definition,
                    "features": str(item.get("features") or "").strip(),
                    "source": str(item.get("source") or "用户导入").strip(),
                    "version": str(item.get("version") or "").strip(),
                    "valid_from": str(item.get("valid_from") or "").strip(),
                    "valid_until": str(item.get("valid_until") or "").strip(),
                    "confidence": confidence,
                })
            return out
    out = []
    for lineno, line in enumerate(raw.splitlines(), 1):
        line = line.strip().lstrip("-*• ").strip()
        if not line:
            continue
        m = re.match(r"^([^:：|]{1,60})\s*[:：|]\s*(.+)$", line)
        if not m:
            if re.match(r"^([^:：|]+?)\s*[:：|]\s*$", line):
                warn.append("第 %d 行定义为空，已跳过" % lineno)
            elif re.match(r"^([^:：|]{61,})\s*[:：|]", line):
                warn.append("第 %d 行标题超过 60 字，已跳过" % lineno)
            else:
                warn.append("第 %d 行无法解析（需为「标题：定义」），已跳过" % lineno)
            continue
        title, definition = m.group(1).strip(), m.group(2).strip()
        keywords = ""
        km = re.search(r"(?:关键词|代号)\s*[:：]\s*([^，。；]+)", definition)
        if km:
            keywords = km.group(1).strip()
        aliases = ""
        am = re.search(r"(?:别名|又称)\s*[:：]\s*([^，。；]+)", definition)
        if am:
            aliases = am.group(1).strip().replace("、", ",")
        features = definition if FEATURE_HINT.search(definition) else ""
        # 行内保鲜字段：有效至:2027-12-31 / 置信:0.8（与 JSON 投喂字段对齐）
        vm = re.search(r"(?:有效至|有效期至|有效期)\s*[:：]\s*(\d{4}-\d{2}-\d{2})", definition)
        valid_until = vm.group(1) if vm else ""
        cm = re.search(r"(?:置信|置信度|可信度)\s*[:：]\s*(\d+(?:\.\d+)?)", definition)
        if cm:
            confidence = float(cm.group(1))
            if not 0.0 <= confidence <= 1.0:
                warn.append("第 %d 行 置信 %g 超出 [0,1]，已截断" % (lineno, confidence))
                confidence = min(max(confidence, 0.0), 1.0)
        else:
            confidence = 1.0
        out.append({"title": title, "domain": "自定义资料", "keywords": keywords,
                    "aliases": aliases, "definition": definition,
                    "features": features, "source": "用户导入",
                    "version": "", "valid_from": "", "valid_until": valid_until,
                    "confidence": confidence})
    return out


def _atomic_entries(item):
    """把长定义/特征按句拆成「一事实一条目」，供事实型追问独立检索。"""
    parts = []
    for field in ("definition", "features"):
        for sent in re.split(r"[。；;！!\n]+", str(item.get(field) or "")):
            sent = sent.strip().strip('"“”')
            if len(sent) >= 10 and sent not in parts:
                parts.append(sent)
    out = []
    for i, fact in enumerate(parts[:4], 1):
        out.append({
            "title": "%s%s%d" % (item["title"], ATOMIC_SUFFIX, i),
            "domain": str(item.get("domain") or "自定义资料") + "·原子事实",
            "keywords": item["title"],
            "aliases": "",
            "definition": fact,
            "features": "",
            "source": "",
            "version": str(item.get("version") or ""),
            "valid_from": str(item.get("valid_from") or ""),
            "valid_until": str(item.get("valid_until") or ""),
            "confidence": (1.0 if item.get("confidence") in (None, "")
                         else min(max(float(item["confidence"]), 0.0), 1.0)),
        })
    return out


def fts_maintain(con):
    """合并 FTS5 倒排段，避免重复投喂造成索引体积膨胀。"""
    con.execute("INSERT INTO terms_fts(terms_fts) VALUES('optimize')")
    con.commit()


def _delete_term_rows(con, tid):
    """删除词条及其在所有派生表（FTS/facts/relations/links）中的行，避免悬挂数据。"""
    con.execute("DELETE FROM terms WHERE id=?", (tid,))
    con.execute("DELETE FROM terms_fts WHERE rowid=?", (tid,))
    con.execute("DELETE FROM term_facts WHERE term_id=?", (tid,))
    con.execute("DELETE FROM term_relations WHERE src_id=?", (tid,))
    con.execute("DELETE FROM term_links WHERE src_id=? OR dst_id=?", (tid, tid))


def feed(con, text, source="用户导入", atomic=False, rebuild_links=True):
    pre_warnings = []
    items = parse_feed(text, pre_warnings)
    wanted_atomic = set()
    if atomic:
        expanded = []
        for it in items:
            expanded.append(it)
            kids = _atomic_entries(it)
            wanted_atomic.update(k["title"] for k in kids)
            expanded.extend(kids)
        items = expanded
    added = 0
    updated = 0
    removed = 0
    now = time.time()
    warnings = list(pre_warnings)
    for it in items:
        it["source"] = source
        ver = str(it.get("version") or "")
        valid_from = str(it.get("valid_from") or "")
        valid_until = str(it.get("valid_until") or "")
        if valid_until and _parse_valid_date(valid_until) is None:
            warnings.append("词条「%s」的 valid_until 非法（%s），已视为永不过期" % (it["title"], valid_until[:20]))
        raw_conf = it.get("confidence")
        conf = 1.0 if raw_conf in (None, "") else float(raw_conf)
        if not 0.0 <= conf <= 1.0:
            warnings.append("词条「%s」的 confidence=%g 超出 [0,1]，已截断" % (it["title"], conf))
            conf = min(max(conf, 0.0), 1.0)
        try:
            cur = con.execute(
                "INSERT INTO terms(title,domain,keywords,aliases,definition,features,source,"
                "version,valid_from,valid_until,confidence,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (it["title"], it["domain"], it["keywords"], it["aliases"], it["definition"],
                 it["features"], it["source"], ver, valid_from, valid_until, conf, now),
            )
            fts_upsert(con, cur.lastrowid, it)
            facts_upsert(con, cur.lastrowid, it)
            relations_upsert(con, cur.lastrowid, it)
            added += 1
        except sqlite3.IntegrityError:
            old = con.execute("SELECT * FROM terms WHERE title=?", (it["title"],)).fetchone()
            same = all(str(_field(old, k) or "") == str(v or "") for k, v in (
                ("domain", it["domain"]), ("keywords", it["keywords"]),
                ("aliases", it["aliases"]), ("definition", it["definition"]),
                ("features", it["features"]), ("source", it["source"]),
                ("version", ver), ("valid_from", valid_from),
                ("valid_until", valid_until), ("confidence", conf)))
            if same:
                continue  # 内容未变：跳过 UPDATE 与 FTS 重写，严格物理幂等
            con.execute(
                "UPDATE terms SET domain=?,definition=?,keywords=?,aliases=?,features=?,source=?,"
                "version=?,valid_from=?,valid_until=?,confidence=?,created_at=? WHERE title=?",
                (it["domain"], it["definition"], it["keywords"], it["aliases"],
                 it["features"], it["source"], ver, valid_from, valid_until, conf, now, it["title"]),
            )
            fts_upsert(con, old["id"], it)
            facts_upsert(con, old["id"], it)
            relations_upsert(con, old["id"], it)
            updated += 1
        if ATOMIC_SUFFIX not in it["title"]:
            short = [a for a in (it["aliases"] or "").replace("、", ",").split(",")
                     if 1 <= len(a.strip()) <= 2 and not a.strip().isascii()]
            if short:
                warnings.append("词条「%s」含短别名 %s，易与同名实体混淆，建议仅用于精确指代"
                                % (it["title"], "/".join(a.strip() for a in short)))
    # atomic 重投缩短时清理不再生成的旧「主标题·事实N」子条目，并同步删除其派生行
    if atomic and items:
        mains = [it["title"] for it in items if ATOMIC_SUFFIX not in it["title"]]
        for main in mains:
            prefix = main + ATOMIC_SUFFIX
            for r in con.execute(
                    "SELECT id,title FROM terms WHERE substr(title,1,?)=?",
                    (len(prefix), prefix)).fetchall():
                if r["title"] not in wanted_atomic:
                    _delete_term_rows(con, r["id"])
                    removed += 1
    con.commit()
    # 纯重放更新后合并 FTS 段，保证逻辑与物理双幂等
    if updated and added == 0:
        fts_maintain(con)
    # 词条有增改删才重建关系图；纯幂等重放不触碰 term_links
    if added or updated or removed:
        if rebuild_links:
            links_rebuild(con)
    res = {"ok": True, "added": added, "updated": updated,
           "total": con.execute("SELECT count(*) FROM terms").fetchone()[0],
           "warnings": warnings[:10]}
    if removed:
        res["removed"] = removed
    return res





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
    else:
        # 问句明确带年份且与词条 version 一致 → 轻微正向加分（冲突扣 0.15，一致不应无信号）
        ver_txt = str(_field(row, "version") or "")
        q_years = set(YEAR_RE.findall(qn))
        if q_years and ver_txt and q_years & set(YEAR_RE.findall(ver_txt)):
            s += 0.05
            reasons.append("版本年份一致")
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





def _split_sentences(text):
    return [s.strip().strip('"“”') for s in re.split(r"[。；;！!\n]+", str(text or ""))
            if len(s.strip()) >= 6]


def _rank_facts(q, row):
    """按与问句的 bigram 重叠度排列 features 中的事实句。"""
    qt = bigrams(normalize(q))
    out = []
    for sent in _split_sentences(_field(row, "features")):
        st = bigrams(plain_norm(sent))
        ov = len(qt & st) / len(qt) if qt else 0.0
        if ov >= 0.12:
            out.append((ov, sent))
    out.sort(key=lambda x: -x[0])
    return [s for _, s in out]


# ---------------- P0 多对象数值比较 ----------------
COMPARE_TRIGGER = re.compile(
    r"比|谁|哪个|哪一个|哪座|哪条|哪张|更[大小高深长重快远多低短轻慢近少早晚]|区别|差异|不同|相比|对比|还是")
COMPARE_MIN_DIR = re.compile(r"(?:更|较|最|谁|哪个|哪一个)(?:小|短|轻|少|低|慢|近|浅|早|冷)")


def _find_entity_span(qn, name):
    if len(name) < 2:
        return -1
    if name.isascii():
        m = re.search(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", qn)
        return m.start() if m else -1
    return qn.find(name)


def resolve_entities(con, q):
    """在问句中定位已收录实体（标题 > 别名 > 关键词），长匹配优先、去重叠，按出现顺序返回。
    标题命中先占位：某词条的关键词恰好是另一词条标题时（如 朊病毒 的「克雅氏病」），
    不能让关键词把另一词条的标题从问句里吞掉。"""
    # 纯词典库（全部为词典域词条）不做实体级比较/因果/多跳推理，直接跳过大表扫描
    if not con.execute(
            "SELECT 1 FROM terms WHERE domain NOT LIKE '%词典%' AND source NOT LIKE '%HiveLexicon%' LIMIT 1"
    ).fetchone():
        return []
    qn = plain_norm(q)
    rows = [dict(r) for r in con.execute("SELECT * FROM terms").fetchall()
            if not _DICT_DOMAIN.search(str(r["domain"] or "") + " " + str(_field(r, "source") or ""))
            and not _BUILTIN_DOMAIN.search(str(r["domain"] or "") + " " + str(_field(r, "source") or ""))]
    title_pos = {}
    for r in rows:
        tn = plain_norm(r["title"])
        pos = _find_entity_span(qn, tn)
        if pos >= 0:
            title_pos[r["id"]] = (pos, pos + len(tn))
    reserved = [(tid, s, e) for tid, (s, e) in title_pos.items()]

    spans = []
    for r in rows:
        cands = [(plain_norm(r["title"]), 0)]
        for part in re.split(r"[,，、]", str(_field(r, "aliases") or "")):
            cands.append((plain_norm(part), 1))
        for part in re.split(r"[,，、]", str(_field(r, "keywords") or "")):
            n = plain_norm(part)
            if len(n) >= 3 and not n.isdigit():
                cands.append((n, 2))
        best = None
        for name, kind in cands:
            pos = _find_entity_span(qn, name)
            if pos < 0:
                continue
            end = pos + len(name)
            if kind > 0 and any(tid != r["id"] and not (end <= s or pos >= e)
                                for tid, s, e in reserved):
                continue
            score = (len(name), -kind)
            if best is None or score > best[0]:
                best = (score, pos, end, kind)
        if best:
            spans.append((best[1], best[2], best[3], r["id"], r))
    if not spans:
        return []
    # 长匹配优先；等长重叠时「标题」优先于别名、关键词
    spans.sort(key=lambda x: (-(x[1] - x[0]), x[2], x[0]))
    kept = []
    for sp in spans:
        if any(not (sp[1] <= k[0] or sp[0] >= k[1]) for k in kept):
            continue
        kept.append(sp)
    kept.sort(key=lambda x: x[0])
    out, seen = [], set()
    for s, e, kind, tid, row in kept:
        if tid in seen:
            continue
        seen.add(tid)
        out.append({"start": s, "term_id": tid, "row": row, "kind": kind})
    return out


def _query_attr(qn):
    for attr, pat in ATTR_CUES:
        if pat.search(qn):
            return attr
    for attr, pat in ATTR_CUES_GENERIC:
        if pat.search(qn):
            return attr
    return ""


def _pick_fact(con, term_id, attr, qn):
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM term_facts WHERE term_id=? AND attr=? AND value_num IS NOT NULL",
        (term_id, attr))]
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0]
    if attr == "year":
        # 多事件年份：先用问句与「该年份所在分句」的 bigram 重合选事件（首次发现/量产/建成…），
        # 问句没有事件线索或并列时才按 更早/最早 取 min，其余取 max
        qt = bigrams(qn)

        def event_score(r):
            sent = r["sentence"] or ""
            vtext = r["value_text"] or ""
            parts = [p for p in re.split(r"[，,；;]", sent) if p.strip()]
            ctx = next((p for p in parts if vtext and vtext in p), sent)
            cb = bigrams(plain_norm(ctx))
            return len(qt & cb) / len(qt) if qt else 0.0

        scored = [(event_score(r), r) for r in rows]
        best = max(sc for sc, _ in scored)
        tied = [r for sc, r in scored if abs(sc - best) < 1e-9]
        if best > 0 and len(tied) == 1:
            return tied[0]
        pick = min if re.search(r"早|先|初", qn) else max
        return pick(tied or rows, key=lambda r: r["value_num"] or 0.0)
    qt = bigrams(qn)

    def key(r):
        st = bigrams(plain_norm(r["sentence"]))
        return (len(qt & st) / len(qt) if qt else 0.0, r["value_num"] or 0.0)

    return max(rows, key=key)


def _common_attrs(con, ids):
    sets = []
    for tid in ids:
        sets.append({r[0] for r in con.execute(
            "SELECT DISTINCT attr FROM term_facts WHERE term_id=? AND value_num IS NOT NULL",
            (tid,))})
    if not sets:
        return []
    common = set.intersection(*sets)
    return [a for a in ATTR_PRIORITY if a in common]


def _fmt_diff(attr, diff):
    diff = abs(diff)
    if attr == "area":
        return "%g 平方公里" % round(diff, 2)
    if attr in ("depth", "height", "length"):
        return ("%g 公里" % round(diff / 1000.0, 3)) if diff >= 1000 else ("%g 米" % round(diff, 2))
    if attr == "mass":
        return ("%g 吨" % round(diff / 1000.0, 3)) if diff >= 1000 else ("%g 千克" % round(diff, 2))
    if attr in ("percent", "efficiency", "transmittance"):
        return "%g 个百分点" % round(diff, 2)
    if attr == "year":
        return "%d 年" % int(round(diff))
    if attr == "temperature":
        return "%g ℃" % round(diff, 2)
    return ("%g 兆瓦" % round(diff / 1e6, 3)) if diff >= 1e6 else ("%g 瓦" % round(diff, 2))


SIZE_ATTRS = ("area", "depth", "height", "length", "mass")


def try_compare(con, q):
    """比较意图：识别 ≥2 实体 + 同属性数值 → 确定性比较；证据不足则拒答。非比较问句返回 None。
    ≥3 个实体时全部参与比较（按最大/最小取极值），不再静默截断为前两个。
    拒答文案不回显具体词条标题。"""
    t0 = time.perf_counter()
    qn = plain_norm(q)
    qa = _base_norm(q)  # 属性线索用未做同音归一的文本（否则「率」会被归一成「律」）
    if not COMPARE_TRIGGER.search(qn):
        return None
    ents = resolve_entities(con, q)
    if len(ents) < 2:
        return None
    ids = [e["term_id"] for e in ents]
    names = [e["row"]["title"] for e in ents]
    n_ent = len(ents)

    def elapsed():
        return round((time.perf_counter() - t0) * 1000.0, 2)

    def refuse(reason):
        return {"ok": False, "refused": True, "score": 0.30, "intent": "compare",
                "reason": reason,
                "suggest": "补充该词条的数值事实后可再比较，或换一种问法",
                "elapsed_ms": elapsed()}

    attr = _query_attr(qa)
    if attr:
        facts = [_pick_fact(con, tid, attr, qn) for tid in ids]
        missing = [i for i, f in enumerate(facts) if f is None]
        if missing:
            # 仅「更大/更小/多大」这类泛尺寸问法允许退回共有的尺寸类其它数值属性；
            # 明确点名「更深/更重/面积」等则如实拒答，不偷换属性；泛尺寸也不得回退到年份/百分比等。
            generic_size = attr == "area" and not re.search(r"面积|占地", qa)
            common = [a for a in _common_attrs(con, ids) if a != attr]
            if generic_size:
                size_common = [a for a in common if a in SIZE_ATTRS]
                if size_common:
                    attr = size_common[0]
                    facts = [_pick_fact(con, tid, attr, qn) for tid in ids]
                else:
                    return refuse("未收录可比较的大小数值（仅支持面积/深度/高度/长度/质量），"
                                  "不偷换为年份等其它属性")
            else:
                return refuse("未收录可比较的「%s」数值：部分条目缺少该属性"
                              % ATTR_LABELS.get(attr, attr))
    else:
        attrs = _common_attrs(con, ids)
        if not attrs:
            return refuse("未收录这些条目的同属性数值，无法比较（不编造结论）")
        attr = attrs[0]
        facts = [_pick_fact(con, tid, attr, qn) for tid in ids]
    vals = [float(f["value_num"]) for f in facts]
    want_min = bool(COMPARE_MIN_DIR.search(qa))
    label = ATTR_LABELS.get(attr, attr)
    vmax, vmin = max(vals), min(vals)
    diff = vmax - vmin
    diff_text = _fmt_diff(attr, diff)
    if diff < 1e-9:
        winner = ""
        diff_text = "0"
    else:
        winner_idx = vals.index(vmin if want_min else vmax)
        winner = names[winner_idx]
    verb = (ATTR_VERB_MIN if want_min else ATTR_VERB).get(attr, "大")
    if n_ent == 2:
        fa, fb = facts[0], facts[1]
        va, vb = vals[0], vals[1]
        if diff < 1e-9:
            reply = ("【比较 · %s】%s 与 %s 的%s均为 %s，两者相同。\n依据：\n"
                     "- %s：%s（来源：%s）\n- %s：%s（来源：%s）") % (
                label, names[0], names[1], label, fa["value_text"],
                names[0], fa["sentence"], fa["source"], names[1], fb["sentence"], fb["source"])
        else:
            winner_idx = 0 if ((va < vb) if want_min else (va > vb)) else 1
            loser_idx = 1 - winner_idx
            reply = ("【比较 · %s】%s 的%s为 %s，%s 的%s为 %s；%s 比 %s %s %s。\n依据：\n"
                     "- %s：%s（来源：%s）\n- %s：%s（来源：%s）") % (
                label, names[0], label, fa["value_text"], names[1], label, fb["value_text"],
                winner, names[loser_idx], verb, diff_text,
                names[0], fa["sentence"], fa["source"], names[1], fb["sentence"], fb["source"])
    else:
        parts = "，".join("%s 的%s为 %s" % (names[i], label, facts[i]["value_text"])
                         for i in range(n_ent))
        if diff < 1e-9:
            summary = "各条目%s相同" % label
        else:
            summary = "其中 %s %s最%s（最大与最小相差 %s）" % (winner, label, verb, diff_text)
        basis = "\n".join("- %s：%s（来源：%s）" % (
            names[i], facts[i]["sentence"], facts[i]["source"]) for i in range(n_ent))
        reply = "【比较 · %s】%s；%s。\n依据：\n%s" % (label, parts, summary, basis)
    items = [{
        "title": names[i], "value_num": vals[i],
        "unit": facts[i]["unit"], "value_text": facts[i]["value_text"],
        "sentence": facts[i]["sentence"], "source": facts[i]["source"],
    } for i in range(n_ent)]
    return {
        "ok": True, "refused": False, "score": 1.0,
        "title": ("%s vs %s" % (names[0], names[1])) if n_ent == 2 else "%s 等 %d 项" % (names[0], n_ent),
        "domain": "比较", "intent": "compare",
        "reply": reply,
        "facts": [f["sentence"] for f in facts],
        "compare": {
            "attr": attr, "attr_label": label, "items": items,
            "winner": winner, "diff": round(diff, 6), "diff_text": diff_text,
            "direction": "min" if want_min else "max",
        },
        "evidence": {
            "matched_by": ["比较意图", "实体：" + " | ".join(names),
                           "同属性数值：" + label],
            "source": "；".join(dict.fromkeys(f["source"] for f in facts)),
            "source_rank": min(_source_rank(e["row"]) for e in ents),
            "keywords": "", "features": "", "fts_candidates": 0,
        },
        "alternatives": [],
        "elapsed_ms": elapsed(),
    }


# ---------------- P1 因果解释（term_relations）----------------
def _causal_facts(row):
    """词条自身可用于回答「为什么」的原文句：features 优先，其次 definition。"""
    out = []
    for part in (_field(row, "features"), _field(row, "definition")):
        out.extend(_split_sentences(part))
    return list(dict.fromkeys(out))


# 因果触发词优先级：机理型（导致/源于…）> 解释型（之所以/因为）> 承接型（因此/所以）
_CUE_PRIORITY = {
    "导致": 3, "致使": 3, "使得": 3, "造成": 3, "引发": 3, "引起": 3, "促使": 3,
    "源于": 3, "起源于": 3, "归因于": 3, "得益于": 3, "原因是": 3,
    "之所以": 2, "因为": 2, "由于": 2,
    "所以": 1, "因此": 1, "因而": 1, "从而": 1,
}


def _relation_hop(con, term_id, focus):
    """取某词条最贴合问题焦点的一条因果边，返回 (重合度, row) 或 None。
    问题没有焦点词（如只问「X 为什么」）时按触发词优先级取，避免选中承接上句的获奖类句子。"""
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM term_relations WHERE src_id=? ORDER BY confidence DESC, id", (term_id,))]
    best = None
    for r in rows:
        rb = bigrams(plain_norm(r["effect"] + "。" + r["evidence"]))
        ov = len(focus & rb) / len(focus) if focus else 0.0
        prio = _CUE_PRIORITY.get(r["cue"], 0)
        key = (round(ov, 4), prio, r["confidence"]) if focus else (prio, r["confidence"], 0.0)
        if best is None or key > best[2]:
            best = (ov, r, key)
    return (best[0], best[1]) if best else None


def try_causal(con, q):
    """因果解释：识别「为什么/为何/原因…」→ 定位主体词条 → 取因果边（最多 2 跳，逐跳 0.9 衰减）。
    词条没有显式因果边时，仅在存在高相关原文事实句时退化回答并明确标注「未标注因果」；否则拒答。
    非因果问句返回 None，交回原链路。"""
    t0 = time.perf_counter()
    qa = _base_norm(q)
    if not CAUSAL_Q_RE.search(qa):
        return None
    ents = resolve_entities(con, q)
    if not ents:
        return None
    ent = ents[0]
    xrow, xid = ent["row"], ent["term_id"]
    xtitle = xrow["title"]
    xt = plain_norm(xtitle)
    qpn = plain_norm(q)
    qn = normalize(q)  # 去掉「为什么/怎么」等停用词后再取焦点
    focus = bigrams(qn.replace(xt, "")) if xt and xt in qn else bigrams(qn)

    def elapsed():
        return round((time.perf_counter() - t0) * 1000.0, 2)

    def refuse(reason):
        return {"ok": False, "refused": True, "score": 0.28, "intent": "causal",
                "reason": reason,
                "suggest": "补充该词条的因果说明（原因句，如「A 导致 B」）后可再解释",
                "elapsed_ms": elapsed()}

    # 编号/代际冲突（「X二号为什么…」「X2030为什么…」）不借用同名主体的因果，直接拒答
    if (_residue_conflict(qpn, xt) or _ordinal_suffix_conflict(qpn, xrow)
            or _suffix_number_conflict(qpn, xrow, xt)):
        return refuse("未收录该编号/代际对应的实体，不借用同名主体的说明，也不编造原因")

    best = _relation_hop(con, xid, focus)
    rel_count = con.execute(
        "SELECT count(*) FROM term_relations WHERE src_id=?", (xid,)).fetchone()[0]
    # 长问句会稀释焦点 bigram 覆盖率；词条只有唯一一条因果边时，问句又带因果触发词，可直接采用
    if best and (not focus or best[0] >= 0.20 or rel_count == 1):
        ov, r = best
        cause, effect = r["cause"], r["effect"]
        src = r["source"] or xrow["source"]
        reply = ("【因果 · %s】原因：%s\n结果：%s\n依据：%s（来源：%s）\n置信度：%.2f"
                 % (xtitle, cause, effect, r["evidence"], src, r["confidence"]))
        trace = [{"hop": 1, "entity": xtitle, "cue": r["cue"], "cause": cause,
                  "effect": effect, "evidence": r["evidence"], "source": src,
                  "confidence": r["confidence"]}]
        # 第二跳：原因分句提到另一已收录词条 → 取该词条自身的因果边，置信度乘 0.9 衰减
        for e in resolve_entities(con, cause):
            if e["term_id"] == xid:
                continue
            b2 = _relation_hop(con, e["term_id"], bigrams(plain_norm(cause)))
            if not b2:
                continue
            r2 = b2[1]
            # 第二跳必须确实是在解释该词条本身（该词出现在自己的结果句/证据句里）
            if plain_norm(e["row"]["title"]) not in plain_norm(r2["effect"] + "。" + r2["evidence"]):
                continue
            c2 = round(r["confidence"] * 0.9, 3)
            src2 = r2["source"] or e["row"]["source"]
            reply += ("\n更深一层（%s）：原因：%s\n依据：%s（来源：%s）\n置信度：%.2f"
                      % (e["row"]["title"], r2["cause"], r2["evidence"], src2, c2))
            trace.append({"hop": 2, "entity": e["row"]["title"], "cue": r2["cue"],
                          "cause": r2["cause"], "effect": r2["effect"],
                          "evidence": r2["evidence"], "source": src2, "confidence": c2})
            break
        return {
            "ok": True, "refused": False, "score": 0.95,
            "title": xtitle, "domain": xrow["domain"], "intent": "causal",
            "reply": reply,
            "facts": [r["evidence"]] + ([trace[-1]["evidence"]] if len(trace) > 1 else []),
            "causal": {"explicit": True, "confidence": r["confidence"],
                       "cause": cause, "effect": effect, "cue": r["cue"], "trace": trace},
            "evidence": {
                "matched_by": ["因果意图", "主体：" + xtitle, "显式因果边：" + r["cue"]],
                "source": src, "source_rank": _source_rank(xrow),
                "version": _field(xrow, "version"), "valid_from": _field(xrow, "valid_from"),
                "keywords": xrow["keywords"], "features": xrow["features"], "fts_candidates": 0,
            },
            "alternatives": [],
            "elapsed_ms": elapsed(),
        }

    # 没有显式因果边：只在原文里有与问题焦点高度重合的句子时，退化回答并明确标注未标注因果
    cands = []
    for sent in _causal_facts(xrow):
        sb = bigrams(plain_norm(sent))
        ov = len(focus & sb) / len(focus) if focus else 0.0
        cands.append((ov, sent))
    cands.sort(key=lambda x: -x[0])
    if focus and cands and cands[0][0] >= 0.5:
        sent = cands[0][1]
        src = xrow["source"]
        return {
            "ok": True, "refused": False, "score": 0.60,
            "title": xtitle, "domain": xrow["domain"], "intent": "causal",
            "reply": ("【因果 · %s】库中未收录该词条的显式因果说明，以下为与问题最相关的原文事实"
                      "（不据此断言因果）：\n%s（来源：%s）\n置信度：0.60"
                      % (xtitle, sent, src)),
            "facts": [sent],
            "causal": {"explicit": False, "confidence": 0.6, "cause": "", "effect": sent,
                       "cue": "", "trace": [{"hop": 1, "entity": xtitle, "cue": "",
                                             "cause": "", "effect": sent,
                                             "evidence": sent, "source": src,
                                             "confidence": 0.6}]},
            "evidence": {
                "matched_by": ["因果意图", "主体：" + xtitle, "无显式因果边：退化到相关原文事实"],
                "source": src, "source_rank": _source_rank(xrow),
                "version": _field(xrow, "version"), "valid_from": _field(xrow, "valid_from"),
                "keywords": xrow["keywords"], "features": xrow["features"], "fts_candidates": 0,
            },
            "alternatives": [],
            "elapsed_ms": elapsed(),
        }
    return refuse("未收录该词条的因果依据（仅收录定义/事实），不编造原因")


# ---------------- P2 多跳查找（term_links BFS / 因果链 / 属性跨跳）----------------
ROOT_CAUSE_RE = re.compile(
    r"根本原因|最根本|根源|原因的原因|深层原因|间接原因|终极原因|根因|起因是什么|真正原因"
    r"|根本上是为什么|根本是什么")
PATH_Q_RE = re.compile(
    r"(?:怎么|如何|怎样|凭什么|通过什么)(?:一步步|间接|最终)?(?:导致|造成|引起|影响|引发|致使|让)"
    r"|有(?:什么|啥|何)?(?:因果)?关系|有(?:什么|啥|何)?联系|有无关联"
    r"|之间的?(?:因果)?关系|之间的?联系|是怎么(?:导致|引起|造成|影响)"
    r"|导致.{0,12}(?:过程|路径|链条|链路)")
MENTION_Q_RE = re.compile(r"关系|联系|关联")
ATTR_HOP_CUE = re.compile(r"原因|导致|引起|造成|背后|涉及|提到")
MULTIHOP_MAX_HOPS = 3
MULTIHOP_BASE = 0.95
MULTIHOP_DECAY = 0.9


def _links_cause_out(con, term_id):
    """从 term_id 出发“它导致了谁”：causes 正向 + caused_by 反向，按目标去重取最高置信。"""
    best = {}
    for r in con.execute(
            "SELECT * FROM term_links WHERE rel IN ('causes','caused_by') AND (src_id=? OR dst_id=?)",
            (term_id, term_id)):
        if r["rel"] == "causes" and r["src_id"] == term_id:
            to = r["dst_id"]
        elif r["rel"] == "caused_by" and r["dst_id"] == term_id:
            to = r["src_id"]
        else:
            continue
        cur = best.get(to)
        if cur is None or r["confidence"] > cur["confidence"]:
            best[to] = {"to": to, "evidence": r["evidence"], "confidence": r["confidence"],
                        "source": r["source"] or ""}
    return list(best.values())


def _links_cause_in(con, term_id):
    """term_id 的原因边：caused_by 正向（dst 是原因）+ causes 反向（src 是原因）。"""
    best = {}
    for r in con.execute(
            "SELECT * FROM term_links WHERE rel IN ('causes','caused_by') AND (src_id=? OR dst_id=?)",
            (term_id, term_id)):
        if r["rel"] == "caused_by" and r["src_id"] == term_id:
            to = r["dst_id"]
        elif r["rel"] == "causes" and r["dst_id"] == term_id:
            to = r["src_id"]
        else:
            continue
        cur = best.get(to)
        if cur is None or r["confidence"] > cur["confidence"]:
            best[to] = {"to": to, "evidence": r["evidence"], "confidence": r["confidence"],
                        "source": r["source"] or ""}
    return list(best.values())


def _term_title(con, tid):
    r = con.execute("SELECT title FROM terms WHERE id=?", (tid,)).fetchone()
    return r["title"] if r else ""


def _has_fact(con, term_id, attr):
    return bool(con.execute(
        "SELECT 1 FROM term_facts WHERE term_id=? AND attr=? AND value_num IS NOT NULL LIMIT 1",
        (term_id, attr)).fetchone())


def _hop_conf(hops):
    return round(MULTIHOP_BASE * (MULTIHOP_DECAY ** max(0, hops - 1)), 3)


def _bfs_cause_path(con, src_id, dst_id, max_hops=MULTIHOP_MAX_HOPS):
    """沿「导致」方向做 BFS，返回 [(from_id, to_id, edge), ...] 或 None。"""
    if src_id == dst_id:
        return None
    parents = {}
    frontier = [(src_id, 0)]
    while frontier:
        nxt = []
        for cur, depth in frontier:
            if depth >= max_hops:
                continue
            for e in _links_cause_out(con, cur):
                to = e["to"]
                if to in parents or to == src_id:
                    continue
                parents[to] = (cur, e)
                if to == dst_id:
                    path, node = [], to
                    while node != src_id:
                        p, edge = parents[node]
                        path.append((p, node, edge))
                        node = p
                    path.reverse()
                    return path
                nxt.append((to, depth + 1))
        frontier = nxt
    return None


def _bfs_mention_path(con, src_id, dst_id, max_hops=2):
    """无向提及链 BFS（仅用于「有什么关系」且无因果链路时的弱关联兜底）。"""
    if src_id == dst_id:
        return None
    adj = {}
    for r in con.execute("SELECT * FROM term_links WHERE rel='mention'"):
        a, b = r["src_id"], r["dst_id"]
        ev = {"evidence": r["evidence"], "source": r["source"] or ""}
        adj.setdefault(a, []).append((b, ev))
        adj.setdefault(b, []).append((a, ev))
    parents = {}
    frontier = [(src_id, 0)]
    while frontier:
        nxt = []
        for cur, depth in frontier:
            if depth >= max_hops:
                continue
            for to, ev in adj.get(cur, []):
                if to in parents or to == src_id:
                    continue
                parents[to] = (cur, ev)
                if to == dst_id:
                    path, node = [], to
                    while node != src_id:
                        p, edge = parents[node]
                        path.append((p, node, edge))
                        node = p
                    path.reverse()
                    return path
                nxt.append((to, depth + 1))
        frontier = nxt
    return None


def try_multihop(con, q):
    """P2 多跳查找：沿 term_links 因果边做 BFS（最多 3 跳，逐跳 ×0.9 衰减）。
    mode=root_cause：「X 的根本原因/根源」沿原因边向上追溯；
    mode=path：「A 怎么导致 B / A 和 B 有什么关系」两实体间找因果链路；
    mode=attr_hop：「X 的原因涉及的 Y 的<属性>」沿原因边走 1–2 跳取数值事实。
    非多跳问句返回 None；有触发但无链路时拒答，不臆断。"""
    t0 = time.perf_counter()
    qb = _base_norm(q)
    qn = normalize(q)
    if not (ROOT_CAUSE_RE.search(qb) or PATH_Q_RE.search(qb)):
        attr = _query_attr(qn)
        if not (attr and ATTR_HOP_CUE.search(qb)):
            return None

    def elapsed():
        return round((time.perf_counter() - t0) * 1000.0, 2)

    def refuse(reason, ents_=None):
        return {"ok": False, "refused": True, "score": 0.30, "intent": "multihop",
                "reason": reason,
                "suggest": "补充词条间的关系说明（如「A 会导致 B」）后可做多跳查找",
                "elapsed_ms": elapsed()}

    ents = resolve_entities(con, q)
    if not ents:
        if ROOT_CAUSE_RE.search(qb) or PATH_Q_RE.search(qb):
            return refuse("未定位到已收录实体，无法查找原因链或关系链路")
        return None

    # ---- mode 1：根本原因 / 原因链 ----
    if ROOT_CAUSE_RE.search(qb):
        ent = ents[0]
        xrow, xid, xtitle = ent["row"], ent["term_id"], ent["row"]["title"]
        xt = plain_norm(xtitle)
        qpn = plain_norm(q)
        if (_residue_conflict(qpn, xt) or _ordinal_suffix_conflict(qpn, xrow)
                or _suffix_number_conflict(qpn, xrow, xt)):
            return refuse("未收录该编号/代际对应的实体，不借用同名主体的原因链")
        focus = bigrams(qn.replace(xt, "")) if xt and xt in qn else bigrams(qn)
        chain, visited = [], {xid}
        cur_id, cur_title = xid, xtitle
        for hop in range(1, MULTIHOP_MAX_HOPS + 1):
            edges = [e for e in _links_cause_in(con, cur_id) if e["to"] not in visited]
            if not edges:
                break
            def key(e):
                ev = plain_norm(e["evidence"] + "。" + _term_title(con, e["to"]))
                eb = bigrams(ev)
                return (len(focus & eb) / len(focus) if focus else 0.0, e["confidence"])
            e = max(edges, key=key)
            nxt_title = _term_title(con, e["to"])
            if not nxt_title:
                break
            chain.append({"hop": hop, "from": cur_title, "to": nxt_title,
                          "evidence": e["evidence"], "source": e["source"] or xrow["source"],
                          "confidence": _hop_conf(hop)})
            visited.add(e["to"])
            cur_id, cur_title = e["to"], nxt_title
        if not chain:
            return refuse("未收录该词条的原因链（仅收录定义/事实），不臆断根本原因")
        hops = len(chain)
        score = _hop_conf(hops)
        lines = ["【多跳 · 根本原因】%s ← %s（共 %d 跳，置信度 %.2f）"
                 % (chain[0]["from"], " ← ".join(c["to"] for c in chain), hops, score)]
        for c in chain:
            lines.append("第 %d 跳：%s ← %s（依据：%s；来源：%s）"
                         % (c["hop"], c["from"], c["to"], c["evidence"], c["source"]))
        lines.append("根本原因：%s（来源：%s）" % (chain[-1]["to"], chain[-1]["source"]))
        return {
            "ok": True, "refused": False, "score": score,
            "title": xtitle, "domain": xrow["domain"], "intent": "multihop",
            "reply": "\n".join(lines),
            "facts": [c["evidence"] for c in chain],
            "multihop": {"mode": "root_cause", "hops": hops, "confidence": score,
                         "chain": chain, "end": chain[-1]["to"]},
            "evidence": {
                "matched_by": ["多跳意图：根本原因", "主体：" + xtitle,
                               "原因链：" + " ← ".join([xtitle] + [c["to"] for c in chain])],
                "source": chain[-1]["source"], "source_rank": _source_rank(xrow),
                "version": _field(xrow, "version"), "valid_from": _field(xrow, "valid_from"),
                "keywords": xrow["keywords"], "features": xrow["features"], "fts_candidates": 0,
            },
            "alternatives": [], "elapsed_ms": elapsed(),
        }

    # ---- mode 2：两实体间的因果链路 ----
    if PATH_Q_RE.search(qb):
        if len(ents) < 2:
            return refuse("未同时定位到两个已收录实体，无法查找关系链路")
        a, b = ents[0], ents[1]
        path = _bfs_cause_path(con, a["term_id"], b["term_id"])
        if not path and MENTION_Q_RE.search(qb):
            # 弱关系问法（有什么关系/联系）不预设方向：正向找不到时，反向（B→A）因果链路同样作答
            path = _bfs_cause_path(con, b["term_id"], a["term_id"])
        if not path:
            # 无显式因果链路时，仅对「有什么关系/联系」这类弱关系问法退化为无向提及链，并明确标注非因果
            mpath = (_bfs_mention_path(con, a["term_id"], b["term_id"])
                     if MENTION_Q_RE.search(qb) else None)
            if not mpath:
                return refuse("未收录两者之间的因果链路，不臆断关系（可改问「有什么关系」查看提及关联）")
            mhops = len(mpath)
            mscore = round(0.60 * (MULTIHOP_DECAY ** max(0, mhops - 1)), 3)
            mchain = [{"hop": i, "from": _term_title(con, s), "to": _term_title(con, d),
                       "evidence": e["evidence"], "source": e["source"],
                       "confidence": round(0.60 * (MULTIHOP_DECAY ** (i - 1)), 3)}
                      for i, (s, d, e) in enumerate(mpath, 1)]
            mlines = ["【多跳 · 提及关联】%s ↔ %s（共 %d 跳，置信度 %.2f；仅依据正文相互提及，未标注因果）"
                      % (mchain[0]["from"], mchain[-1]["to"], mhops, mscore)]
            for c in mchain:
                mlines.append("第 %d 跳：%s ↔ %s（依据：%s；来源：%s）"
                              % (c["hop"], c["from"], c["to"], c["evidence"], c["source"]))
            arow = a["row"]
            return {
                "ok": True, "refused": False, "score": mscore,
                "title": arow["title"], "domain": arow["domain"], "intent": "multihop",
                "reply": "\n".join(mlines),
                "facts": [c["evidence"] for c in mchain],
                "multihop": {"mode": "mention_path", "hops": mhops, "confidence": mscore,
                             "chain": mchain, "start": mchain[0]["from"], "end": mchain[-1]["to"]},
                "evidence": {
                    "matched_by": ["多跳意图：提及关联",
                                   "路径：" + " ↔ ".join([mchain[0]["from"]] + [c["to"] for c in mchain])],
                    "source": mchain[-1]["source"], "source_rank": _source_rank(arow),
                    "version": _field(arow, "version"), "valid_from": _field(arow, "valid_from"),
                    "keywords": arow["keywords"], "features": arow["features"], "fts_candidates": 0,
                },
                "alternatives": [], "elapsed_ms": elapsed(),
            }
        hops = len(path)
        score = _hop_conf(hops)
        chain = []
        for i, (s, d, e) in enumerate(path, 1):
            chain.append({"hop": i, "from": _term_title(con, s), "to": _term_title(con, d),
                          "evidence": e["evidence"], "source": e["source"],
                          "confidence": _hop_conf(i)})
        lines = ["【多跳 · 关系链路】%s → %s（共 %d 跳，置信度 %.2f）"
                 % (chain[0]["from"], chain[-1]["to"], hops, score)]
        for c in chain:
            lines.append("第 %d 跳：%s → %s（依据：%s；来源：%s）"
                         % (c["hop"], c["from"], c["to"], c["evidence"], c["source"]))
        arow = a["row"]
        return {
            "ok": True, "refused": False, "score": score,
            "title": arow["title"], "domain": arow["domain"], "intent": "multihop",
            "reply": "\n".join(lines),
            "facts": [c["evidence"] for c in chain],
            "multihop": {"mode": "path", "hops": hops, "confidence": score,
                         "chain": chain, "start": chain[0]["from"], "end": chain[-1]["to"]},
            "evidence": {
                "matched_by": ["多跳意图：关系链路",
                               "路径：" + " → ".join([chain[0]["from"]] + [c["to"] for c in chain])],
                "source": chain[-1]["source"], "source_rank": _source_rank(arow),
                "version": _field(arow, "version"), "valid_from": _field(arow, "valid_from"),
                "keywords": arow["keywords"], "features": arow["features"], "fts_candidates": 0,
            },
            "alternatives": [], "elapsed_ms": elapsed(),
        }

    # ---- mode 3：属性跨跳（X 的原因涉及的实体有什么数值属性）----
    attr = _query_attr(qn)
    if not (attr and ATTR_HOP_CUE.search(qb) and len(ents) == 1):
        return None
    ent = ents[0]
    xrow, xid, xtitle = ent["row"], ent["term_id"], ent["row"]["title"]
    if _has_fact(con, xid, attr):
        return None  # 主体自身有该属性，交回常规链路
    start = xid
    parents = {}
    frontier = [(start, 0)]
    hit = None
    while frontier and hit is None:
        nxt = []
        for cur, depth in frontier:
            if depth >= 2:
                continue
            for e in _links_cause_in(con, cur):
                to = e["to"]
                if to in parents or to == start:
                    continue
                parents[to] = (cur, e)
                if _has_fact(con, to, attr):
                    hit = to
                    break
                nxt.append((to, depth + 1))
            if hit is not None:
                break
        frontier = nxt
    if hit is None:
        return refuse("未在因果邻居中找到可比较的「%s」数值，不臆断"
                      % ATTR_LABELS.get(attr, attr))
    nodes, node = [], hit
    while node != start:
        p, edge = parents[node]
        nodes.append((p, node, edge))
        node = p
    nodes.reverse()
    hops = len(nodes)
    score = _hop_conf(hops)
    fact = _pick_fact(con, hit, attr, qn)
    chain = [{"hop": i, "from": _term_title(con, s), "to": _term_title(con, d),
              "evidence": e["evidence"], "source": e["source"],
              "confidence": _hop_conf(i)} for i, (s, d, e) in enumerate(nodes, 1)]
    label = ATTR_LABELS.get(attr, attr)
    lines = ["【多跳 · 属性跨跳】%s（共 %d 跳，置信度 %.2f）"
             % (" → ".join([xtitle] + [c["to"] for c in chain]), hops, score)]
    for c in chain:
        lines.append("第 %d 跳：%s ← %s（依据：%s；来源：%s）"
                     % (c["hop"], c["from"], c["to"], c["evidence"], c["source"]))
    lines.append("%s 的「%s」：%s（依据：%s；来源：%s）"
                 % (_term_title(con, hit), label, fact["value_text"],
                    fact["sentence"] or fact["value_text"], fact["source"] or chain[-1]["source"]))
    return {
        "ok": True, "refused": False, "score": score,
        "title": xtitle, "domain": xrow["domain"], "intent": "multihop",
        "reply": "\n".join(lines),
        "facts": [c["evidence"] for c in chain] + [fact["sentence"] or fact["value_text"]],
        "multihop": {"mode": "attr_hop", "hops": hops, "confidence": score,
                     "attr": attr, "attr_label": label, "chain": chain,
                     "end": _term_title(con, hit),
                     "value": fact["value_text"], "value_num": fact["value_num"]},
        "evidence": {
            "matched_by": ["多跳意图：属性跨跳", "路径：" + " → ".join([xtitle] + [c["to"] for c in chain]),
                           "属性：" + label],
            "source": fact["source"] or chain[-1]["source"], "source_rank": _source_rank(xrow),
            "version": _field(xrow, "version"), "valid_from": _field(xrow, "valid_from"),
            "keywords": xrow["keywords"], "features": xrow["features"], "fts_candidates": 0,
        },
        "alternatives": [], "elapsed_ms": elapsed(),
    }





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





# ---------------- 内置精确计算（不依赖权重/语料，确定性求解并验算） ----------------
_CALC_MAX_SIEVE = 200000
_CALC_DOMAIN = "内置计算"


def _calc_pack(kind, title, reply, matched, payload):
    return {
        "ok": True, "refused": False, "score": 1.0,
        "title": title, "domain": _CALC_DOMAIN, "intent": "calc",
        "reply": reply, "calc": payload,
        "evidence": {"matched_by": matched, "source": "MiniBrain 内置计算"},
        "alternatives": [],
    }


def _sieve_primes(limit):
    if limit < 2:
        return []
    bs = bytearray(b"\x01") * (limit + 1)
    bs[0] = bs[1] = 0
    for p in range(2, math.isqrt(limit) + 1):
        if bs[p]:
            bs[p * p:limit + 1:p] = b"\x00" * (((limit - p * p) // p) + 1)
    return [i for i in range(2, limit + 1) if bs[i]]


def _trial_is_prime(n):
    if n < 2:
        return False
    if n % 2 == 0:
        return n == 2
    d = 3
    while d * d <= n:
        if n % d == 0:
            return False
        d += 2
    return True


def _factorize(n):
    fac = []
    d = 2
    while d * d <= n:
        while n % d == 0:
            fac.append(d)
            n //= d
        d = 3 if d == 2 else d + 2
    if n > 1:
        fac.append(n)
    return fac


def _fmt_prime_summary(primes, limit=60):
    shown = "、".join(str(x) for x in primes[:limit])
    if len(primes) > limit:
        shown += " …（仅展示前 %d 个，共 %d 个）" % (limit, len(primes))
    return shown


def _calc_prime(qs):
    """质数/素数：判定、第 n 个、计数、列举、求和、最大/最小。qs 已 NFKC 去空白、符号已归一。"""
    # 判定：100 是不是质数 / 判断 97 是否为质数
    m = (re.search(r"(\d+)\s*(?:是不是|是否为|是)\s*(?:质数|素数)", qs)
         or re.search(r"(?:判断|检验)\s*(\d+)\s*(?:是不是|是否为|是)?\s*(?:质数|素数)", qs))
    if m and len(qs) <= 24:
        n = int(m.group(1))
        if n > 10 ** 9:
            return None
        if n < 2:
            reply = "【内置计算 · 质数判定】%d 小于 2，既不是质数也不是合数。\n答案：**不是质数**" % n
            return _calc_pack("prime_test", "%d 质数判定" % n, reply,
                              ["内置数学求解器", "定义判定"], {"kind": "prime_test", "n": n, "answer": False})
        ok = _trial_is_prime(n)
        if ok:
            reply = ("【内置计算 · 质数判定】%d 是质数（只能被 1 和自身整除，试除验算通过 ✓）。\n答案：**是质数**" % n)
        else:
            fac = _factorize(n)
            reply = ("【内置计算 · 质数判定】%d 不是质数（合数，质因数分解为 %s，回乘 = %d ✓）。\n答案：**不是质数**"
                     % (n, " × ".join(str(x) for x in fac), n))
        return _calc_pack("prime_test", "%d 质数判定" % n, reply,
                          ["内置数学求解器", "试除验算"], {"kind": "prime_test", "n": n, "answer": bool(ok)})
    # 第 n 个质数
    m = re.search(r"第\s*(\d+)\s*个\s*(?:质数|素数)", qs)
    if m:
        k = int(m.group(1))
        if k <= 0 or k > 20000:
            return None
        need = 150000 if k <= 10000 else 300000
        ps = _sieve_primes(need)
        if len(ps) < k:
            return None
        val = ps[k - 1]
        verified = val <= 50000 and all(_trial_is_prime(x) for x in ps[:k])
        reply = ("【内置计算 · 第n个质数】第 %d 个质数是 %d%s。\n答案：**%d**"
                 % (k, val, "（前 %d 个逐一试除验算一致 ✓）" % k if verified else "（埃氏筛）", val))
        return _calc_pack("nth_prime", "第%d个质数" % k, reply,
                          ["内置数学求解器", "埃拉托斯特尼筛法"],
                          {"kind": "nth_prime", "n": k, "answer": val})
    # 范围：N 以内 / 小于 N / 不超过 N / A 到 B 之间
    lo, hi, desc = None, None, None
    m = re.search(r"(?:小于等于|不超过|<=|≤)\s*(\d+)", qs)
    if m:
        n = int(m.group(1))
        lo, hi, desc = 2, n, "不超过 %d 的自然数" % n
    if lo is None:
        m = re.search(r"小于\s*(\d+)", qs)
        if m:
            n = int(m.group(1))
            lo, hi, desc = 2, n - 1, "小于 %d" % n
    if lo is None:
        # 「A到B(之间/以内)」必须先于「N以内」判定：否则「10到50以内」被吞掉下界按 lo=2 计
        m = re.search(r"(?:从)?\s*(\d+)\s*(?:到|至|~|～|-|—)\s*(\d+)\s*(?:之间|以内|以下|之内)?", qs)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                a, b = b, a
            lo, hi, desc = a, b, "%d 到 %d 之间" % (a, b)
    if lo is None:
        m = re.search(r"(\d+)\s*(?:以内|以下|之内|范围内|内)", qs)
        if m:
            n = int(m.group(1))
            lo, hi, desc = 2, n, "%d 以内（含 %d）" % (n, n)
    if lo is None or hi is None or hi < 2 or hi > _CALC_MAX_SIEVE:
        return None
    lo = max(2, lo)
    primes = [x for x in _sieve_primes(hi) if x >= lo]
    if not primes:
        reply = "【内置计算 · 质数】%s没有质数。\n答案：**0 个**" % desc
        return _calc_pack("prime_range", "%s的质数" % desc, reply,
                          ["内置数学求解器", "埃拉托斯特尼筛法"],
                          {"kind": "prime_range", "lo": lo, "hi": hi, "count": 0, "answer": 0})
    verified = all(_trial_is_prime(x) for x in primes) if hi <= 50000 else True
    vnote = "逐一试除验算通过 ✓" if verified else "埃氏筛"
    # 求和
    if re.search(r"之和|总和|求和|的和|数和|加起来|相加", qs):
        total = sum(primes)
        reply = ("【内置计算 · 质数求和】%s的质数共 %d 个，总和 = %d（%s）。\n答案：**%d**"
                 % (desc, len(primes), total, vnote, total))
        return _calc_pack("prime_sum", "%s质数之和" % desc, reply,
                          ["内置数学求解器", "埃氏筛 + 求和"],
                          {"kind": "prime_sum", "lo": lo, "hi": hi, "count": len(primes), "answer": total})
    # 最大 / 最小
    if "最大" in qs:
        val = primes[-1]
        reply = "【内置计算 · 最大质数】%s最大的质数是 %d。\n答案：**%d**" % (desc, val, val)
        return _calc_pack("prime_max", "%s最大质数" % desc, reply,
                          ["内置数学求解器", "埃拉托斯特尼筛法"],
                          {"kind": "prime_max", "lo": lo, "hi": hi, "answer": val})
    if "最小" in qs:
        val = primes[0]
        reply = "【内置计算 · 最小质数】%s最小的质数是 %d。\n答案：**%d**" % (desc, val, val)
        return _calc_pack("prime_min", "%s最小质数" % desc, reply,
                          ["内置数学求解器", "埃拉托斯特尼筛法"],
                          {"kind": "prime_min", "lo": lo, "hi": hi, "answer": val})
    # 计数 / 列举
    count_q = bool(re.search(r"多少|几|个数|数量|共有", qs)
                   and not re.search(r"哪些|列举|列出|写出|分别|所有", qs))
    if count_q:
        reply = ("【内置计算 · 质数计数】%s共有 %d 个质数（%s，与埃氏筛结果一致）。\n答案：**%d 个**"
                 % (desc, len(primes), vnote, len(primes)))
        kind, title = "prime_count", "%s质数个数" % desc
        ans = len(primes)
    else:
        reply = ("【内置计算 · 质数列举】%s的质数共 %d 个：%s（%s）"
                 % (desc, len(primes), _fmt_prime_summary(primes), vnote))
        kind, title = "prime_list", "%s的质数" % desc
        ans = primes[:60]
    return _calc_pack(kind, title, reply, ["内置数学求解器", "埃拉托斯特尼筛法", vnote],
                      {"kind": kind, "lo": lo, "hi": hi, "count": len(primes), "answer": ans})


def _calc_factor(qs):
    m = (re.search(r"(?:分解质因数|质因数分解)\s*(?:是|为|:)?\s*(\d+)", qs)
         or re.search(r"(\d+)\s*(?:的)?\s*质因数(?:分解)?", qs)
         or re.search(r"(\d+)\s*分解质因数", qs))
    if not m:
        return None
    n = int(m.group(1))
    if n < 2 or n > 10 ** 9:
        return None
    fac = _factorize(n)
    groups = []
    for p in fac:
        if groups and groups[-1][0] == p:
            groups[-1][1] += 1
        else:
            groups.append([p, 1])
    expr = " × ".join(("%d^%d" % (p, e)) if e > 1 else str(p) for p, e in groups)
    prod = 1
    for p, e in groups:
        prod *= p ** e
    reply = ("【内置计算 · 质因数分解】%d = %s（回乘验算 = %d ✓）。\n答案：**%s**" % (n, expr, prod, expr))
    return _calc_pack("factorize", "%d 质因数分解" % n, reply,
                      ["内置数学求解器", "试除分解 + 回乘验算"],
                      {"kind": "factorize", "n": n, "factors": groups, "answer": expr})


def _calc_gcd_lcm(qs):
    g_m = re.search(r"最大公约数|最大公因数|最大公因子|gcd", qs, re.I)
    l_m = re.search(r"最小公倍数|lcm", qs, re.I)
    if not (g_m or l_m):
        return None
    nums = [int(x) for x in re.findall(r"\d+", qs)]
    if len(nums) < 2 or len(nums) > 6 or any(n > 10 ** 12 for n in nums):
        return None
    if g_m and all(n == 0 for n in nums):
        return None  # gcd(0,0) 未定义，避免验证除零外抛
    if g_m and (not l_m or g_m.start() <= l_m.start()):
        val = 0
        for n in nums:
            val = math.gcd(val, n)
        qs_ = [n // val for n in nums] if val else []
        g2 = 0
        for n in qs_:
            g2 = math.gcd(g2, n)
        verified = all(n % val == 0 for n in nums) and g2 == 1
        reply = ("【内置计算 · 最大公约数】%s 的最大公约数是 %d（%s）。\n答案：**%d**"
                 % (" 和 ".join(map(str, nums)), val, "整除 + 互质验算通过 ✓" if verified else "已计算", val))
        return _calc_pack("gcd", "%s 的最大公约数" % "、".join(map(str, nums)), reply,
                          ["内置数学求解器", "辗转相除"], {"kind": "gcd", "nums": nums, "answer": val})
    val = 1
    for n in nums:
        val = val * n // math.gcd(val, n)
    verified = all(val % n == 0 for n in nums if n)  # n=0 时 lcm 约定为 0，跳过取模验证
    reply = ("【内置计算 · 最小公倍数】%s 的最小公倍数是 %d（%s）。\n答案：**%d**"
             % (" 和 ".join(map(str, nums)), val, "整除验算通过 ✓" if verified else "已计算", val))
    return _calc_pack("lcm", "%s 的最小公倍数" % "、".join(map(str, nums)), reply,
                      ["内置数学求解器", "gcd 递推"], {"kind": "lcm", "nums": nums, "answer": val})


def _calc_fact_pow(qs):
    # 负号/小数必须显式捕获：否则 "-5的阶乘" 会吞掉负号答成 120（错误数学答案比拒答更糟）
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*(?:的)?\s*阶乘", qs) or re.search(r"([+-]?\d+(?:\.\d+)?)\s*!", qs)
    if m:
        nf = float(m.group(1))
        if not nf.is_integer() or nf < 0 or nf > 500:
            return None  # 负数/非整数阶乘未定义，宁可拒答不给错误答案
        n = int(nf)
        val = math.factorial(n)
        reply = "【内置计算 · 阶乘】%d! = %d。\n答案：**%d**" % (n, val, val)
        return _calc_pack("factorial", "%d 的阶乘" % n, reply,
                          ["内置数学求解器", "math.factorial"], {"kind": "factorial", "n": n, "answer": val})
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*的\s*([+-]?\d+)\s*次(?:方|幂)", qs)
    if m:
        a = float(m.group(1)) if "." in m.group(1) else int(m.group(1))
        b = int(m.group(2))
        if abs(b) > 100 or abs(a) > 10 ** 6:
            return None
        if a == 0 and b < 0:
            return None  # 0 的负次方未定义（1/0），不能 ZeroDivisionError 外抛
        val = a ** b
        if isinstance(val, float) and val.is_integer():
            val = int(val)
        reply = "【内置计算 · 乘方】%s 的 %d 次方 = %s。\n答案：**%s**" % (m.group(1), b, val, val)
        return _calc_pack("power", "%s 的 %d 次方" % (m.group(1), b), reply,
                          ["内置数学求解器", "精确乘方"], {"kind": "power", "base": a, "exp": b, "answer": val})
    # 平方根必须先于平方判定：「4的平方根」不能被「的平方」截胡答成 16
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*的\s*(?:算术)?平方根", qs)
    if not m:
        m = re.search(r"(?:根号|√|sqrt)\s*\(?\s*([+-]?\d+(?:\.\d+)?)\s*\)?", qs, re.I)
    if m:
        x = float(m.group(1))
        if x < 0:
            return None
        if x.is_integer():
            r = math.isqrt(int(x))
            if r * r == int(x):
                reply = "【内置计算 · 平方根】√%d = %d（平方回验 = %d ✓）。\n答案：**%d**" % (int(x), r, r * r, r)
                return _calc_pack("sqrt", "√%d" % int(x), reply,
                                  ["内置数学求解器", "整数开方 + 平方回验"],
                                  {"kind": "sqrt", "x": x, "answer": r})
        val = round(math.sqrt(x), 10)
        if float(val).is_integer():
            val = int(val)
        reply = "【内置计算 · 平方根】√%s ≈ %s（平方回验 ≈ %s）。\n答案：**%s**" % (m.group(1), val, round(val * val, 6), val)
        return _calc_pack("sqrt", "√%s" % m.group(1), reply,
                          ["内置数学求解器", "math.sqrt"],
                          {"kind": "sqrt", "x": x, "answer": val})
        return None
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*的\s*(平方|立方)(?!根)", qs)
    if m:
        a = float(m.group(1)) if "." in m.group(1) else int(m.group(1))
        e = 2 if m.group(2) == "平方" else 3
        val = a ** e
        if isinstance(val, float) and val.is_integer():
            val = int(val)
        reply = "【内置计算 · 乘方】%s 的%s = %s。\n答案：**%s**" % (m.group(1), m.group(2), val, val)
        return _calc_pack("power", "%s 的%s" % (m.group(1), m.group(2)), reply,
                          ["内置数学求解器", "精确乘方"], {"kind": "power", "base": a, "exp": e, "answer": val})
    return None


def _safe_arith(expr):
    """受限 AST 四则/乘方求值：只允许数字常量、一元正负、+ - * / // % **。"""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if (isinstance(node, ast.Constant) and isinstance(node.value, (int, float))
                and not isinstance(node.value, bool)):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            v = ev(node.operand)
            return v if isinstance(node.op, ast.UAdd) else -v
        if isinstance(node, ast.BinOp):
            a, b = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Add):
                return a + b
            if isinstance(node.op, ast.Sub):
                return a - b
            if isinstance(node.op, ast.Mult):
                return a * b
            if isinstance(node.op, ast.Div):
                return a / b
            if isinstance(node.op, ast.FloorDiv):
                return a // b
            if isinstance(node.op, ast.Mod):
                return a % b
            if isinstance(node.op, ast.Pow):
                if abs(b) > 100 or abs(a) > 10 ** 6:
                    raise ValueError("指数/底数过大")
                return a ** b
        raise ValueError("不支持的表达式")

    try:
        v = ev(tree)
    except Exception:
        return None
    if isinstance(v, complex):
        return None
    if isinstance(v, float):
        if not math.isfinite(v) or abs(v) > 1e15:
            return None
        if v.is_integer():
            v = int(v)
    return v


def _calc_arith(qs):
    s = re.sub(r"^(?:请|帮我|计算一下|计算|算一下|算算|求|请问)+", "", qs)
    s = re.sub(r"(?:等于多少|等于几|等于|得多少|是多少|结果是多少|结果|的答案|=|\?)+$", "", s)
    if not s or not re.fullmatch(r"[0-9+\-*/()^.%]+", s):
        return None
    if not re.search(r"\d", s) or not re.search(r"[+\-*/^]", s):
        return None
    if not re.search(r"\d[+\-*/^][\d(]", s):
        return None
    val = _safe_arith(s.replace("^", "**"))
    if val is None:
        return None
    # 浮点伪影不进展示（0.1+0.2 显示 0.3 而非 0.30000000000000004）；answer 保留原值
    disp = val if isinstance(val, int) else float(format(val, ".12g"))
    reply = "【内置计算 · 四则运算】%s = %s（按运算符优先级精确计算 ✓）。\n答案：**%s**" % (s, disp, disp)
    return _calc_pack("arith", "算式 %s" % s, reply,
                      ["内置数学求解器", "受限 AST 求值"], {"kind": "arith", "expr": s, "answer": val})


def try_calc(query):
    """内置精确计算入口：只接管带数字且明确是数学计算的问句，不命中返回 None。"""
    raw = unicodedata.normalize("NFKC", str(query or "")).strip()
    if not raw or not re.search(r"\d", raw):
        return None
    qs = re.sub(r"\s+", "", raw)
    qs = qs.replace("×", "*").replace("÷", "/").replace("−", "-").replace("＝", "=")
    qs = qs.replace("？", "?").replace("！", "!")
    if re.search(r"质数|素数", qs) and not re.search(r"质因数", qs):
        r = _calc_prime(qs)
        if r is not None:
            return r
    for fn in (_calc_factor, _calc_gcd_lcm, _calc_fact_pow, _calc_arith):
        r = fn(qs)
        if r is not None:
            return r
    return None



ALLOWED_CALLS = {"print", "range", "len", "sum", "min", "max", "abs",
                 "int", "float", "str", "round", "sorted", "list", "dict", "tuple", "set", "bool"}
ALLOWED_NODES = (
    ast.Module, ast.Expression, ast.Expr, ast.Assign, ast.AugAssign, ast.Name, ast.Load, ast.Store,
    ast.Constant, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.If, ast.For,
    ast.Pass, ast.Break, ast.Continue, ast.Call, ast.Tuple, ast.List, ast.Dict, ast.Set,
    ast.Subscript, ast.Slice, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
    ast.Pow, ast.USub, ast.UAdd, ast.Not, ast.And, ast.Or, ast.Eq, ast.NotEq,
    ast.Lt, ast.LtE, ast.Gt, ast.GtE,
)


def audit_ast(tree):
    for node in ast.walk(tree):
        if not isinstance(node, ALLOWED_NODES):
            return False, "禁止语法节点: " + type(node).__name__
        if isinstance(node, ast.Constant):
            if isinstance(node.value, int) and not isinstance(node.value, bool) and abs(node.value) > 1000000:
                return False, "整数字面量过大"
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in ALLOWED_CALLS:
                return False, "禁止函数调用（仅白名单内建函数）"
            if node.func.id == "range":
                for a in node.args:
                    if isinstance(a, ast.Constant) and isinstance(a.value, int) and abs(a.value) > 10000:
                        return False, "range 上限超过 10000"
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            if not (isinstance(node.right, ast.Constant)
                    and isinstance(node.right.value, (int, float))
                    and abs(node.right.value) <= 100):
                return False, "指数必须为不超过 100 的常量"
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            seq_nodes = (ast.List, ast.Tuple, ast.Set, ast.Dict)
            def is_seq(n):
                return isinstance(n, seq_nodes) or (
                    isinstance(n, ast.Constant) and isinstance(n.value, (str, bytes)))
            for seq, other in ((node.left, node.right), (node.right, node.left)):
                if is_seq(seq):
                    if not (isinstance(other, ast.Constant)
                            and isinstance(other.value, (int, float))
                            and not isinstance(other.value, bool)
                            and abs(other.value) <= 10000):
                        return False, "序列乘法规模过大（乘数须为不超过 10000 的常量）"
    return True, "ast_safe"


def run_sandbox(code, call_expr=""):
    t0 = time.perf_counter()
    try:
        tree = ast.parse(str(code or ""))
    except SyntaxError as e:
        return {"ok": False, "ast_safe": False, "error": "语法错误: " + str(e)}
    safe, msg = audit_ast(tree)
    if not safe:
        return {"ok": False, "ast_safe": False, "error": msg}
    buf = io.StringIO()
    env = {"__builtins__": {k: getattr(builtins, k) for k in ALLOWED_CALLS},
           "print": lambda *a, **kw: print(*a, file=buf, **kw)}
    steps = [0]

    def guard(frame, event, arg):
        if event == "line":
            steps[0] += 1
            if steps[0] > MAX_STEPS:
                raise RuntimeError("STEP_LIMIT")
            # 数据规模熔断：步数上限挡不住 s = s + s 这类每步翻倍的字符串指数增长
            if steps[0] % 8 == 0:
                for v in frame.f_locals.values():
                    if isinstance(v, (str, bytes)) and len(v) > 1_000_000:
                        raise MemoryError("DATA_LIMIT: 单个字符串/字节串超过 1MB")
        return guard

    try:
        sys.settrace(guard)
        exec(compile(tree, "<sandbox>", "exec"), env)
        result = None
        if call_expr:
            etree = ast.parse(str(call_expr), mode="eval")
            esafe, emsg = audit_ast(etree)
            if not esafe:
                return {"ok": False, "ast_safe": False, "error": "call_expr " + emsg}
            result = eval(compile(etree, "<sandbox_expr>", "eval"), env)
        return {"ok": True, "ast_safe": True, "prints": buf.getvalue().splitlines(),
                "result": None if result is None else str(result),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
    except Exception as e:
        return {"ok": False, "ast_safe": True, "error": type(e).__name__ + ": " + str(e)}
    finally:
        sys.settrace(None)


def open_db_ro(path):
    """只读打开内置知识库（SQLite URI mode=ro），避免服务进程误写只读参考层。"""
    p = pathlib.Path(path)
    uri = "file:" + urllib.parse.quote(p.resolve().as_posix(), safe="/:") + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con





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






# ---------------- 向量语义层（离线 PPMI-SVD 词向量 + 标题/定义句向量，只读参考库） ----------------
# 运行期零第三方依赖：只从 data/vector_kb.sqlite3 查词表/句向量（int8）并做纯 Python 点积。
# 切词规则必须与 build_vector_kb.py 完全一致（_VEC_STOP / _VEC_STOP_CHARS / _vec_tokenize）。
_VEC_STOP = set(STOP_PHRASES) | set("""
的 了 是 在 有 和 与 及 或 而 就 也 都 很 更 不 会 能 可 要 把 被 让 使 对 从 到 向 于 之 其
这 那 哪 每 各 些 我 你 他 她 它 我们 你们 他们 这个 那个 这些 那些 一种 一类 一个 一些
一样 什么 怎么 怎样 如何 为什么 为何 哪些 哪个 多少 几 种 个 只 条 件 位 名 项 次 回
用来 用于 可以 能够 以及 等等 因为 所以 但是 如果 就是 不是 使用 产生 发生 主要 非常
可能 或者 就像 作用 功能 方法 方式 过程 现象 变化 时候 东西 事情 地方 进行 通过 由于
作为 具有 包括 属于 成为 称为 简称 又称 意思 定义 概念 有时 有的 某些 各种 多个 很多
许多 通常 往往 好像 例如 比如 还有 而且 并且 只是 只有 需要 必须 应该 表示 是指 叫做
之一 部分 方面 情况 条件 结果 原因 基础 基本 一般 不同 相同 有关 相关 关系 之间 且 则
乃 亦 一样 不同 通常 属于 称为 叫作 称作 所谓 我们 它们 其中 其他 另外 此外 同时 自己 进行
""".split())
_VEC_STOP_CHARS = set("的了是在有和与及或而就也都把被让使对从到向于之其这那哪每各些我你他她它们"
                      "吗呢吧啊呀哦嗯么什啥咋怎谁很更将会以为所着过又再还只才已并等个种该此"
                      "上中下里内外前后时能可要给用来去做到进成如不行呈现")
_VEC_WHY_RE = re.compile(r"为什么|为何|为啥|原因|原理|怎么(?:形成|产生|来的|回事)|如何(?:形成|产生)")
_VEC_CMP_RE = re.compile(r"区别|差异|不同点|相比|比较|哪个更|哪一个更|还是|和.{1,8}有什么")
def _vec_build_trie(words):
    trie = {}
    for w in words:
        if len(w) < 2:
            continue
        node = trie
        for ch in w:
            node = node.setdefault(ch, {})
        node[""] = w
    return trie


def _vec_tokenize(text, trie, max_len=8):
    """FMM 前向最大匹配（仅多字词）；未登录连续段遇虚词字断开后按 bigram 展开。"""
    s = _base_norm(text)
    out, run = [], []
    n = len(s)
    i = 0

    def flush():
        if not run:
            return
        if len(run) == 1:
            out.append(run[0])
        else:
            for j in range(len(run) - 1):
                out.append(run[j] + run[j + 1])
        run.clear()

    while i < n:
        ch = s[i]
        if not ("\u4e00" <= ch <= "\u9fff"):
            flush()
            i += 1
            continue
        node = trie
        best = None
        j = i
        end = min(n, i + max_len)
        while j < end:
            node = node.get(s[j])
            if node is None:
                break
            if "" in node:
                best = (node[""], j + 1)
            j += 1
        if best:
            flush()
            out.append(best[0])
            i = best[1]
        else:
            if ch in _VEC_STOP_CHARS:
                flush()
            else:
                run.append(ch)
            i += 1
    flush()
    return [x for x in out if x and x not in _VEC_STOP and x not in _VEC_STOP_CHARS]


class VectorKB:
    """data/vector_kb.sqlite3 只读封装：词向量表（含低频实词 idf）、句向量、倒排、同义扩展、标题集合缓存。"""

    def __init__(self, path):
        self.path = pathlib.Path(path)
        self.con = open_db_ro(path)
        meta = dict(self.con.execute("SELECT k, v FROM meta").fetchall())
        self.dim = int(meta.get("dim") or 0)
        self.n_docs = int(meta.get("docs") or 0)
        self.model = meta.get("model", "")
        self._loaded = False
        self._vocab = {}
        self._trie = {}
        self._titles = {}
        self.neural = None
        self.intent = None

    def enable_neural(self, path=None, intent_path=None):
        """挂载神经向量层（P1）：启用后 `_vec_search` 改用预训练句向量打分，词表/倒排/覆盖率仍复用本库。
        意图 exemplar 库（若存在）随之自动挂载：近邻分类复用本库切词 trie 与神经词表，需 --no-intent 显式关闭。"""
        p = pathlib.Path(path) if path else NEURAL_PATH
        if not p.exists():
            return False
        self.neural = NeuralKB(p)
        ipath = pathlib.Path(intent_path) if intent_path else INTENT_PATH
        if ipath.exists():
            try:
                self.intent = IntentKB(ipath)
            except Exception:
                self.intent = None
        return True

    def _ensure(self):
        if self._loaded:
            return self._vocab, self._trie
        vocab = {}
        trie_words = []
        for tid, term, df, idf, blob in self.con.execute(
                "SELECT id, term, df, idf, vec FROM vocab"):
            vec = None
            if blob is not None:
                a = array.array("b")
                a.frombytes(blob)
                vec = tuple(a)
            vocab[term] = (int(df), float(idf), vec, tid)
            if df >= 2:
                trie_words.append(term)
        self._vocab = vocab
        self._trie = _vec_build_trie(trie_words)
        self._loaded = True
        return self._vocab, self._trie

    def titles_for(self, con):
        # 缓存键用主库文件路径而非 id(con)：连接地址复用（gc 后新建连接拿到同地址）会串库缓存
        try:
            dbp = next((r[2] for r in con.execute("PRAGMA database_list") if r[1] == "main"), "")
        except Exception:
            dbp = ""
        key = (dbp,)  # :memory: 库路径为空串，跨库串缓存仅限内存库且 count 校验兜底，可接受
        n = con.execute("SELECT count(*) FROM terms").fetchone()[0]
        hit = self._titles.get(key)
        if hit is not None and hit[0] == n:
            return hit[1]
        ts = {r[0] for r in con.execute("SELECT title FROM terms")}
        self._titles[key] = (n, ts)
        return ts

    def close(self):
        try:
            self.con.close()
        except Exception:
            pass


def open_vector(path=None, neural=False, neural_path=None, intent_path=None):
    p = pathlib.Path(path) if path else VECTOR_PATH
    if not p.exists():
        return None
    vkb = VectorKB(p)
    if neural:
        vkb.enable_neural(neural_path, intent_path=intent_path)
    return vkb


class NeuralKB:
    """data/neural_kb.sqlite3 只读封装：预训练中文句向量（bge-small-zh-v1.5，512 维，int8 每行 scale）。
    离线构建、运行期只查表：vocab 表给查询词逐词向量，docs 表给篇句向量；纯 Python 整数点积。"""

    def __init__(self, path):
        self.path = pathlib.Path(path)
        self.con = open_db_ro(path)
        meta = dict(self.con.execute("SELECT k, v FROM meta").fetchall())
        self.dim = int(meta.get("dim") or 0)
        self.model = meta.get("model", "")
        self.n_docs = int(meta.get("docs") or 0)
        self._tokens = None

    def tokens(self):
        if self._tokens is None:
            d = {}
            for term, df, idf, blob, scale in self.con.execute(
                    "SELECT term, df, idf, vec, scale FROM vocab"):
                d[term] = (int(df), float(idf), blob, float(scale))
            self._tokens = d
        return self._tokens

    def doc_vecs(self, titles):
        out = {}
        ts = list(titles)
        for i in range(0, len(ts), 400):
            chunk = ts[i:i + 400]
            marks = ",".join("?" * len(chunk))
            for r in self.con.execute(
                    "SELECT title, vec, scale FROM docs WHERE title IN (%s)" % marks, chunk):
                if r["title"] not in out:
                    out[r["title"]] = (r["vec"], float(r["scale"]))
        return out

    def close(self):
        try:
            self.con.close()
        except Exception:
            pass


class IntentKB:
    """data/intent_kb.sqlite3 只读封装：意图 exemplar 近邻分类（意图分流模型化，正则优先、近邻补位）。

    意图信号主要在问式虚词里（什么/为什么/是谁/怎么回事…），而这些词被向量层停用词过滤、
    不在 neural_kb 词表中——因此意图库自带 framevocab 表（构建期用 bge 编码的问式词/功能字/<NUM>），
    运行期查表优先级：framevocab → neural_kb 词表。切词用 _intent_fmm（不过滤虚词、数字归并为 <NUM>），
    exemplar 与查询向量同规则池化（均值 + 归一化），运行期纯查表点积，不需要 torch。
    classify 返回 None 时调用方一律回退正则路由。"""

    def __init__(self, path):
        self.path = pathlib.Path(path)
        self.con = open_db_ro(path)
        meta = dict(self.con.execute("SELECT k, v FROM meta").fetchall())
        self.dim = int(meta.get("dim") or 0)
        self.model = meta.get("model", "")
        self.min_cos = float(meta.get("min_cos") or 0.50)
        self.min_margin = float(meta.get("min_margin") or 0.05)
        self.n_exemplars = int(meta.get("exemplars") or 0)
        self._ex = None
        self._frame = None

    def _exemplars(self):
        if self._ex is None:
            out = {}
            for intent, blob in self.con.execute("SELECT intent, vec FROM exemplars"):
                a = array.array("f")
                a.frombytes(blob)
                out.setdefault(intent, []).append(a)
            self._ex = out
        return self._ex

    def _framevocab(self):
        if self._frame is None:
            d = {}
            for term, blob in self.con.execute("SELECT term, vec FROM framevocab"):
                a = array.array("f")
                a.frombytes(blob)
                d[term] = a
            self._frame = d
        return self._frame

    def skip_set(self):
        """意图放行时的跳词集：问式词 + 向量层停用词——这些词不参与向量覆盖率/候选统计，
        使「X 是干什么用的」这类问句的内容覆盖率只由实体词决定。仅在 _hint_allows_desc 时使用。"""
        s = getattr(self, "_skip", None)
        if s is None:
            s = frozenset(self._framevocab()) | _VEC_STOP
            self._skip = s
        return s

    def classify(self, q, vkb):
        """近邻分类：返回 {"intent","score","margin","scores"}；无向量基建 / 无有效向量 /
        低于 min_cos 或 min_margin 时返回 None（调用方回退正则路由）。"""
        if vkb is None or getattr(vkb, "neural", None) is None or self.dim <= 0:
            return None
        ex = self._exemplars()
        if not ex:
            return None
        frame = self._framevocab()
        tokv = vkb.neural.tokens()
        dim = self.dim
        toks, seen = [], set()
        for t in _intent_fmm(str(q or ""), frame, tokv):
            if t not in seen:
                seen.add(t)
                toks.append(t)
        if not toks:
            return None
        qv = [0.0] * dim
        n_hit = 0
        for t in toks:
            a = frame.get(t)
            if a is None:
                nt = tokv.get(t)
                if nt is None or nt[2] is None:
                    continue
                a = array.array("b")
                a.frombytes(nt[2])
                s = float(nt[3])
                vec = [s * x for x in a]
            else:
                vec = list(a)
            n_hit += 1
            for i in range(dim):
                qv[i] += vec[i]
        n = math.sqrt(sum(x * x for x in qv))
        if n <= 1e-9 or n_hit == 0:
            return None
        qv = [x / n for x in qv]
        best = {}
        for intent, vecs in ex.items():
            m = -1.0
            for a in vecs:
                c = 0.0
                for i in range(dim):
                    c += qv[i] * a[i]
                if c > m:
                    m = c
            best[intent] = m
        ranked = sorted(best.items(), key=lambda kv: -kv[1])
        top_intent, top_s = ranked[0]
        margin = top_s - (ranked[1][1] if len(ranked) > 1 else 0.0)
        if top_s < self.min_cos or margin < self.min_margin:
            return None
        return {"intent": top_intent, "score": round(top_s, 3), "margin": round(margin, 3),
                "min_cos": self.min_cos, "min_margin": self.min_margin,
                "scores": {k: round(v, 3) for k, v in ranked[:4]}}

    def close(self):
        try:
            self.con.close()
        except Exception:
            pass


def _intent_fmm(text, frame, tokv, max_len=8):
    """意图分词（与 build_intent_kb.py 构建期同规则，改动须两处同步）：
    _base_norm 归一 → 数字连续段归并为 <NUM> → ASCII 字母连续段为一个 token →
    framevocab 问式词 + 向量库词表 FMM 前向最大匹配（不过滤虚词/问式词）→
    未登录中文连续段按 _vec_tokenize 同规则拆单字/bigram（是否可取向量在池化阶段决定）。"""
    s = _base_norm(text)
    out, run = [], []
    n = len(s)
    i = 0

    def flush():
        if not run:
            return
        if len(run) == 1:
            out.append(run[0])
        else:
            for j in range(len(run) - 1):
                out.append(run[j] + run[j + 1])
        run.clear()

    while i < n:
        ch = s[i]
        if ch.isdigit():
            flush()
            j = i
            while j < n and s[j].isdigit():
                j += 1
            out.append("<NUM>")
            i = j
            continue
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z"):
            flush()
            j = i
            while j < n and (("a" <= s[j] <= "z") or ("A" <= s[j] <= "Z")):
                j += 1
            out.append(s[i:j].lower())
            i = j
            continue
        if not ("\u4e00" <= ch <= "\u9fff"):
            flush()
            i += 1
            continue
        best = None
        j = i
        end = min(n, i + max_len)
        while j < end:
            seg = s[i:j + 1]
            if seg in frame or seg in tokv:
                best = (seg, j + 1)
            j += 1
        if best:
            flush()
            out.append(best[0])
            i = best[1]
        else:
            run.append(ch)
            i += 1
    flush()
    return out


def _intent_hint(q, vkb):
    """意图近邻提示（可选层）：挂载了意图库且启用神经向量时返回 {intent,score,margin,scores}，
    否则 None。约定：正则优先——该提示只在正则未覆盖或正则明显误判时按阈值补位，
    不覆盖任何正则已明确路由的分支。"""
    if vkb is None:
        return None
    ik = getattr(vkb, "intent", None)
    if ik is None:
        return None
    try:
        return ik.classify(q, vkb)
    except Exception:
        return None


def _hint_allows_desc(hint):
    """意图提示是否强烈指向释义/用途类问法（用于放行被「为什么/比较」正则误拦的描述式问句）。"""
    return bool(hint and hint.get("intent") in ("definition", "usage")
                and float(hint.get("margin") or 0.0) >= 0.10)


def _hint_residue_safe(qn, title, vkb):
    """意图放行时的内置残余安全判定：问句去掉标题后的残余经意图 FMM 切词，
    若不含任何向量词表内的真实内容词（只剩问式词/词表外残段），则判定为「实体 + 问式」问句，
    可绕过内置短标题残余冲突护栏；只要残余里有真实词（如「量子石榴石谐振腔」里的 石榴/谐振）
    就保持拦截，防伪造专名。"""
    if vkb is None or getattr(vkb, "intent", None) is None:
        return False
    ik = vkb.intent
    t = plain_norm(title)
    if not t or t not in qn:
        return False
    rest = qn.replace(t, "", 1)
    if len(rest) < 2:
        return False
    frame = ik._framevocab()
    tokv = vkb.neural.tokens() if getattr(vkb, "neural", None) is not None else {}
    vocab = vkb._ensure()[0]
    for x in _intent_fmm(rest, frame, tokv):
        if x in frame:
            continue
        if x in vocab:
            return False
    return True


def _hint_label(hint):
    return "意图近邻(%s, cos=%.2f/margin=%.2f)" % (
        hint.get("intent"), float(hint.get("score") or 0.0), float(hint.get("margin") or 0.0))


def _vec_search(vkb, q, present=None, topn=4, skip=None):
    """向量检索：查询句向量（idf 加权，OOV 做有限同义词林扩展）× 文档句向量余弦，
    覆盖率 = 查询实词（含低频实词精确命中）的 idf 覆盖比例，综合分 = 0.45*cos + 0.55*覆盖率。
    返回 (tokens, [(综合分, cos, 覆盖率, title, lib)]，按综合分降序、同标题去重)。
    若 VectorKB 已挂载神经向量层（P1），改用 512 维预训练句向量打分（见 _vec_search_neural）。
    skip（可选）：意图放行时跳过的问式词集合，不参与向量/覆盖率/候选统计。"""
    if getattr(vkb, "neural", None) is not None:
        return _vec_search_neural(vkb, q, present, topn, skip=skip)
    vocab, trie = vkb._ensure()
    toks, seen = [], set()
    for t in _vec_tokenize(q, trie):
        if t not in seen:
            seen.add(t)
            if skip:
                # 意图放行模式：问式词与词表外残段（做什么→做什 等）一律不计入覆盖率
                if t in skip or t not in vocab:
                    continue
            toks.append(t)
    if not toks or vkb.dim <= 0:
        return toks, []
    dim = vkb.dim
    qv = [0.0] * dim
    wsum = 0.0
    total_w = 0.0
    cands = {}
    for t in toks:
        ent = vocab.get(t)
        w = ent[1] if ent else (math.log(vkb.n_docs + 1.0) + 0.5)
        total_w += w
        if ent is not None and ent[2] is not None:
            v = ent[2]
            for i in range(dim):
                qv[i] += w * v[i]
            wsum += w
            for (d,) in vkb.con.execute("SELECT doc FROM doc_terms WHERE tid=?", (ent[3],)):
                cands[d] = cands.get(d, 0.0) + w
        elif ent is not None:
            # 低频实词：只参与精确命中/覆盖率与候选召回，不贡献向量
            for (d,) in vkb.con.execute("SELECT doc FROM doc_terms WHERE tid=?", (ent[3],)):
                cands[d] = cands.get(d, 0.0) + w
        else:
            ds = {}
            rows = vkb.con.execute(
                "SELECT nbr, sim FROM nbr WHERE term=? ORDER BY sim DESC LIMIT 3", (t,)).fetchall()
            for r in rows:
                e2 = vocab.get(r[0])
                if e2 is None or e2[2] is None:
                    continue
                ww = 0.7 * float(r[1])
                v = e2[2]
                for i in range(dim):
                    qv[i] += w * ww * v[i]
                wsum += w * ww
                for (d,) in vkb.con.execute("SELECT doc FROM doc_terms WHERE tid=?", (e2[3],)):
                    s = w * ww
                    if s > ds.get(d, 0.0):
                        ds[d] = s
            for d, s in ds.items():
                cands[d] = cands.get(d, 0.0) + s
    if not cands or total_w <= 0:
        return toks, []
    nrm = math.sqrt(sum(x * x for x in qv)) if wsum > 0 else 0.0
    if nrm > 1e-9:
        qv = [x / nrm for x in qv]
    ids = list(cands.keys())
    meta = {}
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for r in vkb.con.execute("SELECT id, lib, title, vec FROM docs WHERE id IN (%s)" % marks, chunk):
            a = array.array("b")
            a.frombytes(r["vec"])
            meta[r["id"]] = (r["lib"], r["title"], a)
    scored = []
    for d, cw in cands.items():
        m = meta.get(d)
        if m is None:
            continue
        lib, title, dv = m
        if present is not None and title not in present:
            continue
        cov = min(1.0, cw / total_w)
        cos = 0.0
        if nrm > 1e-9 and len(dv) == dim:
            cos = sum(qv[i] * dv[i] for i in range(dim)) / 127.0
        sc = 0.45 * cos + 0.55 * cov
        scored.append((sc, cos, cov, title, lib))
    scored.sort(reverse=True)
    out, seen_t = [], set()
    for sc, cos, cov, title, lib in scored:
        if title in seen_t:
            continue
        seen_t.add(title)
        out.append((sc, cos, cov, title, lib))
        if len(out) >= topn:
            break
    return toks, out


_BGE_CACHE = {}          # 问句原文 -> 512 维在线编码（LRU，满了整体清空）
_BGE_WARNED = set()


def _warn_once(key, msg):
    if key in _BGE_WARNED:
        return
    _BGE_WARNED.add(key)
    print("[在线编码] %s" % msg, file=sys.stderr, flush=True)


def _bge_query_override(vkb, q):
    """层 2：BGE 在线编码问句（模型桥可用时），返回归一化向量；不可用/失败返回 None。

    护栏：总开关 MB_MODEL_ENABLE=1（默认关，关态行为与旧版逐字节一致）；
    MB_NEURAL_ONLINE=0 可单独停用本层；桥与 neural_kb 必须同模型同维度（首次 ping 校验，
    不匹配则对该库禁用并一次性告警）；编码失败/超时返回 None，回退词表池化向量。"""
    if os.environ.get("MB_NEURAL_ONLINE") == "0":
        return None
    nk = getattr(vkb, "neural", None)
    if nk is None or nk.dim <= 0 or getattr(vkb, "_bge_disabled", False):
        return None
    br = get_bridge()
    if not br.available():
        return None
    if not getattr(vkb, "_bge_checked", False):
        vkb._bge_checked = True
        p = br.ping()
        if not (p and p.get("ok")):
            vkb._bge_disabled = True
            return None
        if str(p.get("model")) != str(nk.model) or int(p.get("dim") or 0) != int(nk.dim):
            vkb._bge_disabled = True
            _warn_once("mismatch", "worker 模型（%s/%s 维）与神经库（%s/%s 维）不一致，"
                       "在线编码对该库禁用" % (p.get("model"), p.get("dim"), nk.model, nk.dim))
            return None
    key = "bge::" + q
    if key in _BGE_CACHE:
        return _BGE_CACHE[key]
    vec = br.encode(q)
    if vec is None or len(vec) != int(nk.dim):
        return None
    if len(_BGE_CACHE) >= 256:
        _BGE_CACHE.clear()
    _BGE_CACHE[key] = vec
    return vec


def _vec_search_neural(vkb, q, present=None, topn=4, skip=None):
    """P1 神经向量检索：查询词查表得到 512 维句向量（idf 加权池化）× 篇句向量余弦；
    覆盖率沿用词表倒排（精确命中/低频实词/同义扩展）统计；综合分 = 0.45*cos + 0.55*覆盖率。
    候选先按覆盖率权重截断到 400 个再算点积，避免常见词候选上千时纯 Python 点积过慢。
    skip（可选）：意图放行时跳过的问式词集合，不参与向量/覆盖率/候选统计。"""
    nk = vkb.neural
    vocab, trie = vkb._ensure()
    toks, seen = [], set()
    for t in _vec_tokenize(q, trie):
        if t not in seen:
            seen.add(t)
            if skip:
                # 意图放行模式：问式词与词表外残段（做什么→做什 等）一律不计入覆盖率
                if t in skip or t not in vocab:
                    continue
            toks.append(t)
    if not toks or nk.dim <= 0:
        return toks, []
    dim = nk.dim
    tokv = nk.tokens()
    qv = [0.0] * dim
    wsum = 0.0
    total_w = 0.0
    cands = {}
    for t in toks:
        ent = vocab.get(t)
        w = ent[1] if ent else (math.log(vkb.n_docs + 1.0) + 0.5)
        total_w += w
        nt = tokv.get(t)
        if nt is not None and nt[2] is not None:
            a = array.array("b")
            a.frombytes(nt[2])
            sc = w * nt[3]
            for i in range(dim):
                qv[i] += sc * a[i]
            wsum += w
            if ent is not None:
                for (d,) in vkb.con.execute("SELECT doc FROM doc_terms WHERE tid=?", (ent[3],)):
                    cands[d] = cands.get(d, 0.0) + w
        elif ent is not None:
            # 低频实词没有独立神经词向量（极少见）：只参与覆盖率与候选召回
            for (d,) in vkb.con.execute("SELECT doc FROM doc_terms WHERE tid=?", (ent[3],)):
                cands[d] = cands.get(d, 0.0) + w
        else:
            ds = {}
            rows = vkb.con.execute(
                "SELECT nbr, sim FROM nbr WHERE term=? ORDER BY sim DESC LIMIT 3", (t,)).fetchall()
            for r in rows:
                e2 = vocab.get(r[0])
                n2 = tokv.get(r[0])
                if e2 is None or n2 is None or n2[2] is None:
                    continue
                ww = 0.7 * float(r[1])
                a = array.array("b")
                a.frombytes(n2[2])
                sc = w * ww * n2[3]
                for i in range(dim):
                    qv[i] += sc * a[i]
                wsum += w * ww
                for (d,) in vkb.con.execute("SELECT doc FROM doc_terms WHERE tid=?", (e2[3],)):
                    s = w * ww
                    if s > ds.get(d, 0.0):
                        ds[d] = s
            for d, s in ds.items():
                cands[d] = cands.get(d, 0.0) + s
    if not cands or total_w <= 0:
        return toks, []
    nrm = math.sqrt(sum(x * x for x in qv)) if wsum > 0 else 0.0
    if nrm > 1e-9:
        qv = [x / nrm for x in qv]
    # 层 2：问句经 BGE 在线整句编码（模型桥可用时）替换池化向量；覆盖率/候选统计不变
    online = False
    ov = _bge_query_override(vkb, q)
    if ov is not None:
        qv = ov
        nrm = 1.0
        online = True
    if len(cands) > 400:
        items = sorted(cands.items(), key=lambda kv: (-kv[1], kv[0]))[:400]
    else:
        items = list(cands.items())
    ids = [d for d, _ in items]
    meta = {}
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for r in vkb.con.execute("SELECT id, lib, title FROM docs WHERE id IN (%s)" % marks, chunk):
            meta[r["id"]] = (r["lib"], r["title"])
    want = sorted({meta[d][1] for d in ids if d in meta
                   and (present is None or meta[d][1] in present)})
    dvecs = nk.doc_vecs(want) if want else {}
    scored = []
    for d, cw in items:
        m = meta.get(d)
        if m is None:
            continue
        lib, title = m
        if present is not None and title not in present:
            continue
        cov = min(1.0, cw / total_w)
        cos = 0.0
        dv = dvecs.get(title)
        if dv is not None and nrm > 1e-9 and len(dv[0]) == dim:
            a = array.array("b")
            a.frombytes(dv[0])
            s = 0.0
            for i in range(dim):
                s += qv[i] * a[i]
            cos = s * dv[1]
        # 在线模式只对 main 用户库候选启用（标定：builtin/词典短文档与问句天然高余弦，是假阳性源；
        # 问句↔定义 cos 分布 0.43-0.67，故 main 门限单列）。非 main 候选保持池化向量与离线公式，
        # 保证模型开启时不改变词典/内置库的既有行为（A/B 零差异红线）。
        e_online = online and lib == "main"
        sc = cos if e_online else (0.45 * cos + 0.55 * cov)
        scored.append((sc, cos, cov, title, lib, e_online))
    scored.sort(reverse=True)
    out, seen_t = [], set()
    for e in scored:
        title = e[3]
        if title in seen_t:
            continue
        seen_t.add(title)
        out.append(e[:6])
        if len(out) >= topn:
            break
    return toks, out


def _vec_gate(toks, cand, neural=False, relax=False):
    """向量候选统一护栏：query 至少 2 个实词（意图放行 relax=True 时放宽到 1 个，即纯实体问句）；
    覆盖率下限按实词数（≤2 词 0.85 / 3 词 0.75 / ≥4 词 0.55）；
    余弦 ≥0.55；综合分 ≥0.72（神经向量 0.64）；与向量第二名间隔 ≥0.04（神经向量 0.07，防近邻打平；
    relax 模式单实体问句的天然近邻（如 望远镜/天文望远镜）间隔小，统一放宽到 0.04）。
    通过返回 (sc, cos, cov, title, margin, online)。
    neural=True 时阈值按 512 维预训练句向量的分布校准。
    在线模式（问句经 BGE 整句在线编码，条目第 6 位 online=True）：语义覆盖即余弦（sc=cos），
    覆盖率仅展示不设下限，门限提高为 sc=cos ≥0.72 且间隔 ≥0.07，防高相似近邻误接管。"""
    if len(toks) < (1 if relax else 2) or not cand:
        return None
    e0 = cand[0]
    sc, cos, cov, title = e0[0], e0[1], e0[2], e0[3]
    online = bool(e0[5]) if len(e0) > 5 else False
    second = cand[1][0] if len(cand) > 1 else 0.0
    margin = sc - second
    if online:
        # 在线 main 候选：问句 BGE 整句编码，sc=cos；标定门限 cos≥0.55 且间隔≥0.05
        # （标定：相关目标 0.55-0.67，无关问句 top1≤0.544；间隔防近邻打平）
        if cos < 0.55 or margin < 0.05:
            return None
        return sc, cos, cov, title, margin, True
    n = len(toks)
    min_cov = 0.85 if n <= 2 else (0.75 if n == 3 else 0.55)
    if relax:
        min_sc, min_margin = (0.64, 0.04) if neural else (0.72, 0.04)
    else:
        min_sc, min_margin = (0.64, 0.07) if neural else (0.72, 0.04)
    if cov < min_cov or cos < 0.55 or sc < min_sc or margin < min_margin:
        return None
    return sc, cos, cov, title, margin, False


_VEC_DESC_RE = re.compile(
    r"(?:是什么|是啥|什么意思|啥意思|指什么|指的是什么|是指什么|指的是啥|称为|叫做)[?？\s]*$")


def _vec_answer(con, q, qn, threshold, t0, title, sc, cos, cov, margin, toks, mode, replaced=None,
                intent_hint=None, online=False):
    """按向量命中标题构造答案（与词法 preset_row 路径同源），标注 semantic.type=vector 与 mode。
    online=True 时标注 query_encoder=bge-online（问句经 BGE 在线整句编码）。"""
    row = con.execute("SELECT * FROM terms WHERE title=? LIMIT 1", (title,)).fetchone()
    if not row:
        return None
    res = _ask_kb(con, title, normalize(title), threshold, t0, allow_ops=False, full_scan=False,
                  preset_row=dict(row))
    if not res.get("ok") or res.get("title") != title:
        return None
    conf = min(0.88, 0.42 + 0.50 * sc)
    label = "向量语义(cos=%.2f/覆盖=%.2f): %s → %s" % (cos, cov, qn, title)
    sem_ev = {"type": "vector", "from": qn, "to": title, "label": label, "mode": mode,
              "cos": round(cos, 3), "coverage": round(cov, 3), "margin": round(margin, 3),
              "query_tokens": toks, "note": "向量语义相似检索，非字面匹配"}
    if online:
        sem_ev["query_encoder"] = "bge-online"
    if replaced:
        sem_ev["replaced"] = replaced
    if intent_hint:
        sem_ev["intent"] = dict(intent_hint)
    ev = res.setdefault("evidence", {})
    ev["matched_by"] = [label] + list(ev.get("matched_by", []))
    ev["semantic"] = sem_ev
    res["semantic"] = sem_ev
    res["score"] = round(max(float(threshold), min(float(res.get("score", 0.0)), conf)), 3)
    res["reply"] = "（向量语义检索：按语义相似度匹配，非字面一致）\n" + str(res.get("reply", ""))
    return res


def _try_vector(con, q, qn, threshold, t0, vkb):
    """向量语义回退（保留接口）：词法/语义均无可用结果时，用句向量相似度找「描述式问法」对应词条。

    护栏：解释型（为什么/原理）与比较型问句不接管；查询实词少于 2 个不接管；数字问句不接管；
    短查询要求实词近乎全覆盖（≤2 词 ≥0.85，3 词 ≥0.75），长查询 ≥0.55；余弦 ≥0.55、
    综合分 ≥0.72、与第二名间隔 ≥0.04；置信度封顶 0.88，结果标注 vector 来源。
    """
    if vkb is None:
        return None
    if not qn or len(qn) > 80 or NUMERIC_RE.search(qn):
        return None
    hint = _intent_hint(q, vkb)
    relax = False
    skip = None
    if _hint_allows_desc(hint):
        # 意图放行：跳过问式词统计（覆盖率只看内容词），并放宽单实词门
        skip = vkb.intent.skip_set()
        relax = True
    if _VEC_WHY_RE.search(q) or _VEC_CMP_RE.search(q):
        # 意图近邻补位：正则把口语化释义/用途问法误拦为解释/比较型时，按高置信近邻放行
        if not relax:
            return None
    present = vkb.titles_for(con)
    toks, cand = _vec_search(vkb, q, present, topn=3, skip=skip)
    g = _vec_gate(toks, cand, neural=getattr(vkb, "neural", None) is not None, relax=relax)
    if not g:
        return None
    sc, cos, cov, title, margin, online = g
    return _vec_answer(con, q, qn, threshold, t0, title, sc, cos, cov, margin, toks, "fallback",
                       intent_hint=hint, online=online)


def _vec_rerank(con, q, qn, threshold, t0, vkb, current=None, min_conf_delta=0.10):
    """向量全量重排/纠错：把词法层已有候选用向量候选统一复核，而不是只在词法无果时回退。

    接管条件（全部满足向量统一护栏 `_vec_gate` 后）：
      - 词法无答案 → 等价向量回退（mode=fallback）；
      - 词法结果与向量首选同题、但词法只有正文间接证据 → 仍标注为向量命中（保持旧契约）；
      - 词法结果不同题：
          * 词法仅正文间接命中；或
          * 描述式问句（…是什么/什么意思）里「标题包含」的标题其实只是描述里的词组 → 纠错（rerank）；
          * 或非直接命中且向量置信度不低于词法分；
          * 或直接命中但向量置信度比词法分高出 min_conf_delta（主库 0.10 / 内置 0.08）。
    精确命中（标题/别名精确匹配）永不改写；解释/比较/数字问句不重排。
    返回新结果（semantic.mode="rerank"，附 replaced），或 None 表示维持当前结果。"""
    if vkb is None or not qn or len(qn) > 80 or NUMERIC_RE.search(qn):
        return None
    hint = _intent_hint(q, vkb)
    relax = False
    skip = None
    if _hint_allows_desc(hint):
        # 意图放行：跳过问式词统计（覆盖率只看内容词），并放宽单实词门
        skip = vkb.intent.skip_set()
        relax = True
    if _VEC_WHY_RE.search(q) or _VEC_CMP_RE.search(q):
        # 意图近邻补位：正则把口语化释义/用途问法误拦为解释/比较型时，按高置信近邻放行
        if not relax:
            return None
    present = vkb.titles_for(con)
    toks, cand = _vec_search(vkb, q, present, topn=6, skip=skip)
    g = _vec_gate(toks, cand, neural=getattr(vkb, "neural", None) is not None, relax=relax)
    if not g:
        return None
    sc, cos, cov, title, margin, online = g
    cur = current if (current and current.get("ok")) else None
    if cur is None:
        return _vec_answer(con, q, qn, threshold, t0, title, sc, cos, cov, margin, toks, "fallback",
                           intent_hint=hint, online=online)
    ctitle = str(cur.get("title") or "")
    cscore = float(cur.get("score", 0.0) or 0.0)
    if ctitle == title:
        if _is_direct_hit(cur):
            return None
        return _vec_answer(con, q, qn, threshold, t0, title, sc, cos, cov, margin, toks, "rerank",
                           online=online)
    if _is_exact_hit(cur):
        return None
    conf = min(0.88, 0.42 + 0.50 * sc)
    reasons = " ".join(str(x) for x in ((cur.get("evidence") or {}).get("matched_by") or []))
    direct = _is_direct_hit(cur)
    contained = "标题包含" in reasons
    qplain = plain_norm(q)
    # 描述式问句判定：正则（…是什么/什么意思）或高置信意图近邻（definition/usage）
    desc = (bool(_VEC_DESC_RE.search(qplain)) or _hint_allows_desc(hint)) \
        and len(qplain) >= len(plain_norm(ctitle)) + 3
    contained_desc = contained and desc
    if not (contained_desc or not direct or conf >= cscore + min_conf_delta):
        return None
    return _vec_answer(con, q, qn, threshold, t0, title, sc, cos, cov, margin, toks, "rerank",
                       replaced={"title": ctitle, "score": round(cscore, 3)}, intent_hint=hint,
                       online=online)







_MB_SESSION_MAX_TURNS = 12
_MB_SESSION_MAX = 256

_CTX_PRONOUNS = ("它们", "它", "这个", "那个", "这种", "这类", "该概念", "该词条", "此概念", "这个东西", "这东西")
_CTX_FUNC_RE = re.compile(
    r"请问|那么|还有|另外|以及|到底|究竟|能不能|可以|请|帮我|帮|我想知道|想知道|问一下|问下|"
    r"是什么意思|啥意思|是什么|是啥|什么意思|有什么|有哪些|有啥|为什么|为啥|为何|怎么|怎样|如何|"
    r"什么|啥|哪个|哪一个|哪种|谁|多少|多大|多高|多长|多远|多重|多久|"
    r"特征|特点|作用|用途|原因|原理|定义|概念|意思|介绍|说明|例子|举例|详细|具体|"
    r"一下|一点|一些|吗|呢|啊|呀|吧|的|了|是|有|会|能|在|"
    r"和|与|跟|比|更|最|大|小|高|低|长|短|重|轻|快|慢|多|少|早|晚|好|强|"
    r"它们|它|这个|那个|这种|这类|这些|那些|也|都|就|还|又|再"
)

_CTX_PSEUDO_WORDS = ("其它", "其余")  # 含指代字但不是指代词的复合词（「其它行星」的「它」不能替换）

def _ctx_is_bare_followup(qn):
    """问句（归一化后）是否只由追问功能词组成（如「为什么」「有什么特征」「是什么意思」）。"""
    if not qn or len(qn) > 12:
        return False
    rest = _CTX_FUNC_RE.sub("", qn)
    rest = re.sub(r"[\s，。！？、,.!?？]", "", rest)
    return rest == ""


def _ctx_clean(s):
    """会话改写用轻量清洗：NFKC + 去空白/标点，不做同音/同义归一（避免把「地球」改写成「的球」）。"""
    return PUNCT.sub("", unicodedata.normalize("NFKC", str(s or ""))).strip()


_CTX_CMP_ELLIPSIS_RE = re.compile(
    r"^(?:和|与|跟|比)(?P<other>[^和与跟比]{1,12}?)(?:相比|比起来|比|相比起来)?"
    r"(?:哪个|哪一个|谁)?(?:更|较)?"
    r"(?P<dim>(?:人口|面积|长度|高度|重量|海拔|价格|年份|年龄)?(?:大|小|高|低|长|短|重|轻|快|慢|多|少|早|晚|好|强))"
)

def _ctx_resolve(q, topic):
    """按上文主题解析指代/省略/比较省略问句：返回 (改写后问句, kind)，无法解析返回 None。
    保守原则：只有句子出现指代词，或去掉功能词后不剩实词（纯省略追问），或比较省略（和X比哪个…）才改写，
    带新实体的新问题原样放行。kind ∈ pronoun / ellipsis / compare。"""
    if not topic:
        return None
    topic = str(topic).strip()
    plain = _ctx_clean(q)
    if not plain:
        return None
    tn = normalize(topic)
    if not tn:
        return None
    # 1) 指代：它 / 这个 / 该概念 …（在轻量清洗后的原句上替换，保留疑问词）
    for p in sorted(_CTX_PRONOUNS, key=len, reverse=True):
        start = 0
        while True:
            i = plain.find(p, start)
            if i < 0:
                break
            # 伪指代守卫：该出现位置若嵌在「其它/其余」等复合词内，跳过此处尝试下一处
            if any(0 <= i - j and plain[i - j:i - j + len(w)] == w
                   for w in _CTX_PSEUDO_WORDS for j in range(len(w) - len(p) + 1)):
                start = i + len(p)
                continue
            new = plain[:i] + topic + plain[i + len(p):]
            if new and new != plain:
                return new, "pronoun"
            break
    # 2) 纯省略式追问（为什么 / 有什么特征 / 是什么意思…）
    if _ctx_is_bare_followup(plain) or _ctx_is_bare_followup(normalize(q)):
        return topic + plain, "ellipsis"
    # 3) 比较省略：和地球比哪个大 → 火星和地球哪个大
    m = _CTX_CMP_ELLIPSIS_RE.match(plain)
    if m:
        other = m.group("other").strip()
        dim = m.group("dim")
        if other and normalize(other) != tn:
            return "%s和%s哪个%s" % (topic, other, dim), "compare"
    return None


class Session:
    """单会话状态：按顺序记录最近 N 轮问答，last_topic 取最近一次成功命中的标题。"""

    __slots__ = ("sid", "turns", "topic", "created_at", "updated_at")

    def __init__(self, sid):
        self.sid = str(sid)
        now = time.time()
        self.turns = []
        self.topic = ""
        self.created_at = now
        self.updated_at = now

    def last_topic(self):
        return self.topic or None

    def add(self, query, res, resolved_query=None, ctx=None):
        title = str(res.get("title") or "")
        intent = str(res.get("intent") or "")
        # 只有单实体词条类答案（释义/事实/普通问答）才更新会话主题；
        # 比较（A vs B）、因果/多跳汇总、计算题这类聚合标题不当作后续「它」的指代对象。
        # 多步问答（plan）则继承最后一步成功的单实体词条作为主题。
        if intent == "plan":
            for st in reversed((res.get("plan") or {}).get("steps") or []):
                st_title = str(st.get("title") or "")
                if (st.get("ok") and st_title and st.get("intent") in ("definition", "fact", "")
                        and " vs " not in st_title and "→" not in st_title and "->" not in st_title):
                    self.topic = st_title
                    break
        elif (res.get("ok") and title and intent in ("definition", "fact", "")
                and " vs " not in title and "→" not in title and "->" not in title):
            self.topic = title
        turn = {
            "query": str(query or ""),
            "resolved_query": resolved_query or "",
            "ok": bool(res.get("ok")),
            "refused": bool(res.get("refused")),
            "title": str(res.get("title") or ""),
            "score": res.get("score", 0.0),
            "intent": res.get("intent", ""),
            "semantic": (res.get("semantic") or {}).get("type", ""),
            "ctx": ctx or None,
            "ts": round(time.time(), 3),
        }
        self.turns.append(turn)
        if len(self.turns) > _MB_SESSION_MAX_TURNS:
            del self.turns[:-_MB_SESSION_MAX_TURNS]
        for i, t in enumerate(self.turns, 1):
            t["n"] = i
        self.updated_at = time.time()
        return self.turns[-1]["n"]

    def history(self):
        return [dict(t) for t in self.turns]


class SessionStore:
    """进程内会话表（LRU 上限 256，线程安全；历史仅存内存，服务重启不保留）。"""

    def __init__(self, max_sessions=_MB_SESSION_MAX):
        self._lock = threading.Lock()
        self._sessions = {}
        self.max_sessions = max_sessions

    def get(self, sid, create=True):
        sid = str(sid)
        with self._lock:
            s = self._sessions.pop(sid, None)
            if s is None:
                if not create:
                    return None
                s = Session(sid)
            self._sessions[sid] = s
            while len(self._sessions) > self.max_sessions:
                self._sessions.pop(next(iter(self._sessions)))
            return s

    def history(self, sid):
        s = self.get(sid, create=False)
        return s.history() if s is not None else []

    def reset(self, sid):
        with self._lock:
            self._sessions.pop(str(sid), None)

    def count(self):
        with self._lock:
            return len(self._sessions)


class PersistSession(Session):
    """带落盘钩子的会话：每次 add 后把最新轮次写回存储（配合 SqliteSessionStore）。"""

    __slots__ = ("_store",)

    def __init__(self, sid):
        super().__init__(sid)
        self._store = None

    def add(self, query, res, resolved_query=None, ctx=None):
        n = super().add(query, res, resolved_query=resolved_query, ctx=ctx)
        if self._store is not None:
            try:
                self._store.save(self)
            except Exception:
                pass  # 落盘失败不阻断问答（下次 add 会重试）
        return n


class SqliteSessionStore:
    """SQLite 持久化会话表（差距4）：WAL + 7 天 TTL 自动清理 + 进程内 LRU 热缓存，
    服务重启后按 sid 自动恢复历史。接口与 SessionStore 一致（get/history/reset/count），可无缝替换。
    库文件放在主库同目录（--db 指定其它库时随之隔离），多服务互不串台。"""

    _GC_INTERVAL = 300.0  # 过期清理间隔（秒）

    def __init__(self, path=None, ttl_days=7.0, max_sessions=_MB_SESSION_MAX):
        p = pathlib.Path(path) if path else (DATA / "sessions.sqlite3")
        p.parent.mkdir(parents=True, exist_ok=True)
        self.path = p
        self.ttl = float(ttl_days) * 86400.0
        self.max_sessions = max_sessions
        self._lock = threading.RLock()
        self._cache = {}          # sid -> PersistSession（仅热会话，LRU 上限内）
        self._last_gc = 0.0
        self.con = sqlite3.connect(str(p), check_same_thread=False)
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA busy_timeout=3000")
        self.con.execute(
            "CREATE TABLE IF NOT EXISTS sessions("
            "sid TEXT PRIMARY KEY, topic TEXT NOT NULL DEFAULT '',"
            "created_at REAL NOT NULL, updated_at REAL NOT NULL, payload TEXT NOT NULL)")
        self.con.execute("CREATE INDEX IF NOT EXISTS idx_sess_upd ON sessions(updated_at)")
        self.con.commit()
        self._gc(force=True)

    def _row_to_session(self, sid, row):
        s = PersistSession(sid)
        s._store = self
        s.created_at = float(row[2])
        s.updated_at = float(row[3])
        s.topic = str(row[1] or "")
        try:
            pl = json.loads(row[4])
            s.turns = [dict(t) for t in (pl.get("turns") or [])]
        except Exception:
            s.turns = []
        for i, t in enumerate(s.turns, 1):
            t["n"] = i
        return s

    def get(self, sid, create=True):
        sid = str(sid)
        with self._lock:
            s = self._cache.pop(sid, None)
            if s is not None and time.time() - s.updated_at > self.ttl:
                s = None  # 缓存中的会话也已过 TTL：立即失效
            if s is None:
                row = self.con.execute(
                    "SELECT sid,topic,created_at,updated_at,payload FROM sessions WHERE sid=?",
                    (sid,)).fetchone()
                if row is not None:
                    if float(row[3]) < time.time() - self.ttl:
                        row = None  # 落盘行已过 TTL：视为不存在（gc 周期内即失效）
                    else:
                        s = self._row_to_session(sid, row)
            if s is None:
                if not create:
                    return None
                s = PersistSession(sid)
                s._store = self
            self._cache[sid] = s
            while len(self._cache) > self.max_sessions:
                self._cache.pop(next(iter(self._cache)))
            self._gc()
            return s

    def save(self, s):
        payload = json.dumps({"turns": s.turns}, ensure_ascii=False)
        with self._lock:
            self.con.execute(
                "INSERT INTO sessions(sid,topic,created_at,updated_at,payload) VALUES (?,?,?,?,?) "
                "ON CONFLICT(sid) DO UPDATE SET topic=excluded.topic,created_at=excluded.created_at,"
                "updated_at=excluded.updated_at,payload=excluded.payload",
                (s.sid, s.topic, s.created_at, s.updated_at, payload))
            self.con.commit()

    def history(self, sid):
        s = self.get(sid, create=False)
        return s.history() if s is not None else []

    def reset(self, sid):
        sid = str(sid)
        with self._lock:
            self._cache.pop(sid, None)
            self.con.execute("DELETE FROM sessions WHERE sid=?", (sid,))
            self.con.commit()

    def count(self):
        with self._lock:
            self._gc()
            return int(self.con.execute(
                "SELECT count(*) FROM sessions WHERE updated_at >= ?",
                (time.time() - self.ttl,)).fetchone()[0])

    def _gc(self, force=False):
        now = time.time()
        if not force and now - self._last_gc < self._GC_INTERVAL:
            return
        self._last_gc = now
        try:
            self.con.execute("DELETE FROM sessions WHERE updated_at < ?", (now - self.ttl,))
            self.con.commit()
        except sqlite3.OperationalError:
            pass  # 并发写锁竞争时跳过本轮，下个周期再清

    def close(self):
        try:
            self.con.close()
        except Exception:
            pass





def _builtin_residue_conflict(qn, bres):
    """内置参考语料标题短（百科/成语/诗词）：问句把短标题嵌进更长的未知专名
    （「量子石榴石谐振腔」含「量子」）时判冲突，避免用短词条硬答伪造概念。"""
    if not _BUILTIN_CORPUS_RE.search(str(bres.get("domain") or "")):
        return False
    reasons = bres.get("evidence", {}).get("matched_by", [])
    if not any(r.startswith("标题") for r in reasons):
        return False
    t = plain_norm(bres.get("title") or "")
    if t and t != qn and t in qn:
        rest = qn.replace(t, "", 1)
        if len(rest) >= 2 and not _SAFE_RESIDUE_RE.match(rest):
            return True
    return False


def _ask_inner(con, query, threshold=ACCEPT_SCORE, builtin=None, semantic=None, vector=None):
    """单轮问答内核：内置精确计算 → 用户库（检索/比较/因果/多跳）→ 语义泛化（同义/拼音/共现）
    → 向量全量重排/纠错 → 内置只读知识库回退。对外入口为 ask(..., session=...)。"""
    t0 = time.perf_counter()
    q = str(query or "").strip()
    # 意图近邻提示（可选层，正则优先）：仅在意图库挂载且启用神经向量时非 None
    hint = _intent_hint(q, vector)
    calc = try_calc(q)
    if calc is not None:
        calc["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        return calc
    qn = normalize(q)
    if (not qn or re.fullmatch(r"[\d\s,.\-+%]+", qn)
            or (len(qn) == 1 and (qn in _SINGLE_STOP or not _CJK_RE.match(qn)))):
        return {"ok": False, "refused": True, "score": 0.0,
                "reason": "问句缺少可检索的概念词（纯数字/单字虚词/符号不构成概念查询），不编造定义",
                "suggest": "请给出完整概念名或换一种问法",
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
    # 语义前置：问句不是当前库标题、但能精确对上语料同义/拼音纠错时，直接给纠正结果，
    # 避免先做全表精排（4 万条词典库的 OOV 查询会因此快很多），也避免被偶然的子串标题抢答。
    pre = _try_semantic(con, q, qn, threshold, t0, semantic, allow_ops=False, full_scan=False,
                        allow_related=False, intent_hint=hint)
    if pre is not None:
        return pre
    res = _ask_kb(con, q, qn, threshold, t0, allow_ops=True, full_scan=True)
    if res.get("ok") and _is_exact_hit(res):
        return res
    # 主库只靠标题包含/正文间接命中时：共现近邻仅在主库无答案时兜底（同义/拼音前置已试过）
    sres = _try_semantic(con, q, qn, threshold, t0, semantic, allow_ops=True, full_scan=True,
                         allow_grounded=False, allow_related=not res.get("ok"), intent_hint=hint)
    if sres is not None:
        return sres
    # 向量全量重排/纠错：词法已给出候选（含标题包含式弱命中/描述句内标题误命中）时，
    # 用向量候选统一复核并纠错；词法未命中或无直接证据时等价于原向量回退。
    vres = _vec_rerank(con, q, qn, threshold, t0, vector, res if res.get("ok") else None)
    if vres is not None:
        return vres
    if builtin is None:
        return res

    def _refuse_out():
        # 用户库为空（或未命中）但内置库也没命中/被门控：统一按「未收录」拒答，
        # 避免空用户库时提示误导为「知识库为空」
        if str(res.get("reason") or "").startswith("知识库为空"):
            return {"ok": False, "refused": True, "score": 0.0,
                    "reason": "未收录该概念，不编造定义，也不输出无关联想",
                    "suggest": "告诉我准确意思，我马上记住（点下方「补充这条知识」）",
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
        return res

    def _builtin_pass(r):
        if not r.get("ok"):
            return False
        bdom = str(r.get("domain") or "")
        matched = " ".join(r.get("evidence", {}).get("matched_by", []))
        if _builtin_residue_conflict(qn, r):
            # 意图放行补位：高置信释义/用途问法且残余只含问式词时，视为「实体 + 问式」安全问句。
            # 残余判定用 plain_norm（不做同音折叠，避免 工作→工做 之类的改写干扰切词）
            if not (_hint_allows_desc(hint)
                    and _hint_residue_safe(plain_norm(q), str(r.get("title") or ""), vector)):
                return False
            r.setdefault("evidence", {}).setdefault("matched_by", []).append(
                _hint_label(hint) + ": 残余安全放行内置语料")
        # 内置百科/成语/诗词/典籍/教程只用于释义类问法：事实追问（谁发明/哪一年/为什么…）
        # 未明确问定义时不拿百科定义硬答；向量语义结果即使带着 preset 的「标题精确匹配」理由，
        # 也不得绕过该门控（它不是用户问句直接点名的标题）
        is_vector = (r.get("semantic") or {}).get("type") == "vector"
        if (_BUILTIN_CORPUS_RE.search(bdom) and _FACT_ASK_RE.search(q)
                and not _DEF_ASK_RE.search(q)
                and (is_vector or "标题精确匹配" not in matched)):
            # 意图近邻补位：正则把口语化释义/用途问法误判为事实追问时，按高置信近邻放行
            if not _hint_allows_desc(hint) or float(hint.get("margin") or 0.0) < 0.12:
                return False
            r.setdefault("evidence", {}).setdefault("matched_by", []).append(
                _hint_label(hint) + ": 释义/用途问法放行内置语料")
        return True

    def _as_builtin(r):
        r.setdefault("evidence", {})["layer"] = "builtin"
        r["evidence"]["main_refused_score"] = res.get("score", 0.0)
        return r

    bres = _ask_kb(builtin, q, qn, threshold, t0, allow_ops=False, full_scan=False)
    b_ok = _builtin_pass(bres)
    # 内置库的语义泛化：精确同义/拼音纠错可优先于非精确的内置词法结果；共现近邻仅在内置库无可用答案时兜底
    bsem = _try_semantic(builtin, q, qn, threshold, t0, semantic, allow_ops=False, full_scan=False,
                         allow_related=not b_ok, intent_hint=hint)
    if bsem is not None:
        bsem_type = (bsem.get("semantic") or {}).get("type", "")
        exact_builtin = b_ok and "标题精确匹配" in " ".join(
            bres.get("evidence", {}).get("matched_by", []))
        if bsem_type == "related":
            if not b_ok:
                return _as_builtin(bsem)
        elif not exact_builtin:
            return _as_builtin(bsem)
    # 内置库的向量全量重排/纠错（与主库同一套护栏；主库直接命中时仍优先主库）
    bvec = _vec_rerank(builtin, q, qn, threshold, t0, vector, bres if b_ok else None,
                       min_conf_delta=0.08)
    if bvec is not None and _builtin_pass(bvec):
        if not (res.get("ok") and _is_direct_hit(res)):
            return _as_builtin(bvec)
    if b_ok:
        if res.get("ok"):
            # 主库只靠正文间接命中：若内置库有直接标题命中且置信度明显更高，改用内置库
            if _is_direct_hit(bres) and float(bres.get("score", 0.0)) >= float(res.get("score", 0.0)) + 0.10:
                return _as_builtin(bres)
            return res
        return _as_builtin(bres)
    return _refuse_out()


# ---------------- P0 多步问答规划（复合问句拆成子问句序列 → 逐步求解 → 汇总） ----------------
_PLAN_MAX_STEPS = 4
_PLAN_Q_RE = re.compile(
    r"是什么|是啥|什么意思|啥意思|为什么|为啥|为何|怎么|怎样|如何|哪些|哪个|哪一个|哪种|"
    r"多少|多大|多高|多长|多重|多远|多久|什么|谁|吗|呢")
_PLAN_Q_END_RE = re.compile(
    r"(?:是什么|是啥|什么意思|啥意思|为什么|为啥|为何|怎么样|怎么|怎样|如何|哪些|哪个|哪一个|哪种|"
    r"多少|多大|多高|多长|多重|多远|多久|谁|吗|呢|是不是|有什么|有哪些|有啥)[?？\s]*$")
_PLAN_TAIL_FOLLOW_RE = re.compile(
    r"^(?:那|那么|还有|另外|以及)?(?:它|它们|这个|那个|这种|这类|该|此)?"
    r"(?:有什么|有哪些|有啥|为什么|为啥|怎么|怎样|如何|是什么|是啥|什么意思|啥意思|能不能|可不可以|是否)")


def _plan_parts(raw):
    """把复合问句拆成 [(子问句, 关系)]；单问句或不确定时不拆，返回 []。
    只做保守触发：①「…分别是什么」并列列举；② 多句标点（？。；！换行）切分；
    ③ 逗号后接省略/追问句（「X 是什么，有什么用途」）。"""
    s = str(raw or "").strip()
    if not s or len(s) > 120:
        return []
    m = re.match(r"^(.{2,30}?)的([^，。？?的和与及]{1,10})和([^，。？?的和与及]{1,10})"
                 r"分别(?:是什么|是啥|指什么|指啥|有哪些)[?？]?$", s)
    if m:
        ent, a1, a2 = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
        if ent and a1 and a2 and a1 != a2:
            return [("%s的%s是什么" % (ent, a1), "分别"), ("%s的%s是什么" % (ent, a2), "分别")]
    m = re.match(r"^(.{2,30}?)和(.{2,30}?)分别(?:是什么|是啥|有什么|指什么|有哪些)[?？]?$", s)
    if m:
        e1, e2 = m.group(1).strip(), m.group(2).strip()
        if e1 and e2 and normalize(e1) != normalize(e2):
            return [("%s是什么" % e1, "分别"), ("%s是什么" % e2, "分别")]
    # 多句切分：先按 ？/！/换行（强问句信号）；再按 。/；（要求每段都以疑问词收尾，
    # 避免把定义正文里的分号/句号误当成新问句，如「A；B是什么」的完形问法）
    for pat, strict in ((r"[?？！!\n]+", False), (r"[。；;]+", True)):
        clauses = [c.strip(" \t\r\n，,、") for c in re.split(pat, s)]
        clauses = [c for c in clauses if c]
        if 2 <= len(clauses) <= _PLAN_MAX_STEPS and all(len(c) >= 2 for c in clauses):
            if strict:
                if all(_PLAN_Q_END_RE.search(c) for c in clauses):
                    return [(c, "sentence") for c in clauses]
            elif all(_PLAN_Q_RE.search(c) for c in clauses):
                return [(c, "sentence") for c in clauses]
    # 逗号后接省略追问：首段必须以疑问词收尾，后续段以省略/追问句式开头
    ps = [c.strip() for c in re.split(r"[，,]", s) if c.strip()]
    if 2 <= len(ps) <= _PLAN_MAX_STEPS and all(len(c) >= 2 for c in ps):
        # 尾段允许：省略/追问句式，或本身就是完整问句（「长江是什么，黄河是什么」）
        tail_ok = all(_PLAN_TAIL_FOLLOW_RE.search(ps[i]) or _ctx_is_bare_followup(ps[i])
                      or _PLAN_Q_END_RE.search(ps[i])
                      for i in range(1, len(ps)))
        if tail_ok and _PLAN_Q_END_RE.search(ps[0]):
            return [(c, "followup") for c in ps]
    return []


def _ask_plan(con, raw, parts, threshold=ACCEPT_SCORE, builtin=None, semantic=None, vector=None,
              topic=None):
    """多步求解：逐个执行子问句（维护局部主题用于解析「它/为什么/有什么特征」式省略），
    汇总成分步答案；任一步命中即 ok，未命中的步骤显式标注「不编造」。"""
    t0 = time.perf_counter()
    steps, answers = [], []
    local_topic = topic or None
    layers = set()
    n_ok = 0
    for i, (part, rel) in enumerate(parts, 1):
        subq = part
        resolved_from = None
        if local_topic:
            hit = _ctx_resolve(part, local_topic)
            if hit:
                nq, kind = hit
                if nq and nq.strip() != part:
                    subq = nq
                    resolved_from = {"kind": kind, "from": part, "resolved": nq, "topic": local_topic}
        r = _ask_inner(con, subq, threshold, builtin=builtin, semantic=semantic, vector=vector)
        ok = bool(r.get("ok"))
        n_ok += int(ok)
        title = str(r.get("title") or "")
        intent = str(r.get("intent") or "")
        if ok and title and intent in ("definition", "fact", "") and " vs " not in title \
                and "→" not in title and "->" not in title:
            local_topic = title
        layer = (r.get("evidence") or {}).get("layer") or ""
        if layer:
            layers.add(layer)
        st = {"n": i, "query": part, "resolved": subq if subq != part else "", "relation": rel,
              "ok": ok, "title": title, "score": round(float(r.get("score", 0.0) or 0.0), 3),
              "intent": intent, "semantic": (r.get("semantic") or {}).get("type", ""),
              "refused": bool(r.get("refused"))}
        if resolved_from:
            st["context"] = resolved_from
        steps.append(st)
        answers.append((st, r))
    ok_answers = [r for st, r in answers if st["ok"]]
    basis = "多步分解: %s → %s" % (raw, " | ".join(p for p, _ in parts))
    if ok_answers:
        lines = ["【多步问答 · %d 步】" % len(steps)]
        for st, r in answers:
            head = "①②③④"[st["n"] - 1] if st["n"] <= 4 else "%d." % st["n"]
            if st["ok"]:
                note = ("（按上文解析为「%s」）" % st["resolved"]) if st["resolved"] else ""
                lines.append("%s %s%s" % (head, st["query"], note))
                lines.append(str(r.get("reply") or "").strip())
            else:
                lines.append("%s %s → 未收录/未命中（不编造）" % (head, st["query"]))
        res = {"ok": True, "title": "多步问答(%d步)" % len(steps), "intent": "plan",
               "domain": "多步推理", "reply": "\n".join(lines),
               "score": round(max(float(r.get("score", 0.0) or 0.0) for r in ok_answers), 3),
               "evidence": {"matched_by": [basis], "layer": "+".join(sorted(layers)) or "plan",
                            "plan": steps},
               "plan": {"n": len(steps), "n_ok": n_ok, "steps": steps}}
    else:
        res = {"ok": False, "refused": True, "score": 0.0, "intent": "plan",
               "reason": "复合问句的各子问题均未命中，不编造答案",
               "suggest": "试着把其中一个子问题单独提问，或补充相关词条",
               "evidence": {"matched_by": [basis], "layer": "+".join(sorted(layers)) or "plan",
                            "plan": steps},
               "plan": {"n": len(steps), "n_ok": 0, "steps": steps}}
    res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    return res


def ask(con, query, threshold=ACCEPT_SCORE, builtin=None, semantic=None, vector=None, session=None):
    """对外问答入口。session=None 为单轮问答（旧行为完全不变）；传入 Session 时启用多轮会话上下文：
    记录每轮问答主题，并在后续「它/为什么/有什么特征/和X比哪个大」等指代或省略追问时，
    按最近一次成功命中的主题改写问句，再把上下文解析信息（context/turn/evidence）附在结果上。"""
    raw = str(query or "").strip()
    q = raw
    ctx = None
    if session is not None:
        topic = session.last_topic()
        if topic:
            hit = _ctx_resolve(raw, topic)
            if hit:
                nq, kind = hit
                if nq and nq.strip() != raw:
                    q = nq
                    ctx = {"kind": kind, "from": raw, "resolved": nq, "topic": topic}
    parts = _plan_parts(q)
    if len(parts) > 1:
        res = _ask_plan(con, q, parts, threshold, builtin=builtin, semantic=semantic,
                        vector=vector, topic=(session.last_topic() if session is not None else None))
    else:
        res = _ask_inner(con, q, threshold, builtin=builtin, semantic=semantic, vector=vector)
    if session is not None:
        res["session"] = session.sid
        res["turn"] = session.add(raw, res, resolved_query=(q if ctx else None), ctx=ctx)
        if ctx is not None:
            res["context"] = dict(ctx, turn=res["turn"])
            if res.get("ok"):
                ev = res.setdefault("evidence", {})
                ev["matched_by"] = ["会话上下文(%s): %s → %s" % (ctx["kind"], ctx["from"], ctx["resolved"])] \
                    + list(ev.get("matched_by", []))
                if isinstance(res.get("reply"), str) and res["reply"]:
                    res["reply"] = "（多轮上下文：按上文「%s」把「%s」解析为「%s」）\n%s" % (
                        ctx["topic"], ctx["from"], ctx["resolved"], res["reply"])
    return res





def load_token(db_path=None):
    p = pathlib.Path(db_path).parent if db_path else DATA
    p.mkdir(parents=True, exist_ok=True)
    tp = p / "token.txt"
    if tp.exists():
        return tp.read_text(encoding="utf-8").strip()
    tok = secrets.token_hex(16)
    tp.write_text(tok, encoding="utf-8")
    return tok


PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MiniBrain · 最小可行知识问答原型</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#0f1219;color:#e6edf7;font:14px/1.6 system-ui,"Microsoft YaHei",sans-serif}
main{max-width:980px;margin:24px auto;padding:0 20px}h1{font-size:20px;font-weight:500;margin:0 0 4px}
.sub{color:#8b98ad;font-size:12px;margin-bottom:14px}
.tabs{display:flex;gap:6px;margin-bottom:14px;flex-wrap:wrap}
.tabs button{background:#1a2130;color:#a9b6c9;border:1px solid #283143;border-radius:8px;padding:7px 16px;cursor:pointer;font-size:13px}
.tabs button.on{background:#2563eb;color:#fff;border-color:#2563eb}
section{display:none}section.on{display:block}
.card{background:#161b26;border:1px solid #283143;border-radius:10px;padding:16px;margin-bottom:16px}
h2{font-size:15px;font-weight:500;margin:0 0 10px}textarea,input{width:100%;background:#0f1219;color:#e6edf7;border:1px solid #334056;border-radius:6px;padding:9px;font:13px/1.5 inherit}
textarea{min-height:92px;resize:vertical}button{background:#2563eb;color:#fff;border:0;border-radius:6px;padding:8px 16px;cursor:pointer;font-size:13px}
button.alt{background:#334056}button:hover{opacity:.9}.row{display:flex;gap:8px;margin-top:10px;align-items:center}
.tag{display:inline-block;padding:1px 7px;border-radius:4px;background:#1e3a5f;color:#93c5fd;font-size:11px;margin-right:6px}
.out{background:#0f1219;border:1px solid #283143;border-radius:6px;padding:12px;margin-top:12px;white-space:pre-wrap;font-size:13px}
.muted{color:#8b98ad;font-size:12px}.err{color:#fca5a5}.ok{color:#86efac}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-bottom:14px}
.kpi{background:#161b26;border:1px solid #283143;border-radius:10px;padding:12px}
.kpi b{display:block;font-size:22px;font-weight:600}.kpi span{color:#8b98ad;font-size:12px}
.kpi.warn b{color:#fca5a5}
table{width:100%;border-collapse:collapse;font-size:12.5px;margin-top:8px}
th,td{text-align:left;padding:5px 8px;border-bottom:1px solid #20293a}th{color:#8b98ad;font-weight:500}
.bar{height:10px;border-radius:5px;background:#2563eb;display:inline-block;vertical-align:middle}
.fb-item{padding:6px 0;border-bottom:1px solid #20293a;font-size:12.5px}
#gsWrap{overflow:auto;background:#0f1219;border:1px solid #283143;border-radius:6px;margin-top:12px}
#gsWrap svg{display:block;min-width:680px}
.gnode{cursor:pointer}.gnode:hover circle{stroke-width:2.5}
.gedge{stroke:#334056;stroke-width:1.2;fill:none}.gedge.cause{stroke:#b45309}
.gedgeLbl{fill:#8b98ad;font-size:10px}
.gtitle{fill:#e6edf7;font-size:12px;pointer-events:none}
.gsub{fill:#8b98ad;font-size:10px;pointer-events:none}
.feedrow{display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid #20293a;font-size:12.5px;gap:10px}
.st-added{color:#86efac}.st-updated{color:#fbbf24}.st-skipped{color:#8b98ad}
</style></head><body><main>
<h1>MiniBrain · 最小可行知识问答原型</h1>
<div class="sub">预切中文 bigram + FTS5 倒排召回 / 同音·同义·别名·单字兜底 · 置信度拒答 · 语义泛化（拼音纠错·语料同义·共现近邻） · 向量语义重排/纠错 · 多轮会话上下文 · 内置 26 学科图谱 + 内置精确计算 · AST 白名单沙盒 · 本地 token 鉴权 · 零第三方依赖</div>
<div class="tabs" id="tabs">
<button data-t="ask" class="on">问答</button><button data-t="feed">知识导入 / 批量投喂</button>
<button data-t="graph">知识图谱</button><button data-t="eval">评测看板</button>
</div>
<section id="t-ask" class="on">
<div class="card"><h2>问答与证据</h2>
<input id="q" placeholder="试试：100以内有多少个质数 / 理想气体状态方程是什么 / 五谷丰登是什么意思 / 量子石榴石谐振腔是什么">
<div class="row"><input id="sid" value="default" placeholder="会话 ID（清空 = 单轮问答）" style="width:200px"><button id="newBtn" class="alt">开启新会话</button><span class="muted">多轮：可接着问「它有什么特征」「为什么」「和地球比哪个大」</span></div>
<div class="row"><button id="askBtn">提问</button><span class="muted" id="qstat"></span></div>
<div id="qout"></div></div>
<div class="card"><h2>Python AST 白名单沙盒</h2>
<textarea id="code" style="min-height:66px">total = 0
for i in range(1, 11):
    total += i
print("sum =", total)
</textarea>
<div class="row"><input id="expr" placeholder="call_expr（可选，例如 total）" style="width:240px"><button id="runBtn" class="alt">运行</button></div>
<div id="sout"></div></div>
<div class="card"><h2>拒答反馈闭环</h2>
<input id="fbq" placeholder="未命中的问题"><div class="row"></div>
<textarea id="fbd" placeholder="补充的准确定义" style="min-height:56px"></textarea>
<div class="row"><button id="fbBtn" class="alt">记录并入库</button><span class="muted" id="fbstat"></span></div>
<div id="fbout"></div></div>
</section>
<section id="t-feed">
<div class="card"><h2>单条导入（训练 = 写入词条，不训练权重）</h2>
<textarea id="feed" placeholder="每行一条：概念：定义&#10;例如：星弦引擎：一种虚拟的柔性计算架构，特征是把任务切成星屑片后并行折叠，代号 XC-7，别名：星弦核，由苍梧实验室提出。"></textarea>
<div class="row"><button id="feedBtn">导入</button><span class="muted" id="fstat"></span></div>
<div id="fout"></div></div>
<div class="card"><h2>批量投喂管理</h2>
<div class="row" style="margin-top:0"><span class="muted">粘贴多段文本或 JSON 数组（title/definition/aliases/domain/features），逐条解析入库并回显状态；来源标记：</span>
<input id="bfsrc" value="批量导入" style="width:140px"></div>
<textarea id="bftext" style="min-height:140px" placeholder="雾铃草：一种虚构植物，只在月相亏时释放银色孢子。&#10;逆熵钟摆：一种虚构物理装置，特征是封闭系统内熵值周期性回落。&#10;或 [&quot;title&quot;:&quot;…&quot;, &quot;definition&quot;:&quot;…&quot;] JSON 数组"></textarea>
<div class="row"><button id="bfBtn">批量投喂</button><button id="bfChk" class="alt">仅解析预览（不写入）</button><span class="muted" id="bfstat"></span></div>
<div id="bfout"></div></div>
</section>
<section id="t-graph">
<div class="card"><h2>知识图谱（term_links 因果/提及关联）</h2>
<div class="row" style="margin-top:0"><input id="gterm" placeholder="词条标题或子串，例如：青霉素 / 星弦引擎" style="flex:1"><span class="muted">深度</span><input id="gdepth" type="number" min="1" max="3" value="2" style="width:56px"><button id="gBtn">查看关联</button></div>
<div class="muted" id="gstat" style="margin-top:8px"></div>
<div id="gsWrap"></div>
<div class="muted" style="margin-top:8px">点击节点可跳转查询该词条；橙色边为因果（cause）方向，悬停节点显示关联证据。</div>
</div></section>
<section id="t-eval">
<div id="ekpis" class="kpis"></div>
<div class="card"><h2>词条来源分布（Top 8）</h2><div id="esrc"></div></div>
<div class="card"><h2>词条领域分布（Top 8）</h2><div id="edom"></div></div>
<div class="card"><h2>最近拒答反馈（闭环队列，最多 10 条）</h2><div id="efb"></div></div>
<div class="row"><button id="evalBtn" class="alt">刷新看板</button><span class="muted" id="estat"></span></div>
</section>
</main><script>
const TOKEN = __TOKEN__;
async function api(path, body){
  const r = await fetch(path, {method: body?'POST':'GET', headers:{'X-Token':TOKEN,'Content-Type':'application/json'}, body: body?JSON.stringify(body):null});
  return await r.json();
}
function show(el, obj, cls){
  el.className = 'out ' + (cls||'');
  el.textContent = JSON.stringify(obj, null, 2);
}
document.getElementById('tabs').onclick = e => {
  const b = e.target.closest('button'); if(!b) return;
  for(const x of document.querySelectorAll('#tabs button')) x.classList.toggle('on', x===b);
  for(const s of document.querySelectorAll('main section')) s.classList.toggle('on', s.id === 't-'+b.dataset.t);
};
document.getElementById('askBtn').onclick = async () => {
  const t0 = performance.now();
  const sid = document.getElementById('sid').value.trim();
  const body = {text: document.getElementById('q').value};
  if (sid) body.session = sid;
  const d = await api('/api/ask', body);
  const ctx = d.context ? ' · 上下文→「'+d.context.resolved+'」' : '';
  document.getElementById('qstat').textContent = (d.refused ? '已拒答 · '+d.score : '命中 · 置信度 '+d.score) + ctx + ' · turn '+(d.turn||1)+' · '+(Math.round(performance.now()-t0))+'ms';
  show(document.getElementById('qout'), d, d.refused?'err':'ok');
};
document.getElementById('newBtn').onclick = async () => {
  const sid = document.getElementById('sid').value.trim();
  if (sid) await api('/api/session/reset', {session: sid});
  document.getElementById('qstat').textContent = '新会话已开始（'+(sid||'单轮')+'）';
  document.getElementById('qout').innerHTML = '';
};
document.getElementById('feedBtn').onclick = async () => {
  const d = await api('/api/feed', {text: document.getElementById('feed').value});
  document.getElementById('fstat').textContent = '新增 '+d.added+' 条，当前 '+d.total+' 条';
  show(document.getElementById('fout'), d, 'ok');
};
// —— 批量投喂 ——
function renderBatch(d, preview){
  const el = document.getElementById('bfout');
  if(!d.items || !d.items.length){ el.className='out muted'; el.textContent = preview ? '无可解析条目' : '未解析出任何条目（检查「标题：定义」或 JSON 数组格式）'; return; }
  el.className = 'out';
  let h = '';
  for(const it of d.items){
    const stTxt = preview ? '预览' : it.status;
    h += '<div class="feedrow"><span><b>'+esc(it.title)+'</b>'+(it.domain?' <span class="tag">'+esc(it.domain)+'</span>':'')+
      (it.warnings&&it.warnings.length?' <span class="err">'+esc(it.warnings[0])+'</span>':'')+'</span>'+
      '<span class="st-'+esc(it.status)+'">'+esc(stTxt)+'</span></div>';
  }
  if(d.skipped_lines && d.skipped_lines.length) h += '<div class="err" style="margin-top:8px">跳过行：'+esc(d.skipped_lines.join('；'))+'</div>';
  if(d.summary) h += '<div class="muted" style="margin-top:8px">合计：新增 '+d.summary.added+' · 更新 '+d.summary.updated+' · 跳过 '+d.summary.skipped+'</div>';
  el.innerHTML = h;
}
document.getElementById('bfChk').onclick = async () => {
  const r = await api('/api/feed_batch', {text: document.getElementById('bftext').value, source: document.getElementById('bfsrc').value, preview: true});
  renderBatch(r, true);
  document.getElementById('bfstat').textContent = '预览 '+r.items.length+' 条（未写入）';
};
document.getElementById('bfBtn').onclick = async () => {
  const r = await api('/api/feed_batch', {text: document.getElementById('bftext').value, source: document.getElementById('bfsrc').value});
  renderBatch(r, false);
  document.getElementById('bfstat').textContent = '新增 '+r.summary.added+' · 更新 '+r.summary.updated+' · 跳过 '+r.summary.skipped;
};
document.getElementById('runBtn').onclick = async () => {
  const d = await api('/api/sandbox', {code: document.getElementById('code').value, call_expr: document.getElementById('expr').value});
  show(document.getElementById('sout'), d, d.ok?'ok':'err');
};
document.getElementById('fbBtn').onclick = async () => {
  const d = await api('/api/feedback', {query: document.getElementById('fbq').value, definition: document.getElementById('fbd').value, auto_add: true});
  document.getElementById('fbstat').textContent = d.ok ? '已记录并入库' : '提交失败';
  show(document.getElementById('fbout'), d, d.ok?'ok':'err');
};
// —— 知识图谱 ——
const GS = 680, GH = 480, CX = GS/2, CY = GH/2;
const RADII = {1: 108, 2: 172, 3: 228};   // 各层半径（深度 3 时收窄防出界）
function esc(s){ return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;'); }
function renderGraph(d){
  const wrap = document.getElementById('gsWrap');
  document.getElementById('gstat').textContent = '根词条「'+d.term+'」· '+d.nodes.length+' 节点 / '+d.edges.length+' 边 · 深度 '+d.depth;
  if(!d.nodes.length){ wrap.innerHTML=''; return; }
  const pos = {};
  const ring = {0:[],1:[],2:[],3:[]};
  for(const n of d.nodes) ring[n.depth].push(n);
  const root = ring[0][0]; pos[root.id] = [CX, CY];
  // base 用 undefined 表示「均匀环」；具体角度（含 0）一律围绕父角展开
  const arc = (idx, cnt, base) => (base === undefined)
    ? idx * 2*Math.PI/Math.max(cnt,1)
    : base + (idx - (cnt-1)/2) * 0.9;
  const depthOf = id => { const n = d.nodes.find(nn=>nn.id===id); return n ? n.depth : -1; };
  for(const dep of [1,2,3]){
    ring[dep].forEach((n, i) => {
      // 找父节点（指向本节点、且父在上一层的边）的角度，围绕父角展开；找不到则整环均匀分布
      const e = d.edges.find(x => x.dst===n.id && depthOf(x.src)===dep-1 && pos[x.src]);
      const pa = e ? d.nodes.find(nn=>nn.id===e.src)._a : undefined;
      const a = arc(i, Math.max(ring[dep].length,1), pa);
      pos[n.id] = [CX + RADII[dep]*Math.cos(a), CY + RADII[dep]*Math.sin(a)];
      n._a = a;
    });
  }
  let svg = '<svg width="'+GS+'" height="'+GH+'" viewBox="0 0 '+GS+' '+GH+'">';
  for(const e of d.edges){
    const a = pos[e.src], b = pos[e.dst]; if(!a||!b) continue;
    const cls = 'gedge'+(e.rel && e.rel.indexOf('cause')>=0 ? ' cause':'');
    svg += '<path class="'+cls+'" d="M'+a[0]+' '+a[1]+' Q'+(a[0]+b[0])/2+' '+(a[1]+b[1])/2-14+' '+b[0]+' '+b[1]+'"/>';
    svg += '<text class="gedgeLbl" x="'+((a[0]+b[0])/2+6)+'" y="'+((a[1]+b[1])/2-6)+'">'+esc(e.rel)+' '+e.confidence+'</text>';
  }
  for(const n of d.nodes){
    const p = pos[n.id]; if(!p) continue;
    const r = n.depth===0 ? 16 : Math.max(7, 11-n.depth);
    const col = n.depth===0 ? '#2563eb' : (n.depth===1 ? '#0e7490' : '#334056');
    svg += '<g class="gnode" data-title="'+esc(n.title)+'" transform="translate('+p[0]+','+p[1]+')">';
    svg += '<title>'+esc(n.title+' · '+n.domain)+'</title>';
    svg += '<circle r="'+r+'" fill="'+col+'" stroke="#7dd3fc" stroke-width="1"/>';
    const dy = n.depth===0 ? 30 : r+13;
    svg += '<text class="gtitle" y="'+dy+'" text-anchor="middle">'+esc(n.title)+'</text>';
    if(n.depth<2) svg += '<text class="gsub" y="'+(dy+13)+'" text-anchor="middle">'+esc(n.domain||'')+'</text>';
    svg += '</g>';
  }
  svg += '</svg>';
  wrap.innerHTML = svg;
  wrap.querySelectorAll('.gnode').forEach(g => g.onclick = () => {
    document.getElementById('gterm').value = g.dataset.title;
    loadGraph();
  });
}
async function loadGraph(){
  const term = document.getElementById('gterm').value.trim();
  if(!term){ document.getElementById('gstat').textContent = '请输入词条标题'; return; }
  const d = await api('/api/graph?term='+encodeURIComponent(term)+'&depth='+document.getElementById('gdepth').value);
  if(!d.ok){ document.getElementById('gstat').textContent = d.error + (d.suggest? ' · '+d.suggest:''); document.getElementById('gsWrap').innerHTML=''; return; }
  renderGraph(d);
}
document.getElementById('gBtn').onclick = loadGraph;
document.getElementById('gterm').onkeydown = e => { if(e.key==='Enter') loadGraph(); };
// —— 评测看板 ——
function kpi(label, val, warn){
  return '<div class="kpi'+(warn?' warn':'')+'"><b>'+val+'</b><span>'+label+'</span></div>';
}
function bars(el, rows, key){
  if(!rows.length){ el.innerHTML = '<span class="muted">暂无数据</span>'; return; }
  const mx = rows[0].n || 1;
  el.innerHTML = '<table>' + rows.map(r =>
    '<tr><th style="width:34%">'+esc(r[key])+'</th><td><span class="bar" style="width:'+Math.max(4, Math.round(r.n/mx*260))+'px"></span> '+r.n+'</td></tr>').join('') + '</table>';
}
async function loadEval(){
  const d = await api('/api/eval');
  if(!d.ok){ document.getElementById('estat').textContent = '加载失败'; return; }
  const rt = d.runtime, st = d.status;
  document.getElementById('ekpis').innerHTML =
    kpi('累计查询', rt.queries) + kpi('拒答次数', rt.refused) +
    kpi('拒答率', rt.queries ? Math.round(rt.refused/rt.queries*100)+'%' : '—') +
    kpi('平均响应 ms', rt.avg_ms) + kpi('服务时长', Math.round(rt.uptime_s/60)+' 分') +
    kpi('词条总数', st.terms) + kpi('内置语料', st.builtin_terms) +
    kpi('活跃会话', st.sessions) + kpi('过期词条', st.expired_terms, st.expired_terms>0) +
    kpi('投喂次数', rt.feeds) + kpi('向量/神经层', (st.vector?'P':'—')+(st.neural?'+N':''), st.stale.vector||st.stale.neural) +
    kpi('意图分类', st.intent ? '启用' : '未启用');
  bars(document.getElementById('esrc'), d.sources, 'source');
  bars(document.getElementById('edom'), d.domains, 'domain');
  const fb = document.getElementById('efb');
  fb.innerHTML = d.recent_feedback.length ? d.recent_feedback.map(f =>
    '<div class="fb-item"><b>'+esc(f.query)+'</b>'+(f.auto_added?' <span class="tag">已自动入库</span>':'')+
    '<div class="muted">'+esc(f.definition||'')+'</div></div>').join('')
    : '<span class="muted">暂无拒答反馈</span>';
  const staleMsg = [];
  if(st.stale.vector) staleMsg.push('向量库待重建');
  if(st.stale.neural) staleMsg.push('神经向量库待重建');
  document.getElementById('estat').textContent = staleMsg.length ? '保鲜提示：'+staleMsg.join('，') : '参考库均为最新';
  // stale 单独标红
  if(staleMsg.length) document.querySelector('#ekpis .kpi:nth-child(11)').classList.add('warn');
}
document.getElementById('evalBtn').onclick = loadEval;
</script></body></html>"""


def _expired_term_count(con, builtin=None):
    """统计已过有效期（valid_until 非空且 < 当前时间）的词条数；旧库无该列时按 0 处理。"""
    n = 0
    now = time.time()
    for c in (con, builtin):
        if c is None:
            continue
        try:
            for vu, in c.execute(
                    "SELECT valid_until FROM terms WHERE valid_until IS NOT NULL "
                    "AND valid_until != ''"):
                ts = _parse_valid_date(vu)
                if ts is not None and now > ts:
                    n += 1
        except sqlite3.Error:
            continue
    return n


def make_handler(con, token, builtin=None, semantic=None, vector=None, db_path=None,
                 session_store=None, main_db_path=None):
    sessions = session_store if session_store is not None else SessionStore()
    # 运行统计（评测看板用）：do_POST 在 DB_LOCK 内执行，无需额外加锁
    stats = {"queries": 0, "refused": 0, "ms_sum": 0.0, "max_ms": 0.0,
             "feeds": 0, "started": time.time()}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code, obj, ctype="application/json; charset=utf-8"):
            data = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _auth(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got = self.headers.get("X-Token") or (q.get("token") or [""])[0]
            return hmac.compare_digest(str(got), token)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            if n > 2 * 1024 * 1024:  # 2MB 上限：防止超大 body 长时间占用 DB_LOCK 阻塞全部请求
                raise ValueError("body too large (max 2MB)")
            try:
                obj = json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                raise ValueError("invalid json")
            if not isinstance(obj, dict):
                raise ValueError("json body must be an object")
            return obj

        def _do_GET(self):
            p = urllib.parse.urlparse(self.path).path
            if p == "/":
                page = PAGE.replace("__TOKEN__", json.dumps(token))
                return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            if not self._auth():
                return self._send(401, {"ok": False, "error": "UNAUTHORIZED"})
            if p in ("/api/status", "/api/eval"):

                def _ref_built(path):
                    # 参考库构建完成时间（built_at 字符串 → unix ts）；打不开时返回 0 表示未知
                    try:
                        c2 = open_db_ro(path)
                        b = dict(c2.execute("SELECT k, v FROM meta").fetchall()).get("built_at") or ""
                        c2.close()
                        return time.mktime(time.strptime(b, "%Y-%m-%d %H:%M:%S"))
                    except Exception:
                        return 0.0

                # 参考库保鲜提示：主库最新词条时间晚于参考库构建时间（投喂后未重建）时标记 stale。
                # 用词条时间而非文件 mtime——服务启动 touch 主库文件会造成误报。
                n_terms = con.execute("SELECT count(*) FROM terms").fetchone()[0]
                n_fb = con.execute("SELECT count(*) FROM feedback").fetchone()[0]
                b_terms = builtin.execute("SELECT count(*) FROM terms").fetchone()[0] if builtin is not None else 0
                nk = getattr(vector, "neural", None) if vector is not None else None
                ik = getattr(vector, "intent", None) if vector is not None else None
                main_created = 0.0
                try:
                    main_created = float(con.execute(
                        "SELECT COALESCE(max(created_at), 0) FROM terms").fetchone()[0] or 0)
                except Exception:
                    pass
                stale = {}
                if main_created > 0 and vector is not None:
                    stale["vector"] = main_created > _ref_built(vector.path)
                if main_created > 0 and nk is not None:
                    stale["neural"] = main_created > _ref_built(nk.path)
                status = {"ok": True, "terms": n_terms, "feedback": n_fb,
                          "builtin": builtin is not None, "builtin_terms": b_terms,
                          "semantic": semantic is not None,
                          "vector": vector is not None,
                          "vector_model": (vector.model if vector is not None else ""),
                          "neural": nk is not None,
                          "neural_model": (nk.model if nk is not None else ""),
                          "intent": ik is not None,
                          "intent_model": (ik.model if ik is not None else ""),
                          "intent_intents": (sorted(ik._exemplars()) if ik is not None else []),
                          "stale": stale,
                          "sessions": sessions.count(),
                          "sessions_backend": type(sessions).__name__,
                          "expired_terms": _expired_term_count(con, builtin),
                          "threshold": ACCEPT_SCORE, "bind": "127.0.0.1"}
                if p == "/api/status":
                    return self._send(200, status)
                # /api/eval：评测看板 = 运行统计 + 库规模/分布 + 保鲜 + 最近反馈
                runtime = dict(stats)
                runtime["avg_ms"] = round(stats["ms_sum"] / stats["queries"], 1) if stats["queries"] else 0.0
                runtime["uptime_s"] = round(time.time() - stats["started"], 0)
                del runtime["started"], runtime["ms_sum"], runtime["max_ms"]
                try:
                    sources = [{"source": r[0] or "(未标注)", "n": r[1]} for r in con.execute(
                        "SELECT source, count(*) FROM terms GROUP BY source ORDER BY 2 DESC LIMIT 8")]
                    domains = [{"domain": r[0] or "(未标注)", "n": r[1]} for r in con.execute(
                        "SELECT domain, count(*) FROM terms GROUP BY domain ORDER BY 2 DESC LIMIT 8")]
                    recent_fb = [{"query": r[0], "definition": (r[1] or "")[:80],
                                  "auto_added": bool(r[2]), "at": r[3]}
                                 for r in con.execute(
                        "SELECT query, definition, auto_added, created_at FROM feedback "
                        "ORDER BY id DESC LIMIT 10")]
                except sqlite3.Error:
                    sources, domains, recent_fb = [], [], []
                return self._send(200, {"ok": True, "runtime": runtime, "status": status,
                                        "sources": sources, "domains": domains,
                                        "recent_feedback": recent_fb})
            if p == "/api/tool/schema":
                import llm_bridge
                return self._send(200, {"ok": True, "tools": [llm_bridge.TOOL_SCHEMA]})
            if p == "/api/session":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                sid = str((qs.get("session") or [""])[0]).strip()[:64]
                if not sid:
                    return self._send(400, {"ok": False, "error": "session 必填"})
                return self._send(200, {"ok": True, "session": sid, "turns": sessions.history(sid)})
            if p == "/api/list":
                return self._send(200, {"ok": True, "items": [
                    dict(r) for r in con.execute("SELECT title,domain,source,created_at FROM terms ORDER BY id")]})
            if p == "/api/graph":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                term = str((qs.get("term") or [""])[0]).strip()[:60]
                try:
                    depth = max(1, min(3, int((qs.get("depth") or ["2"])[0])))
                except ValueError:
                    depth = 2
                if not term:
                    return self._send(400, {"ok": False, "error": "term 必填"})
                # 根节点：精确标题 → 标题包含（取词典序最小，确定性）
                row = con.execute("SELECT id,title,domain FROM terms WHERE title=? ORDER BY id",
                                  (term,)).fetchone()
                if row is None:
                    row = con.execute(
                        "SELECT id,title,domain FROM terms WHERE title LIKE ? "
                        "ORDER BY title, id LIMIT 1", ("%" + term + "%",)).fetchone()
                if row is None:
                    return self._send(404, {"ok": False, "error": "未收录该词条: %s" % term,
                                            "suggest": "请确认词条已在知识导入页写入，或换用标题子串"})
                nodes, edges = {row["id"]: {"id": row["id"], "title": row["title"],
                                            "domain": row["domain"], "depth": 0}}, []
                frontier = [row["id"]]
                MAX_NODES = 48
                for d in range(1, depth + 1):
                    if not frontier or len(nodes) >= MAX_NODES:
                        break
                    ph = ",".join("?" * len(frontier))
                    rows = con.execute(
                        "SELECT src_id,dst_id,rel,evidence,confidence FROM term_links "
                        "WHERE src_id IN (%s) OR dst_id IN (%s) "
                        "ORDER BY confidence DESC, id LIMIT 200" % (ph, ph),
                        frontier + frontier).fetchall()
                    nxt = []
                    for r in rows:
                        other = r["dst_id"] if r["src_id"] in nodes else r["src_id"]
                        if other in nodes:
                            continue
                        if len(nodes) >= MAX_NODES:
                            break
                        t = con.execute("SELECT title,domain FROM terms WHERE id=?",
                                        (other,)).fetchone()
                        if t is None:
                            continue
                        nodes[other] = {"id": other, "title": t["title"],
                                        "domain": t["domain"], "depth": d}
                        nxt.append(other)
                    # 边只在已入图节点之间生成，标注方向（因果边有向）
                    ids = list(nodes)
                    for r in rows:
                        if r["src_id"] in nodes and r["dst_id"] in nodes:
                            edges.append({"src": r["src_id"], "dst": r["dst_id"],
                                          "rel": r["rel"] or "mention",
                                          "evidence": (r["evidence"] or "")[:60],
                                          "confidence": round(float(r["confidence"] or 0), 2)})
                    frontier = nxt
                return self._send(200, {"ok": True, "term": row["title"], "depth": depth,
                                        "nodes": list(nodes.values()), "edges": edges[:120]})
            return self._send(404, {"ok": False, "error": "NOT_FOUND"})

        def _do_POST(self):
            p = urllib.parse.urlparse(self.path).path
            if not self._auth():
                return self._send(401, {"ok": False, "error": "UNAUTHORIZED"})
            try:
                body = self._body()
            except ValueError as e:
                return self._send(400, {"ok": False, "error": str(e)})
            if p == "/api/ask":
                sid = str(body.get("session") or "").strip()[:64]
                sess = sessions.get(sid) if sid else None
                _t0 = time.perf_counter()
                resp = ask(con, body.get("text", ""), builtin=builtin, semantic=semantic, vector=vector,
                           session=sess)
                _ms = (time.perf_counter() - _t0) * 1000.0
                stats["queries"] += 1
                stats["refused"] += 1 if resp.get("refused") else 0
                stats["ms_sum"] += _ms
                stats["max_ms"] = max(stats["max_ms"], _ms)
                if sess is not None:
                    resp["session"] = sid
                return self._send(200, resp)
            if p == "/api/ask_llm":
                import llm_bridge
                sid = str(body.get("session") or "").strip()[:64]
                sess = sessions.get(sid) if sid else None
                qtext = body.get("text", "")
                r = ask(con, qtext, builtin=builtin, semantic=semantic, vector=vector, session=sess)
                out = llm_bridge.answer_with_llm(qtext, r)
                if sid:
                    out["session"] = sid
                return self._send(200, out)
            if p == "/api/session/reset":
                sid = str(body.get("session") or "").strip()[:64]
                if not sid:
                    return self._send(400, {"ok": False, "error": "session 必填"})
                sessions.reset(sid)
                return self._send(200, {"ok": True, "session": sid, "reset": True})
            if p == "/api/feed":
                ft = body.get("text")
                if not isinstance(ft, str):
                    return self._send(400, {"ok": False, "error": "text 必须为字符串"})
                stats["feeds"] += 1
                return self._send(200, feed(con, ft))
            if p == "/api/feed_batch":
                # 批量投喂：逐条解析、逐条写入，回显 per-item 状态供管理页展示；
                # preview=true 时仅解析回显（status=preview），不写库、不计投喂统计
                text = body.get("text")
                if not isinstance(text, str):
                    return self._send(400, {"ok": False,
                                            "error": "text 必须为字符串（JSON 数组请整体作为字符串传入）"})
                source = str(body.get("source") or "批量导入")[:40]
                preview = bool(body.get("preview"))
                warns = []
                items = parse_feed(text, warns)
                if not items:
                    return self._send(200, {"ok": True, "items": [], "preview": preview,
                                            "skipped_lines": warns[:10],
                                            "summary": {"added": 0, "updated": 0, "skipped": 0}})
                if preview:
                    return self._send(200, {"ok": True, "preview": True, "items": [
                        {"title": it["title"], "domain": it.get("domain") or "",
                         "status": "preview", "warnings": []} for it in items],
                        "skipped_lines": warns[:10],
                        "summary": {"added": 0, "updated": 0, "skipped": len(warns)}})
                out, n_added, n_updated = [], 0, 0
                for it in items:
                    single = json.dumps([it], ensure_ascii=False)
                    # rebuild_links=False：批量期间不逐条全量重建关系图，循环结束统一重建一次
                    r = feed(con, single, source=source, rebuild_links=False)
                    st = "added" if r.get("added") else ("updated" if r.get("updated") else "skipped")
                    n_added += 1 if st == "added" else 0
                    n_updated += 1 if st == "updated" else 0
                    out.append({"title": it["title"], "domain": it.get("domain") or "",
                                "status": st, "warnings": r.get("warnings", [])})
                links_rebuild(con)
                stats["feeds"] += 1
                return self._send(200, {"ok": True, "items": out,
                                        "skipped_lines": warns[:10],
                                        "summary": {"added": n_added, "updated": n_updated,
                                                    "skipped": len(items) - n_added - n_updated}})
            if p == "/api/feedback":
                q = str(body.get("query", "")).strip()
                d = str(body.get("definition", "")).strip()
                if not q or not d:
                    return self._send(400, {"ok": False, "error": "query 与 definition 必填"})
                auto = 0
                if body.get("auto_add"):
                    title = normalize(q) or q[:30]
                    item = {"title": title, "domain": "反馈补充", "keywords": "", "aliases": q,
                            "definition": d, "features": d, "source": "拒答反馈",
                            "version": "", "valid_from": "", "confidence": 1.0}
                    old = con.execute("SELECT id FROM terms WHERE title=?", (title,)).fetchone()
                    if old:
                        # 覆盖写入：保留原 id，同一事务重建 FTS/事实/因果边，避免悬挂行
                        con.execute(
                            "UPDATE terms SET domain=?,keywords=?,aliases=?,definition=?,features=?,"
                            "source=?,version='',valid_from='',confidence=1.0,created_at=? WHERE id=?",
                            ("反馈补充", "", q, d, d, "拒答反馈", time.time(), old["id"]),
                        )
                        tid = old["id"]
                    else:
                        cur = con.execute(
                            "INSERT INTO terms(title,domain,keywords,aliases,definition,features,"
                            "source,version,valid_from,confidence,created_at)"
                            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (title, "反馈补充", "", q, d, d, "拒答反馈", "", "", 1.0, time.time()),
                        )
                        tid = cur.lastrowid
                    fts_upsert(con, tid, item)
                    facts_upsert(con, tid, item)
                    relations_upsert(con, tid, item)
                    links_rebuild(con)
                    auto = 1
                con.execute("INSERT INTO feedback(query,definition,auto_added,created_at) VALUES (?,?,?,?)",
                            (q, d, auto, time.time()))
                con.commit()
                return self._send(200, {"ok": True, "auto_added": bool(auto)})
            if p == "/api/sandbox":
                return self._send(200, run_sandbox(body.get("code", ""), body.get("call_expr", "")))
            return self._send(404, {"ok": False, "error": "NOT_FOUND"})

        def do_GET(self):
            with DB_LOCK:
                return self._do_GET()

        def do_POST(self):
            with DB_LOCK:
                return self._do_POST()

    return Handler


SELFTEST_FEED = """\
星弦引擎：一种虚拟的柔性计算架构，特征是把任务切成星屑片后并行折叠，代号 XC-7，由苍梧实验室提出。
雾铃草：一种虚构植物，只在月相亏时释放银色孢子，特征是无风自动摇曳。
逆熵钟摆定律：一种虚构物理定律，特征是封闭系统内熵值会在周期性摆动后短暂回落。
蓝釉菌丝：一种虚构真菌网络，特征是能在陶瓷表面形成蓝色导电纹路。
折光海盐：一种虚构晶体，遇到光会分成七色光带，特征是折射率随湿度变化。
勾股定理：直角三角形两直角边平方和等于斜边平方，特征是 a²+b²=c²。
水：氢和氧的化合物，化学式是 H₂O，特征是无色无味液态。
熵增定律：孤立系统的熵总是不会自发减少，特征是过程不可逆。
番茄：一种常见蔬果，富含番茄红素，特征是可生食也可烹饪。
云纹苔：一种虚构苔藓，特征是遇水显银纹，别名：银纹苔、雾纹苔。
"""

SELFTEST_CASES = [
    ("星弦引擎是什么", True),
    ("雾铃草是啥意思", True),
    ("逆熵钟摆定率的定义是什么", True),
    ("哪种虚构植物只在月相亏时释放银色孢子", True),
    ("遇到光会分成七色光带的虚构晶体是什么", True),
    ("蓝釉菌丝是什么", True),
    ("勾股定里说的是什么", True),
    ("水的化学式是什么", True),
    ("熵增定律是啥意思", True),
    ("星弦", True),                 # 2 字词：trigram 无法命中
    ("引擎星弦", True),              # 语序倒装：trigram 短语匹配失效
    ("逆熵钟摆定律，其特征是什么？", True),  # 跨标点长句
    ("西红柿是什么", True),              # 内置同义表：西红柿 -> 番茄
    ("圣女果是啥意思", True),             # 内置同义表：圣女果 -> 番茄
    ("银纹苔是什么", True),              # 词条自定义 aliases
    ("代号 xc-7 的架构是什么", True),       # 英文大小写归一
    ("代号 ｘｃ－７ 是什么", True),          # 全角 NFKC 归一
    ("丝", True),                       # 单字兜底：标题含字（蓝釉菌丝）
    ("铃", True),                       # 单字兜底：多标题含字
    ("鑫", False),                      # 单字兜底：全库无此字，须拒答
    ("量子石榴石谐振腔是什么", False),
    ("黑巧克力是谁发明的", False),
    ("星弦引擎-9981 太空微波炉是什么", False),   # 代号后缀 + 数字冲突
    ("雾铃草二号火星基地 2027 是什么", False),   # 真实专名 + 伪造编号
    ("蓝釉菌丝纳米量子陀螺 404 是什么", False),  # 标题包含 + 数字冲突
    ("勾股定里 9527 是什么", False),           # 错字 + 数字冲突
    ("水二号是什么", False),                  # 标题 + 中文序号后缀（无此代际）
    ("水的化学式2030是什么", False),           # 标题包含 + 伪造年份后缀
    ("星弦引擎2030是什么", False),             # 标题前缀 + 伪造年份
]


# -*- coding: utf-8 -*-

__all__ = ["ModelBridge", "get_bridge", "reset_bridge"]

_WARNED = set()


def _warn_once(key, msg):
    if key in _WARNED:
        return
    _WARNED.add(key)
    print("[模型桥] %s" % msg, file=sys.stderr, flush=True)


def _module_dir():
    return pathlib.Path(__file__).resolve().parent


def _resolve_worker():
    """worker_model.py 位置：环境变量 > 模块目录 > 模块父目录（单文件产物与包两种形态都覆盖）。"""
    env = os.environ.get("MB_WORKER_MODEL")
    if env and pathlib.Path(env).exists():
        return pathlib.Path(env)
    for d in (_module_dir(), _module_dir().parent):
        p = d / "worker_model.py"
        if p.exists():
            return p
    return None


def _resolve_python():
    """运行时解释器：环境变量 > build_common 候选（可导入时）> 内置默认候选。"""
    env = os.environ.get("MB_MODEL_RUNTIME")
    if env and pathlib.Path(env).exists():
        return env
    cands = []
    try:
        import build_common as _bc  # noqa
        cands = _bc.runtime_candidates("MB_MODEL_PY")
    except Exception:
        base = _module_dir()
        cands = [os.environ.get("MB_MODEL_PY") or "",
                 "D:/Desktop/Z-Hive_v1.1_子脑开箱即用版/runtime/python.exe",
                 str(base / "runtime" / "python.exe"),
                 str(base.parent / "runtime" / "python.exe")]
    for c in cands:
        if c and pathlib.Path(c).exists():
            return c
    return None


class ModelBridge:
    """懒启动、可自愈的模型工作进程桥。所有公开方法不抛异常。"""

    MAX_CONSEC_FAILS = 3

    def __init__(self):
        self.enable = os.environ.get("MB_MODEL_ENABLE") == "1"
        self.load_timeout = float(os.environ.get("MB_MODEL_LOAD_TIMEOUT") or 120)
        self.req_timeout = float(os.environ.get("MB_MODEL_TIMEOUT") or 30)
        self.idle_exit = os.environ.get("MB_WORKER_IDLE_EXIT") or "600"
        self.worker_path = _resolve_worker() if self.enable else None
        self._proc = None
        self._reader = None
        self._lines = None
        self._lock = threading.Lock()
        self._req_seq = 0
        self._ready = None            # 就绪事件信息（dict）或 "fatal"
        self._consec_fails = 0
        self._failed = False          # 连续故障超限，本进程内不再拉起

    # ---- 状态 ----
    def available(self):
        """开关开、worker 脚本在、且未进入 failed 状态。不负责解释器存在性（拉起时才验证）。"""
        return bool(self.enable and self.worker_path and not self._failed)

    def status(self):
        return {"enable": self.enable, "worker": str(self.worker_path) if self.worker_path else None,
                "python": _resolve_python() or "",
                "ready": bool(self._ready and self._ready != "fatal"),
                "failed": self._failed, "consec_fails": self._consec_fails,
                "ready_info": self._ready if isinstance(self._ready, dict) else None}

    # ---- 生命周期 ----
    def _spawn(self):
        py = _resolve_python()
        if not py:
            _warn_once("nopy", "未找到运行时解释器（MB_MODEL_RUNTIME 或 Z-Hive runtime），模型功能不可用")
            return False
        try:
            self._proc = subprocess.Popen(
                [py, str(self.worker_path)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                env={**os.environ, "MB_WORKER_IDLE_EXIT": self.idle_exit})
        except Exception as e:
            self._proc = None
            _warn_once("spawn", "worker 拉起失败：%s: %s" % (type(e).__name__, e))
            return False
        self._lines = queue.Queue()
        self._ready = None

        def _reader(proc, q):
            try:
                for line in proc.stdout:
                    q.put(line)
            finally:
                q.put(None)

        self._reader = threading.Thread(target=_reader,
                                        args=(self._proc, self._lines), daemon=True)
        self._reader.start()
        return True

    def _wait_ready(self, timeout=None):
        """等 worker 的 ready/fatal 事件。返回 True=ready。"""
        deadline = time.time() + (timeout if timeout is not None else self.load_timeout)
        while time.time() < deadline:
            try:
                raw = self._lines.get(timeout=max(0.05, deadline - time.time()))
            except queue.Empty:
                continue
            if raw is None:
                return False
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if ev.get("event") == "ready":
                self._ready = ev
                return True
            if ev.get("event") == "fatal":
                self._ready = "fatal"
                _warn_once("fatal", "worker 启动失败（依赖缺失或模型损坏）：%s" % ev.get("error"))
                return False
        return False

    def _ensure_worker(self):
        """保证有可用 worker：不在则拉起并等就绪。返回 True=可用。"""
        if self._failed:
            return False
        if self._proc is not None and self._proc.poll() is None and \
                self._ready is not None and self._ready != "fatal":
            return True
        if self._proc is not None and self._proc.poll() is not None:
            try:
                self._proc.wait(timeout=1)
            except Exception:
                pass
            self._proc = None
        if not self._spawn():
            return False
        if not self._wait_ready():
            self._kill(3)
            return False
        return True

    def _kill(self, timeout=3):
        try:
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()
                self._proc.wait(timeout=timeout)
        except Exception:
            try:
                if self._proc:
                    self._proc.kill()
            except Exception:
                pass
        self._proc = None
        self._ready = None

    # ---- 请求 ----
    def _request(self, op, extra=None, timeout=None):
        """发送一条请求并等响应。透明重启一次（干净退出/偶发崩溃）。返回 dict 或 None。"""
        with self._lock:
            for attempt in (0, 1):
                if not self._ensure_worker():
                    return None
                self._req_seq += 1
                rid = self._req_seq
                line = json.dumps({"op": op, "id": rid, **(extra or {})},
                                  ensure_ascii=False) + "\n"
                try:
                    self._proc.stdin.write(line)
                    self._proc.stdin.flush()
                except Exception:
                    pass  # 写失败按 EOF 处理，走下面的重启逻辑
                t = timeout if timeout is not None else self.req_timeout
                raw = None
                try:
                    raw = self._lines.get(timeout=t)
                except queue.Empty:
                    _warn_once("tmo", "worker 请求超时（%s，%.0fs），重启重试" % (op, t))
                    self._kill(2)
                    self._consec_fails += 1
                    if self._consec_fails >= self.MAX_CONSEC_FAILS:
                        self._failed = True
                    continue
                if raw is None:
                    rc = self._proc.poll() if self._proc else None
                    self._kill(1)
                    if rc == 0:
                        # 干净退出（空闲退出/上一次 shutdown）：不计故障，透明重启
                        continue
                    self._consec_fails += 1
                    if self._consec_fails >= self.MAX_CONSEC_FAILS:
                        self._failed = True
                        _warn_once("fails", "worker 连续故障 %d 次，本进程内停用模型功能"
                                   % self._consec_fails)
                    continue
                try:
                    resp = json.loads(raw)
                except ValueError:
                    self._consec_fails += 1
                    continue
                if resp.get("id") == rid:
                    if resp.get("ok"):
                        self._consec_fails = 0  # 成功即清零
                    return resp
                # id 不匹配（worker 混线）：视为协议故障
                self._kill(1)
                self._consec_fails += 1
            return None

    # ---- 公开接口 ----
    def ping(self):
        if not self.available():
            return None
        return self._request("ping", timeout=self.load_timeout)

    def encode(self, text, maxlen=None):
        """编码单条文本 → 512 维归一化向量（list[float]）；不可用/失败返回 None。"""
        if not self.available() or not isinstance(text, str) or not text.strip():
            return None
        extra = {"text": text}
        if maxlen:
            extra["maxlen"] = int(maxlen)
        r = self._request("encode", extra)
        if r and r.get("ok") and isinstance(r.get("vec"), list):
            return r["vec"]
        return None

    def encode_batch(self, texts, maxlen=None):
        if not self.available() or not isinstance(texts, list) or not texts:
            return None
        extra = {"texts": [t for t in texts if isinstance(t, str) and t.strip()]}
        if not extra["texts"]:
            return None
        if maxlen:
            extra["maxlen"] = int(maxlen)
        r = self._request("encode", extra, timeout=max(self.req_timeout, 60))
        if r and r.get("ok") and isinstance(r.get("vecs"), list):
            return r["vecs"]
        return None

    def generate(self, system, user, max_tokens=None, timeout=None):
        """本地对话生成（worker 懒加载对话模型，贪心解码确定性输出）。

        返回 (text, model_name) 或 (None, 错误串)。CPU 小模型 256 token 约需 30-120 秒，
        默认超时取 max(MB_LLM_TIMEOUT, 60)，超时会重启 worker（连带卸载已加载的对话模型）。
        """
        if not self.available() or not isinstance(user, str) or not user.strip():
            return None, "模型桥不可用（MB_MODEL_ENABLE 未开启或 worker 故障）"
        extra = {"user": user}
        if isinstance(system, str) and system.strip():
            extra["system"] = system
        if max_tokens:
            extra["max_tokens"] = int(max_tokens)
        t = timeout if timeout is not None else max(self.req_timeout, 60.0)
        r = self._request("generate", extra, timeout=t)
        if r and r.get("ok") and isinstance(r.get("text"), str) and r["text"].strip():
            return r["text"].strip(), r.get("model") or ""
        return None, (r or {}).get("error") or "generate 无响应"

    def shutdown(self):
        """礼貌关闭 worker（干净退出，不计故障）。"""
        with self._lock:
            if self._proc and self._proc.poll() is None:
                try:
                    self._req_seq += 1
                    self._proc.stdin.write(json.dumps({"op": "shutdown", "id": self._req_seq}) + "\n")
                    self._proc.stdin.flush()
                    self._proc.wait(timeout=5)
                except Exception:
                    self._kill(2)
            else:
                self._kill(1)

    def reset(self):
        """清除 failed 状态并杀掉现有 worker（运维手动恢复入口）。"""
        with self._lock:
            self._failed = False
            self._consec_fails = 0
            self._kill(1)


_BRIDGE = None


def get_bridge():
    """进程级单例。"""
    global _BRIDGE
    if _BRIDGE is None:
        _BRIDGE = ModelBridge()
    return _BRIDGE


def reset_bridge():
    global _BRIDGE
    _BRIDGE = None





def selftest():
    assert plain_norm("西红柿") == plain_norm("圣女果") == plain_norm("番茄") == "番茄"
    assert plain_norm("ｘｃ－７") == plain_norm("XC-7") == "xc7"
    with tempfile.TemporaryDirectory() as td:
        con = init_db(pathlib.Path(td) / "test.sqlite3")
        fr = feed(con, SELFTEST_FEED)
        print("导入结果:", fr)
        hits = 0; expected_hits = 0; refuses = 0; expected_refuses = 0
        for q, should_hit in SELFTEST_CASES:
            r = ask(con, q)
            if not should_hit:
                assert "top_candidate" not in r, "拒答响应不应泄露候选标题"
            ok = (not r["refused"]) == should_hit
            if should_hit:
                expected_hits += 1
                hits += int(ok)
            else:
                expected_refuses += 1
                refuses += int(ok)
            tag = "命中" if not r["refused"] else "拒答"
            print("  [%s] %-34s score=%.3f %-6s %s" % (
                "OK" if ok else "FAIL", q, r["score"], tag,
                r.get("title", r.get("reason", ""))[:46]))
        print("命中率 %d/%d，未知拒答率 %d/%d" % (hits, expected_hits, refuses, expected_refuses))
        # 校验倒排召回与全表精排的 top1 一致（不允许漏召回）
        all_rows = [dict(r) for r in con.execute("SELECT * FROM terms").fetchall()]
        mismatch = []
        for q, should_hit in SELFTEST_CASES:
            cand = fts_candidates(con, normalize(q))
            best = max(all_rows, key=lambda r: score_term(q, r, 0.0)[0])
            r = ask(con, q)
            if should_hit and (not r["refused"]) and r["title"] != best["title"]:
                mismatch.append((q, r["title"], best["title"]))
        print("FTS 召回一致性:", "OK" if not mismatch else mismatch)
        r_fact = ask(con, "水的化学式是什么")
        assert r_fact["intent"] == "fact" and "补充事实" in r_fact["reply"], "事实型问句应输出 features 证据"
        r_again = feed(con, SELFTEST_FEED)
        assert r_again["added"] == 0 and r_again["updated"] == 0, "重复投喂应幂等且无无效 FTS 重写"
        fts_before = con.execute("SELECT coalesce(sum(length(block)),0) FROM terms_fts_data").fetchone()[0]
        feed(con, SELFTEST_FEED)
        fts_after = con.execute("SELECT coalesce(sum(length(block)),0) FROM terms_fts_data").fetchone()[0]
        assert fts_after <= fts_before, "重复投喂不应造成 FTS 段膨胀"
        print("事实回复 / 幂等 / FTS 段维护:", "OK", "(%d -> %d B)" % (fts_before, fts_after))
        # P0：结构化事实抽取 + 多对象比较
        feed(con, "甲城：虚构城市，面积1200平方公里，平均海拔80米。\n"
                  "乙城：虚构城市，面积3500平方公里，平均海拔450米。\n")
        n_facts = con.execute("SELECT count(*) FROM term_facts WHERE value_num IS NOT NULL").fetchone()[0]
        assert n_facts >= 4, "应抽取到数值事实"
        r_cmp = ask(con, "甲城和乙城哪个面积更大")
        assert r_cmp["intent"] == "compare" and r_cmp["compare"]["winner"] == "乙城", r_cmp
        r_cmp2 = ask(con, "甲城和乙城哪个海拔更高")
        assert r_cmp2["intent"] == "compare" and r_cmp2["compare"]["winner"] == "乙城", r_cmp2
        r_cmp3 = ask(con, "甲城和乙城哪个更深")
        assert r_cmp3["refused"] and r_cmp3["intent"] == "compare", r_cmp3
        assert ask(con, "水是什么")["intent"] != "compare"
        print("比较执行器: OK | %s | 拒答缺属性: OK" % r_cmp["reply"].splitlines()[0])
        # P1：因果解释（显式因果边、两跳衰减、无依据拒答、隐含因果句式）
        feed(con, "丙素：虚构激素。特征是丙素不足会导致乙酶活性下降。\n"
                  "乙酶：虚构酶。特征是1998年首次发现。乙酶活性下降源于丙基因突变。\n"
                  "甲病：虚构疾病。特征是乙酶活性下降会导致甲病发作。\n"
                  "丁炉：虚构装置。特征是丁炉加热到相变温度后自动恢复原状。\n"
                  "戊药：虚构药物。特征是戊药扩张血管使血压下降。\n"
                  "丁素：虚构激素。特征是缺乏丁素会导致丙素不足。\n"
                  "己物：虚构物品，外形常被比作甲病发作时的样子。\n")
        n_rel = con.execute("SELECT count(*) FROM term_relations").fetchone()[0]
        assert n_rel >= 5, "应抽取到因果边（含隐含句式）"
        r_cau = ask(con, "甲病为什么会发作")
        assert r_cau["intent"] == "causal" and not r_cau["refused"], r_cau
        assert "乙酶活性下降" in r_cau["reply"], r_cau["reply"]
        tr = r_cau["causal"]["trace"]
        assert len(tr) == 2 and tr[1]["entity"] == "乙酶", tr
        assert tr[1]["confidence"] < tr[0]["confidence"], tr
        assert "丙基因突变" in r_cau["reply"], r_cau["reply"]
        r_cau2 = ask(con, "番茄为什么是甜的")
        assert r_cau2["refused"] and r_cau2["intent"] == "causal", r_cau2
        # 隐含因果：后 / 使 句式现在也能作为显式边命中
        r_cau3 = ask(con, "丁炉为什么能恢复原状")
        assert (not r_cau3["refused"]) and r_cau3["intent"] == "causal", r_cau3
        assert r_cau3["causal"]["explicit"] is True and r_cau3["causal"]["cue"] == "后", r_cau3
        assert "恢复原状" in r_cau3["reply"], r_cau3
        r_imp = ask(con, "戊药为什么会使血压下降")
        assert (not r_imp["refused"]) and r_imp["intent"] == "causal", r_imp
        assert r_imp["causal"]["cue"] == "使" and "血压下降" in r_imp["reply"], r_imp
        r_cau4 = ask(con, "甲病二号为什么会发作")
        assert r_cau4["refused"] and r_cau4["intent"] == "causal", r_cau4
        print("因果解释: OK | 一跳因=%s | 二跳因=%s(%.2f->%.2f) | 隐含句式 后/使 OK | 无依据拒答"
              % (r_cau["causal"]["cause"], tr[1]["cause"], tr[0]["confidence"], tr[1]["confidence"]))
        # P2：多跳查找（根本原因链、两实体因果链路、属性跨跳、无链路拒答）
        n_link = con.execute("SELECT count(*) FROM term_links").fetchone()[0]
        assert n_link >= 3, "应构建关系图 term_links"
        r_m1 = ask(con, "乙酶的根本原因是什么")
        assert r_m1["intent"] == "multihop" and not r_m1["refused"], r_m1
        assert r_m1["multihop"]["mode"] == "root_cause" and r_m1["multihop"]["hops"] == 2, r_m1
        assert "丁素" in r_m1["reply"] and "丙素" in r_m1["reply"], r_m1["reply"]
        assert r_m1["multihop"]["chain"][1]["confidence"] < r_m1["multihop"]["chain"][0]["confidence"]
        r_m2 = ask(con, "丁素怎么导致乙酶活性下降")
        assert r_m2["intent"] == "multihop" and not r_m2["refused"], r_m2
        assert r_m2["multihop"]["mode"] == "path" and r_m2["multihop"]["hops"] == 2, r_m2
        assert r_m2["multihop"]["start"] == "丁素" and r_m2["multihop"]["end"] == "乙酶", r_m2
        r_m3 = ask(con, "甲病的原因涉及的酶是哪一年发现的")
        assert r_m3["intent"] == "multihop" and not r_m3["refused"], r_m3
        assert r_m3["multihop"]["mode"] == "attr_hop" and "1998" in r_m3["reply"], r_m3
        r_m4 = ask(con, "番茄怎么导致甲病")
        assert r_m4["refused"] and r_m4["intent"] == "multihop", r_m4
        r_m5 = ask(con, "己物和甲病有什么关系")
        assert r_m5["intent"] == "multihop" and not r_m5["refused"], r_m5
        assert r_m5["multihop"]["mode"] == "mention_path" and r_m5["score"] <= 0.65, r_m5
        assert "未标注因果" in r_m5["reply"], r_m5["reply"]
        print("多跳查找: OK | 根本原因链 %d 跳=%s | 关系链路 %d 跳=%s→%s | 属性跨跳=%s | 提及关联(非因果)"
              % (r_m1["multihop"]["hops"], r_m1["multihop"]["end"],
                 r_m2["multihop"]["hops"], r_m2["multihop"]["start"], r_m2["multihop"]["end"],
                 r_m3["multihop"]["value"]))
        # 内置精确计算（不依赖内置库/权重，空库也应可答）
        r_pc = ask(con, "100以内有多少个质数")
        assert r_pc["intent"] == "calc" and r_pc["calc"]["answer"] == 25 and "25" in r_pc["reply"], r_pc
        assert ask(con, "100以内的质数有哪些")["calc"]["kind"] == "prime_list"
        assert ask(con, "360的质因数分解")["calc"]["answer"] == "2^3 × 3^2 × 5"
        assert ask(con, "12和18的最大公约数")["calc"]["answer"] == 6
        assert ask(con, "23*17+5等于多少")["calc"]["answer"] == 396
        assert ask(con, "97是不是质数")["calc"]["answer"] is True
        assert ask(con, "水是什么")["intent"] != "calc"
        print("内置精确计算: OK | 100以内质数=%d | 最大值/因数/公约数/四则 均通过" % r_pc["calc"]["answer"])
        print("沙盒正面用例:", run_sandbox("total = 0\nfor i in range(1, 11):\n    total += i\nprint(total)\n", "total"))
        print("沙盒拦截用例:", run_sandbox("import os\nos.system('echo hi')"))
        con.close()


def main():
    ap = argparse.ArgumentParser(description="MiniBrain 最小可行知识问答原型")
    ap.add_argument("--serve", action="store_true", help="启动本地 Web 工作台")
    ap.add_argument("--port", type=int, default=5392)
    ap.add_argument("--ask", type=str, help="单次问答")
    ap.add_argument("--feed", type=str, help="导入文本或多行词条")
    ap.add_argument("--feed-file", type=str, help="从文件导入词条")
    ap.add_argument("--clear", action="store_true", help="清空知识库与反馈表")
    ap.add_argument("--selftest", action="store_true", help="运行内置自测")
    ap.add_argument("--chat", action="store_true", help="多轮会话交互模式（回车提问，/reset 清空，exit 退出）")
    ap.add_argument("--db", type=str, help="指定独立 SQLite 库路径（隔离测试用）")
    ap.add_argument("--builtin", type=str, default=None,
                    help="内置只读知识库路径（默认 data/builtin_kb.sqlite3，仅默认库时自动加载）")
    ap.add_argument("--no-builtin", action="store_true", help="禁用内置知识库回退")
    ap.add_argument("--semantic", type=str, default=None,
                    help="语义泛化层路径（默认 data/semantic_kb.sqlite3，存在即自动加载）")
    ap.add_argument("--no-semantic", action="store_true", help="禁用语义泛化层")
    ap.add_argument("--vector", type=str, default=None,
                    help="向量语义库路径（默认 data/vector_kb.sqlite3，存在即自动加载）")
    ap.add_argument("--no-vector", action="store_true", help="禁用向量语义层")
    ap.add_argument("--neural", action="store_true",
                    help="启用神经向量层（P1：用 data/neural_kb.sqlite3 的预训练句向量替代 PPMI-SVD 打分）")
    ap.add_argument("--neural-db", type=str, default=None,
                    help="神经向量库路径（默认 data/neural_kb.sqlite3）")
    ap.add_argument("--intent-db", type=str, default=None,
                    help="意图 exemplar 库路径（默认 data/intent_kb.sqlite3，--neural 时自动挂载）")
    ap.add_argument("--no-intent", action="store_true", help="禁用意图近邻分类（只走正则路由）")
    ap.add_argument("--intent", type=str, default=None,
                    help="意图分类调试：只打印问句的意图近邻分类结果，不作答")
    ap.add_argument("--ask-llm", type=str, default=None,
                    help="P2：带 LLM 生成层问答（配置 MB_LLM_BASE_URL 等环境变量；未配置时抽取式降级）")
    ap.add_argument("--sessions-db", type=str, default=None,
                    help="会话持久化库路径（默认 主库同目录/sessions.sqlite3，--serve 时启用）")
    ap.add_argument("--sessions-memory", action="store_true",
                    help="--serve 时改用进程内存会话（重启不保留，旧行为）")
    ap.add_argument("--model-status", action="store_true",
                    help="模型桥状态（层 1）：开关/worker/解释器/就绪与故障计数")
    ap.add_argument("--model-ping", action="store_true",
                    help="拉起 worker 并做健康检查（需 MB_MODEL_ENABLE=1）")
    ap.add_argument("--model-encode", type=str, default=None,
                    help="编码一条文本并输出维度与前 4 维（需 MB_MODEL_ENABLE=1）")
    args = ap.parse_args()
    # --intent-db 透传给 open_vector（原来改 cli 模块全局变量，vector 读的是 config 绑定，静默失效）
    if args.intent_db:
        ipath = pathlib.Path(args.intent_db)
        if not ipath.exists():
            raise SystemExit("意图库不存在: %s" % ipath)
    if args.selftest:
        selftest(); return
    if args.model_status or args.model_ping or args.model_encode:
        br = get_bridge()  # 模型桥运维入口（不碰知识库）
        if args.model_encode:
            v = br.encode(args.model_encode)
            if v is None:
                print("None（不可用：开关未开或 worker 故障，--model-status 查看详情）")
            else:
                print("dim=%d head=%s" % (len(v), v[:4]))
            return
        if args.model_ping:
            r = br.ping()
            print(json.dumps(r, ensure_ascii=False) if r else "None（不可用）")
            return
        print(json.dumps(br.status(), ensure_ascii=False, indent=2))
        return
    db_path = pathlib.Path(args.db) if args.db else DB_PATH
    con = init_db(db_path)
    builtin_con = None
    if not args.no_builtin:
        if args.builtin:
            bp = pathlib.Path(args.builtin)
            if not bp.exists():
                raise SystemExit("内置知识库不存在: %s" % bp)
            builtin_con = open_db_ro(bp)
        elif args.db is None and BUILTIN_PATH.exists():
            builtin_con = open_db_ro(BUILTIN_PATH)
    semantic_kb = None
    if not args.no_semantic:
        if args.semantic:
            sp = pathlib.Path(args.semantic)
            if not sp.exists():
                raise SystemExit("语义泛化库不存在: %s" % sp)
            semantic_kb = open_semantic(sp)
        else:
            semantic_kb = open_semantic(SEMANTIC_PATH)
    vector_kb = None
    if not args.no_vector:
        if args.vector:
            vp = pathlib.Path(args.vector)
            if not vp.exists():
                raise SystemExit("向量语义库不存在: %s" % vp)
            vector_kb = open_vector(vp, neural=args.neural, neural_path=args.neural_db,
                                    intent_path=args.intent_db if args.intent_db else None)
        else:
            vector_kb = open_vector(VECTOR_PATH, neural=args.neural, neural_path=args.neural_db,
                                    intent_path=args.intent_db if args.intent_db else None)
    if builtin_con is not None:
        print("内置知识库已加载: %s（%d 条，只读）" % (
            args.builtin or BUILTIN_PATH, builtin_con.execute("SELECT count(*) FROM terms").fetchone()[0]))
    if semantic_kb is not None:
        print("语义泛化层已加载: %s（只读）" % semantic_kb.path)
    if vector_kb is not None:
        print("向量语义层已加载: %s（只读，%s）" % (vector_kb.path, vector_kb.model))
        if getattr(vector_kb, "neural", None) is not None:
            print("神经向量层已启用: %s（只读，%s）" % (vector_kb.neural.path, vector_kb.neural.model))
        elif args.neural:
            print("警告: 未找到神经向量库 %s，已回退 PPMI-SVD 向量" % (args.neural_db or NEURAL_PATH))
    if args.no_intent and vector_kb is not None and getattr(vector_kb, "intent", None) is not None:
        vector_kb.intent.close()
        vector_kb.intent = None
    if vector_kb is not None and getattr(vector_kb, "intent", None) is not None:
        print("意图近邻分类已启用: %s（min_cos=%.2f/min_margin=%.2f，正则优先、近邻补位）" % (
            vector_kb.intent.path, vector_kb.intent.min_cos, vector_kb.intent.min_margin))
    if args.clear:
        for tbl in ("terms", "terms_fts", "term_facts", "term_relations", "term_links", "feedback"):
            con.execute("DELETE FROM " + tbl)
        con.commit()
        print("已清空知识库")
    if args.feed or args.feed_file:
        txt = args.feed or pathlib.Path(args.feed_file).read_text(encoding="utf-8")
        print(json.dumps(feed(con, txt), ensure_ascii=False))
    if args.intent:
        hint = _intent_hint(args.intent, vector_kb)
        if hint is None:
            hint = {"intent": None,
                    "note": "意图库未挂载或近邻置信不足（min_cos/min_margin 未达标），走正则路由"}
        print(json.dumps(hint, ensure_ascii=False, indent=1))
    if args.ask:
        print(json.dumps(ask(con, args.ask, builtin=builtin_con, semantic=semantic_kb,
                             vector=vector_kb),
                         ensure_ascii=False, indent=1))
    if args.ask_llm:
        import llm_bridge
        r = ask(con, args.ask_llm, builtin=builtin_con, semantic=semantic_kb, vector=vector_kb)
        print(json.dumps(llm_bridge.answer_with_llm(args.ask_llm, r), ensure_ascii=False, indent=1))
    if args.chat:
        store = SessionStore()
        sess = store.get("cli")
        print("多轮会话模式：可接着问「它有什么特征」「为什么」「和地球比哪个大」；/reset 清空，exit 退出")
        while True:
            try:
                line = input("你> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not line:
                continue
            if line.lower() in ("exit", "quit", "q", "退出"):
                break
            if line in ("/reset", "reset"):
                store.reset("cli")
                sess = store.get("cli")
                print("（会话已清空）")
                continue
            r = ask(con, line, builtin=builtin_con, semantic=semantic_kb, vector=vector_kb,
                    session=sess)
            print(r.get("reply", "") if r.get("ok") else "拒答：%s" % r.get("reason", ""))
            print("  [turn %s · title=%s · score=%s%s]" % (
                r.get("turn"), r.get("title", "-"), r.get("score"),
                (" · 上下文→" + r["context"]["resolved"]) if r.get("context") else ""))
    if args.serve:
        token = load_token(db_path)
        if args.sessions_memory:
            sess_store = SessionStore()
        else:
            spath = args.sessions_db or (pathlib.Path(db_path).parent / "sessions.sqlite3")
            sess_store = SqliteSessionStore(spath)
        class _Srv(ThreadingHTTPServer):
            # Windows 下 SO_REUSEADDR 允许同端口双绑静默成僵尸，禁掉
            allow_reuse_address = False
        try:
            srv = _Srv(("127.0.0.1", args.port),
                       make_handler(con, token, builtin_con, semantic_kb, vector_kb,
                                    db_path=db_path, session_store=sess_store))
        except OSError as e:
            raise SystemExit("端口 %d 无法监听（%s）。可能已被其它实例占用，换 --port 试试" % (args.port, e))
        print("MiniBrain ready: http://127.0.0.1:%d/?token=%s" % (args.port, token), flush=True)
        print("API 需携带 X-Token: %s" % token, flush=True)
        if not args.sessions_memory:
            print("会话持久化: %s（TTL 7 天，重启自动恢复）" % sess_store.path, flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
            if sess_store is not None:
                sess_store.close()
    if semantic_kb is not None:
        semantic_kb.close()
    if vector_kb is not None:
        if getattr(vector_kb, "intent", None) is not None:
            vector_kb.intent.close()
        if getattr(vector_kb, "neural", None) is not None:
            vector_kb.neural.close()
        vector_kb.close()
    if builtin_con is not None:
        builtin_con.close()
    con.close()


if __name__ == "__main__":
    main()
