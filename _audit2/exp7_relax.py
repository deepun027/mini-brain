# -*- coding: utf-8 -*-
"""实验7: 内置库伪专名 relax 放行（定向构造 _hint_residue_safe 绕过）"""
import sys, shutil, tempfile, pathlib
sys.path.insert(0, r'C:/Users/admin/WorkBuddy/2026-12-30-20-25-56/mini_brain')
import mini_brain as mb
from mini_brain_pkg.sandbox import open_db_ro

tmp = tempfile.mkdtemp(prefix="mb_a7_")
con = mb.init_db(pathlib.Path(tmp) / "kb.sqlite3")   # 空主库
bp = r'C:/Users/admin/WorkBuddy/2026-12-30-20-25-56/mini_brain/data/builtin_kb.sqlite3'
bcon = open_db_ro(bp)
rows = bcon.execute("SELECT title FROM terms WHERE length(title)=2 AND domain LIKE '内置百科' LIMIT 40").fetchall()
print("2字内置百科标题:", [r[0] for r in rows])
vkb = mb.open_vector(neural=True)
ik = vkb.intent
for q in ["黑洞玄冥镜匣是什么", "基因曦光鼎炉是什么", "鲸鱼燧岩炉鼎是什么"]:
    h = mb._intent_hint(q, vkb)
    # 找 builtin 里包含在 qn 里的标题
    qn = mb.normalize(q)
    hit = [r[0] for r in bcon.execute("SELECT title FROM terms WHERE instr(?, title)>0 LIMIT 5", (qn,))]
    safe = None
    for t in hit:
        safe = mb._hint_residue_safe(qn, t, vkb)
        print("  q=%r builtin_contain=%r intent=%s residue_safe(%s)=%s" % (q, hit, h and h.get("intent"), t, safe))
    r = mb.ask(con, q, builtin=bcon, vector=vkb)
    print("  -> ok=%s title=%r domain=%r score=%s sem=%s" % (
        r.get("ok"), r.get("title"), r.get("domain"), r.get("score"),
        (r.get("semantic") or {}).get("type")))
vkb.close()
shutil.rmtree(tmp, ignore_errors=True)
print("\ntmp cleaned")
