"""结构化问答：实体消解、比较、因果、多跳推理。"""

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
from .guard import _field, _ordinal_suffix_conflict, _residue_conflict, _source_rank, _suffix_number_conflict
from .kb import ATTR_CUES, ATTR_CUES_GENERIC, ATTR_LABELS, ATTR_PRIORITY, ATTR_VERB, ATTR_VERB_MIN, CAUSAL_Q_RE, _BUILTIN_DOMAIN, _DICT_DOMAIN, bigrams
from .normalize import _base_norm, normalize, plain_norm


def _split_sentences(text):
    return [s.strip().strip('"“”') for s in re.split(r"[。；;！!\n]+", str(text or ""))
            if len(s.strip()) >= 6]


def _rank_facts(q, row):
    """按与问句的 bigram 重叠度排列 features 中的事实句。"""
    qt = bigrams(normalize(q))
    out = []
    for sent in _split_sentences(_field(row, "features")):
        st = bigrams(plain_norm(sent))
        ov = len(qt & st) / len(qt) if qt else 0.0
        if ov >= 0.12:
            out.append((ov, sent))
    out.sort(key=lambda x: -x[0])
    return [s for _, s in out]


# ---------------- P0 多对象数值比较 ----------------
COMPARE_TRIGGER = re.compile(
    r"比|谁|哪个|哪一个|哪座|哪条|哪张|更[大小高深长重快远多低短轻慢近少早晚]?|区别|差异|不同|相比|对比|还是")
COMPARE_MIN_DIR = re.compile(r"(?:更|较|最|谁|哪个|哪一个)(?:小|短|轻|少|低|慢|近|浅|早|冷)")


def _find_entity_span(qn, name):
    if len(name) < 2:
        return -1
    if name.isascii():
        m = re.search(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", qn)
        return m.start() if m else -1
    return qn.find(name)


def resolve_entities(con, q):
    """在问句中定位已收录实体（标题 > 别名 > 关键词），长匹配优先、去重叠，按出现顺序返回。
    标题命中先占位：某词条的关键词恰好是另一词条标题时（如 朊病毒 的「克雅氏病」），
    不能让关键词把另一词条的标题从问句里吞掉。"""
    # 纯词典库（全部为词典域词条）不做实体级比较/因果/多跳推理，直接跳过大表扫描
    if not con.execute(
            "SELECT 1 FROM terms WHERE domain NOT LIKE '%词典%' AND source NOT LIKE '%HiveLexicon%' LIMIT 1"
    ).fetchone():
        return []
    qn = plain_norm(q)
    rows = [dict(r) for r in con.execute("SELECT * FROM terms").fetchall()
            if not _DICT_DOMAIN.search(str(r["domain"] or "") + " " + str(_field(r, "source") or ""))
            and not _BUILTIN_DOMAIN.search(str(r["domain"] or "") + " " + str(_field(r, "source") or ""))]
    title_pos = {}
    for r in rows:
        tn = plain_norm(r["title"])
        pos = _find_entity_span(qn, tn)
        if pos >= 0:
            title_pos[r["id"]] = (pos, pos + len(tn))
    reserved = [(tid, s, e) for tid, (s, e) in title_pos.items()]

    spans = []
    for r in rows:
        cands = [(plain_norm(r["title"]), 0)]
        for part in re.split(r"[,，、]", str(_field(r, "aliases") or "")):
            cands.append((plain_norm(part), 1))
        for part in re.split(r"[,，、]", str(_field(r, "keywords") or "")):
            n = plain_norm(part)
            if len(n) >= 3 and not n.isdigit():
                cands.append((n, 2))
        best = None
        for name, kind in cands:
            pos = _find_entity_span(qn, name)
            if pos < 0:
                continue
            end = pos + len(name)
            if kind > 0 and any(tid != r["id"] and not (end <= s or pos >= e)
                                for tid, s, e in reserved):
                continue
            score = (len(name), -kind)
            if best is None or score > best[0]:
                best = (score, pos, end, kind)
        if best:
            spans.append((best[1], best[2], best[3], r["id"], r))
    if not spans:
        return []
    # 长匹配优先；等长重叠时「标题」优先于别名、关键词
    spans.sort(key=lambda x: (-(x[1] - x[0]), x[2], x[0]))
    kept = []
    for sp in spans:
        if any(not (sp[1] <= k[0] or sp[0] >= k[1]) for k in kept):
            continue
        kept.append(sp)
    kept.sort(key=lambda x: x[0])
    out, seen = [], set()
    for s, e, kind, tid, row in kept:
        if tid in seen:
            continue
        seen.add(tid)
        out.append({"start": s, "term_id": tid, "row": row, "kind": kind})
    return out


def _query_attr(qn):
    for attr, pat in ATTR_CUES:
        if pat.search(qn):
            return attr
    for attr, pat in ATTR_CUES_GENERIC:
        if pat.search(qn):
            return attr
    return ""


def _pick_fact(con, term_id, attr, qn):
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM term_facts WHERE term_id=? AND attr=? AND value_num IS NOT NULL",
        (term_id, attr))]
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0]
    if attr == "year":
        # 多事件年份：先用问句与「该年份所在分句」的 bigram 重合选事件（首次发现/量产/建成…），
        # 问句没有事件线索或并列时才按 更早/最早 取 min，其余取 max
        qt = bigrams(qn)

        def event_score(r):
            sent = r["sentence"] or ""
            vtext = r["value_text"] or ""
            parts = [p for p in re.split(r"[，,；;]", sent) if p.strip()]
            ctx = next((p for p in parts if vtext and vtext in p), sent)
            cb = bigrams(plain_norm(ctx))
            return len(qt & cb) / len(qt) if qt else 0.0

        scored = [(event_score(r), r) for r in rows]
        best = max(sc for sc, _ in scored)
        tied = [r for sc, r in scored if abs(sc - best) < 1e-9]
        if best > 0 and len(tied) == 1:
            return tied[0]
        pick = min if re.search(r"早|先|初", qn) else max
        return pick(tied or rows, key=lambda r: r["value_num"] or 0.0)
    qt = bigrams(qn)

    def key(r):
        st = bigrams(plain_norm(r["sentence"]))
        return (len(qt & st) / len(qt) if qt else 0.0, r["value_num"] or 0.0)

    return max(rows, key=key)


