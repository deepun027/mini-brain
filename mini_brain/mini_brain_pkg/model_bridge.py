# -*- coding: utf-8 -*-
"""model_bridge.py — 模型桥（层 1）：核心白盒层与模型工作进程之间的唯一通道。

设计约束：
- 纯标准库；核心代码永远不 import torch/numpy —— 模型只住在 worker 子进程里。
- 懒启动：首次真正用到模型类请求才拉起 worker（Z-Hive 的 27 秒启动问题不入主进程）。
- worker 由运行时解释器（Z-Hive runtime，含 numpy/torch/transformers）执行 worker_model.py，
  模型只加载一次常驻内存；空闲 MB_WORKER_IDLE_EXIT 秒后 worker 自行退出，下次请求再拉起。
- 故障策略：worker 崩溃（非 0 退出）计入连续故障，上限 3 次后本进程内标记 failed（不再反复拉起）；
  干净退出（exit 0 = 空闲退出/shutdown）不计故障，下次请求透明重启。
- 全部请求失败/不可用时返回 None，绝不抛异常打断问答链路；一次性告警避免刷屏。
- 环境变量：
    MB_MODEL_ENABLE=1        总开关（默认 0 = 完全关闭，行为与无模型时代码路径逐字节一致）
    MB_MODEL_RUNTIME=<exe>   运行时解释器路径（默认自动探测 Z-Hive runtime）
    MB_WORKER_MODEL=<path>   worker 脚本路径（默认在模块目录/其父目录找 worker_model.py）
    MB_MODEL_LOAD_TIMEOUT=120   worker 就绪超时秒数（含模型加载）
    MB_MODEL_TIMEOUT=30         编码请求超时秒数
    MB_WORKER_IDLE_EXIT=600     worker 空闲退出秒数
"""
import json
import os
import pathlib
import queue
import subprocess
import sys
import threading
import time

__all__ = ["ModelBridge", "get_bridge", "reset_bridge"]

_WARNED = set()


def _warn_once(key, msg):
    if key in _WARNED:
        return
    _WARNED.add(key)
    print("[模型桥] %s" % msg, file=sys.stderr, flush=True)


def _module_dir():
    return pathlib.Path(__file__).resolve().parent


def _resolve_worker():
    """worker_model.py 位置：环境变量 > 模块目录 > 模块父目录（单文件产物与包两种形态都覆盖）。"""
    env = os.environ.get("MB_WORKER_MODEL")
    if env and pathlib.Path(env).exists():
        return pathlib.Path(env)
    for d in (_module_dir(), _module_dir().parent):
        p = d / "worker_model.py"
        if p.exists():
            return p
    return None


def _resolve_python():
    """运行时解释器：环境变量 > build_common 候选（可导入时）> 内置默认候选。"""
    env = os.environ.get("MB_MODEL_RUNTIME")
    if env and pathlib.Path(env).exists():
        return env
    cands = []
    try:
        import build_common as _bc  # noqa
        cands = _bc.runtime_candidates("MB_MODEL_PY")
    except Exception:
        base = _module_dir()
        cands = [os.environ.get("MB_MODEL_PY") or "",
                 "D:/Desktop/Z-Hive_v1.1_子脑开箱即用版/runtime/python.exe",
                 str(base / "runtime" / "python.exe"),
                 str(base.parent / "runtime" / "python.exe")]
    for c in cands:
        if c and pathlib.Path(c).exists():
            return c
    return None


