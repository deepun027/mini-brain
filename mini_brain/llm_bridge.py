#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P2 生成层桥接（llm_bridge）：MiniBrain 负责检索/拒答/证据，LLM 只负责把证据组织成自然语言。

设计约束（与核心零依赖一致）：
- 本模块只用标准库（urllib）；不引入任何第三方包。
- 生成后端由 MB_LLM_BACKEND 选择（默认 api）：
    api   外部 LLM，OpenAI 兼容 /chat/completions 接口，环境变量配置：
        MB_LLM_BASE_URL   例如 https://api.deepseek.com/v1 或 http://127.0.0.1:8000/v1
        MB_LLM_API_KEY    对应密钥（本地服务可为空但建议非空）
        MB_LLM_MODEL      模型名，如 deepseek-chat / qwen2.5-0.5b-instruct
    local 本地模型，经模型桥（model_bridge worker 子进程）调用 transformers 生成：
        MB_LLM_LOCAL_MODEL     对话模型名（worker 侧读取，默认 Qwen/Qwen2.5-0.5B-Instruct）
        MB_LLM_MAX_NEW_TOKENS  最大新生成 token 数（默认 256）
        前提：MB_MODEL_ENABLE=1 且运行时解释器可用（模型只住在 worker 子进程里）。
    MB_LLM_TIMEOUT    超时秒数，api 默认 20，local 默认 120（CPU 生成慢）
- 未配置、调用失败或生成内容未通过 grounding 校验时，自动降级为「抽取式作答」（直接复用词条原文）。
- 拒答（库中未收录）不会交给 LLM 自由发挥，避免幻觉——两种后端同一红线。
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "mini_brain_ask",
        "description": (
            "检索本地白盒知识库（词典 / 内置百科 / 用户库 + 语义/向量/多步推理）并返回带证据的答案。"
            "只返回库中真实收录的内容；未收录时会明确拒答。适合回答定义、比较、因果、多跳与精确整数计算。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "用户问题原文（中文）"},
                "session": {"type": "string", "description": "可选多轮会话 ID，用于指代/省略追问"},
            },
            "required": ["query"],
        },
    },
}

SYSTEM_PROMPT = (
    "你是检索增强回答助手。只能依据用户消息里「证据」部分的内容作答："
    "不得使用证据以外的知识，不得编造数字、年份、人名、地名或结论。"
    "如果证据不足以回答问题，就明确回复「库中未收录，无法回答」。"
    "回答用简洁中文，先给结论再补一句依据，并在结尾用括号标注来源词条标题。"
)

_NUM_RE = re.compile(r"\d+(?:\.\d+)?%?")
_QUOTE_RE = re.compile(r"「([^」]{1,40})」|“([^”]{1,40})”|\"([^\"]{1,40})\"")


def _canon_units(text):
    """把常见等价单位统一写法（公里→千米、公斤→千克、℃→摄氏度…），供 grounding 比对。
    LLM 把证据里的「6300公里」说成「6300千米」是忠实表达，不应判为幻觉。"""
    t = str(text)
    return (t.replace("℃", "摄氏度").replace("°C", "摄氏度").replace("°c", "摄氏度")
             .replace("公里", "千米").replace("千米", "千米")
             .replace("公斤", "千克"))


def config():
    """读取 LLM 配置（每次调用现读环境变量，便于运行中切换/测试）。"""
    backend = (os.environ.get("MB_LLM_BACKEND") or "api").strip().lower()
    if backend not in ("api", "local"):
        backend = "api"
    default_timeout = 120.0 if backend == "local" else 20.0  # CPU 生成慢，local 默认放宽
    try:
        timeout = float(os.environ.get("MB_LLM_TIMEOUT") or default_timeout)
    except ValueError:
        timeout = default_timeout  # 环境变量配错不能让 /api/ask_llm 整个无响应
    return {
        "backend": backend,
        "base_url": (os.environ.get("MB_LLM_BASE_URL") or "").strip().rstrip("/"),
        "api_key": (os.environ.get("MB_LLM_API_KEY") or "").strip(),
        "model": (os.environ.get("MB_LLM_MODEL") or "deepseek-chat").strip(),
        "timeout": timeout,
    }


def _num_in_evidence(num, evidence):
    digits = num.rstrip("%")
    ev = _canon_units(evidence)
    return re.search(r"(?<!\d)" + re.escape(digits) + r"(?!\d)", ev) is not None


def grounding_check(answer, evidence_text):
    """校验 LLM 输出是否被证据支持：答案中出现的数字、引号内专名必须能在证据原文中找到。

    返回 dict：grounded / unsupported_numbers / unsupported_quotes / checked。
    这是轻量校验（数字 + 引号专名），并非完整事实核验；不通过则调用方回退抽取式答案。
    """
    ans = str(answer or "")
    ev = str(evidence_text or "")
    bad_nums, bad_quotes = [], []
    nums = _NUM_RE.findall(ans)
    for n in nums:
        if not _num_in_evidence(n, ev):
            bad_nums.append(n)
    quotes = []
    for m in _QUOTE_RE.finditer(ans):
        q = next((g for g in m.groups() if g), "")
        if q:
            quotes.append(q)
            if q not in ev:
                bad_quotes.append(q)
    return {
        "grounded": not bad_nums and not bad_quotes,
        "checked_numbers": len(nums),
        "checked_quotes": len(quotes),
        "unsupported_numbers": bad_nums[:10],
        "unsupported_quotes": bad_quotes[:10],
    }


def extractive_compose(res):
    """无 LLM / LLM 失败 / grounding 不通过时的确定性降级：直接复述词条原文（去证据段）。"""
    body = str(res.get("reply") or "").strip()
    cut = body.split("\n依据")[0].split("\n证据")[0].split("\n来源")[0].strip()
    return cut or body