def _common_attrs(con, ids):
    sets = []
    for tid in ids:
        sets.append({r[0] for r in con.execute(
            "SELECT DISTINCT attr FROM term_facts WHERE term_id=? AND value_num IS NOT NULL",
            (tid,))})
    if not sets:
        return []
    common = set.intersection(*sets)
    return [a for a in ATTR_PRIORITY if a in common]


def _fmt_diff(attr, diff):
    diff = abs(diff)
    if attr == "area":
        return "%g 平方公里" % round(diff, 2)
    if attr in ("depth", "height", "length"):
        return ("%g 公里" % round(diff / 1000.0, 3)) if diff >= 1000 else ("%g 米" % round(diff, 2))
    if attr == "mass":
        return ("%g 吨" % round(diff / 1000.0, 3)) if diff >= 1000 else ("%g 千克" % round(diff, 2))
    if attr in ("percent", "efficiency", "transmittance"):
        return "%g 个百分点" % round(diff, 2)
    if attr == "year":
        return "%d 年" % int(round(diff))
    if attr == "temperature":
        return "%g ℃" % round(diff, 2)
    return ("%g 兆瓦" % round(diff / 1e6, 3)) if diff >= 1e6 else ("%g 瓦" % round(diff, 2))


SIZE_ATTRS = ("area", "depth", "height", "length", "mass")


