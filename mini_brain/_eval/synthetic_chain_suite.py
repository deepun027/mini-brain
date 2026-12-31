# -*- coding: utf-8 -*-
"""合成库：链式推理专项覆盖（确定性、不依赖主库数据）。

主库是开放式百科语料，因果链稀疏且可能继续增删；链式推理的算法正确性
（多跳根本原因、1–3 跳路径与截断、反向/无链路拒答、属性跨跳、弱提及链、
环检测、编号冲突）全部由本文件在隔离的合成库上断言。

用法：
  python _eval/synthetic_chain_suite.py
  python _eval/synthetic_chain_suite.py --json _eval/synthetic_chain_suite.json
"""
import argparse
import json
import pathlib
import sys
import tempfile

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain  # noqa: E402

# 三组合成事实：
#   1) 5 级因果链 乙酶 <- 丙素 <- 丁素 <- 戊源 <- 己根（含 1/2/3 跳与超 3 跳截断）
#   2) 甲病 <- 乙酶（属性跨跳：乙酶 1998 年、丙素直径 3 毫米）
#   3) 己物/庚物 仅正文提及（弱关联）；环甲/环乙 互为因果（环检测）
SYNTH_FEED = (
    "乙酶：虚构酶。特征是1998年首次发现。乙酶活性下降源于丙素不足。\n"
    "丙素：虚构激素。特征是丙素不足会导致乙酶活性下降。分子直径 3 毫米。\n"
    "丁素：虚构激素。特征是缺乏丁素会导致丙素不足。\n"
    "戊源：虚构来源。特征是戊源缺乏会导致丁素不足。\n"
    "己根：虚构根源。特征是己根缺失会导致戊源不足。\n"
    "甲病：虚构疾病。特征是乙酶活性下降会导致甲病发作。\n"
    "己物：虚构物品，外形常被比作甲病发作时的样子。\n"
    "庚物：虚构物品，常与己物成对出现。\n"
    "环甲：虚构概念。环乙不足会导致环甲失效。\n"
    "环乙：虚构概念。环甲不足会导致环乙失效。\n"
)

# (问句, 是否拒答, 期望 mode, 期望跳数, 期望链路节点 [(from,to)...], 回复须含, 回复不得含)
CASES = [
    # ---- 根本原因链：1 / 2 / 3 跳 + 最大 3 跳截断 ----
    ("戊源的根本原因是什么", False, "root_cause", 1, [("戊源", "己根")], ["己根"], []),
    ("丁素的根本原因是什么", False, "root_cause", 2, [("丁素", "戊源"), ("戊源", "己根")],
     ["戊源", "己根", "共 2 跳"], []),
    ("乙酶的根本原因是什么", False, "root_cause", 3,
     [("乙酶", "丙素"), ("丙素", "丁素"), ("丁素", "戊源")], ["丙素", "丁素", "戊源"], ["己根"]),
    ("丙素的根本原因是什么", False, "root_cause", 3,
     [("丙素", "丁素"), ("丁素", "戊源"), ("戊源", "己根")], ["己根"], []),
    # ---- 两实体因果路径：2 跳 / 3 跳 / 反向拒答 / 超 3 跳拒答 ----
    ("丙素怎么导致甲病", False, "path", 2, [("丙素", "乙酶"), ("乙酶", "甲病")],
     ["丙素 → 乙酶", "乙酶 → 甲病"], []),
    ("戊源怎么导致乙酶", False, "path", 3,
     [("戊源", "丁素"), ("丁素", "丙素"), ("丙素", "乙酶")], ["共 3 跳"], []),
    ("乙酶和甲病有什么因果关系", False, "path", 1, [("乙酶", "甲病")], ["乙酶 → 甲病"], []),
    ("乙酶怎么导致丁素", True, "path", None, None, [], []),
    ("己根怎么导致乙酶", True, "path", None, None, [], []),
    # ---- 属性跨跳：1 跳年份 / 2 跳长度 / 缺失属性拒答 ----
    ("甲病的原因涉及的酶是哪一年发现的", False, "attr_hop", 1, [("甲病", "乙酶")],
     ["1998"], []),
    ("甲病的原因涉及的酶有多长", False, "attr_hop", 2, [("甲病", "乙酶"), ("乙酶", "丙素")],
     ["3毫米", "长度"], []),
    ("甲病的原因涉及的酶有多重", True, "attr_hop", None, None, [], []),
    # ---- 弱提及链（非因果）：1 跳 / 2 跳，均须标注未标注因果且不得给高置信 ----
    ("己物和甲病有什么关系", False, "mention_path", 1, [("己物", "甲病")],
     ["未标注因果"], ["关系链路", "【多跳 · 根本原因】"]),
    ("庚物和甲病有什么关系", False, "mention_path", 2,
     [("庚物", "己物"), ("己物", "甲病")], ["未标注因果", "共 2 跳"], []),
    # ---- 拒答与护栏 ----
    ("庚物和戊源有什么因果关系", True, "path", None, None, [], []),
    ("乙酶二号的根本原因是什么", True, "", None, None, [], []),
    ("不存在的概念的根本原因是什么", True, "", None, None, [], []),
    # ---- 环检测：互为因果时按已访问集合截断，不无限循环、不把自己当根本原因 ----
    ("环甲的根本原因是什么", False, "root_cause", 1, [("环甲", "环乙")], ["根本原因：环乙"], ["根本原因：环甲"]),
]


