# -*- coding: utf-8 -*-
"""MiniBrain 第二批联网词条：正式投喂主库脚本（本次任务中【未执行】，等用户/主智能体决定后使用）。

背景：隔离试跑（_eval/webfeed2_trial.py）中，新概念 35/35、变体 34/35、事实 35/35、
旧知识回归 40/40 完全一致、幂等 OK，但「拒答护栏」22/37 = 59.5% < 90% 的门槛，
按任务书「任一不达标 -> 不投主库」的约定，本次没有改动主库。
若用户确认豁免护栏门槛，或后续修好 mini_brain.py 的序号/错别字护栏后，运行本脚本即可完成步骤 3：

  python _eval/webfeed2_apply_main.py              # 默认投 data/mini_brain.sqlite3 并做 HTTP 只读验证
  python _eval/webfeed2_apply_main.py --dryrun     # 在 _eval/webfeed2_apply_dryrun.sqlite3 副本上演练，不碰主库
  python _eval/webfeed2_apply_main.py --no-http    # 跳过 HTTP 验证

说明：脚本不会打印 token；不会改动任何现有代码/报告/词典库/备份文件。
"""
import argparse
import hashlib
import json
import os
import pathlib
import shutil
import sys
import time
import urllib.request

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "_eval"))
import mini_brain as mb  # noqa: E402
import web_batch2_queries as Q  # noqa: E402

MAIN_DB = BASE / "data" / "mini_brain.sqlite3"
ENTRIES_JSON = BASE / "_eval" / "web_batch2_entries.json"
TRIAL_JSON = BASE / "_eval" / "webfeed2_trial_result.json"
TOKEN_PATH = BASE / "data" / "token.txt"
API_BASE = "http://127.0.0.1:5392"
HTTP_ASK_SAMPLES = ["丹霞地貌是什么", "端粒是什么", "三星堆遗址是什么"]


def md5(path):
    return hashlib.md5(pathlib.Path(path).read_bytes()).hexdigest()


def stats(con, path):
    return {
        "terms": con.execute("SELECT count(*) FROM terms").fetchone()[0],
        "feedback": con.execute("SELECT count(*) FROM feedback").fetchone()[0],
        "fts_data_bytes": con.execute(
            "SELECT coalesce(sum(length(block)),0) FROM terms_fts_data").fetchone()[0],
        "db_bytes": os.path.getsize(str(path)),
        "md5": md5(path),
    }


def feed_all(con, entries):
    out = []
    for it in entries:
        t0 = time.perf_counter()
        r = mb.feed(con, json.dumps([it], ensure_ascii=False), source=it["source"])
        out.append({"title": it["title"], "added": r.get("added"), "updated": r.get("updated"),
                    "total": r.get("total"), "warnings": r.get("warnings"),
                    "ms": round((time.perf_counter() - t0) * 1000.0, 2)})
    return out


def pick_regression(con):
    by_cat = {}
    for q, e, c in Q.REGRESSION_CANDIDATES:
        r = mb.ask(con, q)
        if (not r.get("refused")) and r.get("title") == e:
            by_cat.setdefault(c, []).append({"q": q, "expect": e, "cat": c, "score": r.get("score"),
                                             "title": r.get("title")})
    picked = []
    for cat, n in Q.REGRESSION_QUOTA:
        picked.extend(by_cat.get(cat, [])[:n])
    order = {q: i for i, (q, _e, _c) in enumerate(Q.REGRESSION_CANDIDATES)}
    picked.sort(key=lambda x: order[x["q"]])  # 与试跑一致：按候选表顺序
    return picked


