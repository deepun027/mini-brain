#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""model_worker_verify.py — 模型桥（层 1）与 worker 协议验收。

结构：
  T-01~T-12 纯逻辑测试：无需 Z-Hive 运行时，用零依赖测试桩（stub_worker_model.py）
            经真实 subprocess IPC 验证懒启动 / 协议 / 崩溃重启 / 故障封顶 / 空闲退出。
  I-01~I-03 集成测试：仅当检测到运行时解释器时执行，真实 worker_model.py + BGE 编码。
SUMMARY 行 + exit code，与既有验收脚本同约定。
"""
import json
import math
import os
import pathlib
import sys
import time

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "_eval"))

os.environ.setdefault("MB_MODEL_ENABLE", "0")
sys.path.insert(0, str(BASE / "mini_brain_pkg"))
import model_bridge as mbr  # noqa: E402

STUB = str(BASE / "_eval" / "stub_worker_model.py")
REAL_WORKER = str(BASE / "worker_model.py")
PASS, FAIL = [], []


def check(name, cond, detail=None):
    if cond:
        PASS.append(name)
        print("[PASS] %s" % name)
    else:
        FAIL.append(name)
        print("[FAIL] %s -> %r" % (name, detail))
    return cond


def with_env(**kw):
    """临时设置环境变量构造新桥，结束时恢复。"""
    saved = {k: os.environ.get(k) for k in kw}
    os.environ.update({k: v for k, v in kw.items() if v is not None})
    for k, v in kw.items():
        if v is None:
            os.environ.pop(k, None)
    try:
        yield mbr.ModelBridge()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def cos(a, b):
    return sum(x * y for x, y in zip(a, b)) / (
        math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)) or 1.0)


# ---------------- 纯逻辑 ----------------
def test_disabled():
    br = mbr.ModelBridge()  # 默认 MB_MODEL_ENABLE=0
    check("T-01 默认关闭：available=False / encode=None / 未拉起进程",
          not br.available() and br.encode("你好") is None and br._proc is None, br.status())


def test_resolve():
    w = mbr._resolve_worker()
    check("T-02 worker 脚本解析命中 worker_model.py",
          w is not None and pathlib.Path(w).name == "worker_model.py", w)
    py = mbr._resolve_python()
    check("T-03 解释器解析：返回存在路径或 None（无运行时机器允许 None）",
          py is None or pathlib.Path(py).exists(), py)


def test_stub_basic():
    for br in with_env(MB_MODEL_ENABLE="1", MB_WORKER_MODEL=STUB):
        p = br.ping()
        check("T-04a ping：ok + dim=8（stub）", bool(p and p.get("ok") and p.get("dim") == 8), p)
        v1 = br.encode("第一性原理")
        v2 = br.encode("第一性原理")
        check("T-04b encode：8 维向量且同文本确定性一致",
              v1 is not None and len(v1) == 8 and v1 == v2, (v1, v2))
        vs = br.encode_batch(["贝叶斯更新", "熵增定律"])
        check("T-05 encode_batch：两条各 8 维",
              vs is not None and len(vs) == 2 and all(len(v) == 8 for v in vs), vs)
        check("T-06 非法输入：空串/非 str 返回 None 不抛异常",
              br.encode("") is None and br.encode(None) is None
              and br.encode_batch([]) is None, None)
        br.shutdown()


def test_crash_restart():
    for br in with_env(MB_MODEL_ENABLE="1", MB_WORKER_MODEL=STUB,
                       STUB_MODE="crash_after_reply=1"):
        r = [br.encode("测试%d" % i) for i in range(3)]
        check("T-07 worker 每答后崩溃：三次请求全部透明重启成功、无故障累计",
              all(x is not None for x in r) and br.status()["consec_fails"] == 0,
              (r, br.status()))
        br.shutdown()


def test_fail_cap():
    t0 = time.time()
    for br in with_env(MB_MODEL_ENABLE="1", MB_WORKER_MODEL=STUB,
                       STUB_MODE="crash_before_reply"):
        r1 = br.encode("a")
        r2 = br.encode("b")
        st = br.status()
        t1 = time.time()
        r3 = br.encode("c")
        check("T-08 连续故障封顶：两次 None 后 failed=True，第三次快速返回 None",
              r1 is None and r2 is None and st["failed"] and r3 is None
              and (t1 - t0) < 10 and (time.time() - t1) < 2.0,
              (st, t1 - t0))
        os.environ.pop("STUB_MODE", None)  # 换回正常桩再 reset，验证可恢复
        br.reset()
        check("T-08b reset 后可重新拉起并成功", br.encode("a") is not None, br.status())
        br.shutdown()


def test_idle_exit():
    for br in with_env(MB_MODEL_ENABLE="1", MB_WORKER_MODEL=STUB, MB_WORKER_IDLE_EXIT="1"):
        assert br.encode("预热") is not None
        time.sleep(2.2)  # 超过空闲退出时间
        v = br.encode("空闲退出后再问")
        check("T-09 空闲退出后下次请求透明重启成功",
              v is not None and br.status()["consec_fails"] == 0, (v, br.status()))
        br.shutdown()


def test_shutdown():
    for br in with_env(MB_MODEL_ENABLE="1", MB_WORKER_MODEL=STUB):
        assert br.encode("你好") is not None
        proc = br._proc
        br.shutdown()
        gone = proc.poll() is not None
        v = br.encode("shutdown 后再来一条")
        check("T-10 shutdown 干净退出且下次请求自动重启",
              gone and v is not None and br.status()["consec_fails"] == 0,
              (gone, br.status()))
        br.shutdown()


def test_singlefile_and_purity():
    sf = (BASE / "mini_brain.py").read_text(encoding="utf-8")
    import mini_brain as mb  # noqa
    check("T-11 单文件聚合包含 model_bridge（ModelBridge/get_bridge 可用）",
          "class ModelBridge" in sf and hasattr(mb, "ModelBridge") and hasattr(mb, "get_bridge"),
          None)
    import ast as _ast
    tree = _ast.parse(pathlib.Path(mbr.__file__).read_text(encoding="utf-8"))
    mods = set()
    for node in _ast.walk(tree):
        if isinstance(node, _ast.Import):
            mods |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, _ast.ImportFrom) and node.module and node.level == 0:
            mods.add(node.module.split(".")[0])
    bad = mods - set(sys.stdlib_module_names) - {"build_common"}  # build_common 为项目内可选依赖
    check("T-12 红线：model_bridge 实际 import 全为标准库/项目内（AST 解析，排除 docstring 误报）",
          bad == set(), sorted(mods))


# ---------------- 集成（有运行时才跑） ----------------
def test_integration():
    py = mbr._resolve_python()
    if not py:
        print("[SKIP] I-01~I-03：未检测到运行时解释器（Z-Hive runtime），集成测试跳过")
        return
    for br in with_env(MB_MODEL_ENABLE="1"):  # 不设 MB_WORKER_MODEL → 用真实 worker
        if not pathlib.Path(py).exists():
            print("[SKIP] I-01~I-03：解释器不存在")
            return
        p = br.ping()
        check("I-01 真实 worker ping：ok + dim=512 + bge 模型",
              bool(p and p.get("ok") and p.get("dim") == 512 and "bge" in str(p.get("model"))), p)
        t0 = time.time()
        va = br.encode("什么是熵增定律")
        dt = time.time() - t0
        vb = br.encode("什么是熵增定律")
        vc = br.encode("今天天气真好，出去玩吧")
        ok = (va is not None and len(va) == 512 and vb == va and vc is not None)
        check("I-02 BGE 编码：512 维、同文一致、异文不同", ok, (len(va) if va else None))
        check("I-03 编码语义：同文 cos≈1 且异文 cos 明显更低、延迟 <2s",
              abs(cos(va, vb) - 1.0) < 1e-6 and cos(va, vc) < 0.99 and dt < 2.0,
              (round(cos(va, vb), 6), round(cos(va, vc), 4), round(dt, 3)))
        br.shutdown()


def main():
    test_disabled()
    test_resolve()
    test_stub_basic()
    test_crash_restart()
    test_fail_cap()
    test_idle_exit()
    test_shutdown()
    test_singlefile_and_purity()
    test_integration()
    print("SUMMARY: PASS=%d FAIL=%d%s" % (len(PASS), len(FAIL),
          " SKIP=integration" if not any(n.startswith("I-") for n in PASS + FAIL) else ""))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
