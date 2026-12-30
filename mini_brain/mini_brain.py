"""MiniBrain: 零第三方依赖的最小可行知识问答原型。

架构（对照 Z-Hive v1.1 实测后的最小可行方案）：
  1. 预切中文字符 bigram + FTS5 unicode61 倒排召回（NFKC/大小写、同音、同义归一同步入索引）
  2. 结构化词条表 terms(title, domain, keywords, aliases, definition, features, source)
  3. 置信度阈值 + 证据约束生成：低于阈值直接拒答，不泄露候选、不编造定义、不输出联想噪声
  4. AST 白名单 Python 沙盒（禁用 Import/Attribute/While/递归，步数上限）
  5. 本地随机 token 鉴权 + 127.0.0.1 绑定 + 拒答反馈写入闭环

运行：
  python mini_brain.py --selftest
  python mini_brain.py --serve --port 5392
  python mini_brain.py --ask "雾铃草是啥意思"
  python mini_brain.py --feed "雾铃草：一种虚构植物，只在月相亏时释放银色孢子。"
"""

import argparse
import ast
import builtins
import difflib
import hmac
import html as html_lib
import io
import json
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

BASE = pathlib.Path(__file__).resolve().parent
DATA = BASE / "data"
DB_PATH = DATA / "mini_brain.sqlite3"
TOKEN_PATH = DATA / "token.txt"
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
    "是什么", "是啥", "咋回事", "怎么回事", "的定义是什么", "的定义是", "的定义",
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
FACT_CUE = re.compile(
    r"(多少|几|什么材料|什么合金|什么型号|分子式|化学式|什么时候|哪一年|哪天|采用什么"
    r"|用的是什么|深度|高度|速度|精度|航程|重量|功率|寿命|为什么|如何|怎么"
    r"|哪个|哪些|分别|原料|成分|吨|米|克|公里|纳秒|比特)"
)
ATOMIC_SUFFIX = "·事实"
OPTIMIZE_EVERY = 32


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
        # 中文短别名只认精确相等或几乎占满问句，避免「祝融」「九章」被长问句吸走
        return len(k) / max(len(qn), 1) >= 0.7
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


