"""对外问答编排：_ask_inner/多步规划 _ask_plan/入口 ask()。"""

import argparse
import ast
import builtins
import array
import difflib
import hmac
import html as html_lib
import io
import json
import math
import pathlib
import re
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from .calc import try_calc
from .config import ACCEPT_SCORE, _CJK_RE, _SINGLE_STOP
from .core import _ask_kb
from .kb import _BUILTIN_CORPUS_RE, _DEF_ASK_RE, _FACT_ASK_RE, _SAFE_RESIDUE_RE
from .normalize import normalize, plain_norm
from .guard import _is_direct_hit, _is_exact_hit
from .semantic import _try_semantic
from .session import _ctx_is_bare_followup, _ctx_resolve
from .vector import _hint_allows_desc, _hint_label, _hint_residue_safe, _intent_hint, _vec_rerank


def _builtin_residue_conflict(qn, bres):
    """内置参考语料标题短（百科/成语/诗词）：问句把短标题嵌进更长的未知专名
    （「量子石榴石谐振腔」含「量子」）时判冲突，避免用短词条硬答伪造概念。"""
    if not _BUILTIN_CORPUS_RE.search(str(bres.get("domain") or "")):
        return False
    reasons = bres.get("evidence", {}).get("matched_by", [])
    if not any(r.startswith("标题") for r in reasons):
        return False
    t = plain_norm(bres.get("title") or "")
    if t and t != qn and t in qn:
        rest = qn.replace(t, "", 1)
        if len(rest) >= 2 and not _SAFE_RESIDUE_RE.match(rest):
            return True
    return False