def build_db(td):
    con = mini_brain.init_db(pathlib.Path(td) / "synthetic_chain.sqlite3")
    mini_brain.feed(con, SYNTH_FEED, source="合成链式库")
    return con


def run():
    with tempfile.TemporaryDirectory() as td:
        con = build_db(td)
        try:
            links = con.execute(
                "SELECT count(*) FROM term_links WHERE rel IN ('causes','caused_by')").fetchone()[0]
            pass_n, fail = 0, []
            for q, should_refuse, mode, hops, nodes, must, must_not in CASES:
                r = mini_brain.ask(con, q)
                errs = []
                if r.get("intent") != "multihop":
                    errs.append("intent=%s" % r.get("intent"))
                if bool(r.get("refused")) != should_refuse:
                    errs.append("refused=%s" % r.get("refused"))
                if should_refuse:
                    if "top_candidate" in r or "title" in r:
                        errs.append("拒答泄露候选")
                else:
                    mh = r.get("multihop") or {}
                    if mode and mh.get("mode") != mode:
                        errs.append("mode=%s" % mh.get("mode"))
                    if hops is not None and mh.get("hops") != hops:
                        errs.append("hops=%s" % mh.get("hops"))
                    if nodes is not None:
                        got = [(c["from"], c["to"]) for c in mh.get("chain", [])]
                        if got != nodes:
                            errs.append("chain=%s" % got)
                    score = r.get("score", 0.0)
                    if mode == "mention_path":
                        exp = round(0.60 * (0.9 ** ((hops or 1) - 1)), 3)
                        if score > 0.65 or abs(score - exp) > 0.002:
                            errs.append("mention score=%.3f" % score)
                    elif hops:
                        exp = mini_brain._hop_conf(hops)
                        if abs(score - exp) > 0.002:
                            errs.append("score=%.3f exp=%.3f" % (score, exp))
                    reply = r.get("reply") or ""
                    for kw in must:
                        if kw not in reply:
                            errs.append("缺关键词:%s" % kw)
                    for kw in must_not:
                        if kw in reply:
                            errs.append("不应含:%s" % kw)
                if errs:
                    fail.append({"q": q, "errors": errs, "refused": r.get("refused"),
                                 "intent": r.get("intent"), "score": r.get("score")})
                else:
                    pass_n += 1
            return {"total": len(CASES), "pass": pass_n, "fail": fail,
                    "causal_links": links, "terms": con.execute(
                        "SELECT count(*) FROM terms").fetchone()[0]}
        finally:
            con.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", type=str, default="")
    args = ap.parse_args()
    res = run()
    print("合成库链式推理 %d/%d（因果边 %d，词条 %d）" % (
        res["pass"], res["total"], res["causal_links"], res["terms"]))
    for x in res["fail"]:
        print("  [CHAIN FAIL] %-36s %s" % (x["q"], "; ".join(x["errors"])))
    print("SUMMARY: PASS=%d FAIL=%d" % (res["pass"], res["total"] - res["pass"]))
    if args.json:
        pathlib.Path(args.json).write_text(json.dumps(res, ensure_ascii=False, indent=1),
                                           encoding="utf-8")
    return 0 if res["pass"] == res["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
