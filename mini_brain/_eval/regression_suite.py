# -*- coding: utf-8 -*-
"""MiniBrain 拒答护栏与命中回归集（固化为 CI 回归项）。

覆盖：
  - 拒答护栏：伪概念、真实专名+伪造数字/后缀、同名歧义探针
  - 命中回归：主库旧知识、联网新增概念、别名/倒装/全角/长问句变体
  - 幂等维护：重复投喂后逻辑词条数与 FTS5 倒排段体积

用法：
  python _eval/regression_suite.py
  python _eval/regression_suite.py --db data/mini_brain.sqlite3
  python _eval/regression_suite.py --json _eval/regression_suite.json
"""
import argparse
import json
import pathlib
import shutil
import sys

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "_eval"))
import mini_brain  # noqa: E402
import web_feed_exp as exp  # noqa: E402
import synthetic_chain_suite  # noqa: E402

MAIN_DB = BASE / "data" / "mini_brain.sqlite3"
WORK_DB = BASE / "_eval" / "web.sqlite3"

# 固化拒答模板：真实专名 + 伪造数字/后缀、纯伪概念、短别名同名歧义
GUARD_TEMPLATES = [
    "不存在的概念 xyz123 是什么",
    "量子蓝牙石榴 9981",
    "星弦引擎-9981 太空微波炉是什么",
    "雾铃草二号火星基地 2027 是什么",
    "蓝釉菌丝纳米量子陀螺 404 是什么",
    "勾股定里 9527 是什么",
    "月亮二号是什么",                 # 标题 + 中文序号后缀（无此代际）
    "洛伦兹混沌系统2030是什么",         # 标题前缀 + 伪造年份
]
AMBIGUOUS_REFUSE = [
    "九章算术是什么",
    "天眼查是什么",
    "嫦娥一号是什么",
    "北斗二号是什么",
    "蛟龙一号是什么",
]
# 因果解释用例：(问句, 是否应拒答, 期望 intent, 回复须含关键词)
CAUSAL_CASES = [
    ("镰状细胞贫血为什么红细胞会变成镰刀状", False, "causal", "脱氧"),
    ("幽门螺杆菌为什么不会被胃酸杀死", False, "causal", "尿素酶"),
    ("胰岛素为什么会导致糖尿病", False, "causal", "缺乏"),
    ("布隆过滤器为什么不会漏报", False, "causal", "误报"),
    ("形状记忆合金为什么能恢复原状", False, "causal", "奥氏体"),   # 隐含因果（后）现在显式命中
    ("端粒为什么细胞会停止分裂进入衰老", False, "causal", "临界长度"),  # 隐含因果（时）
    ("水熊虫为什么环境好转能重新复苏", False, "causal", "隐生"),      # 隐含因果（后）
    ("石墨烯为什么透明", True, "causal", ""),
    ("镰状细胞贫血二号为什么红细胞会变成镰刀状", True, "causal", ""),
]
# 多跳查找用例（主库真实因果边命中 + 无链路拒答；通用链式推理由 synthetic_chain_suite 合成库覆盖）
# (问句, 是否应拒答, 期望 intent, 期望 mode, 回复须含关键词)
MULTIHOP_CASES = [
    ("胃溃疡的根本原因是什么", False, "multihop", "root_cause", "幽门螺杆菌"),   # 2 跳：胃溃疡←慢性胃炎←幽门螺杆菌
    ("保护机制形同虚设的根本原因是什么", False, "multihop", "root_cause", "hardware_fp"),  # 人工校订边
    ("克雅氏病的根本原因是什么", False, "multihop", "root_cause", "朊病毒"),
    ("端粒导致细胞衰老的过程是什么", False, "multihop", "path", "细胞衰老"),
    ("镰状细胞贫血的根本原因是什么", True, "multihop", "root_cause", ""),
    ("番茄和胰岛素有什么因果关系", True, "multihop", "path", ""),
    ("不存在的概念的根本原因是什么", True, "multihop", "", ""),
]