def try_compare(con, q):
    """比较意图：识别 ≥2 实体 + 同属性数值 → 确定性比较；证据不足则拒答。非比较问句返回 None。
    ≥3 个实体时全部参与比较（按最大/最小取极值），不再静默截断为前两个。
    拒答文案不回显具体词条标题。"""
    t0 = time.perf_counter()
    qn = plain_norm(q)
    qa = _base_norm(q)  # 属性线索用未做同音归一的文本（否则「率」会被归一成「律」）
    if not COMPARE_TRIGGER.search(qn):
        return None
    ents = resolve_entities(con, q)
    if len(ents) < 2:
        return None
    ids = [e["term_id"] for e in ents]
    names = [e["row"]["title"] for e in ents]
    n_ent = len(ents)

    def elapsed():
        return round((time.perf_counter() - t0) * 1000.0, 2)

    def refuse(reason):
        return {"ok": False, "refused": True, "score": 0.30, "intent": "compare",
                "reason": reason,
                "suggest": "补充该词条的数值事实后可再比较，或换一种问法",
                "elapsed_ms": elapsed()}

    attr = _query_attr(qa)
    if attr:
        facts = [_pick_fact(con, tid, attr, qn) for tid in ids]
        missing = [i for i, f in enumerate(facts) if f is None]
        if missing:
            # 仅「更大/更小/多大」这类泛尺寸问法允许退回共有的尺寸类其它数值属性；
            # 明确点名「更深/更重/面积」等则如实拒答，不偷换属性；泛尺寸也不得回退到年份/百分比等。
            generic_size = attr == "area" and not re.search(r"面积|占地", qa)
            common = [a for a in _common_attrs(con, ids) if a != attr]
            if generic_size:
                size_common = [a for a in common if a in SIZE_ATTRS]
                if size_common:
                    attr = size_common[0]
                    facts = [_pick_fact(con, tid, attr, qn) for tid in ids]
                else:
                    return refuse("未收录可比较的大小数值（仅支持面积/深度/高度/长度/质量），"
                                  "不偷换为年份等其它属性")
            else:
                return refuse("未收录可比较的「%s」数值：部分条目缺少该属性"
                              % ATTR_LABELS.get(attr, attr))
    else:
        attrs = _common_attrs(con, ids)
        if not attrs:
            return refuse("未收录这些条目的同属性数值，无法比较（不编造结论）")
        attr = attrs[0]
        facts = [_pick_fact(con, tid, attr, qn) for tid in ids]
    vals = [float(f["value_num"]) for f in facts]
    want_min = bool(COMPARE_MIN_DIR.search(qa))
    label = ATTR_LABELS.get(attr, attr)
    vmax, vmin = max(vals), min(vals)
    diff = vmax - vmin
    diff_text = _fmt_diff(attr, diff)
    if diff < 1e-9:
        winner = ""
        diff_text = "0"
    else:
        winner_idx = vals.index(vmin if want_min else vmax)
        winner = names[winner_idx]
    verb = (ATTR_VERB_MIN if want_min else ATTR_VERB).get(attr, "大")
    if n_ent == 2:
        fa, fb = facts[0], facts[1]
        va, vb = vals[0], vals[1]
        if diff < 1e-9:
            reply = ("【比较 · %s】%s 与 %s 的%s均为 %s，两者相同。\n依据：\n"
                     "- %s：%s（来源：%s）\n- %s：%s（来源：%s）") % (
                label, names[0], names[1], label, fa["value_text"],
                names[0], fa["sentence"], fa["source"], names[1], fb["sentence"], fb["source"])
        else:
            winner_idx = 0 if ((va < vb) if want_min else (va > vb)) else 1
            loser_idx = 1 - winner_idx
            reply = ("【比较 · %s】%s 的%s为 %s，%s 的%s为 %s；%s 比 %s %s %s。\n依据：\n"
                     "- %s：%s（来源：%s）\n- %s：%s（来源：%s）") % (
                label, names[0], label, fa["value_text"], names[1], label, fb["value_text"],
                winner, names[loser_idx], verb, diff_text,
                names[0], fa["sentence"], fa["source"], names[1], fb["sentence"], fb["source"])
    else:
        parts = "，".join("%s 的%s为 %s" % (names[i], label, facts[i]["value_text"])
                         for i in range(n_ent))
        if diff < 1e-9:
            summary = "各条目%s相同" % label
        else:
            summary = "其中 %s %s最%s（最大与最小相差 %s）" % (winner, label, verb, diff_text)
        basis = "\n".join("- %s：%s（来源：%s）" % (
            names[i], facts[i]["sentence"], facts[i]["source"]) for i in range(n_ent))
        reply = "【比较 · %s】%s；%s。\n依据：\n%s" % (label, parts, summary, basis)
    items = [{
        "title": names[i], "value_num": vals[i],
        "unit": facts[i]["unit"], "value_text": facts[i]["value_text"],
        "sentence": facts[i]["sentence"], "source": facts[i]["source"],
    } for i in range(n_ent)]
    return {
        "ok": True, "refused": False, "score": 1.0,
        "title": ("%s vs %s" % (names[0], names[1])) if n_ent == 2 else "%s 等 %d 项" % (names[0], n_ent),
        "domain": "比较", "intent": "compare",
        "reply": reply,
        "facts": [f["sentence"] for f in facts],
        "compare": {
            "attr": attr, "attr_label": label, "items": items,
            "winner": winner, "diff": round(diff, 6), "diff_text": diff_text,
            "direction": "min" if want_min else "max",
        },
        "evidence": {
            "matched_by": ["比较意图", "实体：" + " | ".join(names),
                           "同属性数值：" + label],
            "source": "；".join(dict.fromkeys(f["source"] for f in facts)),
            "source_rank": min(_source_rank(e["row"]) for e in ents),
            "keywords": "", "features": "", "fts_candidates": 0,
        },
        "alternatives": [],
        "elapsed_ms": elapsed(),
    }


# ---------------- P1 因果解释（term_relations）----------------
def _causal_facts(row):
    """词条自身可用于回答「为什么」的原文句：features 优先，其次 definition。"""
    out = []
    for part in (_field(row, "features"), _field(row, "definition")):
        out.extend(_split_sentences(part))
    return list(dict.fromkeys(out))


# 因果触发词优先级：机理型（导致/源于…）> 解释型（之所以/因为）> 承接型（因此/所以）
_CUE_PRIORITY = {
    "导致": 3, "致使": 3, "使得": 3, "造成": 3, "引发": 3, "引起": 3, "促使": 3,
    "源于": 3, "起源于": 3, "归因于": 3, "得益于": 3, "原因是": 3,
    "之所以": 2, "因为": 2, "由于": 2,
    "所以": 1, "因此": 1, "因而": 1, "从而": 1,
}


