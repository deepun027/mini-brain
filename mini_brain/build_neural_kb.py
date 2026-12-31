#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线构建神经向量层 data/neural_kb.sqlite3（P1：把 PPMI-SVD 统计向量换成预训练神经句向量）。

- 构建期：需要 torch + transformers + numpy（优先用本地 Z-Hive 运行时，可用环境变量 MB_NEURAL_PY 指定），
  首次会从 HF 镜像下载 BAAI/bge-small-zh-v1.5（缓存到 data/cache/hf，已 gitignore）。
- 运行期：mini_brain.py 只用标准库查表 + 整数点积，不需要 torch/transformers。
- 产物：
    docs(id, lib, title, vec BLOB int8, scale REAL)   # 篇句向量
    vocab(id, term, df, idf, vec BLOB int8, scale REAL)  # 词条向量（供查询词查表池化）
    meta(k, v)
"""
import argparse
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


def build(out_path=DEFAULT_OUT, model_name=DEFAULT_MODEL, limit=0, force=False):
    _setup_hf_env()
    _ensure_runtime()
    import build_vector_kb as bv

    out_path = pathlib.Path(out_path)
    if out_path.exists() and not force:
        raise SystemExit("已存在 %s，如需重建请加 --force" % out_path)
    t0 = time.perf_counter()
    docs = bv.load_docs()
    if not docs:
        raise SystemExit("没有可用语料（三个知识库都不存在或为空）")
    if limit and limit < len(docs):
        docs = docs[:limit]
    con_v = sqlite3.connect("file:" + VECTOR_DB.as_posix() + "?mode=ro", uri=True)
    if not pathlib.Path(VECTOR_DB).exists():
        raise SystemExit("缺少 %s，请先运行 build_vector_kb.py（词表与 idf 从向量库读取）" % VECTOR_DB)
    vocab = con_v.execute("SELECT id, term, df, idf FROM vocab ORDER BY id").fetchall()
    con_v.close()
    if not vocab:
        raise SystemExit("vector_kb.sqlite3 的 vocab 为空")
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
    con.execute("CREATE TABLE docs(id INTEGER PRIMARY KEY, lib TEXT, title TEXT, vec BLOB, scale REAL)")
    con.execute("CREATE TABLE vocab(id INTEGER PRIMARY KEY, term TEXT UNIQUE, df INTEGER, idf REAL, vec BLOB, scale REAL)")

    # 1) 文档句向量（标题：定义 前 200 字）
    texts = ["%s：%s" % (d[1], d[3]) for d in docs]
    rows = []
    batch = 96
    for i in range(0, len(texts), batch):
        chunk = texts[i:i + batch]
        V = _encode(tok, model, chunk, 96, batch)
        for j, v in enumerate(V):
            blob, sc = _quantize(v)
            lib, title = docs[i + j][0], docs[i + j][1]
            rows.append((i + j, lib, title, blob, sc))
        if len(rows) % 4800 < batch:
            print("  文档 %d/%d %.0fs" % (len(rows), len(texts), time.perf_counter() - t0), flush=True)
    con.executemany("INSERT INTO docs(id, lib, title, vec, scale) VALUES (?,?,?,?,?)", rows)
    print("文档编码完成 %d 篇，用时 %.1fs；开始编码词条…" % (len(rows), time.perf_counter() - t0), flush=True)

    # 2) 词条向量（查询侧查表池化用；与运行期查询切词后逐个 token 查表对应）
    terms = [r[1] for r in vocab]
    vrows = []
    for i in range(0, len(terms), 256):
        chunk = terms[i:i + 256]
        V = _encode(tok, model, chunk, 24, 256)
        for j, v in enumerate(V):
            vid, term, df, idf = vocab[i + j]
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
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    con.executemany("INSERT INTO meta(k, v) VALUES (?, ?)", list(meta.items()))
    con.commit()
    con.close()
    if out_path.exists():
        out_path.unlink()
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
    args = ap.parse_args()
    build(args.out, args.model, args.limit, args.force)


if __name__ == "__main__":
    main()