def _post_json(url, payload, headers, timeout):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw.decode("utf-8"))


def _call_local(system_prompt, user_prompt, cfg):
    """本地后端：经模型桥调用 worker 内的对话模型。返回 (text, None) 或 (None, 错误串)。

    延迟 import mini_brain：单文件聚合里 get_bridge 就在那里；包形态下同理可用。
    拒答查询不会走到这里（answer_with_llm 前置拦截），模型只见过检索层给出的证据。
    """
    try:
        import mini_brain as mb
        br = mb.get_bridge()
    except Exception as e:  # noqa: BLE001 - 桥不可用统一降级
        return None, "模型桥加载失败: %s: %s" % (type(e).__name__, e)
    if not br.available():
        return None, "模型桥不可用（MB_MODEL_ENABLE 未开启或 worker 连续故障）"
    return br.generate(system_prompt, user_prompt, timeout=cfg.get("timeout"))


def call_llm(system_prompt, user_prompt, cfg=None):
    """按 backend 分发生成：local 走模型桥，api 走 OpenAI 兼容接口。
    成功返回 (text, None)，失败返回 (None, 错误串)。"""
    cfg = cfg or config()
    if cfg["backend"] == "local":
        return _call_local(system_prompt, user_prompt, cfg)
    if not cfg["base_url"]:
        return None, "未配置 MB_LLM_BASE_URL"
    url = cfg["base_url"] + "/chat/completions"
    payload = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.1,
        "max_tokens": 320,
        "stream": False,
    }
    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = "Bearer " + cfg["api_key"]
    try:
        obj = _post_json(url, payload, headers, cfg["timeout"])
        msg = obj["choices"][0]["message"]
        text = msg.get("content")
        if not isinstance(text, str) or not text.strip():
            return None, "LLM 返回空内容"
        return text.strip(), None
    except urllib.error.HTTPError as e:
        return None, "HTTP %s" % e.code
    except Exception as e:  # noqa: BLE001 - 网络层失败统一降级
        return None, type(e).__name__ + ": " + str(e)


def build_prompt(query, evidence_text):
    ev = str(evidence_text or "").strip()
    if len(ev) > 1500:
        ev = ev[:1500]
    return "问题：%s\n\n证据：\n%s" % (str(query or "").strip(), ev)


def answer_with_llm(query, res, cfg=None):
    """在 MiniBrain 结果 res 之上组织自然语言回答。

    - res 为拒答：原样返回拒答，不调用 LLM（不让模型在无证据时自由发挥）。
    - 未配置 LLM：抽取式作答（generator=extractive）。
    - 配置了 LLM：调用生成 → grounding_check；不通过则回退抽取式并保留 llm_rejected。
    返回字段：ok/refused/answer/generator/grounded/title/evidence/source/semantic...（含 kb 摘要）
    """
    cfg = cfg or config()
    source = str(res.get("title") or "")
    base = {
        "ok": bool(res.get("ok")),
        "refused": bool(res.get("refused")),
        "title": source,
        "score": res.get("score"),
        "intent": res.get("intent", ""),
        "semantic": res.get("semantic"),
        "evidence": res.get("evidence"),
        "plan": res.get("plan"),
        "backend": cfg["backend"],
    }
    if not res.get("ok"):
        base.update({"answer": "", "generator": "none", "grounded": True,
                     "reason": res.get("reason", "未收录"),
                     "suggest": res.get("suggest", "")})
        return base
    evidence_text = str(res.get("reply") or "")
    if cfg["backend"] != "local" and not cfg["base_url"]:
        base.update({"answer": extractive_compose(res), "generator": "extractive", "grounded": True,
                     "note": "未配置 MB_LLM_BASE_URL，使用抽取式作答"})
        return base
    text, err = call_llm(SYSTEM_PROMPT, build_prompt(query, evidence_text), cfg)
    if text is None:
        note = ("本地模型不可用（%s），降级为抽取式" if cfg["backend"] == "local"
                else "LLM 调用失败（%s），降级为抽取式") % err
        base.update({"answer": extractive_compose(res), "generator": "extractive", "grounded": True,
                     "note": note})
        return base
    chk = grounding_check(text, evidence_text)
    if not chk["grounded"]:
        base.update({"answer": extractive_compose(res), "generator": "extractive(fallback)",
                     "grounded": True, "llm_rejected": text, "grounding": chk,
                     "note": "LLM 输出含证据外内容（数字/引号专名未在证据中出现），已回退抽取式"})
        return base
    base.update({"answer": text, "generator": "llm", "grounded": True, "grounding": chk})
    return base


def run_tool(name, arguments, con, builtin=None, semantic=None, vector=None, session=None):
    """执行 OpenAI function-calling 工具调用：返回带证据的原始问答结果（供外部 LLM 组织答案）。"""
    if name != "mini_brain_ask":
        return {"ok": False, "error": "未知工具: %s" % name}
    args = arguments if isinstance(arguments, dict) else {}
    query = str(args.get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "query 必填"}
    import mini_brain as mb
    r = mb.ask(con, query, builtin=builtin, semantic=semantic, vector=vector, session=session)
    return {
        "ok": bool(r.get("ok")),
        "refused": bool(r.get("refused")),
        "title": r.get("title", ""),
        "score": r.get("score", 0.0),
        "intent": r.get("intent", ""),
        "reply": r.get("reply", ""),
        "evidence": r.get("evidence"),
        "semantic": r.get("semantic"),
        "context": r.get("context"),
        "plan": r.get("plan"),
        "reason": r.get("reason", ""),
    }