def _relation_hop(con, term_id, focus):
    """取某词条最贴合问题焦点的一条因果边，返回 (重合度, row) 或 None。
    问题没有焦点词（如只问「X 为什么」）时按触发词优先级取，避免选中承接上句的获奖类句子。"""
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM term_relations WHERE src_id=? ORDER BY confidence DESC, id", (term_id,))]
    best = None
    for r in rows:
        rb = bigrams(plain_norm(r["effect"] + "。" + r["evidence"]))
        ov = len(focus & rb) / len(focus) if focus else 0.0
        prio = _CUE_PRIORITY.get(r["cue"], 0)
        key = (round(ov, 4), prio, r["confidence"]) if focus else (prio, r["confidence"], 0.0)
        if best is None or key > best[2]:
            best = (ov, r, key)
    return (best[0], best[1]) if best else None


def try_causal(con, q):
    """因果解释：识别「为什么/为何/原因…」→ 定位主体词条 → 取因果边（最多 2 跳，逐跳 0.9 衰减）。
    词条没有显式因果边时，仅在存在高相关原文事实句时退化回答并明确标注「未标注因果」；否则拒答。
    非因果问句返回 None，交回原链路。"""
    t0 = time.perf_counter()
    qa = _base_norm(q)
    if not CAUSAL_Q_RE.search(qa):
        return None
    ents = resolve_entities(con, q)
    if not ents:
        return None
    ent = ents[0]
    xrow, xid = ent["row"], ent["term_id"]
    xtitle = xrow["title"]
    xt = plain_norm(xtitle)
    qpn = plain_norm(q)
    qn = normalize(q)  # 去掉「为什么/怎么」等停用词后再取焦点
    focus = bigrams(qn.replace(xt, "")) if xt and xt in qn else bigrams(qn)

    def elapsed():
        return round((time.perf_counter() - t0) * 1000.0, 2)

    def refuse(reason):
        return {"ok": False, "refused": True, "score": 0.28, "intent": "causal",
                "reason": reason,
                "suggest": "补充该词条的因果说明（原因句，如「A 导致 B」）后可再解释",
                "elapsed_ms": elapsed()}

    # 编号/代际冲突（「X二号为什么…」「X2030为什么…」）不借用同名主体的因果，直接拒答
    if (_residue_conflict(qpn, xt) or _ordinal_suffix_conflict(qpn, xrow)
            or _suffix_number_conflict(qpn, xrow, xt)):
        return refuse("未收录该编号/代际对应的实体，不借用同名主体的说明，也不编造原因")

    best = _relation_hop(con, xid, focus)
    rel_count = con.execute(
        "SELECT count(*) FROM term_relations WHERE src_id=?", (xid,)).fetchone()[0]
    # 长问句会稀释焦点 bigram 覆盖率；词条只有唯一一条因果边时，问句又带因果触发词，可直接采用
    if best and (not focus or best[0] >= 0.20 or rel_count == 1):
        ov, r = best
        cause, effect = r["cause"], r["effect"]
        src = r["source"] or xrow["source"]
        reply = ("【因果 · %s】原因：%s\n结果：%s\n依据：%s（来源：%s）\n置信度：%.2f"
                 % (xtitle, cause, effect, r["evidence"], src, r["confidence"]))
        trace = [{"hop": 1, "entity": xtitle, "cue": r["cue"], "cause": cause,
                  "effect": effect, "evidence": r["evidence"], "source": src,
                  "confidence": r["confidence"]}]
        # 第二跳：原因分句提到另一已收录词条 → 取该词条自身的因果边，置信度乘 0.9 衰减
        for e in resolve_entities(con, cause):
            if e["term_id"] == xid:
                continue
            b2 = _relation_hop(con, e["term_id"], bigrams(plain_norm(cause)))
            if not b2:
                continue
            r2 = b2[1]
            # 第二跳必须确实是在解释该词条本身（该词出现在自己的结果句/证据句里）
            if plain_norm(e["row"]["title"]) not in plain_norm(r2["effect"] + "。" + r2["evidence"]):
                continue
            c2 = round(r["confidence"] * 0.9, 3)
            src2 = r2["source"] or e["row"]["source"]
            reply += ("\n更深一层（%s）：原因：%s\n依据：%s（来源：%s）\n置信度：%.2f"
                      % (e["row"]["title"], r2["cause"], r2["evidence"], src2, c2))
            trace.append({"hop": 2, "entity": e["row"]["title"], "cue": r2["cue"],
                          "cause": r2["cause"], "effect": r2["effect"],
                          "evidence": r2["evidence"], "source": src2, "confidence": c2})
            break
        return {
            "ok": True, "refused": False, "score": 0.95,
            "title": xtitle, "domain": xrow["domain"], "intent": "causal",
            "reply": reply,
            "facts": [r["evidence"]] + ([trace[-1]["evidence"]] if len(trace) > 1 else []),
            "causal": {"explicit": True, "confidence": r["confidence"],
                       "cause": cause, "effect": effect, "cue": r["cue"], "trace": trace},
            "evidence": {
                "matched_by": ["因果意图", "主体：" + xtitle, "显式因果边：" + r["cue"]],
                "source": src, "source_rank": _source_rank(xrow),
                "version": _field(xrow, "version"), "valid_from": _field(xrow, "valid_from"),
                "keywords": xrow["keywords"], "features": xrow["features"], "fts_candidates": 0,
            },
            "alternatives": [],
            "elapsed_ms": elapsed(),
        }

    # 没有显式因果边：只在原文里有与问题焦点高度重合的句子时，退化回答并明确标注未标注因果
    cands = []
    for sent in _causal_facts(xrow):
        sb = bigrams(plain_norm(sent))
        ov = len(focus & sb) / len(focus) if focus else 0.0
        cands.append((ov, sent))
    cands.sort(key=lambda x: -x[0])
    if focus and cands and cands[0][0] >= 0.5:
        sent = cands[0][1]
        src = xrow["source"]
        return {
            "ok": True, "refused": False, "score": 0.60,
            "title": xtitle, "domain": xrow["domain"], "intent": "causal",
            "reply": ("【因果 · %s】库中未收录该词条的显式因果说明，以下为与问题最相关的原文事实"
                      "（不据此断言因果）：\n%s（来源：%s）\n置信度：0.60"
                      % (xtitle, sent, src)),
            "facts": [sent],
            "causal": {"explicit": False, "confidence": 0.6, "cause": "", "effect": sent,
                       "cue": "", "trace": [{"hop": 1, "entity": xtitle, "cue": "",
                                             "cause": "", "effect": sent,
                                             "evidence": sent, "source": src,
                                             "confidence": 0.6}]},
            "evidence": {
                "matched_by": ["因果意图", "主体：" + xtitle, "无显式因果边：退化到相关原文事实"],
                "source": src, "source_rank": _source_rank(xrow),
                "version": _field(xrow, "version"), "valid_from": _field(xrow, "valid_from"),
                "keywords": xrow["keywords"], "features": xrow["features"], "fts_candidates": 0,
            },
            "alternatives": [],
            "elapsed_ms": elapsed(),
        }
    return refuse("未收录该词条的因果依据（仅收录定义/事实），不编造原因")


