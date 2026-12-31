"""多轮会话：上下文改写与内存/SQLite 持久化后端。"""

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
from .config import DATA, PUNCT
from .normalize import normalize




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