def http_json(method, path, token, payload=None):
    data = None
    headers = {"X-Token": token}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(API_BASE + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_verify(token, expect_terms):
    out = {"api": API_BASE, "status": None, "ask": []}
    try:
        st = http_json("GET", "/api/status", token)
        out["status"] = st
        out["status_terms_match"] = (st.get("terms") == expect_terms)
        for q in HTTP_ASK_SAMPLES:
            a = http_json("POST", "/api/ask", token, {"text": q})
            out["ask"].append({"q": q, "refused": a.get("refused"), "score": a.get("score"),
                               "title": a.get("title")})
    except Exception as exc:  # 服务未启动等
        out["error"] = "%s: %s" % (type(exc).__name__, exc)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dryrun", action="store_true", help="在 _eval 副本上演练，不碰主库")
    ap.add_argument("--no-http", action="store_true")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    target = BASE / "_eval" / "webfeed2_apply_dryrun.sqlite3" if args.dryrun else MAIN_DB
    out_json = pathlib.Path(args.out) if args.out else (
        BASE / "_eval" / ("webfeed2_apply_dryrun_result.json" if args.dryrun
                          else "webfeed2_main_result.json"))
    if args.dryrun:
        shutil.copyfile(str(MAIN_DB), str(target))
    entries = json.loads(ENTRIES_JSON.read_text(encoding="utf-8"))
    assert len(entries) == 35

    con = mb.init_db(target)
    before = stats(con, target)

    # 1) 投喂前基线（本库自身）：40 条旧知识回归
    reg_base = pick_regression(con)
    assert len(reg_base) == 40, len(reg_base)
    if TRIAL_JSON.exists():
        trial = json.loads(TRIAL_JSON.read_text(encoding="utf-8"))
        trial_q = [x["q"] for x in trial["regression"]["items"]]
        assert [x["q"] for x in reg_base] == trial_q, "基线抽题与试跑不一致，停止"

    # 2) 逐条 feed
    feed_log = feed_all(con, entries)
    after = stats(con, target)

    # 3) 旧知识回归 40 条，逐一对比 refused/title/score
    reg = []
    for b in reg_base:
        r = mb.ask(con, b["q"])
        same = (r.get("refused") == False and r.get("title") == b["title"]
                and r.get("score") == b["score"])
        reg.append({"q": b["q"], "cat": b["cat"], "baseline": [b["score"], b["title"]],
                    "after": [r.get("score"), r.get("title")], "identical": same})

    # 4) 幂等：同一批 JSON 复喂
    refeed = feed_all(con, entries)
    after2 = stats(con, target)
    con.close()

    res = {
        "stage": "dryrun" if args.dryrun else "main",
        "db": str(target),
        "before": before, "after_feed": after, "after_refeed": after2,
        "feed_added": sum(x["added"] or 0 for x in feed_log),
        "feed_updated": sum(x["updated"] or 0 for x in feed_log),
        "feed_ms_sum": round(sum(x["ms"] for x in feed_log), 2),
        "feed_ms_max": max(x["ms"] for x in feed_log),
        "feed_log": feed_log,
        "regression": {"ok": sum(1 for x in reg if x["identical"]), "total": len(reg),
                       "items": reg},
        "refeed_added": sum(x["added"] or 0 for x in refeed),
        "refeed_updated": sum(x["updated"] or 0 for x in refeed),
        "idempotent": (sum(x["added"] or 0 for x in refeed) == 0
                       and sum(x["updated"] or 0 for x in refeed) == 0
                       and after2["fts_data_bytes"] <= after["fts_data_bytes"]
                       and after2["terms"] == after["terms"]),
    }

    # 5) HTTP 只读验证（仅正式库且未 --no-http）
    if (not args.dryrun) and (not args.no_http):
        token = TOKEN_PATH.read_text(encoding="utf-8").strip()
        res["http"] = http_verify(token, after["terms"])
    out_json.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("before:", before["terms"], before["fts_data_bytes"], before["db_bytes"], before["feedback"], before["md5"])
    print("after :", after["terms"], after["fts_data_bytes"], after["db_bytes"], after["feedback"], after["md5"])
    print("feed added=%d updated=%d total=%d ms_sum=%.2f max=%.2f" % (
        res["feed_added"], res["feed_updated"], after["terms"], res["feed_ms_sum"], res["feed_ms_max"]))
    print("regression identical %d/%d" % (res["regression"]["ok"], res["regression"]["total"]))
    print("idempotent:", res["idempotent"], "refeed added/updated:", res["refeed_added"], res["refeed_updated"])
    for x in reg:
        if not x["identical"]:
            print("  [REG DIFF]", x)
    if "http" in res:
        h = res["http"]
        print("http status:", h.get("status"), "match:", h.get("status_terms_match"))
        for a in h.get("ask", []):
            print("  http ask:", a)
        if h.get("error"):
            print("  http error:", h["error"])
    print("result ->", out_json)


if __name__ == "__main__":
    main()