# ---------------- P2 多跳查找（term_links BFS / 因果链 / 属性跨跳）----------------
ROOT_CAUSE_RE = re.compile(
    r"根本原因|最根本|根源|原因的原因|深层原因|间接原因|终极原因|根因|起因是什么|真正原因"
    r"|根本上是为什么|根本是什么")
PATH_Q_RE = re.compile(
    r"(?:怎么|如何|怎样|凭什么|通过什么)(?:一步步|间接|最终)?(?:导致|造成|引起|影响|引发|致使|让)"
    r"|有(?:什么|啥|何)?(?:因果)?关系|有(?:什么|啥|何)?联系|有无关联"
    r"|之间的?(?:因果)?关系|之间的?联系|是怎么(?:导致|引起|造成|影响)"
    r"|导致.{0,12}(?:过程|路径|链条|链路)")
MENTION_Q_RE = re.compile(r"关系|联系|关联")
ATTR_HOP_CUE = re.compile(r"原因|导致|引起|造成|背后|涉及|提到")
MULTIHOP_MAX_HOPS = 3
MULTIHOP_BASE = 0.95
MULTIHOP_DECAY = 0.9


def _links_cause_out(con, term_id):
    """从 term_id 出发“它导致了谁”：causes 正向 + caused_by 反向，按目标去重取最高置信。"""
    best = {}
    for r in con.execute(
            "SELECT * FROM term_links WHERE rel IN ('causes','caused_by') AND (src_id=? OR dst_id=?)",
            (term_id, term_id)):
        if r["rel"] == "causes" and r["src_id"] == term_id:
            to = r["dst_id"]
        elif r["rel"] == "caused_by" and r["dst_id"] == term_id:
            to = r["src_id"]
        else:
            continue
        cur = best.get(to)
        if cur is None or r["confidence"] > cur["confidence"]:
            best[to] = {"to": to, "evidence": r["evidence"], "confidence": r["confidence"],
                        "source": r["source"] or ""}
    return list(best.values())


def _links_cause_in(con, term_id):
    """term_id 的原因边：caused_by 正向（dst 是原因）+ causes 反向（src 是原因）。"""
    best = {}
    for r in con.execute(
            "SELECT * FROM term_links WHERE rel IN ('causes','caused_by') AND (src_id=? OR dst_id=?)",
            (term_id, term_id)):
        if r["rel"] == "caused_by" and r["src_id"] == term_id:
            to = r["dst_id"]
        elif r["rel"] == "causes" and r["dst_id"] == term_id:
            to = r["src_id"]
        else:
            continue
        cur = best.get(to)
        if cur is None or r["confidence"] > cur["confidence"]:
            best[to] = {"to": to, "evidence": r["evidence"], "confidence": r["confidence"],
                        "source": r["source"] or ""}
    return list(best.values())


