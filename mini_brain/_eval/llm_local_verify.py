#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""llm_local_verify.py — 生成层 local 后端（llm_bridge × model_bridge）验收。

结构：
  T-01~T-08 纯逻辑：零依赖测试桩（stub_worker_model.py）经真实 subprocess IPC 验证
            backend 配置 / 不可用降级 / 生成成功 / grounding 拦截 / 拒答红线 / api 兼容 / 红线。
  I-01~I-03 集成：仅当运行时解释器存在且 Qwen 模型已在 HF 缓存时执行，真实生成。
SUMMARY 行 + exit code，与既有验收脚本同约定。
"""
import json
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
import llm_bridge as lb     # noqa: E402

STUB = str(BASE / "_eval" / "stub_worker_model.py")
PASS, FAIL = [], []
_LOG = str(BASE / "_eval" / "_stub_ops.log")
_STUB_ENV_KEYS = ("MB_LLM_BACKEND", "MB_MODEL_ENABLE", "MB_WORKER_MODEL", "MB_MODEL_RUNTIME",
                  "STUB_LOG", "STUB_GEN_TEXT", "STUB_GEN_HALLUCINATE", "MB_LLM_TIMEOUT",
                  "MB_LLM_BASE_URL", "MB_LLM_MODEL")


def check(name, cond, detail=None):
    if cond:
        PASS.append(name)
        print("[PASS] %s" % name)
    else:
        FAIL.append(name)
        print("[FAIL] %s -> %r" % (name, detail))
    return cond


def stub_env(**kw):
    """进入 stub 环境：设置环境变量、清桩日志、重置桥单例（with 语法）。"""
    import contextlib

    @contextlib.contextmanager
    def _ctx():
        saved = {k: os.environ.get(k) for k in _STUB_ENV_KEYS}
        base = {"MB_MODEL_ENABLE": "1", "MB_WORKER_MODEL": STUB,
                "MB_MODEL_RUNTIME": sys.executable, "STUB_LOG": _LOG,
                "MB_LLM_BACKEND": "local", "MB_LLM_TIMEOUT": "30"}
        base.update(kw)
        for k, v in base.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        p = pathlib.Path(_LOG)
        if p.exists():
            p.unlink()
        import mini_brain as mb
        mb.reset_bridge()
        try:
            yield mb
        finally:
            mb.reset_bridge()
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    return _ctx()


def stub_ops():
    p = pathlib.Path(_LOG)
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def _get_res(mb, con, q):
    r = mb.ask(con, q)
    return r


# ---------------- T 系列 ----------------
def test_config():
    saved = {k: os.environ.pop(k, None) for k in _STUB_ENV_KEYS}
    try:
        c = lb.config()
        check("T-01a config 默认：backend=api / timeout=20",
              c["backend"] == "api" and c["timeout"] == 20.0, c)
        os.environ["MB_LLM_BACKEND"] = "local"
        c = lb.config()
        check("T-01b backend=local：默认超时放宽到 120",
              c["backend"] == "local" and c["timeout"] == 120.0, c)
        os.environ["MB_LLM_TIMEOUT"] = "45"
        c = lb.config()
        check("T-01c MB_LLM_TIMEOUT 显式优先", c["timeout"] == 45.0, c)
        os.environ.pop("MB_LLM_TIMEOUT", None)
        os.environ["MB_LLM_BACKEND"] = "banana"
        c = lb.config()
        check("T-01d 非法 backend 回落 api", c["backend"] == "api", c)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_grounding_unit():
    chk = lb.grounding_check("答案是 42.7% 的概率", "证据里只有 6300 千米")
    check("T-02 grounding 拦截编造数字", not chk["grounded"] and "42.7%" in chk["unsupported_numbers"], chk)
    chk = lb.grounding_check("全长约 6300 公里", "全长约 6300 千米")
    check("T-03 单位归一放行（公里→千米）", chk["grounded"], chk)
    chk = lb.grounding_check("这就是「熵增定律」的内容", "这就是「熵增定律」的内容")
    check("T-04 证据内引号专名放行", chk["grounded"], chk)


def test_unavailable():
    with stub_env(MB_MODEL_ENABLE="0") as mb:
        import mini_brain as _mb  # noqa
        con = _mb.open_db_ro(str(BASE / "data" / "mini_brain.sqlite3"))
        r = _get_res(mb, con, "什么是熵增定律")
        a = lb.answer_with_llm("什么是熵增定律", r)
        check("T-05 local 后端 + 桥不可用：降级抽取式并注明原因",
              a["backend"] == "local" and a["generator"] == "extractive"
              and a["grounded"] and "不可用" in a.get("note", ""), a.get("note"))
        con.close()


def _maindb_open(mb):
    return mb.open_db_ro(str(BASE / "data" / "mini_brain.sqlite3"))


STUB_GOOD = "熵增定律指孤立系统混乱度自发上升（据证据）。来源：熵增定律"


def test_generate_ok():
    with stub_env(STUB_GEN_TEXT=STUB_GOOD) as mb:
        con = _maindb_open(mb)
        r = _get_res(mb, con, "什么是熵增定律")
        a = lb.answer_with_llm("什么是熵增定律", r)
        check("T-06 local 生成成功：generator=llm / 回答=桩文本 / grounded",
              a["backend"] == "local" and a["generator"] == "llm"
              and a["answer"] == STUB_GOOD and a["grounded"], a.get("answer"))
        con.close()


def test_grounding_reject():
    with stub_env(STUB_GEN_HALLUCINATE="1") as mb:
        con = _maindb_open(mb)
        r = _get_res(mb, con, "什么是熵增定律")
        a = lb.answer_with_llm("什么是熵增定律", r)
        check("T-07 编造内容被 grounding 拦截：降级抽取式并保留 llm_rejected",
              a["generator"] == "extractive(fallback)" and a.get("llm_rejected")
              and a["grounded"] and a.get("grounding", {}).get("unsupported_numbers"),
              (a.get("generator"), a.get("grounding")))
        con.close()


def test_refused_redline():
    with stub_env(STUB_GEN_TEXT=STUB_GOOD) as mb:
        con = _maindb_open(mb)
        r = _get_res(mb, con, "黑巧克力是谁发明的")
        assert r.get("refused"), "预置拒答问句在主库上应拒答"
        a = lb.answer_with_llm("黑巧克力是谁发明的", r)
        ops = stub_ops()
        check("T-08 拒答红线：generator=none 且 generate 从未进入 worker",
              a["generator"] == "none" and a["refused"]
              and all(o.get("op") != "generate" for o in ops),
              (a.get("generator"), [o.get("op") for o in ops]))
        con.close()


def test_api_compat():
    with stub_env(MB_LLM_BACKEND="api") as mb:
        con = _maindb_open(mb)
        r = _get_res(mb, con, "什么是熵增定律")
        a = lb.answer_with_llm("什么是熵增定律", r)
        check("T-09 api 后端兼容：未配 BASE_URL 仍抽取式（原行为）",
              a["backend"] == "api" and a["generator"] == "extractive"
              and "未配置" in a.get("note", ""), a.get("note"))
        ops = stub_ops()
        check("T-10 api 后端不触碰 worker", all(o.get("op") != "generate" for o in ops),
              [o.get("op") for o in ops])
        con.close()


def test_bridge_generate_contract():
    with stub_env(STUB_GEN_TEXT=STUB_GOOD) as mb:
        import mini_brain as _mb
        br = _mb.get_bridge()
        assert br.encode("预热") is not None  # 拉起 worker
        text, model = br.generate("sys", "user 内容")
        check("T-11 bridge.generate：返回 (文本, 模型名)",
              text == STUB_GOOD and model == "stub-chat", (text, model))
        t2, err2 = br.generate("sys", "")
        check("T-12 空 user 请求被拒并返回错误串",
              t2 is None and isinstance(err2, str) and err2, (t2, err2))
        # 超时参数：stub 秒答，超时传入不影响
        t3, _ = br.generate("sys", "user", timeout=15)
        check("T-13 显式 timeout 生效路径不破坏正常请求", t3 == STUB_GOOD, t3)
        br.shutdown()


def test_purity():
    import ast as _ast
    src = pathlib.Path(BASE / "llm_bridge.py").read_text(encoding="utf-8")
    tree = _ast.parse(src)
    mods = set()
    for node in tree.body:  # 仅顶层 import；函数内延迟 import（mini_brain）是有意设计
        if isinstance(node, _ast.Import):
            mods |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, _ast.ImportFrom) and node.module and node.level == 0:
            mods.add(node.module.split(".")[0])
    check("T-14 红线：llm_bridge 顶层 import 全为标准库（mini_brain 为函数内延迟 import）",
          mods <= set(sys.stdlib_module_names), sorted(mods))


# ---------------- I 系列（真实生成，条件执行） ----------------
def _qwen_cached():
    d = BASE / "data" / "cache" / "hf" / "hub" / "models--Qwen--Qwen2.5-0.5B-Instruct"
    return d.exists() and (d / "snapshots").exists() and any((d / "snapshots").iterdir())


def test_integration():
    py = mbr._resolve_python()
    if not (py and pathlib.Path(py).exists()):
        print("[SKIP] I-01~I-03：未检测到运行时解释器")
        return
    if not _qwen_cached():
        print("[SKIP] I-01~I-03：Qwen2.5-0.5B-Instruct 未在 HF 缓存"
              "（可用 huggingface snapshot_download 预下载后重跑）")
        return
    with stub_env(MB_WORKER_MODEL=None, MB_LLM_TIMEOUT="180", MB_MODEL_RUNTIME=py) as mb:
        # 真实 worker（清掉 MB_WORKER_MODEL，运行时指回 Z-Hive 解释器）
        os.environ.pop("MB_WORKER_MODEL", None)
        os.environ.pop("STUB_LOG", None)
        br = mb.get_bridge()
        p = br.ping()
        check("I-01 真实 worker ping：dim=512 且协议含 chat_model 字段",
              bool(p and p.get("ok") and p.get("dim") == 512 and "chat_model" in p), p)
        sys_prompt = ("你是检索增强回答助手。只能依据证据作答，不得编造。"
                      "回答用一句简洁中文，结尾括号标注来源词条标题。")
        user_prompt = ("问题：熵增定律是什么\n\n证据：\n熵增定律：热力学第二定律，"
                       "特征是孤立系统的混乱度（熵）只会自发上升，不会自发下降。"
                       "由克劳修斯于 1850 年提出。")
        t0 = time.time()
        t1, m1 = br.generate(sys_prompt, user_prompt, timeout=170)
        dt = time.time() - t0
        t2, _ = br.generate(sys_prompt, user_prompt, timeout=170)
        ok = t1 and t1 == t2 and 0 < len(t1) <= 600
        check("I-02 真实本地生成：非空、确定性（两次一致）、延迟 <170s",
              ok and dt < 170, (len(t1) if t1 else None, round(dt, 1), m1))
        # 端到端：local 后端 answer_with_llm（真实检索 + 真实生成 + grounding）
        con = _maindb_open(mb)
        r = _get_res(mb, con, "什么是熵增定律")
        a = lb.answer_with_llm("什么是熵增定律", r)
        check("I-03 端到端 local 生成：grounded=True 且回答非空（生成器为 llm 或安全降级）",
              a["backend"] == "local" and a["grounded"] and a["answer"]
              and a["generator"] in ("llm", "extractive(fallback)"),
              (a["generator"], (a.get("answer") or "")[:60]))
        v = br.encode("对话模型加载后 encode 仍可用")
        check("I-04 加载对话模型后 encode 仍服务", v is not None and len(v) == 512, len(v) if v else None)
        con.close()
        br.shutdown()


def main():
    test_config()
    test_grounding_unit()
    test_unavailable()
    test_generate_ok()
    test_grounding_reject()
    test_refused_redline()
    test_api_compat()
    test_bridge_generate_contract()
    test_purity()
    test_integration()
    print("SUMMARY: PASS=%d FAIL=%d%s" % (len(PASS), len(FAIL),
          " SKIP=integration" if not any(n.startswith("I-") for n in PASS + FAIL) else ""))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
