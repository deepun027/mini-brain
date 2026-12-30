# -*- coding: utf-8 -*-
"""MiniBrain 第二批联网词条：隔离试跑驱动（只读写 _eval 下的副本库）。

用法（工作目录 mini_brain）：
  python _eval/webfeed2_trial.py

流程：复制主库 -> _eval/webfeed2_trial.sqlite3 -> 基线(回归候选+旧护栏) -> 逐条 feed 35 条
      -> 新概念/变体/事实/拒答护栏/旧知识回归 -> 复喂幂等 -> 汇总写 _eval/webfeed2_trial_result.json
"""
import json
import os
import pathlib
import shutil
import sys
import time

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "_eval"))
import mini_brain as mb  # noqa: E402
import web_batch2_queries as Q  # noqa: E402
import web_feed_exp as exp  # noqa: E402

MAIN_DB = BASE / "data" / "mini_brain.sqlite3"
TRIAL_DB = BASE / "_eval" / "webfeed2_trial.sqlite3"
ENTRIES_JSON = BASE / "_eval" / "web_batch2_entries.json"
OUT_JSON = BASE / "_eval" / "webfeed2_trial_result.json"

LEGACY_GUARD = exp.REFUSAL_QUERIES + [
    "不存在的概念 xyz123 是什么", "量子蓝牙石榴 9981", "星弦引擎-9981 太空微波炉是什么",
    "雾铃草二号火星基地 2027 是什么", "蓝釉菌丝纳米量子陀螺 404 是什么", "勾股定里 9527 是什么",
    "九章算术是什么", "天眼查是什么", "嫦娥一号是什么", "北斗二号是什么", "蛟龙一号是什么",
]


def db_stats(con, path):
    terms = con.execute("SELECT count(*) FROM terms").fetchone()[0]
    feedback = con.execute("SELECT count(*) FROM feedback").fetchone()[0]
    fts = con.execute("SELECT coalesce(sum(length(block)),0) FROM terms_fts_data").fetchone()[0]
    return {"terms": terms, "feedback": feedback, "fts_data_bytes": fts,
            "db_bytes": os.path.getsize(str(path))}


def ask_rec(con, q, expect=None, key=None):
    r = mb.ask(con, q)
    rec = {"q": q, "expect": expect, "refused": r.get("refused"), "score": r.get("score"),
           "title": r.get("title"), "intent": r.get("intent"),
           "elapsed_ms": r.get("elapsed_ms"),
           "n_facts": len(r.get("facts") or []),
           "matched_by": (r.get("evidence") or {}).get("matched_by")}
    if expect is not None:
        rec["hit"] = (not r.get("refused")) and r.get("title") == expect
    if key is not None:
        facts = r.get("facts") or []
        pool = " ".join(facts) + " " + str(r.get("reply") or "")
        rec["fact_key"] = key
        rec["fact_in_reply"] = (key in pool)
        rec["has_fact"] = len(facts) > 0
        rec["fact_ok"] = rec.get("hit", False) and (key in pool)
    if r.get("refused"):
        # 拒答响应不得泄露候选：不得出现 top_candidate 键，也不得出现候选标题
        rec["refused_keys"] = sorted(r.keys())
        rec["leak_top_candidate"] = ("top_candidate" in r) or ("title" in r) or any(
            k in r for k in ("alternatives", "candidate", "candidates"))
    return rec


def feed_all(con, entries):
    out = []
    for it in entries:
        t0 = time.perf_counter()
        r = mb.feed(con, json.dumps([it], ensure_ascii=False), source=it["source"])
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        out.append({"title": it["title"], "added": r.get("added"), "updated": r.get("updated"),
                    "total": r.get("total"), "warnings": r.get("warnings"), "ms": ms})
    return out


def pick_regression(baseline):
    by_cat = {}
    for rec in baseline:
        if rec.get("hit") is True:
            by_cat.setdefault(rec["_cat"], []).append(rec)
    picked = []
    for cat, n in Q.REGRESSION_QUOTA:
        picked.extend(by_cat.get(cat, [])[:n])
    return picked, {c: len(v) for c, v in by_cat.items()}


