# -*- coding: utf-8 -*-
"""实验8: 定位 G 案例(伪专名标题包含)的打分明细 + rerank 接管反例尝试"""
import sys, shutil, tempfile, pathlib
sys.path.insert(0, r'C:/Users/admin/WorkBuddy/2026-12-30-20-25-56/mini_brain')
import mini_brain as mb

tmp = tempfile.mkdtemp(prefix="mb_a8_")
con = mb.init_db(pathlib.Path(tmp) / "kb.sqlite3")
feed_text = """黑洞：黑洞是引力极强连光都无法逃脱的天体，由恒星坍缩形成。
史瓦西黑洞：史瓦西黑洞是不旋转不带电荷的最简单黑洞，由史瓦西解描述。
黑洞质量：黑洞质量通常为数倍到上百倍太阳质量，由吸积与并合增长。
量子力学：量子力学是描述微观粒子运动规律的物理理论，核心是波函数与不确定性原理。
石榴石：石榴石是一类硅酸盐矿物，常用作磨料与宝石。
谐振腔：谐振腔是使电磁波在其中振荡的空腔结构，用于激光与微波器件。
鲸鱼：鲸鱼是生活在海洋中用肺呼吸的胎生哺乳动物。"""
mb.feed(con, feed_text)

def row_of(title):
    return dict(con.execute("SELECT * FROM terms WHERE title=?", (title,)).fetchone())

for q in ["量子石榴石谐振腔是什么", "鲸鱼石榴谐振腔是什么", "量子力学石榴石谐振腔是什么"]:
    qn = mb.normalize(q)
    print("q=%r qn=%r" % (q, qn))
    for t in ("石榴石", "谐振腔", "量子力学", "鲸鱼"):
        s, rs = mb.score_term(q, row_of(t))
        print("   %-6s %.4f %s" % (t, s, rs))

vkb = mb.open_vector(neural=True)
def ask(q):
    r = mb.ask(con, q, vector=vkb)
    sem = r.get("semantic") or {}
    print("q=%r -> ok=%s title=%r score=%s mode=%s repl=%s matched=%s" % (
        q, r.get("ok"), r.get("title"), r.get("score"), sem.get("mode"),
        (sem.get("replaced") or {}).get("title"),
        (r.get("evidence") or {}).get("matched_by")))
    return r
print("\n--- rerank 接管反例尝试 ---")
ask("超大质量黑洞是什么")
ask("最简单的黑洞是什么")
ask("由吸积与并合增长的黑洞质量是什么")
vkb.close()
shutil.rmtree(tmp, ignore_errors=True)
print("tmp cleaned")
