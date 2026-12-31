#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""worker_model.py — 模型工作进程（由 model_bridge 在 Z-Hive 运行时解释器下拉起）。

职责单一：加载一次 BGE 句向量模型，常驻内存，经 stdin/stdout JSON 行协议服务：
    {"op":"ping",    "id":N}                      -> {"id":N,"ok":true,"loaded":bool,"model":...,"dim":N}
    {"op":"encode",  "id":N,"text":"..."}          -> {"id":N,"ok":true,"vec":[...] }
    {"op":"encode",  "id":N,"texts":["..."]}       -> {"id":N,"ok":true,"vecs":[[...]] }
    {"op":"shutdown","id":N}                      -> {"id":N,"ok":true} 后退出（exit 0）
- 启动：模型加载完成后向 stdout 打 {"event":"ready",...}；依赖缺失打 {"event":"fatal",...} 并 exit 2。
- 空闲退出：连续 MB_WORKER_IDLE_EXIT 秒（默认 600）无请求则干净退出，由桥在下次请求时重新拉起。
- 与 build_neural_kb.py 使用同一模型（BAAI/bge-small-zh-v1.5）、同一 HF 缓存与同一编码方式
  （CLS 池化 + L2 归一化，maxlen 96），保证与 neural_kb 预编码向量同空间可比。
- 本文件只在该解释器下运行，允许使用 numpy/torch/transformers；不碰任何 sqlite 文件。
"""
import json
import os
import pathlib
import queue
import sys
import threading
import time

BASE = pathlib.Path(__file__).resolve().parent
HF_CACHE = BASE / "data" / "cache" / "hf"
DEFAULT_MODEL = "BAAI/bge-small-zh-v1.5"
IDLE_EXIT = float(os.environ.get("MB_WORKER_IDLE_EXIT") or 600)


def _emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _setup_hf_env():
    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    HF_CACHE.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(HF_CACHE))
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")


def _load_model(name):
    """与 build_neural_kb._load_model 同逻辑：缓存已存在时只用本地文件。"""
    from transformers import AutoModel, AutoTokenizer
    local_only = os.environ.get("MB_NEURAL_LOCAL_ONLY") == "1"
    if not local_only:
        d = HF_CACHE / "hub" / ("models--" + name.replace("/", "--"))
        if (d / "snapshots").exists() and any((d / "snapshots").iterdir()):
            local_only = True
    kw = {"local_files_only": True} if local_only else {}
    tok = AutoTokenizer.from_pretrained(name, **kw)
    model = AutoModel.from_pretrained(name, **kw)
    model.eval()
    return tok, model


def _encode(tok, model, texts, maxlen):
    """与 build_neural_kb._encode 同逻辑：CLS 池化 + L2 归一化，float32。"""
    import numpy as np
    import torch
    b = tok(texts, padding=True, truncation=True, max_length=maxlen, return_tensors="pt")
    with torch.no_grad():
        o = model(**b).last_hidden_state[:, 0]
    v = torch.nn.functional.normalize(o, dim=-1).float().numpy().astype("float32")
    return v


def main():
    model_name = os.environ.get("MB_MODEL_NAME") or DEFAULT_MODEL
    tok = model = None
    dim = 0
    try:
        _setup_hf_env()
        tok, model = _load_model(model_name)
    except Exception as e:  # 依赖缺失/模型损坏：fatal 上报，桥据此标记不可用
        _emit({"event": "fatal", "error": "%s: %s" % (type(e).__name__, e)})
        return 2
    probe = _encode(tok, model, ["探针"], 16)
    dim = int(probe.shape[1])
    _emit({"event": "ready", "model": model_name, "dim": dim})

    lines = queue.Queue()

    def _reader():
        for line in sys.stdin:
            lines.put(line)
        lines.put(None)  # stdin 关闭：父进程退出/崩溃

    threading.Thread(target=_reader, daemon=True).start()

    last = time.time()
    while True:
        try:
            raw = lines.get(timeout=1.0)
        except queue.Empty:
            if time.time() - last > IDLE_EXIT:
                return 0  # 空闲干净退出（exit 0，桥不记故障）
            continue
        if raw is None:
            return 0
        last = time.time()
        try:
            req = json.loads(raw)
        except ValueError:
            _emit({"ok": False, "error": "bad json"})
            continue
        rid = req.get("id")
        op = req.get("op")
        try:
            if op == "ping":
                _emit({"id": rid, "ok": True, "loaded": True, "model": model_name, "dim": dim})
            elif op == "encode":
                texts = req.get("texts")
                if texts is None:
                    t = req.get("text")
                    if not isinstance(t, str) or not t.strip():
                        _emit({"id": rid, "ok": False, "error": "text required"})
                        continue
                    texts = [t]
                if not isinstance(texts, list) or not texts or len(texts) > 64 \
                        or not all(isinstance(x, str) for x in texts):
                    _emit({"id": rid, "ok": False, "error": "texts invalid"})
                    continue
                maxlen = req.get("maxlen") or 96
                if not isinstance(maxlen, int) or not (8 <= maxlen <= 256):
                    maxlen = 96
                v = _encode(tok, model, texts, maxlen)
                if texts is not None and req.get("texts") is None:
                    vec = [round(float(x), 6) for x in v[0]]
                    _emit({"id": rid, "ok": True, "vec": vec, "dim": dim})
                else:
                    vecs = [[round(float(x), 6) for x in row] for row in v]
                    _emit({"id": rid, "ok": True, "vecs": vecs, "dim": dim})
            elif op == "shutdown":
                _emit({"id": rid, "ok": True})
                return 0
            else:
                _emit({"id": rid, "ok": False, "error": "unknown op"})
        except Exception as e:
            _emit({"id": rid, "ok": False, "error": "%s: %s" % (type(e).__name__, e)})


if __name__ == "__main__":
    sys.exit(main())