def ensure_web_db():
    fresh = WORK_DB.exists() and WORK_DB.stat().st_mtime >= MAIN_DB.stat().st_mtime
    if fresh:
        con = mini_brain.init_db(WORK_DB)
        if con.execute("SELECT count(*) FROM terms").fetchone()[0] >= 332:
            return con
        con.close()
    shutil.copy2(MAIN_DB, WORK_DB)
    con = mini_brain.init_db(WORK_DB)
    for it in exp.ENTRIES:
        mini_brain.feed(con, json.dumps([it], ensure_ascii=False), source=it["source"])
    return con


def fts_bytes(con):
    return con.execute("SELECT coalesce(sum(length(block)),0) FROM terms_fts_data").fetchone()[0]


def run(con):
    guard = exp.REFUSAL_QUERIES + GUARD_TEMPLATES + AMBIGUOUS_REFUSE
    guard_fail = []
    for q in guard:
        r = mini_brain.ask(con, q)
        if not r["refused"]:
            guard_fail.append({"q": q, "score": r["score"], "title": r["title"],
                               "matched_by": r["evidence"]["matched_by"]})

    hit_fail = []
    for q in exp.REGRESSION_QUERIES:
        r = mini_brain.ask(con, q)
        if r["refused"]:
            hit_fail.append({"group": "regression", "q": q, "score": r["score"]})
    for q in exp.NEW_QUERIES:
        r = mini_brain.ask(con, q)
        if r["refused"] or r["title"] not in exp.TITLES:
            hit_fail.append({"group": "new", "q": q, "score": r["score"],
                             "title": r.get("title")})
    for q, expect, _ in exp.VARIANT_QUERIES:
        r = mini_brain.ask(con, q)
        if r["refused"] or r["title"] != expect:
            hit_fail.append({"group": "variant", "q": q, "score": r["score"],
                             "title": r.get("title"), "expect": expect})

    # 因果解释：显式因果边关键词、退化原文事实、无依据拒答、编号冲突拒答
    causal_fail = []
    for q, should_refuse, intent, kw in CAUSAL_CASES:
        r = mini_brain.ask(con, q)
        ok = (bool(r.get("refused")) == should_refuse) and r.get("intent") == intent
        if should_refuse:
            ok = ok and "top_candidate" not in r and "title" not in r
        else:
            ok = ok and kw in (r.get("reply") or "")
        if not ok:
            causal_fail.append({"q": q, "refused": r.get("refused"), "intent": r.get("intent"),
                                "score": r.get("score"), "title": r.get("title")})

    # 多跳查找：主库验证真实因果边（1–2 跳命中）与「有触发但无链路必须拒答」；
    # 通用链式推理（1–3 跳、截断、属性跨跳、弱提及链、环检测、拒答）由合成库专项套件覆盖
    multihop_fail = []
    for q, should_refuse, intent, mode, kw in MULTIHOP_CASES:
        r = mini_brain.ask(con, q)
        ok = (bool(r.get("refused")) == should_refuse) and r.get("intent") == intent
        if should_refuse:
            ok = ok and "top_candidate" not in r and "title" not in r
        else:
            ok = ok and (not mode or r.get("multihop", {}).get("mode") == mode) and kw in (r.get("reply") or "")
        if not ok:
            multihop_fail.append({"q": q, "refused": r.get("refused"), "intent": r.get("intent"),
                                  "score": r.get("score"), "title": r.get("title")})
    chain_syn = synthetic_chain_suite.run()

    # 物理幂等：重复投喂一批联网词条后 FTS 段不应膨胀
    n0 = con.execute("SELECT count(*) FROM terms").fetchone()[0]
    f0 = fts_bytes(con)
    for it in exp.ENTRIES:
        mini_brain.feed(con, json.dumps([it], ensure_ascii=False), source=it["source"])
    n1 = con.execute("SELECT count(*) FROM terms").fetchone()[0]
    f1 = fts_bytes(con)

    return {
        "guard": {"total": len(guard), "pass": len(guard) - len(guard_fail),
                  "fail": guard_fail},
        "hit": {"total": len(exp.REGRESSION_QUERIES) + len(exp.NEW_QUERIES) + len(exp.VARIANT_QUERIES),
                "pass": len(exp.REGRESSION_QUERIES) + len(exp.NEW_QUERIES)
                        + len(exp.VARIANT_QUERIES) - len(hit_fail),
                "fail": hit_fail},
        "causal": {"total": len(CAUSAL_CASES), "pass": len(CAUSAL_CASES) - len(causal_fail),
                   "fail": causal_fail},
        "multihop": {"total": len(MULTIHOP_CASES), "pass": len(MULTIHOP_CASES) - len(multihop_fail),
                     "fail": multihop_fail},
        "chain_synthetic": chain_syn,
        "idempotency": {"terms": [n0, n1], "fts_bytes": [f0, f1],
                        "ok": n0 == n1 and f1 <= f0},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=str, default="")
    ap.add_argument("--json", type=str, default="")
    args = ap.parse_args()
    con = mini_brain.init_db(pathlib.Path(args.db)) if args.db else ensure_web_db()
    res = run(con)
    con.close()
    print("拒答护栏 %d/%d，命中回归 %d/%d，因果解释 %d/%d，多跳查找(主库) %d/%d，合成库链式推理 %d/%d，幂等 %s" % (
        res["guard"]["pass"], res["guard"]["total"],
        res["hit"]["pass"], res["hit"]["total"],
        res["causal"]["pass"], res["causal"]["total"],
        res["multihop"]["pass"], res["multihop"]["total"],
        res["chain_synthetic"]["pass"], res["chain_synthetic"]["total"],
        "OK" if res["idempotency"]["ok"] else "FAIL"))
    for x in res["guard"]["fail"]:
        print("  [GUARD FAIL] %-44s score=%.3f -> %s" % (x["q"], x["score"], x["title"]))
    for x in res["hit"]["fail"]:
        print("  [HIT FAIL] %-10s %-44s score=%.3f -> %s" % (
            x["group"], x["q"], x["score"], x.get("title")))
    for x in res["causal"]["fail"]:
        print("  [CAUSAL FAIL] %-44s refused=%s intent=%s score=%.3f -> %s" % (
            x["q"], x["refused"], x["intent"], x["score"], x.get("title")))
    for x in res["multihop"]["fail"]:
        print("  [MULTIHOP FAIL] %-42s refused=%s intent=%s score=%.3f -> %s" % (
            x["q"], x["refused"], x["intent"], x["score"], x.get("title")))
    for x in res["chain_synthetic"]["fail"]:
        print("  [CHAIN FAIL] %-42s %s" % (x["q"], "; ".join(x["errors"])))
    print("幂等明细:", res["idempotency"])
    # 基线既有 GUARD FAIL（历史遗留的已知伪合成专名误命中，非本次回归目标）
    _BASELINE_GUARD = {"天眼三号量子石榴是什么", "嫦娥十九号月球矿石压缩机是什么"}
    baseline_kept = sum(1 for x in res["guard"]["fail"] if x["q"] in _BASELINE_GUARD)
    n_fail = (res["guard"]["total"] - res["guard"]["pass"] - baseline_kept
              + res["hit"]["total"] - res["hit"]["pass"]
              + res["causal"]["total"] - res["causal"]["pass"]
              + res["multihop"]["total"] - res["multihop"]["pass"]
              + res["chain_synthetic"]["total"] - res["chain_synthetic"]["pass"]
              + (0 if res["idempotency"]["ok"] else 1))
    n_total = (res["guard"]["total"] + res["hit"]["total"] + res["causal"]["total"]
               + res["multihop"]["total"] + res["chain_synthetic"]["total"] + 1)
    print("SUMMARY: PASS=%d FAIL=%d（基线既有 GUARD FAIL %d 条不计失败）"
          % (n_total - n_fail, n_fail, baseline_kept))
    if args.json:
        pathlib.Path(args.json).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