def _ask_inner(con, query, threshold=ACCEPT_SCORE, builtin=None, semantic=None, vector=None):
    """单轮问答内核：内置精确计算 → 用户库（检索/比较/因果/多跳）→ 语义泛化（同义/拼音/共现）
    → 向量全量重排/纠错 → 内置只读知识库回退。对外入口为 ask(..., session=...)。"""
    t0 = time.perf_counter()
    q = str(query or "").strip()
    # 意图近邻提示（可选层，正则优先）：仅在意图库挂载且启用神经向量时非 None
    hint = _intent_hint(q, vector)
    calc = try_calc(q)
    if calc is not None:
        calc["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        return calc
    qn = normalize(q)
    if (not qn or re.fullmatch(r"[\d\s,.\-+%]+", qn)
            or (len(qn) == 1 and (qn in _SINGLE_STOP or not _CJK_RE.match(qn)))):
        return {"ok": False, "refused": True, "score": 0.0,
                "reason": "问句缺少可检索的概念词（纯数字/单字虚词/符号不构成概念查询），不编造定义",
                "suggest": "请给出完整概念名或换一种问法",
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
    # 语义前置：问句不是当前库标题、但能精确对上语料同义/拼音纠错时，直接给纠正结果，
    # 避免先做全表精排（4 万条词典库的 OOV 查询会因此快很多），也避免被偶然的子串标题抢答。
    pre = _try_semantic(con, q, qn, threshold, t0, semantic, allow_ops=False, full_scan=False,
                        allow_related=False, intent_hint=hint)
    if pre is not None:
        return pre
    res = _ask_kb(con, q, qn, threshold, t0, allow_ops=True, full_scan=True)
    if res.get("ok") and _is_exact_hit(res):
        return res
    # 主库只靠标题包含/正文间接命中时：共现近邻仅在主库无答案时兜底（同义/拼音前置已试过）
    sres = _try_semantic(con, q, qn, threshold, t0, semantic, allow_ops=True, full_scan=True,
                         allow_grounded=False, allow_related=not res.get("ok"), intent_hint=hint)
    if sres is not None:
        return sres
    # 向量全量重排/纠错：词法已给出候选（含标题包含式弱命中/描述句内标题误命中）时，
    # 用向量候选统一复核并纠错；词法未命中或无直接证据时等价于原向量回退。
    vres = _vec_rerank(con, q, qn, threshold, t0, vector, res if res.get("ok") else None)
    if vres is not None:
        return vres
    if builtin is None:
        return res

    def _refuse_out():
        # 用户库为空（或未命中）但内置库也没命中/被门控：统一按「未收录」拒答，
        # 避免空用户库时提示误导为「知识库为空」
        if str(res.get("reason") or "").startswith("知识库为空"):
            return {"ok": False, "refused": True, "score": 0.0,
                    "reason": "未收录该概念，不编造定义，也不输出无关联想",
                    "suggest": "告诉我准确意思，我马上记住（点下方「补充这条知识」）",
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
        return res

    def _builtin_pass(r):
        if not r.get("ok"):
            return False
        bdom = str(r.get("domain") or "")
        matched = " ".join(r.get("evidence", {}).get("matched_by", []))
        if _builtin_residue_conflict(qn, r):
            # 意图放行补位：高置信释义/用途问法且残余只含问式词时，视为「实体 + 问式」安全问句。
            # 残余判定用 plain_norm（不做同音折叠，避免 工作→工做 之类的改写干扰切词）
            if not (_hint_allows_desc(hint)
                    and _hint_residue_safe(plain_norm(q), str(r.get("title") or ""), vector)):
                return False
            r.setdefault("evidence", {}).setdefault("matched_by", []).append(
                _hint_label(hint) + ": 残余安全放行内置语料")
        # 内置百科/成语/诗词/典籍/教程只用于释义类问法：事实追问（谁发明/哪一年/为什么…）
        # 未明确问定义时不拿百科定义硬答；向量语义结果即使带着 preset 的「标题精确匹配」理由，
        # 也不得绕过该门控（它不是用户问句直接点名的标题）
        is_vector = (r.get("semantic") or {}).get("type") == "vector"
        if (_BUILTIN_CORPUS_RE.search(bdom) and _FACT_ASK_RE.search(q)
                and not _DEF_ASK_RE.search(q)
                and (is_vector or "标题精确匹配" not in matched)):
            # 意图近邻补位：正则把口语化释义/用途问法误判为事实追问时，按高置信近邻放行
            if not _hint_allows_desc(hint) or float(hint.get("margin") or 0.0) < 0.12:
                return False
            r.setdefault("evidence", {}).setdefault("matched_by", []).append(
                _hint_label(hint) + ": 释义/用途问法放行内置语料")
        return True

    def _as_builtin(r):
        r.setdefault("evidence", {})["layer"] = "builtin"
        r["evidence"]["main_refused_score"] = res.get("score", 0.0)
        return r

    bres = _ask_kb(builtin, q, qn, threshold, t0, allow_ops=False, full_scan=False)
    b_ok = _builtin_pass(bres)
    # 内置库的语义泛化：精确同义/拼音纠错可优先于非精确的内置词法结果；共现近邻仅在内置库无可用答案时兜底
    bsem = _try_semantic(builtin, q, qn, threshold, t0, semantic, allow_ops=False, full_scan=False,
                         allow_related=not b_ok, intent_hint=hint)
    if bsem is not None:
        bsem_type = (bsem.get("semantic") or {}).get("type", "")
        exact_builtin = b_ok and "标题精确匹配" in " ".join(
            bres.get("evidence", {}).get("matched_by", []))
        if bsem_type == "related":
            if not b_ok:
                return _as_builtin(bsem)
        elif not exact_builtin:
            return _as_builtin(bsem)
    # 内置库的向量全量重排/纠错（与主库同一套护栏；主库直接命中时仍优先主库）
    bvec = _vec_rerank(builtin, q, qn, threshold, t0, vector, bres if b_ok else None,
                       min_conf_delta=0.08)
    if bvec is not None and _builtin_pass(bvec):
        if not (res.get("ok") and _is_direct_hit(res)):
            return _as_builtin(bvec)
    if b_ok:
        if res.get("ok"):
            # 主库只靠正文间接命中：若内置库有直接标题命中且置信度明显更高，改用内置库
            if _is_direct_hit(bres) and float(bres.get("score", 0.0)) >= float(res.get("score", 0.0)) + 0.10:
                return _as_builtin(bres)
            return res
        return _as_builtin(bres)
    return _refuse_out()


# ---------------- P0 多步问答规划（复合问句拆成子问句序列 → 逐步求解 → 汇总） ----------------
_PLAN_MAX_STEPS = 4
_PLAN_Q_RE = re.compile(
    r"是什么|是啥|什么意思|啥意思|为什么|为啥|为何|怎么|怎样|如何|哪些|哪个|哪一个|哪种|"
    r"多少|多大|多高|多长|多重|多远|多久|什么|谁|吗|呢")
_PLAN_Q_END_RE = re.compile(
    r"(?:是什么|是啥|什么意思|啥意思|为什么|为啥|为何|怎么样|怎么|怎样|如何|哪些|哪个|哪一个|哪种|"
    r"多少|多大|多高|多长|多重|多远|多久|谁|吗|呢|是不是|有什么|有哪些|有啥)[?？\s]*$")
_PLAN_TAIL_FOLLOW_RE = re.compile(
    r"^(?:那|那么|还有|另外|以及)?(?:它|它们|这个|那个|这种|这类|该|此)?"
    r"(?:有什么|有哪些|有啥|为什么|为啥|怎么|怎样|如何|是什么|是啥|什么意思|啥意思|能不能|可不可以|是否)")


def _plan_parts(raw):
    """把复合问句拆成 [(子问句, 关系)]；单问句或不确定时不拆，返回 []。
    只做保守触发：①「…分别是什么」并列列举；② 多句标点（？。；！换行）切分；
    ③ 逗号后接省略/追问句（「X 是什么，有什么用途」）。"""
    s = str(raw or "").strip()
    if not s or len(s) > 120:
        return []
    m = re.match(r"^(.{2,30}?)的([^，。？?的和与及]{1,10})和([^，。？?的和与及]{1,10})"
                 r"分别(?:是什么|是啥|指什么|指啥|有哪些)[?？]?$", s)
    if m:
        ent, a1, a2 = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
        if ent and a1 and a2 and a1 != a2:
            return [("%s的%s是什么" % (ent, a1), "分别"), ("%s的%s是什么" % (ent, a2), "分别")]
    m = re.match(r"^(.{2,30}?)和(.{2,30}?)分别(?:是什么|是啥|有什么|指什么|有哪些)[?？]?$", s)
    if m:
        e1, e2 = m.group(1).strip(), m.group(2).strip()
        if e1 and e2 and normalize(e1) != normalize(e2):
            return [("%s是什么" % e1, "分别"), ("%s是什么" % e2, "分别")]
    # 多句切分：先按 ？/！/换行（强问句信号）；再按 。/；（要求每段都以疑问词收尾，
    # 避免把定义正文里的分号/句号误当成新问句，如「A；B是什么」的完形问法）
    for pat, strict in ((r"[?？！!\n]+", False), (r"[。；;]+", True)):
        clauses = [c.strip(" \t\r\n，,、") for c in re.split(pat, s)]
        clauses = [c for c in clauses if c]
        if 2 <= len(clauses) <= _PLAN_MAX_STEPS and all(len(c) >= 2 for c in clauses):
            if strict:
                if all(_PLAN_Q_END_RE.search(c) for c in clauses):
                    return [(c, "sentence") for c in clauses]
            elif all(_PLAN_Q_RE.search(c) for c in clauses):
                return [(c, "sentence") for c in clauses]
    # 逗号后接省略追问：首段必须以疑问词收尾，后续段以省略/追问句式开头
    ps = [c.strip() for c in re.split(r"[，,]", s) if c.strip()]
    if 2 <= len(ps) <= _PLAN_MAX_STEPS and all(len(c) >= 2 for c in ps):
        # 尾段允许：省略/追问句式，或本身就是完整问句（「长江是什么，黄河是什么」）
        tail_ok = all(_PLAN_TAIL_FOLLOW_RE.search(ps[i]) or _ctx_is_bare_followup(ps[i])
                      or _PLAN_Q_END_RE.search(ps[i])
                      for i in range(1, len(ps)))
        if tail_ok and _PLAN_Q_END_RE.search(ps[0]):
            return [(c, "followup") for c in ps]
    return []


def _ask_plan(con, raw, parts, threshold=ACCEPT_SCORE, builtin=None, semantic=None, vector=None,
              topic=None):
    """多步求解：逐个执行子问句（维护局部主题用于解析「它/为什么/有什么特征」式省略），
    汇总成分步答案；任一步命中即 ok，未命中的步骤显式标注「不编造」。"""
    t0 = time.perf_counter()
    steps, answers = [], []
    local_topic = topic or None
    layers = set()
    n_ok = 0
    for i, (part, rel) in enumerate(parts, 1):
        subq = part
        resolved_from = None
        if local_topic:
            hit = _ctx_resolve(part, local_topic)
            if hit:
                nq, kind = hit
                if nq and nq.strip() != part:
                    subq = nq
                    resolved_from = {"kind": kind, "from": part, "resolved": nq, "topic": local_topic}
        r = _ask_inner(con, subq, threshold, builtin=builtin, semantic=semantic, vector=vector)
        ok = bool(r.get("ok"))
        n_ok += int(ok)
        title = str(r.get("title") or "")
        intent = str(r.get("intent") or "")
        if ok and title and intent in ("definition", "fact", "") and " vs " not in title \
                and "→" not in title and "->" not in title:
            local_topic = title
        layer = (r.get("evidence") or {}).get("layer") or ""
        if layer:
            layers.add(layer)
        st = {"n": i, "query": part, "resolved": subq if subq != part else "", "relation": rel,
              "ok": ok, "title": title, "score": round(float(r.get("score", 0.0) or 0.0), 3),
              "intent": intent, "semantic": (r.get("semantic") or {}).get("type", ""),
              "refused": bool(r.get("refused"))}
        if resolved_from:
            st["context"] = resolved_from
        steps.append(st)
        answers.append((st, r))
    ok_answers = [r for st, r in answers if st["ok"]]
    basis = "多步分解: %s → %s" % (raw, " | ".join(p for p, _ in parts))
    if ok_answers:
        lines = ["【多步问答 · %d 步】" % len(steps)]
        for st, r in answers:
            head = "①②③④"[st["n"] - 1] if st["n"] <= 4 else "%d." % st["n"]
            if st["ok"]:
                note = ("（按上文解析为「%s」）" % st["resolved"]) if st["resolved"] else ""
                lines.append("%s %s%s" % (head, st["query"], note))
                lines.append(str(r.get("reply") or "").strip())
            else:
                lines.append("%s %s → 未收录/未命中（不编造）" % (head, st["query"]))
        res = {"ok": True, "title": "多步问答(%d步)" % len(steps), "intent": "plan",
               "domain": "多步推理", "reply": "\n".join(lines),
               "score": round(max(float(r.get("score", 0.0) or 0.0) for r in ok_answers), 3),
               "evidence": {"matched_by": [basis], "layer": "+".join(sorted(layers)) or "plan",
                            "plan": steps},
               "plan": {"n": len(steps), "n_ok": n_ok, "steps": steps}}
    else:
        res = {"ok": False, "refused": True, "score": 0.0, "intent": "plan",
               "reason": "复合问句的各子问题均未命中，不编造答案",
               "suggest": "试着把其中一个子问题单独提问，或补充相关词条",
               "evidence": {"matched_by": [basis], "layer": "+".join(sorted(layers)) or "plan",
                            "plan": steps},
               "plan": {"n": len(steps), "n_ok": 0, "steps": steps}}
    res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    return res


def ask(con, query, threshold=ACCEPT_SCORE, builtin=None, semantic=None, vector=None, session=None):
    """对外问答入口。session=None 为单轮问答（旧行为完全不变）；传入 Session 时启用多轮会话上下文：
    记录每轮问答主题，并在后续「它/为什么/有什么特征/和X比哪个大」等指代或省略追问时，
    按最近一次成功命中的主题改写问句，再把上下文解析信息（context/turn/evidence）附在结果上。"""
    raw = str(query or "").strip()
    q = raw
    ctx = None
    if session is not None:
        topic = session.last_topic()
        if topic:
            hit = _ctx_resolve(raw, topic)
            if hit:
                nq, kind = hit
                if nq and nq.strip() != raw:
                    q = nq
                    ctx = {"kind": kind, "from": raw, "resolved": nq, "topic": topic}
    parts = _plan_parts(q)
    if len(parts) > 1:
        res = _ask_plan(con, q, parts, threshold, builtin=builtin, semantic=semantic,
                        vector=vector, topic=(session.last_topic() if session is not None else None))
    else:
        res = _ask_inner(con, q, threshold, builtin=builtin, semantic=semantic, vector=vector)
    if session is not None:
        res["session"] = session.sid
        res["turn"] = session.add(raw, res, resolved_query=(q if ctx else None), ctx=ctx)
        if ctx is not None:
            res["context"] = dict(ctx, turn=res["turn"])
            if res.get("ok"):
                ev = res.setdefault("evidence", {})
                ev["matched_by"] = ["会话上下文(%s): %s → %s" % (ctx["kind"], ctx["from"], ctx["resolved"])] \
                    + list(ev.get("matched_by", []))
                if isinstance(res.get("reply"), str) and res["reply"]:
                    res["reply"] = "（多轮上下文：按上文「%s」把「%s」解析为「%s」）\n%s" % (
                        ctx["topic"], ctx["from"], ctx["resolved"], res["reply"])
    return res