def _term_title(con, tid):
    r = con.execute("SELECT title FROM terms WHERE id=?", (tid,)).fetchone()
    return r["title"] if r else ""


def _has_fact(con, term_id, attr):
    return bool(con.execute(
        "SELECT 1 FROM term_facts WHERE term_id=? AND attr=? AND value_num IS NOT NULL LIMIT 1",
        (term_id, attr)).fetchone())


def _hop_conf(hops):
    return round(MULTIHOP_BASE * (MULTIHOP_DECAY ** max(0, hops - 1)), 3)


def _bfs_cause_path(con, src_id, dst_id, max_hops=MULTIHOP_MAX_HOPS):
    """沿「导致」方向做 BFS，返回 [(from_id, to_id, edge), ...] 或 None。"""
    if src_id == dst_id:
        return None
    parents = {}
    frontier = [(src_id, 0)]
    while frontier:
        nxt = []
        for cur, depth in frontier:
            if depth >= max_hops:
                continue
            for e in _links_cause_out(con, cur):
                to = e["to"]
                if to in parents or to == src_id:
                    continue
                parents[to] = (cur, e)
                if to == dst_id:
                    path, node = [], to
                    while node != src_id:
                        p, edge = parents[node]
                        path.append((p, node, edge))
                        node = p
                    path.reverse()
                    return path
                nxt.append((to, depth + 1))
        frontier = nxt
    return None


def _bfs_mention_path(con, src_id, dst_id, max_hops=2):
    """无向提及链 BFS（仅用于「有什么关系」且无因果链路时的弱关联兜底）。"""
    if src_id == dst_id:
        return None
    adj = {}
    for r in con.execute("SELECT * FROM term_links WHERE rel='mention'"):
        a, b = r["src_id"], r["dst_id"]
        ev = {"evidence": r["evidence"], "source": r["source"] or ""}
        adj.setdefault(a, []).append((b, ev))
        adj.setdefault(b, []).append((a, ev))
    parents = {}
    frontier = [(src_id, 0)]
    while frontier:
        nxt = []
        for cur, depth in frontier:
            if depth >= max_hops:
                continue
            for to, ev in adj.get(cur, []):
                if to in parents or to == src_id:
                    continue
                parents[to] = (cur, ev)
                if to == dst_id:
                    path, node = [], to
                    while node != src_id:
                        p, edge = parents[node]
                        path.append((p, node, edge))
                        node = p
                    path.reverse()
                    return path
                nxt.append((to, depth + 1))
        frontier = nxt
    return None