def bigrams(s):
    if not s:
        return set()
    return {s[i:i + 2] for i in range(len(s) - 1)} or {s}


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
    """)
    # 旧库迁移：补 aliases 列，并从 trigram external-content 表平滑迁移到预切 bigram 独立表
    cols = {r["name"] for r in con.execute("PRAGMA table_info(terms)")}
    new_alias_col = "aliases" not in cols
    if new_alias_col:
        con.execute("ALTER TABLE terms ADD COLUMN aliases TEXT NOT NULL DEFAULT ''")
    for col, ddl in (("version", "TEXT NOT NULL DEFAULT ''"),
                     ("valid_from", "TEXT NOT NULL DEFAULT ''"),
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
    con.commit()
    return con


def parse_feed(text):
    """把粘贴文本解析为词条列表，支持 JSON 数组或「标题：定义」多行。"""
    raw = str(text or "").strip()
    if not raw:
        return []
    if raw.startswith("["):
        try:
            arr = json.loads(raw)
            out = []
            for item in arr:
                if isinstance(item, dict) and item.get("title") and item.get("definition"):
                    out.append({
                        "title": str(item["title"]).strip(),
                        "domain": str(item.get("domain") or "自定义资料").strip(),
                        "keywords": str(item.get("keywords") or "").strip(),
                        "aliases": ", ".join(item["aliases"]) if isinstance(item.get("aliases"), list)
                                   else str(item.get("aliases") or "").strip(),
                        "definition": str(item["definition"]).strip(),
                        "features": str(item.get("features") or "").strip(),
                        "source": str(item.get("source") or "用户导入").strip(),
                        "version": str(item.get("version") or "").strip(),
                        "valid_from": str(item.get("valid_from") or "").strip(),
                        "confidence": float(item.get("confidence") or 1.0),
                    })
            return out
        except json.JSONDecodeError:
            pass
    out = []
    for line in raw.splitlines():
        line = line.strip().lstrip("-*• ").strip()
        if not line:
            continue
        m = re.match(r"^([^:：|]{1,60})\s*[:：|]\s*(.+)$", line)
        if not m:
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
        out.append({"title": title, "domain": "自定义资料", "keywords": keywords,
                    "aliases": aliases, "definition": definition,
                    "features": features, "source": "用户导入",
                    "version": "", "valid_from": "", "confidence": 1.0})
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
            "confidence": float(item.get("confidence") or 1.0),
        })
    return out


def fts_maintain(con):
    """合并 FTS5 倒排段，避免重复投喂造成索引体积膨胀。"""
    con.execute("INSERT INTO terms_fts(terms_fts) VALUES('optimize')")
    con.commit()


def feed(con, text, source="用户导入", atomic=False):
    items = parse_feed(text)
    if atomic:
        expanded = []
        for it in items:
            expanded.append(it)
            expanded.extend(_atomic_entries(it))
        items = expanded
    added = 0
    updated = 0
    now = time.time()
    warnings = []
    for it in items:
        it["source"] = source
        ver = str(it.get("version") or "")
        valid_from = str(it.get("valid_from") or "")
        conf = float(it.get("confidence") or 1.0)
        try:
            cur = con.execute(
                "INSERT INTO terms(title,domain,keywords,aliases,definition,features,source,"
                "version,valid_from,confidence,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (it["title"], it["domain"], it["keywords"], it["aliases"], it["definition"],
                 it["features"], it["source"], ver, valid_from, conf, now),
            )
            fts_upsert(con, cur.lastrowid, it)
            added += 1
        except sqlite3.IntegrityError:
            old = con.execute("SELECT * FROM terms WHERE title=?", (it["title"],)).fetchone()
            same = all(str(_field(old, k) or "") == str(v or "") for k, v in (
                ("domain", it["domain"]), ("keywords", it["keywords"]),
                ("aliases", it["aliases"]), ("definition", it["definition"]),
                ("features", it["features"]), ("source", it["source"]),
                ("version", ver), ("valid_from", valid_from), ("confidence", conf)))
            if same:
                continue  # 内容未变：跳过 UPDATE 与 FTS 重写，严格物理幂等
            con.execute(
                "UPDATE terms SET definition=?,keywords=?,aliases=?,features=?,source=?,"
                "version=?,valid_from=?,confidence=?,created_at=? WHERE title=?",
                (it["definition"], it["keywords"], it["aliases"], it["features"],
                 it["source"], ver, valid_from, conf, now, it["title"]),
            )
            fts_upsert(con, old["id"], it)
            updated += 1
        if ATOMIC_SUFFIX not in it["title"]:
            short = [a for a in (it["aliases"] or "").replace("、", ",").split(",")
                     if 1 <= len(a.strip()) <= 2 and not a.strip().isascii()]
            if short:
                warnings.append("词条「%s」含短别名 %s，易与同名实体混淆，建议仅用于精确指代"
                                % (it["title"], "/".join(a.strip() for a in short)))
    con.commit()
    # 纯重放更新后合并 FTS 段，保证逻辑与物理双幂等
    if updated and added == 0:
        fts_maintain(con)
    return {"ok": True, "added": added, "updated": updated,
            "total": con.execute("SELECT count(*) FROM terms").fetchone()[0],
            "warnings": warnings[:10]}


def score_term(q, row, bm25_bonus=0.0):
    qn = normalize(q)
    t = plain_norm(row["title"])
    kws = [plain_norm(k) for k in (row["keywords"] or "").replace("、", ",").split(",") if k.strip()]
    als = [plain_norm(k) for k in (_field(row, "aliases") or "").replace("、", ",").split(",") if k.strip()]
    body = plain_norm((row["features"] or "") + " " + (row["definition"] or ""))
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
    if qt and len(qn) >= 4:
        ov_count = len(qt & fb)
        overlap = ov_count / len(qt)
        # 长问句仅靠 1 个 bigram 重叠不足以构成特征证据（如「九章算术」只共享「九章」）
        if overlap >= 0.25 and (ov_count >= 2 or len(qt) < 3):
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


def ask(con, query, threshold=ACCEPT_SCORE):
    t0 = time.perf_counter()
    q = str(query or "").strip()
    if not con.execute("SELECT 1 FROM terms LIMIT 1").fetchone():
        return {"ok": False, "refused": True, "score": 0.0,
                "reason": "知识库为空，未收录该概念，不编造定义",
                "suggest": "用 --feed 或「知识导入」添加：概念：定义", "elapsed_ms": 0.0}
    qn = normalize(q)
    if len(qn) == 1:
        # 单字兜底：只从标题 / 关键词 / 别名含该字的词条中取候选，不用长定义做证据
        fts_scores = {}
        rows = []
        for r in con.execute("SELECT * FROM terms").fetchall():
            d = dict(r)
            kws = [plain_norm(k) for k in (d["keywords"] or "").replace("、", ",").split(",") if k.strip()]
            als = [plain_norm(k) for k in (_field(d, "aliases") or "").replace("、", ",").split(",") if k.strip()]
            if qn in plain_norm(d["title"]) or qn in kws or qn in als:
                rows.append(d)
        if not rows:
            return {"ok": False, "refused": True, "score": 0.0,
                    "reason": "未收录该概念，不编造定义，也不输出无关联想",
                    "suggest": "告诉我准确意思，我马上记住（点下方「补充这条知识」）",
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
    else:
        fts_scores = fts_candidates(con, qn)
        if fts_scores:
            ids = list(fts_scores)
            marks = ",".join("?" for _ in ids)
            rows = [dict(r) for r in con.execute(
                "SELECT * FROM terms WHERE id IN (%s)" % marks, ids)]
        else:
            rows = [dict(r) for r in con.execute("SELECT * FROM terms").fetchall()]
    scored = []
    for r in rows:
        s, reasons = score_term(q, r, fts_scores.get(r["id"], 0.0))
        scored.append((s, reasons, r))
    scored.sort(key=lambda x: -x[0])
    top_s, top_reasons, top = scored[0]
    elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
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
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in ALLOWED_CALLS:
                return False, "禁止函数调用（仅白名单内建函数）"
            if node.func.id == "range":
                for a in node.args:
                    if isinstance(a, ast.Constant) and isinstance(a.value, int) and abs(a.value) > 10000:
                        return False, "range 上限超过 10000"
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            if isinstance(node.right, ast.Constant) and isinstance(node.right.value, (int, float)):
                if abs(node.right.value) > 100:
                    return False, "指数过大"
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
main{max-width:920px;margin:32px auto;padding:0 20px}h1{font-size:20px;font-weight:500;margin:0 0 4px}
.sub{color:#8b98ad;font-size:12px;margin-bottom:20px}
.card{background:#161b26;border:1px solid #283143;border-radius:10px;padding:16px;margin-bottom:16px}
h2{font-size:15px;font-weight:500;margin:0 0 10px}textarea,input{width:100%;background:#0f1219;color:#e6edf7;border:1px solid #334056;border-radius:6px;padding:9px;font:13px/1.5 inherit}
textarea{min-height:92px;resize:vertical}button{background:#2563eb;color:#fff;border:0;border-radius:6px;padding:8px 16px;cursor:pointer;font-size:13px}
button.alt{background:#334056}button:hover{opacity:.9}.row{display:flex;gap:8px;margin-top:10px;align-items:center}
.tag{display:inline-block;padding:1px 7px;border-radius:4px;background:#1e3a5f;color:#93c5fd;font-size:11px;margin-right:6px}
.out{background:#0f1219;border:1px solid #283143;border-radius:6px;padding:12px;margin-top:12px;white-space:pre-wrap;font-size:13px}
.muted{color:#8b98ad;font-size:12px}.err{color:#fca5a5}.ok{color:#86efac}
</style></head><body><main>
<h1>MiniBrain · 最小可行知识问答原型</h1>
<div class="sub">预切中文 bigram + FTS5 倒排召回 / 同音·同义·别名·单字兜底 · 置信度拒答 · AST 白名单沙盒 · 本地 token 鉴权 · 零第三方依赖</div>
<div class="card"><h2>1. 问答与证据</h2>
<input id="q" placeholder="试试：雾铃草是啥意思 / 逆熵钟摆定率的定义是什么 / 量子石榴石谐振腔是什么">
<div class="row"><button id="askBtn">提问</button><span class="muted" id="qstat"></span></div>
<div id="qout"></div></div>
<div class="card"><h2>2. 知识导入（训练 = 写入词条，不训练权重）</h2>
<textarea id="feed" placeholder="每行一条：概念：定义&#10;例如：星弦引擎：一种虚拟的柔性计算架构，特征是把任务切成星屑片后并行折叠，代号 XC-7，别名：星弦核，由苍梧实验室提出。"></textarea>
<div class="row"><button id="feedBtn">导入</button><span class="muted" id="fstat"></span></div>
<div id="fout"></div></div>
<div class="card"><h2>3. Python AST 白名单沙盒</h2>
<textarea id="code" style="min-height:66px">total = 0
for i in range(1, 11):
    total += i
print("sum =", total)
</textarea>
<div class="row"><input id="expr" placeholder="call_expr（可选，例如 total）" style="width:240px"><button id="runBtn" class="alt">运行</button></div>
<div id="sout"></div></div>
<div class="card"><h2>4. 拒答反馈闭环</h2>
<input id="fbq" placeholder="未命中的问题"><div class="row"></div>
<textarea id="fbd" placeholder="补充的准确定义" style="min-height:56px"></textarea>
<div class="row"><button id="fbBtn" class="alt">记录并入库</button><span class="muted" id="fbstat"></span></div>
<div id="fbout"></div></div>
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
document.getElementById('askBtn').onclick = async () => {
  const t0 = performance.now();
  const d = await api('/api/ask', {text: document.getElementById('q').value});
  document.getElementById('qstat').textContent = d.refused ? '已拒答 · '+d.score : '命中 · 置信度 '+d.score+' · '+(Math.round(performance.now()-t0))+'ms';
  show(document.getElementById('qout'), d, d.refused?'err':'ok');
};
document.getElementById('feedBtn').onclick = async () => {
  const d = await api('/api/feed', {text: document.getElementById('feed').value});
  document.getElementById('fstat').textContent = '新增 '+d.added+' 条，当前 '+d.total+' 条';
  show(document.getElementById('fout'), d, 'ok');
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
</script></body></html>"""


