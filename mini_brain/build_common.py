# -*- coding: utf-8 -*-
"""build_common.py — 构建脚本公共逻辑：构建期依赖探测与解释器切换。

build_vector_kb / build_neural_kb / build_intent_kb 三处共用的探测-re-exec 逻辑收敛于此。
注意：execv 目标必须是调用方脚本自身（历史上直接复用他人 _ensure_runtime 曾 execv 到
build_neural_kb.py 触发神经库误重建，故以参数显式传入调用方路径，不走模块级单例）。
"""
import os
import pathlib
import sys


def ensure_runtime(script_path, probe_imports, candidates, env_key, label):
    """探测构建期依赖（probe_imports 全部可导入即返回）；缺失时依次尝试 candidates
    里的解释器并 execv 重启调用方脚本。env_key 如 MB_VEC_PY / MB_NEURAL_PY。"""
    try:
        for mod in probe_imports:
            __import__(mod)
        return
    except Exception:
        pass
    guard = env_key[:-3] + "_REEXEC"  # MB_VEC_PY -> MB_VEC_REEXEC / MB_NEURAL_PY -> MB_NEURAL_REEXEC
    if os.environ.get(guard) == "1":
        raise SystemExit("构建%s需要 %s：请用装好这些的 Python 运行"
                         "（或设置环境变量 %s 指向该解释器）。运行期不需要它们。" % (label, "、".join(probe_imports), env_key))
    if os.environ.get(env_key) and not any(pathlib.Path(c).exists() for c in candidates if c):
        print("[警告] %s 指向的解释器不存在，已回退候选列表（请确认路径）" % env_key, flush=True)
    for cand in candidates:
        if cand and pathlib.Path(cand).exists():
            os.environ[guard] = "1"
            os.execv(cand, [cand, str(pathlib.Path(script_path).resolve())] + sys.argv[1:])
    raise SystemExit("未找到可用的 %s 构建环境：请安装 %s，或用环境变量 %s 指定解释器。"
                     % (label, "、".join(probe_imports), env_key))


def runtime_candidates(env_key):
    """默认候选：环境变量优先，其次本地 Z-Hive 运行时，最后项目内 runtime/。"""
    return [
        os.environ.get(env_key) or "",
        "D:/Desktop/Z-Hive_v1.1_子脑开箱即用版/runtime/python.exe",
        str(pathlib.Path(__file__).resolve().parent / "runtime" / "python.exe"),
    ]
