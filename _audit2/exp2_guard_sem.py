# -*- coding: utf-8 -*-
"""审计实验2/3: guard 误伤 + semantic（挂项目 semantic_kb）"""
import sys, shutil, tempfile, pathlib
sys.path.insert(0, r'C:/Users/admin/WorkBuddy/2026-12-30-20-25-56/mini_brain')
import mini_brain as mb

tmp = tempfile.mkdtemp(prefix="mb_a2_")
con = mb.init_db(pathlib.Path(tmp) / "kb.sqlite3")
feed_text = """星弦引擎：星弦引擎是2026年发布的推理框架，由星弦公司研制。特点是低延迟高吞吐。
朊病毒：朊病毒是一种错误折叠的蛋白质，能够引起克雅氏病。
嫦娥三号：嫦娥三号是中国的月球探测器，2013年着陆月面。
九章：九章是中国研制的量子计算原型机。
公式：公式是用数学符号表达两个量之间关系的式子。
订金：订金是预付款的一种，不具担保性质。"""
print(mb.feed(con, feed_text))

sem = mb.open_semantic()
print("semantic =", sem is not None)

def ask(q):
    r = mb.ask(con, q, semantic=sem)
    print("q=%r -> ok=%s title=%r score=%s sem=%s" % (
        q, r.get("ok"), r.get("title"), r.get("score"),
        (r.get("semantic") or {}).get("type") or (r.get("evidence") or {}).get("layer") or ""))
    return r

print("\n--- B. guard 误伤测试（合法问句应命中） ---")
ask("星弦引擎2024年有什么新功能")
ask("星弦引擎2024年的进展")
ask("2024年星弦引擎的进展")
ask("星弦引擎2024年发布时的性能")
ask("朊病毒2024年的研究进展")
ask("朊病毒研究结果如何")

print("\n--- C. semantic 拼音纠错: 真词保护 ---")
ask("订金和定金的区别")
ask("订金是什么")
ask("共事是什么")     # 若「共事」不在语义库词典 → 可能被纠成「公式」？
ask("攻势是什么")
ask("工时是什么")

print("\n--- D. semantic 同义两跳 ---")
ask("西红柿是什么")
ask("圣女果是什么")

print("\n--- E. 别名/同音改写是否把对的改错 ---")
ask("朊病毒是什么")   # 库内真标题 → 不改写

sem.close()
shutil.rmtree(tmp, ignore_errors=True)
print("\ntmp cleaned")
