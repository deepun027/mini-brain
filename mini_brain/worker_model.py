#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""worker_model.py — 模型工作进程（由 model_bridge 在 Z-Hive 运行时解释器下拉起）。

职责单一：加载一次 BGE 句向量模型，常驻内存，经 stdin/stdout JSON 行协议服务：
    {"op":"ping",    "id":N}                      -> {"id":N,"ok":true,"loaded":bool,"model":...,"dim":N}
    {"op":"encode",  "id":N,"text":"..."}          -> {"id":N,"ok":true,"vec":[...] }
    {"op":"encode",  "id":N,"texts":["..."]}       -> {"id":N,"ok":true,"vecs":[[...]] }
    {"op":"generate","id":N,"system":"...","user":"...","max_tokens":N}
                                                  -> {"id":N,"ok":true,"text":"..." }
    {"op":"shutdown","id":N}                      -> {"id":N,"ok":true} 后退出（exit 0）
- 启动：模型加载完成后向 stdout 打 {"event":"ready",...}；依赖缺失打 {"event":"fatal",...} 并 exit 2。
- generate 的对话模型懒加载（首次 generate 请求才加载，纯编码场景不付加载成本）；
  加载失败只对该请求返回 ok:false，不影响 encode 继续服务。
- 生成确定性：do_sample=False（贪心解码），同一输入同一输出，便于 grounding 校验与测试。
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
DEFAULT_CHAT_MODEL = "Qwen/Qwen2.5-0.5B-Instruct"
IDLE_EXIT = float(os.environ.get("MB_WORKER_IDLE_EXIT") or 600)
MAX_NEW_TOKENS = int(os.environ.get("MB_LLM_MAX_NEW_TOKENS") or 256)

_chat = {"tok": None, "model": None, "name": None, "err": None}


def _load_chat_model(name):
    """懒加载对话模型（与 _load_model 同 local_only 策略）。失败返回错误串，不抛出。"""
    if _chat["model"] is not None:
        return None
    if _chat["err"] is not None:
        return _chat["err"]  # 上次失败：不再重复加载同一坏模型
    try:
        from transformers import AutoModelForCausalLM, AutoTokenizer
        local_only = os.environ.get("MB_NEURAL_LOCAL_ONLY") == "1"
        if not local_only:
            d = HF_CACHE / "hub" / ("models--" + name.replace("/", "--"))
            if (d / "snapshots").exists() and any((d / "snapshots").iterdir()):
                local_only = True
        kw = {"local_files_only": True} if local_only else {}
        tok = AutoTokenizer.from_pretrained(name, **kw)
        mdl = AutoModelForCausalLM.from_pretrained(name, **kw)
        mdl.eval()
        _chat.update(tok=tok, model=mdl, name=name)
        return None
    except Exception as e:
        _chat["err"] = "%s: %s" % (type(e).__name__, e)
        return _chat["err"]


def _generate(system, user, max_new_tokens):
    """确定性生成（贪心解码）。仅收 system+user 两条消息。"""
    import torch
    msgs = [{"role": "system", "content": str(system or "")},
            {"role": "user", "content": str(user or "")}]
    tok, mdl = _chat["tok"], _chat["model"]
    prompt = tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)
    inputs = tok(prompt, return_tensors="pt", truncation=True, max_length=2048)
    with torch.no_grad():
        out = mdl.generate(**inputs, max_new_tokens=int(max_new_tokens), do_sample=False)
    text = tok.decode(out[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True)
    return text.strip()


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
                _emit({"id": rid, "ok": True, "loaded": True, "model": model_name, "dim": dim,
                       "chat_model": _chat["name"] or _chat["err"]})
            elif op == "generate":
                system, user = req.get("system"), req.get("user")
                if not isinstance(user, str) or not user.strip():
                    _emit({"id": rid, "ok": False, "error": "user required"})
                    continue
                chat_name = os.environ.get("MB_LLM_LOCAL_MODEL") or DEFAULT_CHAT_MODEL
                err = _load_chat_model(chat_name)
                if err:
                    _emit({"id": rid, "ok": False, "error": "chat model load: " + err})
                    continue
                mnt = req.get("max_tokens") or MAX_NEW_TOKENS
                if not isinstance(mnt, int) or not (16 <= mnt <= 1024):
                    mnt = MAX_NEW_TOKENS
                text = _generate(system if isinstance(system, str) else "", user, mnt)
                _emit({"id": rid, "ok": True, "text": text, "model": _chat["name"]})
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