def make_handler(con, token):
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
            try:
                return json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                return {}

        def _do_GET(self):
            p = urllib.parse.urlparse(self.path).path
            if p == "/":
                page = PAGE.replace("__TOKEN__", json.dumps(token))
                return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            if not self._auth():
                return self._send(401, {"ok": False, "error": "UNAUTHORIZED"})
            if p == "/api/status":
                n_terms = con.execute("SELECT count(*) FROM terms").fetchone()[0]
                n_fb = con.execute("SELECT count(*) FROM feedback").fetchone()[0]
                return self._send(200, {"ok": True, "terms": n_terms, "feedback": n_fb,
                                        "threshold": ACCEPT_SCORE, "bind": "127.0.0.1"})
            if p == "/api/list":
                return self._send(200, {"ok": True, "items": [
                    dict(r) for r in con.execute("SELECT title,domain,source,created_at FROM terms ORDER BY id")]})
            return self._send(404, {"ok": False, "error": "NOT_FOUND"})

        def _do_POST(self):
            p = urllib.parse.urlparse(self.path).path
            if not self._auth():
                return self._send(401, {"ok": False, "error": "UNAUTHORIZED"})
            body = self._body()
            if p == "/api/ask":
                return self._send(200, ask(con, body.get("text", "")))
            if p == "/api/feed":
                return self._send(200, feed(con, body.get("text", "")))
            if p == "/api/feedback":
                q = str(body.get("query", "")).strip()
                d = str(body.get("definition", "")).strip()
                if not q or not d:
                    return self._send(400, {"ok": False, "error": "query 与 definition 必填"})
                auto = 0
                if body.get("auto_add"):
                    title = normalize(q) or q[:30]
                    con.execute("DELETE FROM terms WHERE title=?", (title,))
                    cur = con.execute(
                        "INSERT INTO terms(title,domain,keywords,aliases,definition,features,source,created_at)"
                        " VALUES (?,?,?,?,?,?,?,?)",
                        (title, "反馈补充", "", q, d, d, "拒答反馈", time.time()),
                    )
                    fts_upsert(con, cur.lastrowid, {"title": title, "keywords": "", "aliases": q,
                                                   "definition": d, "features": d})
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
    ap.add_argument("--db", type=str, help="指定独立 SQLite 库路径（隔离测试用）")
    args = ap.parse_args()
    if args.selftest:
        selftest(); return
    db_path = pathlib.Path(args.db) if args.db else DB_PATH
    con = init_db(db_path)
    if args.clear:
        con.execute("DELETE FROM terms"); con.execute("DELETE FROM terms_fts")
        con.execute("DELETE FROM feedback"); con.commit()
        print("已清空知识库")
    if args.feed or args.feed_file:
        txt = args.feed or pathlib.Path(args.feed_file).read_text(encoding="utf-8")
        print(json.dumps(feed(con, txt), ensure_ascii=False))
    if args.ask:
        print(json.dumps(ask(con, args.ask), ensure_ascii=False, indent=1))
    if args.serve:
        token = load_token(db_path)
        srv = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(con, token))
        print("MiniBrain ready: http://127.0.0.1:%d/?token=%s" % (args.port, token), flush=True)
        print("API 需携带 X-Token: %s" % token, flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
    con.close()


if __name__ == "__main__":
    main()
