#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线构建神经向量层 data/neural_kb.sqlite3（P1：把 PPMI-SVD 统计向量换成预训练神经句向量）。

- 构建期：需要 torch + transformers + numpy（优先用本地 Z-Hive 运行时，可用环境变量 MB_NEURAL_PY 指定），
  首次会从 HF 镜像下载 BAAI/bge-small-zh-v1.5（缓存到 data/cache/hf，已 gitignore）。
- 运行期：mini_brain.py 只用标准库查表 + 整数点积，不需要 torch/transformers。
- 产物：
    docs(id, lib, title, vec BLOB int8, scale REAL, thash TEXT)  # 篇句向量（thash=正文 md5，供增量）
    vocab(id, term, df, idf, vec BLOB int8, scale REAL)  # 词条向量（供查询词查表池化）
    meta(k, v)
"""
import argparse
import hashlib
import os
import pathlib
import sqlite3
import sys
import time

BASE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
DATA = BASE / "data"
DEFAULT_OUT = DATA / "neural_kb.sqlite3"
VECTOR_DB = DATA / "vector_kb.sqlite3"
HF_CACHE = DATA / "cache" / "hf"
DEFAULT_MODEL = "BAAI/bge-small-zh-v1.5"
RUNTIME_CANDIDATES = [
    os.environ.get("MB_NEURAL_PY") or "",
    "D:/Desktop/Z-Hive_v1.1_子脑开箱即用版/runtime/python.exe",
    str(BASE / "runtime" / "python.exe"),
]


def _ensure_runtime():
    try:
        import numpy  # noqa: F401
        import torch  # noqa: F401
        import transformers  # noqa: F401
        return
    except Exception:
        pass
    if os.environ.get("MB_NEURAL_REEXEC") == "1":
        raise SystemExit("构建神经向量库需要 numpy/torch/transformers：请用装好这些的 Python 运行"
                         "（或设置环境变量 MB_NEURAL_PY 指向该解释器）。运行期不需要它们。")
    if os.environ.get("MB_NEURAL_PY") and not any(pathlib.Path(c).exists() for c in RUNTIME_CANDIDATES if c):
        print("[警告] MB_NEURAL_PY 指向的解释器不存在，已回退候选列表（请确认路径）", flush=True)
    for cand in RUNTIME_CANDIDATES:
        if cand and pathlib.Path(cand).exists():
            os.environ["MB_NEURAL_REEXEC"] = "1"
            os.execv(cand, [cand, str(pathlib.Path(__file__).resolve())] + sys.argv[1:])
    raise SystemExit("未找到可用的 torch/transformers 构建环境：请安装，或用 MB_NEURAL_PY 指定解释器。")


def _setup_hf_env():
    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    HF_CACHE.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(HF_CACHE))
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")


def _load_model(name):
    from transformers import AutoModel, AutoTokenizer
    local_only = os.environ.get("MB_NEURAL_LOCAL_ONLY") == "1"
    if not local_only:
        # 缓存已存在时直接用本地文件，避免每次去 hub 查元数据触发限流
        d = HF_CACHE / "hub" / ("models--" + name.replace("/", "--"))
        if (d / "snapshots").exists() and any((d / "snapshots").iterdir()):
            local_only = True
    kw = {"local_files_only": True} if local_only else {}
    tok = AutoTokenizer.from_pretrained(name, **kw)
    model = AutoModel.from_pretrained(name, **kw)
    model.eval()
    return tok, model


def _encode(tok, model, texts, maxlen, batch):
    import numpy as np
    import torch
    out = []
    for i in range(0, len(texts), batch):
        chunk = texts[i:i + batch]
        b = tok(chunk, padding=True, truncation=True, max_length=maxlen, return_tensors="pt")
        with torch.no_grad():
            o = model(**b).last_hidden_state[:, 0]
        v = torch.nn.functional.normalize(o, dim=-1).float().numpy().astype("float32")
        out.append(v)
    return np.vstack(out)


def _quantize(v):
    """归一化向量 → int8 + 每行 scale（对称量化，保留约 1/127 相对精度）。"""
    import numpy as np
    m = float(np.max(np.abs(v))) if len(v) else 0.0
    if m <= 1e-9:
        return bytes(len(v)), 0.0
    s = m / 127.0
    q = np.rint(v / s).clip(-127, 127).astype(np.int8)
    return q.tobytes(), s


def _md5(s):
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def build(out_path=DEFAULT_OUT, model_name=DEFAULT_MODEL, limit=0, force=False, incremental=False):
    _setup_hf_env()
    _ensure_runtime()
    import build_vector_kb as bv

    out_path = pathlib.Path(out_path)
    if out_path.exists() and not force and not incremental:
        raise SystemExit("已存在 %s，如需重建请加 --force 或 --incremental" % out_path)
    t0 = time.perf_counter()
    docs = bv.load_docs()
    if not docs:
        raise SystemExit("没有可用语料（三个知识库都不存在或为空）")
    if limit and limit < len(docs):
        docs = docs[:limit]
    if not pathlib.Path(VECTOR_DB).exists():
        raise SystemExit("缺少 %s，请先运行 build_vector_kb.py（词表与 idf 从向量库读取）" % VECTOR_DB)
    con_v = sqlite3.connect("file:" + VECTOR_DB.as_posix() + "?mode=ro", uri=True)
    vocab = con_v.execute("SELECT id, term, df, idf FROM vocab ORDER BY id").fetchall()
    con_v.close()
    if not vocab:
        raise SystemExit("vector_kb.sqlite3 的 vocab 为空")

    # 增量模式：旧库缺 thash 列时自动退回全量（重建一次建立基线，之后可增量）
    inc = False
    old_docs = {}   # (lib, title) -> (vec, scale, thash)   跨库同名标题各自独立（title 键会互相覆盖导致误重编码）
    old_vocab = {}  # term -> (vec, scale)
    if incremental and out_path.exists():
        con_old = sqlite3.connect("file:" + out_path.as_posix() + "?mode=ro", uri=True)
        cols = [r[1] for r in con_old.execute("PRAGMA table_info(docs)")]
        old_meta = dict(con_old.execute("SELECT k, v FROM meta").fetchall()) if cols else {}
        if "thash" in cols and old_meta.get("model", "") in ("", model_name):
            # 仅当旧库与本次同模型（或旧库无 model 记录）才允许沿用：换模型必须全量，否则异模型向量混插
            inc = True
            for lib, title, vec, scale, th in con_old.execute(
                    "SELECT lib, title, vec, scale, thash FROM docs"):
                old_docs[(lib, title)] = (vec, scale, th)
            for term, vec, scale in con_old.execute("SELECT term, vec, scale FROM vocab"):
                old_vocab[term] = (vec, scale)
        con_old.close()
        if not inc:
            print("旧库缺 thash 列或 model 已变更，本次执行全量重建（此后可 --incremental）", flush=True)
    inc_kept = inc_new = inc_dropped = inc_new_terms = 0

    print("语料 %d 篇 / 词条 %d / 模型 %s，加载模型…" % (len(docs), len(vocab), model_name), flush=True)

    tok, model = _load_model(model_name)
    dim = int(getattr(model.config, "hidden_size", 0) or 0)
    if dim <= 0:
        dim = int(model(**tok(["测试"], return_tensors="pt")).last_hidden_state.shape[-1])
    print("模型加载完成 dim=%d，用时 %.1fs；开始编码文档…" % (dim, time.perf_counter() - t0), flush=True)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    if tmp.exists():
        tmp.unlink()
    con = sqlite3.connect(str(tmp))
    con.execute("PRAGMA journal_mode=OFF")
    con.execute("PRAGMA synchronous=OFF")
    con.execute("CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT)")
    con.execute("CREATE TABLE docs(id INTEGER PRIMARY KEY, lib TEXT, title TEXT, vec BLOB, "
                "scale REAL, thash TEXT)")
    con.execute("CREATE TABLE vocab(id INTEGER PRIMARY KEY, term TEXT UNIQUE, df INTEGER, "
                "idf REAL, vec BLOB, scale REAL)")

    # 1) 文档句向量（标题：定义 前 200 字）。增量模式：正文 md5 未变的篇目直接沿用旧向量。
    rows = []
    if inc:
        new_keys = {(d[0], d[1]) for d in docs}
        to_encode = []  # (docs 下标, text, thash)
        for i, d in enumerate(docs):
            text = "%s：%s" % (d[1], d[3])
            th = _md5(text)
            old = old_docs.get((d[0], d[1]))
            if old is not None and old[2] == th:
                rows.append((len(rows), d[0], d[1], old[0], old[1], th))
                inc_kept += 1
            else:
                to_encode.append((i, text, th))
        inc_dropped = sum(1 for k in old_docs if k not in new_keys)
        inc_new = len(to_encode)
        print("增量：沿用 %d / 重编码 %d / 删除 %d 篇" % (inc_kept, inc_new, inc_dropped), flush=True)
        batch = 96
        done = 0
        for k in range(0, len(to_encode), batch):
            chunk = to_encode[k:k + batch]
            V = _encode(tok, model, [c[1] for c in chunk], 96, batch)
            for j, v in enumerate(V):
                i, _text, th = chunk[j]
                blob, sc = _quantize(v)
                rows.append((len(rows), docs[i][0], docs[i][1], blob, sc, th))
            done += len(chunk)
            if done % 4800 < batch:
                print("  文档 %d/%d %.0fs" % (done, len(to_encode), time.perf_counter() - t0), flush=True)
    else:
        texts = ["%s：%s" % (d[1], d[3]) for d in docs]
        batch = 96
        for i in range(0, len(texts), batch):
            chunk = texts[i:i + batch]
            V = _encode(tok, model, chunk, 96, batch)
            for j, v in enumerate(V):
                blob, sc = _quantize(v)
                lib, title = docs[i + j][0], docs[i + j][1]
                rows.append((i + j, lib, title, blob, sc, _md5(chunk[j])))
            if len(rows) % 4800 < batch:
                print("  文档 %d/%d %.0fs" % (len(rows), len(texts), time.perf_counter() - t0), flush=True)
    con.executemany("INSERT INTO docs(id, lib, title, vec, scale, thash) VALUES (?,?,?,?,?,?)", rows)
    print("文档编码完成 %d 篇，用时 %.1fs；开始编码词条…" % (len(rows), time.perf_counter() - t0), flush=True)

    # 2) 词条向量（查询侧查表池化用）。增量模式：词义不随语料变化，旧词直接沿用，只编码新词。
    vrows = []
    terms_new = []
    for vid, term, df, idf in vocab:
        old = old_vocab.get(term) if inc else None
        if old is not None:
            vrows.append((vid, term, int(df), float(idf), old[0], old[1]))
        else:
            terms_new.append((vid, term, df, idf))
    inc_new_terms = len(terms_new)
    if inc:
        print("增量：词条沿用 %d / 新编码 %d" % (len(vocab) - inc_new_terms, inc_new_terms), flush=True)
    for i in range(0, len(terms_new), 256):
        chunk = [t[1] for t in terms_new[i:i + 256]]
        V = _encode(tok, model, chunk, 24, 256)
        for j, v in enumerate(V):
            vid, term, df, idf = terms_new[i + j]
            blob, sc = _quantize(v)
            vrows.append((vid, term, int(df), float(idf), blob, sc))
    con.executemany("INSERT INTO vocab(id, term, df, idf, vec, scale) VALUES (?,?,?,?,?,?)", vrows)
    print("词条编码完成 %d，用时 %.1fs" % (len(vrows), time.perf_counter() - t0), flush=True)

    meta = {
        "model": model_name,
        "dim": str(dim),
        "docs": str(len(rows)),
        "vocab": str(len(vrows)),
        "quant": "int8/sym per-row scale",
        "doc_maxlen": "96",
        "text": "title：definition[:200]",
        "incremental": "1" if inc else "0",
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if inc:
        meta["inc_kept"] = str(inc_kept)
        meta["inc_new"] = str(inc_new)
        meta["inc_dropped"] = str(inc_dropped)
        meta["inc_new_terms"] = str(inc_new_terms)
    con.executemany("INSERT INTO meta(k, v) VALUES (?, ?)", list(meta.items()))
    con.commit()
    con.close()
    if out_path.exists():
        try:
            out_path.unlink()
        except PermissionError:
            raise SystemExit("%s 正被占用（Windows 下运行中的 mini_brain 服务会锁定该文件），"
                             "请先停止服务再重建" % out_path)
    os.replace(tmp, out_path)
    size = out_path.stat().st_size
    print("完成：%s（%.2f MB，总耗时 %.1fs）" % (out_path, size / 1048576.0, time.perf_counter() - t0), flush=True)
    return out_path


def main():
    ap = argparse.ArgumentParser(description="构建神经向量层 data/neural_kb.sqlite3")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--limit", type=int, default=0, help="只编码前 N 篇（调试用）")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--incremental", action="store_true",
                    help="增量模式：只重编码正文变化的篇目与新词条（旧库需含 thash 列）")
    args = ap.parse_args()
    build(args.out, args.model, args.limit, args.force, args.incremental)


if __name__ == "__main__":
    main()
