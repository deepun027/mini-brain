# -*- coding: utf-8 -*-
"""构建向量语义库 data/vector_kb.sqlite3（离线构建，运行期只用标准库查表/点积）。

做什么：
  1. 汇总三个本地知识库（词典库 / 内置库 / 主库）的「标题 + 定义」作为语料；
  2. 用 FMM 前向最大匹配（词典 = 标题 + 同义词词林 + 迭代收敛后的词表）切词，
     去掉疑问/虚词停用词，迭代到运行期词表与构建期一致；
  3. 文档共现 PPMI 矩阵做截断 SVD（scipy，k=96）得到词向量，SIF 加权（标题 ×1.8）
     池化得到每个词条的文档向量，L2 归一化后 int8 量化存库；
  4. 同义词词林（可选，data/cache/cilin.txt）生成 `nbr` 表，供运行期对 OOV 查询词
     做有限（同义级 ≥0.72、至多 3 个）同义扩展。

运行要求：构建期需要 numpy + scipy（优先直接跑；系统 Python 没有时自动切换到
Z-Hive 运行时的 python.exe，可用环境变量 MB_VEC_PY 指定）。运行期 mini_brain.py
仍然零第三方依赖：只读查询 vocab/docs/doc_terms/nbr 并做纯 Python 点积。

用法：
  python build_vector_kb.py [--out data/vector_kb.sqlite3] [--dim 96]
                            [--cilin data/cache/cilin.txt] [--no-cilin]
"""
import argparse
import collections
import math
import os
import pathlib
import sqlite3
import sys
import time

BASE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402

DATA = BASE / "data"
DEFAULT_OUT = DATA / "vector_kb.sqlite3"
DEFAULT_CILIN = DATA / "cache" / "cilin.txt"
RUNTIME_CANDIDATES = [
    os.environ.get("MB_VEC_PY") or "",
    "D:/Desktop/Z-Hive_v1.1_子脑开箱即用版/runtime/python.exe",
    str(BASE / "runtime" / "python.exe"),
]
LIBS = [
    ("lexicon", DATA / "zh_lexicon.sqlite3"),
    ("builtin", DATA / "builtin_kb.sqlite3"),
    ("main", DATA / "mini_brain.sqlite3"),
]
DEFAULT_DIM = 96
MAX_TOKENS_PER_DOC = 32
TITLE_TOKEN_WEIGHT = 1.8
SIF_A = 0.001
NBR_MIN_SIM = 0.72
NBR_MAX_PER_WORD = 6


def _ensure_numpy():
    try:
        import numpy  # noqa: F401
        import scipy  # noqa: F401
        return
    except Exception:
        pass
    if os.environ.get("MB_VEC_REEXEC") == "1":
        raise SystemExit("构建向量库需要 numpy/scipy：请用装有 numpy+scipy 的 Python 运行"
                         "（或设置环境变量 MB_VEC_PY 指向该解释器）。运行期不需要它们。")
    if os.environ.get("MB_VEC_PY") and not any(pathlib.Path(c).exists() for c in RUNTIME_CANDIDATES if c):
        print("[警告] MB_VEC_PY 指向的解释器不存在，已回退候选列表（请确认路径）", flush=True)
    for cand in RUNTIME_CANDIDATES:
        if cand and pathlib.Path(cand).exists():
            os.environ["MB_VEC_REEXEC"] = "1"
            os.execv(cand, [cand, str(pathlib.Path(__file__).resolve())] + sys.argv[1:])
    raise SystemExit("未找到可用的 numpy/scipy 构建环境：请安装，或用环境变量 MB_VEC_PY 指定解释器。")