class ModelBridge:
    """懒启动、可自愈的模型工作进程桥。所有公开方法不抛异常。"""

    MAX_CONSEC_FAILS = 3

    def __init__(self):
        self.enable = os.environ.get("MB_MODEL_ENABLE") == "1"
        self.load_timeout = float(os.environ.get("MB_MODEL_LOAD_TIMEOUT") or 120)
        self.req_timeout = float(os.environ.get("MB_MODEL_TIMEOUT") or 30)
        self.idle_exit = os.environ.get("MB_WORKER_IDLE_EXIT") or "600"
        self.worker_path = _resolve_worker() if self.enable else None
        self._proc = None
        self._reader = None
        self._lines = None
        self._lock = threading.Lock()
        self._req_seq = 0
        self._ready = None            # 就绪事件信息（dict）或 "fatal"
        self._consec_fails = 0
        self._failed = False          # 连续故障超限，本进程内不再拉起

    # ---- 状态 ----
    def available(self):
        """开关开、worker 脚本在、且未进入 failed 状态。不负责解释器存在性（拉起时才验证）。"""
        return bool(self.enable and self.worker_path and not self._failed)

    def status(self):
        return {"enable": self.enable, "worker": str(self.worker_path) if self.worker_path else None,
                "python": _resolve_python() or "",
                "ready": bool(self._ready and self._ready != "fatal"),
                "failed": self._failed, "consec_fails": self._consec_fails,
                "ready_info": self._ready if isinstance(self._ready, dict) else None}

    # ---- 生命周期 ----
    def _spawn(self):
        py = _resolve_python()
        if not py:
            _warn_once("nopy", "未找到运行时解释器（MB_MODEL_RUNTIME 或 Z-Hive runtime），模型功能不可用")
            return False
        try:
            self._proc = subprocess.Popen(
                [py, str(self.worker_path)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                env={**os.environ, "MB_WORKER_IDLE_EXIT": self.idle_exit})
        except Exception as e:
            self._proc = None
            _warn_once("spawn", "worker 拉起失败：%s: %s" % (type(e).__name__, e))
            return False
        self._lines = queue.Queue()
        self._ready = None

        def _reader(proc, q):
            try:
                for line in proc.stdout:
                    q.put(line)
            finally:
                q.put(None)

        self._reader = threading.Thread(target=_reader,
                                        args=(self._proc, self._lines), daemon=True)
        self._reader.start()
        return True

    def _wait_ready(self, timeout=None):
        """等 worker 的 ready/fatal 事件。返回 True=ready。"""
        deadline = time.time() + (timeout if timeout is not None else self.load_timeout)
        while time.time() < deadline:
            try:
                raw = self._lines.get(timeout=max(0.05, deadline - time.time()))
            except queue.Empty:
                continue
            if raw is None:
                return False
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if ev.get("event") == "ready":
                self._ready = ev
                return True
            if ev.get("event") == "fatal":
                self._ready = "fatal"
                _warn_once("fatal", "worker 启动失败（依赖缺失或模型损坏）：%s" % ev.get("error"))
                return False
        return False

    def _ensure_worker(self):
        """保证有可用 worker：不在则拉起并等就绪。返回 True=可用。"""
        if self._failed:
            return False
        if self._proc is not None and self._proc.poll() is None and \
                self._ready is not None and self._ready != "fatal":
            return True
        if self._proc is not None and self._proc.poll() is not None:
            try:
                self._proc.wait(timeout=1)
            except Exception:
                pass
            self._proc = None
        if not self._spawn():
            return False
        if not self._wait_ready():
            self._kill(3)
            return False
        return True

    def _kill(self, timeout=3):
        try:
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()
                self._proc.wait(timeout=timeout)
        except Exception:
            try:
                if self._proc:
                    self._proc.kill()
            except Exception:
                pass
        self._proc = None
        self._ready = None

    # ---- 请求 ----
    def _request(self, op, extra=None, timeout=None):
        """发送一条请求并等响应。透明重启一次（干净退出/偶发崩溃）。返回 dict 或 None。"""
        with self._lock:
            for attempt in (0, 1):
                if not self._ensure_worker():
                    return None
                self._req_seq += 1
                rid = self._req_seq
                line = json.dumps({"op": op, "id": rid, **(extra or {})},
                                  ensure_ascii=False) + "\n"
                try:
                    self._proc.stdin.write(line)
                    self._proc.stdin.flush()
                except Exception:
                    pass  # 写失败按 EOF 处理，走下面的重启逻辑
                t = timeout if timeout is not None else self.req_timeout
                raw = None
                try:
                    raw = self._lines.get(timeout=t)
                except queue.Empty:
                    _warn_once("tmo", "worker 请求超时（%s，%.0fs），重启重试" % (op, t))
                    self._kill(2)
                    self._consec_fails += 1
                    if self._consec_fails >= self.MAX_CONSEC_FAILS:
                        self._failed = True
                    continue
                if raw is None:
                    rc = self._proc.poll() if self._proc else None
                    self._kill(1)
                    if rc == 0:
                        # 干净退出（空闲退出/上一次 shutdown）：不计故障，透明重启
                        continue
                    self._consec_fails += 1
                    if self._consec_fails >= self.MAX_CONSEC_FAILS:
                        self._failed = True
                        _warn_once("fails", "worker 连续故障 %d 次，本进程内停用模型功能"
                                   % self._consec_fails)
                    continue
                try:
                    resp = json.loads(raw)
                except ValueError:
                    self._consec_fails += 1
                    continue
                if resp.get("id") == rid:
                    if resp.get("ok"):
                        self._consec_fails = 0  # 成功即清零
                    return resp
                # id 不匹配（worker 混线）：视为协议故障
                self._kill(1)
                self._consec_fails += 1
            return None

    # ---- 公开接口 ----
    def ping(self):
        if not self.available():
            return None
        return self._request("ping", timeout=self.load_timeout)

    def encode(self, text, maxlen=None):
        """编码单条文本 → 512 维归一化向量（list[float]）；不可用/失败返回 None。"""
        if not self.available() or not isinstance(text, str) or not text.strip():
            return None
        extra = {"text": text}
        if maxlen:
            extra["maxlen"] = int(maxlen)
        r = self._request("encode", extra)
        if r and r.get("ok") and isinstance(r.get("vec"), list):
            return r["vec"]
        return None

    def encode_batch(self, texts, maxlen=None):
        if not self.available() or not isinstance(texts, list) or not texts:
            return None
        extra = {"texts": [t for t in texts if isinstance(t, str) and t.strip()]}
        if not extra["texts"]:
            return None
        if maxlen:
            extra["maxlen"] = int(maxlen)
        r = self._request("encode", extra, timeout=max(self.req_timeout, 60))
        if r and r.get("ok") and isinstance(r.get("vecs"), list):
            return r["vecs"]
        return None

    def generate(self, system, user, max_tokens=None, timeout=None):
        """本地对话生成（worker 懒加载对话模型，贪心解码确定性输出）。

        返回 (text, model_name) 或 (None, 错误串)。CPU 小模型 256 token 约需 30-120 秒，
        默认超时取 max(MB_LLM_TIMEOUT, 60)，超时会重启 worker（连带卸载已加载的对话模型）。
        """
        if not self.available() or not isinstance(user, str) or not user.strip():
            return None, "模型桥不可用（MB_MODEL_ENABLE 未开启或 worker 故障）"
        extra = {"user": user}
        if isinstance(system, str) and system.strip():
            extra["system"] = system
        if max_tokens:
            extra["max_tokens"] = int(max_tokens)
        t = timeout if timeout is not None else max(self.req_timeout, 60.0)
        r = self._request("generate", extra, timeout=t)
        if r and r.get("ok") and isinstance(r.get("text"), str) and r["text"].strip():
            return r["text"].strip(), r.get("model") or ""
        return None, (r or {}).get("error") or "generate 无响应"

    def shutdown(self):
        """礼貌关闭 worker（干净退出，不计故障）。"""
        with self._lock:
            if self._proc and self._proc.poll() is None:
                try:
                    self._req_seq += 1
                    self._proc.stdin.write(json.dumps({"op": "shutdown", "id": self._req_seq}) + "\n")
                    self._proc.stdin.flush()
                    self._proc.wait(timeout=5)
                except Exception:
                    self._kill(2)
            else:
                self._kill(1)

    def reset(self):
        """清除 failed 状态并杀掉现有 worker（运维手动恢复入口）。"""
        with self._lock:
            self._failed = False
            self._consec_fails = 0
            self._kill(1)


_BRIDGE = None


def get_bridge():
    """进程级单例。"""
    global _BRIDGE
    if _BRIDGE is None:
        _BRIDGE = ModelBridge()
    return _BRIDGE


def reset_bridge():
    global _BRIDGE
    _BRIDGE = None
