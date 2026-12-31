# -*- coding: utf-8 -*-
"""Test 5/6: semantic/vector 边界 + ask 端到端（挂载项目只读 semantic/vector 库）"""
import sys, json, shutil, tempfile, traceback, pathlib
sys.path.insert(0, r'C:/Users/admin/WorkBuddy/2026-12-30-20-25-56/mini_brain')
import mini_brain as mb

tmp = tempfile.mkdtemp(prefix="mb_test5_")
con = mb.init_db(pathlib.Path(tmp) / "kb.sqlite3")
feed_text = """星弦引擎：星弦引擎是2026年发布的推理框架。特点是低延迟高吞吐。
甲城：甲城是2024年人口一百万的示范城市。
朊病毒：朊病毒是一种错误折叠的蛋白质，能够引起克雅氏病。"""
print(mb.feed(con, feed_text))

sem = mb.open_semantic()      # 只读挂载项目 data/semantic_kb.sqlite3
vkb = mb.open_vector()        # 只读挂载项目 data/vector_kb.sqlite3
print("semantic =", sem is not None, "vector =", vkb is not None)

def w(name, fn):
    try:
        fn()
    except Exception as e:
        print(f"[{name}] CRASH {type(e).__name__}: {e}")
        traceback.print_exc(limit=3)

def ask(q, session=None):
    t0 = __import__('time').perf_counter()
    try:
        r = mb.ask(con, q, semantic=sem, vector=vkb, session=session)
        dt = (__import__('time').perf_counter() - t0) * 1000
        keys_ok = all(k in r for k in ("ok", "score"))
        print(f"q={q!r:.80} -> ok={r.get('ok')} refused={r.get('refused')} intent={r.get('intent')} "
              f"title={r.get('title')!r} score={r.get('score')} keys_ok={keys_ok} ({dt:.0f}ms)")
        return r
    except Exception as e:
        print(f"q={q!r:.80} CRASH {type(e).__name__}: {e}")
        traceback.print_exc(limit=3)
        return None

QUERIES = [
    # 单字查询
    "星", "甲", "朊", "的", "它",
    # 纯数字查询
    "12345", "2024", "3.14",
    # emoji / 生僻字
    "🎉", "🎊🎉🎊", "䯂", "龘", "星弦引擎🎉", "朊病毒䯂龘",
    # 超长问句（500字）
    "请问" + "关于星弦引擎的" * 80 + "定义",
    # 混合
    "a", "A", "%", "null", "\\", "'", ";DROP TABLE terms;--",
    "星弦引擎的定义是什么",
    "朊病毒是什么",
    "甲城2024年人口多少",
    "什么是朊病毒",
]

for q in QUERIES:
    ask(q)

# 会话多轮 + 边界输入
w("session-flow", lambda: (
    ask("星弦引擎是什么", session=mb.Session("t1")),
    ask("它有什么特征", session=None),  # placeholder
))
s1 = mb.Session("t1")
ask("星弦引擎是什么", session=s1)
r = ask("它有什么特征", session=s1)
r = ask("🎉", session=s1)
r = ask("0.1+0.2", session=s1)
print("history turns =", len(s1.history()))

# 端到端：calc 结果结构检查
r = ask("100以内的质数有多少个")
print("calc keys:", sorted(r.keys()))

sem.close() if sem else None
vkb.close() if vkb else None
shutil.rmtree(tmp, ignore_errors=True)
print("\ntmp cleaned")
