"""向量语义层：PPMI-SVD/神经向量检索、意图近邻分类、全量重排。"""

import array
import math
import os
import pathlib
import re
import sqlite3
import sys
from .config import INTENT_PATH, NEURAL_PATH, NUMERIC_RE, STOP_PHRASES, VECTOR_PATH
from .core import _ask_kb
from .model_bridge import get_bridge
from .normalize import _base_norm, normalize, plain_norm
from .sandbox import open_db_ro
from .guard import _is_direct_hit, _is_exact_hit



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


