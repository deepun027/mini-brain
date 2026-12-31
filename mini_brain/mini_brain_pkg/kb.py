"""库与写入：bigram/FTS5 索引、schema、事实抽取、因果链路、投喂。"""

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
from .config import ATOMIC_SUFFIX, CAUSAL_SEED_PATH, FEATURE_HINT
from .guard import _field
from .normalize import _parse_valid_date, plain_norm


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


