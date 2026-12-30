# -*- coding: utf-8 -*-
"""QA 探针 5：反馈覆盖残留、年份选择、单位文案、长问句、别名拒答泄露、主库脏边。"""
import http.server
import json
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import threading
import urllib.request

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402
MAIN_DB = BASE / "data" / "mini_brain.sqlite3"


def show(tag, v):
    print("[%s] %s" % (tag, json.dumps(v, ensure_ascii=False, default=str)[:420]))


print("===== A. feedback 覆盖既有词条：事实/关系/链接/FTS 残留 =====")
with tempfile.TemporaryDirectory() as td:
    con = mb.init_db(pathlib.Path(td) / "a.sqlite3")
    mb.feed(con, "甲城：虚构城市，面积1200平方公里。\n"
                 "丙素：虚构激素。特征是丙素不足会导致甲病发作。\n"
                 "甲病：虚构疾病。特征是甲病会发热。\n")
    old = {}
    for t in ("甲城", "丙素"):
        old[t] = con.execute("select id from terms where title=?", (t,)).fetchone()[0]
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), mb.make_handler(con, "qa"))
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def post(path, obj):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                     data=json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                                     method="POST", headers={"X-Token": "qa"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            return "ERR", "%s: %s" % (type(e).__name__, str(e)[:80])

    r1 = post("/api/feedback", {"query": "甲城是什么", "definition": "反馈新增的甲城定义", "auto_add": True})
    r2 = post("/api/feedback", {"query": "丙素为什么会导致甲病", "definition": "反馈新增的丙素定义", "auto_add": True})
    show("feedback 甲城", r1)
    show("feedback 丙素", r2)
    for t, oid in old.items():
        nid = con.execute("select id from terms where title=?", (t,)).fetchone()[0]
        show("%s id" % t, [oid, nid])
        for tbl, col in (("term_facts", "term_id"), ("term_relations", "src_id")):
            show("  %s 残留(old)" % tbl, con.execute("select count(*) from %s where %s=?" % (tbl, col), (oid,)).fetchone()[0])
        show("  term_links 残留(old)", con.execute("select count(*) from term_links where src_id=? or dst_id=?", (oid, oid)).fetchone()[0])
        show("  terms_fts 残留(old rowid)", con.execute("select count(*) from terms_fts where rowid=?", (oid,)).fetchone()[0])
        show("  新词条 facts/rel/links", [
            con.execute("select count(*) from term_facts where term_id=?", (nid,)).fetchone()[0],
            con.execute("select count(*) from term_relations where src_id=?", (nid,)).fetchone()[0],
            con.execute("select count(*) from term_links where src_id=? or dst_id=?", (nid, nid)).fetchone()[0]])
    show("全库悬挂 links", con.execute("select count(*) from term_links where src_id not in (select id from terms) or dst_id not in (select id from terms)").fetchone()[0])
    show("全库悬挂 relations", con.execute("select count(*) from term_relations where src_id not in (select id from terms)").fetchone()[0])
    show("全库悬挂 facts", con.execute("select count(*) from term_facts where term_id not in (select id from terms)").fetchone()[0])
    show("ask 甲城是什么", post("/api/ask", {"text": "甲城是什么"}))
    show("ask 甲病的根本原因", post("/api/ask", {"text": "甲病的根本原因是什么"}))
    httpd.shutdown(); httpd.server_close()
    con.close()

print("\n===== B. 比较：年份选择 / 效率单位 / 千分位数值比较 =====")
with tempfile.TemporaryDirectory() as td:
    con = mb.init_db(pathlib.Path(td) / "b.sqlite3")
    mb.feed(con, "甲器：虚构仪器，1998年首次发现，2020年量产。\n"
                 "乙器：虚构仪器，2001年首次发现，2015年量产。\n"
                 "效甲：虚构引擎，效率60%，功率100千瓦。\n"
                 "效乙：虚构引擎，效率85%，功率80千瓦。\n"
                 "甲城：虚构城市，面积1200平方公里。\n"
                 "丁城：虚构城市，面积12,000平方公里。\n")
    for q in ["甲器和乙器哪个首次发现更晚", "效甲和效乙哪个效率更高", "效甲和效乙哪个功率更大",
              "甲城和丁城哪个面积更大", "甲器和乙器哪个量产更早"]:
        r = mb.ask(con, q)
        show("Q:" + q, {k: r.get(k) for k in ("refused", "intent", "reason") if k in r} | {"line0": (r.get("reply") or "").splitlines()[0][:120], "cmp": {k: v for k, v in (r.get("compare") or {}).items() if k in ("attr", "winner", "diff", "diff_text")}})
    show("_fmt_diff(efficiency, 15)", mb._fmt_diff("efficiency", 15))
    show("_fmt_diff(transmittance, 30)", mb._fmt_diff("transmittance", 30))
    show("_fmt_diff(percent, 30)", mb._fmt_diff("percent", 30))
    con.close()

print("\n===== C. 主库副本：别名拒答回显规范标题 / 主库脏因果边 =====")
with tempfile.TemporaryDirectory() as td:
    p = pathlib.Path(td) / "m.sqlite3"
    shutil.copy2(str(MAIN_DB), str(p))
    con = mb.init_db(p)
    # 找 aliases 与 title 不同且别名>=2字的词条
    cands = []
    for r in con.execute("select id,title,aliases,keywords from terms"):
        for a in [x.strip() for x in (r["aliases"] or "").replace("、", ",").split(",") if x.strip()]:
            if len(a) >= 2 and mb.plain_norm(a) != mb.plain_norm(r["title"]) and mb.plain_norm(a) not in mb.plain_norm(r["title"]):
                cands.append((r["title"], a))
    print("别名≠标题样例:", cands[:12])
    for title, a in cands[:8]:
        for q in ["%s为什么" % a, "%s的根本原因是什么" % a]:
            r = mb.ask(con, q)
            if r.get("refused") and title in (r.get("reason") or "") and title not in q:
                show("泄露Q:" + q, {"refused": r.get("refused"), "intent": r.get("intent"), "reason": r.get("reason"), "keys": sorted(r.keys())})
    # 主库中带公式符号/套话的显式因果边
    junk = []
    for r in con.execute("select t.title, r.cue, r.cause, r.effect from term_relations r join terms t on t.id=r.src_id"):
        ce = r["cause"] + r["effect"]
        if mb._MATH_SYM.search(ce) or mb._BOILER.search(ce):
            junk.append((r["title"], r["cue"], r["cause"][:24], r["effect"][:24]))
    print("主库含公式符号/套话的因果边数:", len(junk), junk[:6])
    # 否定句因果边（主库）
    neg = []
    for r in con.execute("select t.title, r.cue, r.cause, r.effect from term_relations r join terms t on t.id=r.src_id"):
        if r["cause"].endswith("不") or "不会" in r["cause"] or "不能" in r["cause"] or "无法" in r["cause"]:
            neg.append((r["title"], r["cue"], r["cause"][:24], r["effect"][:24]))
    print("主库疑似否定被抽成正向因果边:", len(neg), neg[:8])
    con.close()