# 与运行期完全一致的切词/停用词规则（mini_brain.py 里 _vec_tokenize 同款）
VEC_STOP = set(mb.STOP_PHRASES) | set("""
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
VEC_STOP_CHARS = set("的了是在有和与及或而就也都把被让使对从到向于之其这那哪每各些我你他她它们"
                     "吗呢吧啊呀哦嗯么什啥咋怎谁很更将会以为所着过又再还只才已并等个种该此"
                     "上中下里内外前后时能可要给用来去做到进成如不行呈现")


def _base_norm(text):
    return mb._base_norm(text)


def _build_trie(words):
    """只把多字词放入匹配 trie：单字不参与最长匹配，只在未登录连续段里按 bigram/单字兜底产生，
    避免词典库里的单字词条（下/用/来/高/成…）把「最高」「使用」「含量」切碎。"""
    trie = {}
    for w in words:
        if len(w) < 2:
            continue
        node = trie
        for ch in w:
            node = node.setdefault(ch, {})
        node[""] = w
    return trie


def _tokenize(text, trie, max_len=8):
    """FMM 前向最大匹配（仅多字词）；未登录连续段去掉首尾虚词字后按 bigram 展开，过滤停用词。"""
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
            # 虚词字直接当分隔符，避免 bigram 跨过「的/在/了」产生「的细」「接的」这类噪声 token
            if ch in VEC_STOP_CHARS:
                flush()
            else:
                run.append(ch)
            i += 1
    flush()
    return [x for x in out if x and x not in VEC_STOP and x not in VEC_STOP_CHARS]


def load_cilin(path):
    entries = collections.defaultdict(list)
    p = pathlib.Path(path)
    if not p.exists():
        return entries
    for line in p.read_bytes().decode("gb18030", errors="replace").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        code = parts[0]
        c7 = code[:7]
        mk = code[7] if len(code) > 7 else "="
        for w in parts[1:]:
            if 2 <= len(w) <= 8 and all("\u4e00" <= c <= "\u9fff" for c in w):
                entries[w].append((c7, mk))
    return entries


def load_docs():
    docs = []
    for lib, path in LIBS:
        if not path.exists():
            continue
        con = sqlite3.connect("file:" + path.as_posix() + "?mode=ro", uri=True)
        for title, definition in con.execute("SELECT title, definition FROM terms"):
            t = str(title or "").strip()
            d = str(definition or "").strip()
            if not t or len(d) < 4 or len(t) > 12:
                continue
            if not any("\u4e00" <= c <= "\u9fff" for c in t):
                continue
            docs.append((lib, t, mb.normalize(t) or _base_norm(t), d[:200]))
        con.close()
    return docs


def tokenize_docs(docs, words):
    trie = _build_trie(words)
    out = []
    for lib, t, nt, text in docs:
        tw = {}
        for x in _tokenize(t, trie):
            tw[x] = TITLE_TOKEN_WEIGHT
        for x in _tokenize(text, trie):
            if x not in tw:
                tw[x] = 1.0
        # 限制每篇 token 数：标题 + 定义前部，控制 PPMI 配对规模
        if len(tw) > MAX_TOKENS_PER_DOC:
            keys = list(tw.keys())[:MAX_TOKENS_PER_DOC]
            tw = {k: tw[k] for k in keys}
        out.append(tw)
    return out


def fit_vocab(docs, seed_words, min_df=2):
    words = set(seed_words)
    seen = set()
    toks_docs, df = [], collections.Counter()
    for _it in range(6):
        toks_docs = tokenize_docs(docs, words)
        df = collections.Counter()
        for tw in toks_docs:
            df.update(tw.keys())
        new_words = {w for w, c in df.items() if c >= min_df and 1 <= len(w) <= 8}
        key = frozenset(new_words)
        if new_words == words or key in seen:
            words = new_words
            break
        seen.add(key)
        words = new_words
    return words, df, toks_docs


def build_ppmi_svd(vocab, df, toks_docs, n_docs, dim):
    import numpy as np
    from scipy.sparse import coo_matrix
    from scipy.sparse.linalg import svds

    term2id = {w: i for i, w in enumerate(vocab)}
    V = len(vocab)
    pair = {}
    total = 0
    for tw in toks_docs:
        ids = [term2id[x] for x in tw if x in term2id]
        k = len(ids)
        if k < 2:
            continue
        total += k * (k - 1) // 2
        for ii in range(k):
            a = ids[ii]
            for jj in range(ii + 1, k):
                b = ids[jj]
                if a == b:
                    continue
                key = a * V + b if a < b else b * V + a
                pair[key] = pair.get(key, 0) + 1
    if not pair:
        raise SystemExit("语料为空或切词后没有共现对，无法训练词向量")
    keys = np.fromiter(pair.keys(), dtype=np.int64, count=len(pair))
    counts = np.fromiter(pair.values(), dtype=np.float64, count=len(pair))
    a_idx = keys // V
    b_idx = keys % V
    df_arr = np.array([df[w] for w in vocab], dtype=np.float64)
    df_arr[df_arr <= 0] = 1.0
    pmi = np.log((counts * (n_docs * n_docs)) / (float(total) * df_arr[a_idx] * df_arr[b_idx]))
    mask = pmi > 0
    rows = np.concatenate([a_idx[mask], b_idx[mask]])
    cols = np.concatenate([b_idx[mask], a_idx[mask]])
    data = np.concatenate([pmi[mask], pmi[mask]]).astype("float32")
    M = coo_matrix((data, (rows, cols)), shape=(V, V)).tocsr()
    k = max(2, min(dim, V - 2))
    U, S, _Vt = svds(M, k=k, tol=1e-3)
    order = np.argsort(-S)
    S = S[order]
    U = U[:, order]
    W = (U * np.sqrt(np.maximum(S, 0.0))).astype("float64")
    # 行归一化 → 去均值（all-but-the-top 简易版）
    W /= (np.linalg.norm(W, axis=1, keepdims=True) + 1e-12)
    W = W - W.mean(axis=0, keepdims=True)
    W /= (np.linalg.norm(W, axis=1, keepdims=True) + 1e-12)
    return term2id, W


def _pack_vec(vec):
    import numpy as np
    v = np.asarray(vec, dtype="float64")
    nrm = float(np.linalg.norm(v))
    if nrm > 1e-12:
        v = v / nrm
    q = np.rint(v * 127.0).clip(-127, 127).astype("int8")
    return q.tobytes()


def build(out_path=DEFAULT_OUT, dim=DEFAULT_DIM, cilin_path=DEFAULT_CILIN, use_cilin=True):
    import numpy as np
    t0 = time.perf_counter()
    docs = load_docs()
    if not docs:
        raise SystemExit("没有可用语料（三个知识库都不存在或为空）")
    entries = load_cilin(cilin_path) if use_cilin else {}
    seed = {}
    for _lib, t, _nt, _text in docs:
        if 2 <= len(t) <= 10 and all("\u4e00" <= c <= "\u9fff" for c in t):
            seed[t] = 1
    for w in entries:
        if 2 <= len(w) <= 6:
            seed[w] = 1
    words, df, toks_docs = fit_vocab(docs, seed)
    vocab = sorted(words, key=lambda w: (-df[w], w))
    term2id, W = build_ppmi_svd(vocab, df, toks_docs, len(docs), dim)
    V, D = W.shape
    # 词表之外的低频 token（df==1）：只参与精确命中/覆盖率/候选召回，不参与 SVD 向量
    # （如「画圆」只在一篇定义里出现，却是把「用来画圆的工具」指向圆规的关键实词）
    rare = sorted(w for w, c in df.items() if w not in term2id and 1 <= len(w) <= 8 and c >= 1)
    full_vocab = vocab + rare
    full_id = {w: i for i, w in enumerate(full_vocab)}
    print("语料 %d 篇 / 词表 %d(含低频 %d) / 维度 %d / 训练 %.1fs" % (
        len(docs), len(full_vocab), len(rare), D, time.perf_counter() - t0))

    # 文档向量：SIF 加权池化（标题 token ×TITLE_TOKEN_WEIGHT）
    sif = np.array([SIF_A / (SIF_A + df[w] / float(len(docs))) for w in vocab], dtype="float64")
    idf_arr = np.array([math.log((len(docs) + 1) / (df[w] + 1.0)) + 0.5 for w in full_vocab], dtype="float64")

    out = pathlib.Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.sqlite3")
    if tmp.exists():
        tmp.unlink()
    con = sqlite3.connect(str(tmp))
    con.execute("PRAGMA journal_mode=OFF")
    con.execute("PRAGMA synchronous=OFF")
    con.execute("CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT)")
    con.execute("CREATE TABLE vocab(id INTEGER PRIMARY KEY, term TEXT UNIQUE, df INTEGER, idf REAL, vec BLOB)")
    con.execute("CREATE TABLE docs(id INTEGER PRIMARY KEY, lib TEXT, title TEXT, norm TEXT, vec BLOB)")
    con.execute("CREATE TABLE doc_terms(tid INTEGER, doc INTEGER, PRIMARY KEY(tid, doc)) WITHOUT ROWID")
    con.execute("CREATE TABLE nbr(term TEXT, nbr TEXT, sim REAL, PRIMARY KEY(term, nbr)) WITHOUT ROWID")
    vrows = []
    for i, w in enumerate(full_vocab):
        if i < V:
            vrows.append((i, w, int(df[w]), float(idf_arr[i]), _pack_vec(W[i])))
        else:
            vrows.append((i, w, int(df[w]), float(idf_arr[i]), None))
    con.executemany("INSERT INTO vocab(id,term,df,idf,vec) VALUES (?,?,?,?,?)", vrows)

    doc_rows = []
    dt_rows = []
    doc_id = 0
    kept = 0
    for (lib, t, nt, _text), tw in zip(docs, toks_docs):
        ids, ws, all_ids = [], [], []
        for x, base_w in tw.items():
            fid = full_id.get(x)
            if fid is None:
                continue
            all_ids.append(fid)
            j = term2id.get(x)
            if j is None:
                continue
            ids.append(j)
            ws.append(base_w * float(sif[j]))
        if not all_ids:
            continue
        if not ids:
            # 整篇只有低频 token：给一个零向量占位（无可比余弦），仅靠覆盖率/精确命中参与
            pack = bytes(D)
        else:
            v = (W[ids] * np.array(ws, dtype="float64")[:, None]).sum(axis=0)
            nrm = float(np.linalg.norm(v))
            if nrm < 1e-9:
                pack = bytes(D)
            else:
                pack = _pack_vec(v)
        doc_rows.append((doc_id, lib, t, nt, pack))
        for j in all_ids:
            dt_rows.append((j, doc_id))
        doc_id += 1
        kept += 1
    con.executemany("INSERT INTO docs(id,lib,title,norm,vec) VALUES (?,?,?,?,?)", doc_rows)
    con.executemany("INSERT INTO doc_terms(tid,doc) VALUES (?,?)", dt_rows)
    print("文档向量 %d 条 / doc_terms %d 行 / %.1fs" % (
        kept, len(dt_rows), time.perf_counter() - t0))

    nbr_rows = 0
    if use_cilin and entries:
        nbr_rows = _build_nbr(con, entries, term2id, df)
        print("同义扩展 nbr %d 行" % nbr_rows)
    con.executemany("INSERT INTO meta(k,v) VALUES (?,?)", [
        ("version", "1"), ("dim", str(D)), ("vocab", str(len(full_vocab))), ("embed_vocab", str(V)), ("rare_vocab", str(len(rare))), ("docs", str(kept)),
        ("doc_terms", str(len(dt_rows))), ("nbr", str(nbr_rows)),
        ("built_at", time.strftime("%Y-%m-%d %H:%M:%S")),
        ("model", "PPMI-SVD k=%d / SIF / title_w=%.1f / int8" % (D, TITLE_TOKEN_WEIGHT)),
        ("tokenizer", "FMM+bigram fallback, base_norm"),
    ])
    con.commit()
    con.execute("VACUUM")
    con.close()
    if out.exists():
        out.unlink()
    tmp.replace(out)
    print("完成：%s（%.2f MB，总耗时 %.1fs）" % (
        out, out.stat().st_size / 1048576.0, time.perf_counter() - t0))


def _build_nbr(con, entries, term2id, df):
    """同义词词林 → 查询侧 OOV 同义扩展：同码同级优先，仅保留同义/同类（≥0.72），每词至多 6 个。"""
    g7 = collections.defaultdict(set)
    g5 = collections.defaultdict(set)
    marks = {}
    for w, codes in entries.items():
        for c7, mk in codes:
            g7[c7].add(w)
            g5[c7[:5]].add(w)
            marks[(w, c7)] = mk
    rows = []
    for w, codes in entries.items():
        best = {}
        for c7, mk in codes:
            for p in g7.get(c7, ()):
                if p == w:
                    continue
                em = marks.get((p, c7), "=")
                s = 0.95 if (mk == "=" and em == "=") else (0.85 if mk != "@" and em != "@" else 0.72)
                if s > best.get(p, 0.0):
                    best[p] = s
            for p in g5.get(c7[:5], ()):
                if p != w and 0.72 > best.get(p, 0.0):
                    best[p] = 0.72
        peers = [(p, s) for p, s in best.items() if s >= NBR_MIN_SIM and p in term2id]
        if not peers:
            continue
        peers.sort(key=lambda kv: (-kv[1], df.get(kv[0], 0)))
        for p, s in peers[:NBR_MAX_PER_WORD]:
            rows.append((w, p, round(s, 3)))
    con.executemany("INSERT OR IGNORE INTO nbr(term,nbr,sim) VALUES (?,?,?)", rows)
    return len(rows)


def main():
    ap = argparse.ArgumentParser(description="构建 MiniBrain 向量语义库")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--dim", type=int, default=DEFAULT_DIM)
    ap.add_argument("--cilin", default=str(DEFAULT_CILIN))
    ap.add_argument("--no-cilin", action="store_true")
    args = ap.parse_args()
    _ensure_numpy()
    build(args.out, args.dim, args.cilin, use_cilin=not args.no_cilin)


if __name__ == "__main__":
    main()
