# -*- coding: utf-8 -*-
"""QA 探针 2：主库副本上的打分细节（单字/纯数字/年份后缀/误命中归因）。"""
import json
import pathlib
import shutil
import sys
import tempfile

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402
MAIN_DB = BASE / "data" / "mini_brain.sqlite3"

with tempfile.TemporaryDirectory() as td:
    p = pathlib.Path(td) / "m.sqlite3"
    shutil.copy2(str(MAIN_DB), str(p))
    con = mb.init_db(p)
    qs = ["零", "龄", "a", "e", "1", "7", "的", "2025", "水2024年是什么", "九章四号2023年的成果是什么",
          "嫦娥五号2020年发射的任务是什么", "嫦娥五号是什么", "九章四号是什么", "水是什么",
          "西红柿为什么是甜的", "番茄为什么是甜的", "铃", "丝"]
    for q in qs:
        r = mb.ask(con, q)
        ev = r.get("evidence", {})
        print("Q=%-24s refused=%-5s score=%-6s title=%-20s by=%s" % (
            q, r.get("refused"), r.get("score"), r.get("title", ""),
            ev.get("matched_by", r.get("reason", ""))))
    # 看看有哪些词条标题/别名含“零”“的”
    print("\n-- 含 零/铃 的 title/keywords/aliases --")
    for r in con.execute("select id,title,keywords,aliases from terms"):
        hay = (r["title"] or "") + (r["keywords"] or "") + (r["aliases"] or "")
        if "零" in hay or "铃" in hay:
            print("  ", r["id"], r["title"], "| kw=", r["keywords"][:40], "| al=", r["aliases"][:40])
    print("\n-- score_term 单字“的”逐一前 5 --")
    rows = [dict(r) for r in con.execute("select * from terms")]
    sc = sorted(((mb.score_term("的", r, 0.0), r["title"]) for r in rows), key=lambda x: -x[0][0])[:5]
    for (s, reasons), t in sc:
        print("   %.3f %s %s" % (s, t, reasons))
    rows2 = [dict(r) for r in con.execute("select * from terms where title='AlphaProof：强化学习与形式化数学推理'")]
    for r in rows2:
        print("  AlphaProof terms:", mb.score_term("2025", r, 0.0))
        print("   hay:", mb._row_hay(r)[:300])
    con.close()
