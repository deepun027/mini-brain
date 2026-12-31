#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stub_worker_model.py — 测试桩：与 worker_model.py 同协议的零依赖假实现。

用途：model_worker_verify 在没有 Z-Hive 运行时的机器上也能验证桥的
IPC / 生命周期 / 崩溃重启 / 故障封顶 / 空闲退出逻辑。向量由文本 md5 确定性生成（dim=8）。

STUB_MODE 环境变量：
    （默认）            正常服务
    crash_after_reply=N 每成功应答一次就 exit(1)（测试透明重启：响应不丢、进程被重启）
    crash_before_reply  收到首个业务请求即 exit(1) 不应答（测试连续故障封顶）
"""
import json
import hashlib
import os
import queue
import sys
import threading
import time

MODE = os.environ.get("STUB_MODE") or ""
DIM = 8


def _emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _vec(text):
    h = hashlib.md5(text.encode("utf-8")).digest()
    v = [(b / 255.0) * 2 - 1 for b in h[:DIM]]
    n = sum(x * x for x in v) ** 0.5 or 1.0
    return [round(x / n, 6) for x in v]


def main():
    idle_exit = float(os.environ.get("MB_WORKER_IDLE_EXIT") or 600)
    _emit({"event": "ready", "model": "stub", "dim": DIM})

    lines = queue.Queue()

    def _reader():
        for line in sys.stdin:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=_reader, daemon=True).start()

    served = 0
    last = time.time()
    while True:
        try:
            raw = lines.get(timeout=0.5)
        except queue.Empty:
            if time.time() - last > idle_exit:
                return 0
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
        if op == "ping":
            _emit({"id": rid, "ok": True, "loaded": True, "model": "stub", "dim": DIM})
        elif op == "encode":
            if MODE == "crash_before_reply":
                sys.exit(1)
            texts = req.get("texts") if req.get("texts") is not None else [req.get("text")]
            if not isinstance(texts, list) or not all(isinstance(x, str) and x for x in texts):
                _emit({"id": rid, "ok": False, "error": "text required"})
                continue
            if req.get("texts") is not None:
                _emit({"id": rid, "ok": True, "vecs": [_vec(t) for t in texts], "dim": DIM})
            else:
                _emit({"id": rid, "ok": True, "vec": _vec(texts[0]), "dim": DIM})
            served += 1
            if MODE.startswith("crash_after_reply") and served >= int(MODE.split("=")[1]):
                sys.exit(1)
        elif op == "shutdown":
            _emit({"id": rid, "ok": True})
            return 0
        else:
            _emit({"id": rid, "ok": False, "error": "unknown op"})


if __name__ == "__main__":
    sys.exit(main())
