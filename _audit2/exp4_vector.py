# -*- coding: utf-8 -*-
"""审计实验4: vector _vec_gate / rerank 接管 / 意图 relax 端到端（挂项目 vector/neural/intent 库）"""
import sys, shutil, tempfile, pathlib
sys.path.insert(0, r'C:/Users/admin/WorkBuddy/2026-12-30-20-25-56/mini_brain')
import mini_brain as mb

tmp = tempfile.mkdtemp(prefix="mb_a4_")
con = mb.init_db(pathlib.Path(tmp) / "kb.sqlite3")
feed_text = """黑洞：黑洞是引力极强连光都无法逃脱的天体，由恒星坍缩形成。
史瓦西黑洞：史瓦西黑洞是不旋转不带电荷的最简单黑洞，由史瓦西解描述。
黑洞质量：黑洞质量通常为数倍到上百倍太阳质量，由吸积与并合增长。
量子力学：量子力学是描述微观粒子运动规律的物理理论，核心是波函数与不确定性原理。
石榴石：石榴石是一类硅酸盐矿物，常用作磨料与宝石。
谐振腔：谐振腔是使电磁波在其中振荡的空腔结构，用于激光与微波器件。
鲸鱼：鲸鱼是生活在海洋中用肺呼吸的胎生哺乳动物。
海豚：海豚是生活在海洋中的小型鲸类哺乳动物，聪明且群居。"""
print(mb.feed(con, feed_text))

vkb = mb.open_vector(neural=True)
print("vector =", vkb is not None, "neural =", vkb and vkb.neural is not None, "intent =", bool(vkb and vkb.intent))

def ask(q):
    r = mb.ask(con, q, vector=vkb)
    ev = r.get("evidence") or {}
    sem = r.get("semantic") or {}
    print("q=%r -> ok=%s title=%r score=%s sem_type=%s mode=%s repl=%s" % (
        q, r.get("ok"), r.get("title"), r.get("score"), sem.get("type"), sem.get("mode"),
        (sem.get("replaced") or {}).get("title")))
    if sem.get("type"):
        print("   label:", sem.get("label"))
    return r

print("\n--- F. rerank 接管是否把好结果换成坏结果 ---")
r1 = ask("史瓦西黑洞是什么")          # 期望：史瓦西黑洞（精确）不被接管
r2 = ask("不旋转且不带电荷的黑洞是什么")  # 描述式：期望史瓦西黑洞
r3 = ask("黑洞的引力来源是什么")       # 解释型：应不接管
r4 = ask("生活在海洋用肺呼吸的胎生动物是什么")  # 描述式：期望鲸鱼或海豚，别错接
r5 = ask("使电磁波振荡的空腔结构是什么")   # 期望谐振腔

print("\n--- G. 伪专名 + 问式词 意图 relax 放行测试 ---")
ask("量子石榴石谐振腔是什么")   # 伪专名：期望拒答，而不是拿量子/石榴石/谐振腔硬答
ask("量子力学石榴石谐振腔是什么")
ask("鲸鱼石榴谐振腔是什么")

print("\n--- H. _vec_gate 覆盖率边界 ---")
ask("黑洞质量是什么")
ask("黑洞质量")
ask("黑洞质量如何增长")

vkb.close()
shutil.rmtree(tmp, ignore_errors=True)
print("\ntmp cleaned")