def try_multihop(con, q):
    """P2 多跳查找：沿 term_links 因果边做 BFS（最多 3 跳，逐跳 ×0.9 衰减）。
    mode=root_cause：「X 的根本原因/根源」沿原因边向上追溯；
    mode=path：「A 怎么导致 B / A 和 B 有什么关系」两实体间找因果链路；
    mode=attr_hop：「X 的原因涉及的 Y 的<属性>」沿原因边走 1–2 跳取数值事实。
    非多跳问句返回 None；有触发但无链路时拒答，不臆断。"""
    t0 = time.perf_counter()
    qb = _base_norm(q)
    qn = normalize(q)
    if not (ROOT_CAUSE_RE.search(qb) or PATH_Q_RE.search(qb)):
        attr = _query_attr(qn)
        if not (attr and ATTR_HOP_CUE.search(qb)):
            return None

    def elapsed():
        return round((time.perf_counter() - t0) * 1000.0, 2)

    def refuse(reason, ents_=None):
        return {"ok": False, "refused": True, "score": 0.30, "intent": "multihop",
                "reason": reason,
                "suggest": "补充词条间的关系说明（如「A 会导致 B」）后可做多跳查找",
                "elapsed_ms": elapsed()}

    ents = resolve_entities(con, q)
    if not ents:
        if ROOT_CAUSE_RE.search(qb) or PATH_Q_RE.search(qb):
            return refuse("未定位到已收录实体，无法查找原因链或关系链路")
        return None

    # ---- mode 1：根本原因 / 原因链 ----
    if ROOT_CAUSE_RE.search(qb):
        ent = ents[0]
        xrow, xid, xtitle = ent["row"], ent["term_id"], ent["row"]["title"]
        xt = plain_norm(xtitle)
        qpn = plain_norm(q)
        if (_residue_conflict(qpn, xt) or _ordinal_suffix_conflict(qpn, xrow)
                or _suffix_number_conflict(qpn, xrow, xt)):
            return refuse("未收录该编号/代际对应的实体，不借用同名主体的原因链")
        focus = bigrams(qn.replace(xt, "")) if xt and xt in qn else bigrams(qn)
        chain, visited = [], {xid}
        cur_id, cur_title = xid, xtitle
        for hop in range(1, MULTIHOP_MAX_HOPS + 1):
            edges = [e for e in _links_cause_in(con, cur_id) if e["to"] not in visited]
            if not edges:
                break
            def key(e):
                ev = plain_norm(e["evidence"] + "。" + _term_title(con, e["to"]))
                eb = bigrams(ev)
                return (len(focus & eb) / len(focus) if focus else 0.0, e["confidence"])
            e = max(edges, key=key)
            nxt_title = _term_title(con, e["to"])
            if not nxt_title:
                break
            chain.append({"hop": hop, "from": cur_title, "to": nxt_title,
                          "evidence": e["evidence"], "source": e["source"] or xrow["source"],
                          "confidence": _hop_conf(hop)})
            visited.add(e["to"])
            cur_id, cur_title = e["to"], nxt_title
        if not chain:
            return refuse("未收录该词条的原因链（仅收录定义/事实），不臆断根本原因")
        hops = len(chain)
        score = _hop_conf(hops)
        lines = ["【多跳 · 根本原因】%s ← %s（共 %d 跳，置信度 %.2f）"
                 % (chain[0]["from"], " ← ".join(c["to"] for c in chain), hops, score)]
        for c in chain:
            lines.append("第 %d 跳：%s ← %s（依据：%s；来源：%s）"
                         % (c["hop"], c["from"], c["to"], c["evidence"], c["source"]))
        lines.append("根本原因：%s（来源：%s）" % (chain[-1]["to"], chain[-1]["source"]))
        return {
            "ok": True, "refused": False, "score": score,
            "title": xtitle, "domain": xrow["domain"], "intent": "multihop",
            "reply": "\n".join(lines),
            "facts": [c["evidence"] for c in chain],
            "multihop": {"mode": "root_cause", "hops": hops, "confidence": score,
                         "chain": chain, "end": chain[-1]["to"]},
            "evidence": {
                "matched_by": ["多跳意图：根本原因", "主体：" + xtitle,
                               "原因链：" + " ← ".join([xtitle] + [c["to"] for c in chain])],
                "source": chain[-1]["source"], "source_rank": _source_rank(xrow),
                "version": _field(xrow, "version"), "valid_from": _field(xrow, "valid_from"),
                "keywords": xrow["keywords"], "features": xrow["features"], "fts_candidates": 0,
            },
            "alternatives": [], "elapsed_ms": elapsed(),
        }

    # ---- mode 2：两实体间的因果链路 ----
    if PATH_Q_RE.search(qb):
        if len(ents) < 2:
            return refuse("未同时定位到两个已收录实体，无法查找关系链路")
        a, b = ents[0], ents[1]
        path = _bfs_cause_path(con, a["term_id"], b["term_id"])
        if not path:
            # 无显式因果链路时，仅对「有什么关系/联系」这类弱关系问法退化为无向提及链，并明确标注非因果
            mpath = (_bfs_mention_path(con, a["term_id"], b["term_id"])
                     if MENTION_Q_RE.search(qb) else None)
            if not mpath:
                return refuse("未收录两者之间的因果链路，不臆断关系（可改问「有什么关系」查看提及关联）")
            mhops = len(mpath)
            mscore = round(0.60 * (MULTIHOP_DECAY ** max(0, mhops - 1)), 3)
            mchain = [{"hop": i, "from": _term_title(con, s), "to": _term_title(con, d),
                       "evidence": e["evidence"], "source": e["source"],
                       "confidence": round(0.60 * (MULTIHOP_DECAY ** (i - 1)), 3)}
                      for i, (s, d, e) in enumerate(mpath, 1)]
            mlines = ["【多跳 · 提及关联】%s ↔ %s（共 %d 跳，置信度 %.2f；仅依据正文相互提及，未标注因果）"
                      % (mchain[0]["from"], mchain[-1]["to"], mhops, mscore)]
            for c in mchain:
                mlines.append("第 %d 跳：%s ↔ %s（依据：%s；来源：%s）"
                              % (c["hop"], c["from"], c["to"], c["evidence"], c["source"]))
            arow = a["row"]
            return {
                "ok": True, "refused": False, "score": mscore,
                "title": arow["title"], "domain": arow["domain"], "intent": "multihop",
                "reply": "\n".join(mlines),
                "facts": [c["evidence"] for c in mchain],
                "multihop": {"mode": "mention_path", "hops": mhops, "confidence": mscore,
                             "chain": mchain, "start": mchain[0]["from"], "end": mchain[-1]["to"]},
                "evidence": {
                    "matched_by": ["多跳意图：提及关联",
                                   "路径：" + " ↔ ".join([mchain[0]["from"]] + [c["to"] for c in mchain])],
                    "source": mchain[-1]["source"], "source_rank": _source_rank(arow),
                    "version": _field(arow, "version"), "valid_from": _field(arow, "valid_from"),
                    "keywords": arow["keywords"], "features": arow["features"], "fts_candidates": 0,
                },
                "alternatives": [], "elapsed_ms": elapsed(),
            }
        hops = len(path)
        score = _hop_conf(hops)
        chain = []
        for i, (s, d, e) in enumerate(path, 1):
            chain.append({"hop": i, "from": _term_title(con, s), "to": _term_title(con, d),
                          "evidence": e["evidence"], "source": e["source"],
                          "confidence": _hop_conf(i)})
        lines = ["【多跳 · 关系链路】%s → %s（共 %d 跳，置信度 %.2f）"
                 % (chain[0]["from"], chain[-1]["to"], hops, score)]
        for c in chain:
            lines.append("第 %d 跳：%s → %s（依据：%s；来源：%s）"
                         % (c["hop"], c["from"], c["to"], c["evidence"], c["source"]))
        arow = a["row"]
        return {
            "ok": True, "refused": False, "score": score,
            "title": arow["title"], "domain": arow["domain"], "intent": "multihop",
            "reply": "\n".join(lines),
            "facts": [c["evidence"] for c in chain],
            "multihop": {"mode": "path", "hops": hops, "confidence": score,
                         "chain": chain, "start": chain[0]["from"], "end": chain[-1]["to"]},
            "evidence": {
                "matched_by": ["多跳意图：关系链路",
                               "路径：" + " → ".join([chain[0]["from"]] + [c["to"] for c in chain])],
                "source": chain[-1]["source"], "source_rank": _source_rank(arow),
                "version": _field(arow, "version"), "valid_from": _field(arow, "valid_from"),
                "keywords": arow["keywords"], "features": arow["features"], "fts_candidates": 0,
            },
            "alternatives": [], "elapsed_ms": elapsed(),
        }

    # ---- mode 3：属性跨跳（X 的原因涉及的实体有什么数值属性）----
    attr = _query_attr(qn)
    if not (attr and ATTR_HOP_CUE.search(qb) and len(ents) == 1):
        return None
    ent = ents[0]
    xrow, xid, xtitle = ent["row"], ent["term_id"], ent["row"]["title"]
    if _has_fact(con, xid, attr):
        return None  # 主体自身有该属性，交回常规链路
    start = xid
    parents = {}
    frontier = [(start, 0)]
    hit = None
    while frontier and hit is None:
        nxt = []
        for cur, depth in frontier:
            if depth >= 2:
                continue
            for e in _links_cause_in(con, cur):
                to = e["to"]
                if to in parents or to == start:
                    continue
                parents[to] = (cur, e)
                if _has_fact(con, to, attr):
                    hit = to
                    break
                nxt.append((to, depth + 1))
            if hit is not None:
                break
        frontier = nxt
    if hit is None:
        return refuse("未在因果邻居中找到可比较的「%s」数值，不臆断"
                      % ATTR_LABELS.get(attr, attr))
    nodes, node = [], hit
    while node != start:
        p, edge = parents[node]
        nodes.append((p, node, edge))
        node = p
    nodes.reverse()
    hops = len(nodes)
    score = _hop_conf(hops)
    fact = _pick_fact(con, hit, attr, qn)
    chain = [{"hop": i, "from": _term_title(con, s), "to": _term_title(con, d),
              "evidence": e["evidence"], "source": e["source"],
              "confidence": _hop_conf(i)} for i, (s, d, e) in enumerate(nodes, 1)]
    label = ATTR_LABELS.get(attr, attr)
    lines = ["【多跳 · 属性跨跳】%s（共 %d 跳，置信度 %.2f）"
             % (" → ".join([xtitle] + [c["to"] for c in chain]), hops, score)]
    for c in chain:
        lines.append("第 %d 跳：%s ← %s（依据：%s；来源：%s）"
                     % (c["hop"], c["from"], c["to"], c["evidence"], c["source"]))
    lines.append("%s 的「%s」：%s（依据：%s；来源：%s）"
                 % (_term_title(con, hit), label, fact["value_text"],
                    fact["sentence"] or fact["value_text"], fact["source"] or chain[-1]["source"]))
    return {
        "ok": True, "refused": False, "score": score,
        "title": xtitle, "domain": xrow["domain"], "intent": "multihop",
        "reply": "\n".join(lines),
        "facts": [c["evidence"] for c in chain] + [fact["sentence"] or fact["value_text"]],
        "multihop": {"mode": "attr_hop", "hops": hops, "confidence": score,
                     "attr": attr, "attr_label": label, "chain": chain,
                     "end": _term_title(con, hit),
                     "value": fact["value_text"], "value_num": fact["value_num"]},
        "evidence": {
            "matched_by": ["多跳意图：属性跨跳", "路径：" + " → ".join([xtitle] + [c["to"] for c in chain]),
                           "属性：" + label],
            "source": fact["source"] or chain[-1]["source"], "source_rank": _source_rank(xrow),
            "version": _field(xrow, "version"), "valid_from": _field(xrow, "valid_from"),
            "keywords": xrow["keywords"], "features": xrow["features"], "fts_candidates": 0,
        },
        "alternatives": [], "elapsed_ms": elapsed(),
    }