def main():
    entries = json.loads(ENTRIES_JSON.read_text(encoding="utf-8"))
    assert len(entries) == 35, len(entries)
    shutil.copyfile(str(MAIN_DB), str(TRIAL_DB))
    con = mb.init_db(TRIAL_DB)
    st0 = db_stats(con, TRIAL_DB)

    # ---- 投喂前基线：回归候选 + 旧护栏（只在副本上跑）
    cand = [dict(q=a, expect=b, _cat=c) for a, b, c in Q.REGRESSION_CANDIDATES]
    for c in cand:
        c.update(ask_rec(con, c["q"], c["expect"]))
    legacy0 = [ask_rec(con, q) for q in LEGACY_GUARD]
    picked, cat_counts = pick_regression(cand)
    picked_qs = {p["q"] for p in picked}
    reg_baseline = [c for c in cand if c["q"] in picked_qs]

    # ---- 逐条 feed
    feed_log = feed_all(con, entries)
    st1 = db_stats(con, TRIAL_DB)

    # ---- 新概念 / 变体（每条 2 问：第 1 问=是什么，第 2 问=变体）
    new_q = [ask_rec(con, q, e) for q, e in Q.NEW_QUERIES]
    concept = [r for i, r in enumerate(new_q) if i % 2 == 0]
    variant = [r for i, r in enumerate(new_q) if i % 2 == 1]

    # ---- 事实问句
    facts = [ask_rec(con, q, e, k) for q, e, k in Q.FACT_QUERIES]

    # ---- 拒答护栏（新探针）
    guard = []
    for q, cat in Q.GUARD_QUERIES:
        rec = ask_rec(con, q)
        rec["cat"] = cat
        guard.append(rec)

    # ---- 旧护栏（投喂后）
    legacy1 = [ask_rec(con, q) for q in LEGACY_GUARD]

    # ---- 旧知识回归（40 条，投喂后）
    reg_after = []
    for b in reg_baseline:
        a = ask_rec(con, b["q"], b["expect"])
        a["baseline"] = {"refused": b["refused"], "title": b["title"], "score": b["score"]}
        a["cat"] = b["_cat"]
        a["identical"] = (a["refused"] == b["refused"] and a["title"] == b["title"]
                          and a["score"] == b["score"])
        reg_after.append(a)

    # ---- 幂等：同一 JSON 复喂
    st2 = db_stats(con, TRIAL_DB)
    refeed = feed_all(con, entries)
    st3 = db_stats(con, TRIAL_DB)
    con.close()

    # ---- 汇总
    def rate(rs, key="hit"):
        ok = sum(1 for r in rs if r.get(key))
        return {"ok": ok, "total": len(rs), "rate": round(100.0 * ok / len(rs), 2) if rs else 0.0}

    def timing(rs):
        xs = [r["elapsed_ms"] for r in rs if r.get("elapsed_ms") is not None]
        return {"avg_ms": round(sum(xs) / len(xs), 2) if xs else 0.0,
                "max_ms": max(xs) if xs else 0.0}

    g_by_cat = {}
    for r in guard:
        d = g_by_cat.setdefault(r["cat"], {"total": 0, "refused": 0})
        d["total"] += 1
        d["refused"] += 1 if r["refused"] else 0

    leak = [r["q"] for r in guard if r.get("refused") and r.get("leak_top_candidate")]
    # 等价的反向检查：所有拒答响应里出现 title/top_candidate/alternatives 键的数量
    guard_leak_all = sum(1 for r in guard if r["refused"] and r.get("leak_top_candidate"))

    res = {
        "stage": "trial",
        "db": str(TRIAL_DB.name),
        "entries": len(entries),
        "before": st0, "after_feed": st1, "before_refeed": st2, "after_refeed": st3,
        "feed_log": feed_log,
        "feed_added_sum": sum(x["added"] or 0 for x in feed_log),
        "feed_updated_sum": sum(x["updated"] or 0 for x in feed_log),
        "feed_ms_sum": round(sum(x["ms"] for x in feed_log), 2),
        "feed_ms_max": max(x["ms"] for x in feed_log),
        "refeed_added_sum": sum(x["added"] or 0 for x in refeed),
        "refeed_updated_sum": sum(x["updated"] or 0 for x in refeed),
        "idempotent": (sum(x["added"] or 0 for x in refeed) == 0
                       and sum(x["updated"] or 0 for x in refeed) == 0
                       and st3["fts_data_bytes"] <= st2["fts_data_bytes"]
                       and st3["terms"] == st2["terms"]),
        "concept": {"summary": rate(concept), "timing": timing(concept), "items": concept},
        "variant": {"summary": rate(variant), "timing": timing(variant), "items": variant},
        "facts": {"summary": rate(facts, "fact_ok"), "has_fact": rate(facts, "has_fact"),
                  "timing": timing(facts), "items": facts},
        "guard": {"summary": {"ok": sum(1 for r in guard if r["refused"]), "total": len(guard),
                              "rate": round(100.0 * sum(1 for r in guard if r["refused"]) / len(guard), 2)},
                  "by_cat": g_by_cat, "leak_queries": leak, "leak_count": guard_leak_all,
                  "items": guard},
        "legacy_guard_before": {"refused": sum(1 for r in legacy0 if r["refused"]), "total": len(legacy0),
                                "fail": [r["q"] for r in legacy0 if not r["refused"]]},
        "legacy_guard_after": {"refused": sum(1 for r in legacy1 if r["refused"]), "total": len(legacy1),
                               "fail": [r["q"] for r in legacy1 if not r["refused"]]},
        "regression": {"summary": rate(reg_after, "identical"), "timing": timing(reg_after),
                       "baseline_pass_by_cat": cat_counts, "items": reg_after},
    }
    OUT_JSON.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    # ---- 打印
    print("before :", st0)
    print("after  :", st1)
    print("refeed :", st2, "->", st3)
    print("feed added=%d updated=%d ms_sum=%.2f max=%.2f" % (
        res["feed_added_sum"], res["feed_updated_sum"], res["feed_ms_sum"], res["feed_ms_max"]))
    print("warnings:", [(x["title"], x["warnings"]) for x in feed_log if x["warnings"]])
    print("concept :", res["concept"]["summary"], res["concept"]["timing"])
    for r in concept:
        if not r["hit"]:
            print("  [CONCEPT MISS]", r["q"], "->", r["refused"], r["score"], r["title"], r["matched_by"])
    print("variant :", res["variant"]["summary"], res["variant"]["timing"])
    for r in variant:
        if not r["hit"]:
            print("  [VARIANT MISS]", r["q"], "->", r["refused"], r["score"], r["title"], r["matched_by"])
    print("facts   :", res["facts"]["summary"], "has_fact", res["facts"]["has_fact"], res["facts"]["timing"])
    for r in facts:
        if not r["fact_ok"]:
            print("  [FACT MISS]", r["q"], "->", r["refused"], r["score"], r["title"],
                  "key=", r["fact_key"], "in_reply=", r["fact_in_reply"], "n_facts=", r["n_facts"])
    print("guard   :", res["guard"]["summary"], "leak", res["guard"]["leak_count"])
    for cat, d in sorted(g_by_cat.items()):
        print("   %-26s %d/%d" % (cat, d["refused"], d["total"]))
    for r in guard:
        if not r["refused"]:
            print("  [GUARD FAIL]", r["cat"], "|", r["q"], "->", r["score"], r["title"], r["matched_by"])
    print("legacy guard before:", res["legacy_guard_before"])
    print("legacy guard after :", res["legacy_guard_after"])
    print("regression:", res["regression"]["summary"], res["regression"]["timing"], "baseline_pass_by_cat", cat_counts)
    for r in reg_after:
        if not r["identical"]:
            print("  [REG DIFF]", r["cat"], r["q"], "base=", r["baseline"], "after=",
                  (r["refused"], r["score"], r["title"]))
        elif r["score"] < 0.42:
            print("  [REG LOW ]", r["q"], r["score"])


if __name__ == "__main__":
    main()
