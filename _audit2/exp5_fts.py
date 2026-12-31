# -*- coding: utf-8 -*-
"""审计实验5: kb.py FTS 召回缺口 + fts_upsert 一致性 + bm25；实验6: 内置库伪专名 relax 放行"""
import sys, shutil, tempfile, pathlib
sys.path.insert(0, r'C:/Users/admin/WorkBuddy/2026-12-30-20-25-56/mini_brain')
import mini_brain as mb
from mini_brain_pkg.kb import ngram_tokens
from mini_brain_pkg.rank import fts_candidates

tmp = tempfile.mkdtemp(prefix="mb_a5_")
con = mb.init_db(pathlib.Path(tmp) / "kb.sqlite3")
feed_text = """氢能源：氢能源是通过氢的化学反应产生能量的清洁能源。
水杯：水杯是盛水的容器。
C919：C919是中国自主研制的大型客机。
水星：水星是离太阳最近的行星。"""
print(mb.feed(con, feed_text))

def ft(q):
    toks = ngram_tokens(q)
    cands = fts_candidates(con, mb.normalize(q))
    print("q=%r toks=%s fts_cands=%s" % (q, toks, cands))

print("--- I. FTS 召回 ---")
ft("氢")       # 单字查「氢能源」：召回?
ft("水")       # 单字查「水杯/水星」
ft("客机")     # 在「C919」的 keywords? 无 → 定义里有
ft("c919")
ft("C919大飞机")
ft("2024年氢能源大会")
ft("大型客机")

print("--- J. fts_upsert UPDATE 一致性 ---")
mb.feed(con, "水杯：水杯是盛水的一种带把手的容器。", source="用户导入")  # 更新水杯定义
row = con.execute("SELECT id FROM terms WHERE title='水杯'").fetchone()
frow = con.execute("SELECT definition FROM terms_fts WHERE rowid=?", (row[0],)).fetchone()
print("fts definition after update:", (frow[0] or "")[:40], "| contains 把手:", "把手" in (frow[0] or ""))
# 大小写更新
mb.feed(con, "C919：C919是中国自主研发的大客机。", source="用户导入")
frow = con.execute("SELECT title FROM terms_fts WHERE rowid=?", (row[0],)).fetchone()
print("c919 fts row still at same rowid:", bool(frow))

print("--- K. 内置库伪专名 + 意图relax放行（vector.py _hint_residue_safe）---")
builtin = mb.init_db(mb.mini_brain_pkg.config.BUILTIN_PATH) if hasattr(mb, 'mini_brain_pkg') else None
import mini_brain as _m
bp = pathlib.Path(r'C:/Users/admin/WorkBuddy/2026-12-30-20-25-56/mini_brain/data/builtin_kb.sqlite3')
from mini_brain_pkg.sandbox import open_db_ro
bcon = open_db_ro(str(bp))
vkb = mb.open_vector(neural=True)
def ask2(q):
    r = mb.ask(con, q, builtin=bcon, vector=vkb)
    print("q=%r -> ok=%s title=%r domain=%r score=%s" % (
        q, r.get("ok"), r.get("title"), r.get("domain"), r.get("score")))
    return r
# 伪专名=真实词(OOV残段)+内置短标题？先找内置短标题
rows = bcon.execute("SELECT title,domain FROM terms WHERE length(title)<=3 LIMIT 8").fetchall()
print("builtin short titles sample:", [(r[0], r[1]) for r in rows])
ask2("量子玄冥镜匣是什么")   # 残段全 OOV → _hint_residue_safe 可能放行内置「量子」？
ask2("玄冥镜匣量子是什么")
vkb.close()
shutil.rmtree(tmp, ignore_errors=True)
print("\ntmp cleaned")
