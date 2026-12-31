# -*- coding: utf-8 -*-
"""Test 4: session 边界探测（SqliteSessionStore + 并发）"""
import sys, json, shutil, tempfile, threading, sqlite3, traceback
sys.path.insert(0, r'C:/Users/admin/WorkBuddy/2026-12-30-20-25-56/mini_brain')
import mini_brain as mb

tmp = tempfile.mkdtemp(prefix="mb_test4_")
spath = tmp + "/sessions.sqlite3"

def w(name, fn):
    try:
        fn()
        print(f"[{name}] OK")
    except Exception as e:
        print(f"[{name}] CRASH {type(e).__name__}: {e}")
        traceback.print_exc(limit=3)

st = mb.SqliteSessionStore(spath, ttl_days=7.0)

# 1. 特殊字符 sid
weird_sids = ["", " ", "a/b/c", "a'--DROP TABLE", "中文sid🎉", "x" * 10000, "a\nb", "\x00null"]
for sid in weird_sids:
    def f(sid=sid):
        s = st.get(sid)
        s.add("测试问句", {"ok": True, "title": "测试词", "intent": "definition"})
        h = st.history(sid)
        assert h, "history empty after add"
        st.reset(sid)
    w(f"sid={sid[:20]!r}{'(len=%d)' % len(sid) if len(sid) > 20 else ''}", f)

# 2. reset 不存在 sid / get(create=False) 不存在
w("reset-nonexistent", lambda: st.reset("no-such-sid"))
w("get-nonexistent", lambda: (st.get("no-such", create=False), st.history("no-such")))

# 3. payload 损坏行
def corrupt():
    con = sqlite3.connect(spath)
    con.execute("INSERT INTO sessions(sid,topic,created_at,updated_at,payload) VALUES (?,?,?,?,?)",
                ("broken1", "t", 0, __import__('time').time(), "这不是JSON{{{"))
    con.commit(); con.close()
    s = st.get("broken1")
    print("  broken1 turns =", s.turns, "topic =", s.topic)
    s.add("问题", {"ok": True, "title": "词", "intent": "definition"})
    h = st.history("broken1")
    print("  after add history len =", len(h))
corrupt()
print("[payload-corrupt] done")

# payload 为 JSON 数组（非对象）/ turns 不是列表 / turn 不是 dict
def corrupt2():
    con = sqlite3.connect(spath)
    con.execute("INSERT INTO sessions(sid,topic,created_at,updated_at,payload) VALUES (?,?,?,?,?)",
                ("broken2", "t", 0, __import__('time').time(), '[1,2,3]'))
    con.execute("INSERT INTO sessions(sid,topic,created_at,updated_at,payload) VALUES (?,?,?,?,?)",
                ("broken3", "t", 0, __import__('time').time(), '{"turns": "notalist"}'))
    con.execute("INSERT INTO sessions(sid,topic,created_at,updated_at,payload) VALUES (?,?,?,?,?)",
                ("broken4", "t", 0, __import__('time').time(), '{"turns": [null, "str", 42]}'))
    con.commit(); con.close()
    for sid in ("broken2", "broken3", "broken4"):
        try:
            s = st.get(sid)
            print(f"  {sid} turns={s.turns!r:.120}")
            st.history(sid)
        except Exception as e:
            print(f"  {sid} CRASH on get/history: {type(e).__name__}: {e}")
corrupt2()
print("[payload-corrupt2] done")

# 4. TTL 边界：updated_at = now - ttl - 1 应失效
def ttl_edge():
    import time
    con = sqlite3.connect(spath)
    con.execute("INSERT INTO sessions(sid,topic,created_at,updated_at,payload) VALUES (?,?,?,?,?)",
                ("expired1", "t", 0, time.time() - 7.0 * 86400 - 1, '{"turns":[]}'))
    con.execute("INSERT INTO sessions(sid,topic,created_at,updated_at,payload) VALUES (?,?,?,?,?)",
                ("fresh1", "t", 0, time.time() - 7.0 * 86400 + 5, '{"turns":[]}'))
    con.commit(); con.close()
    print("  get(expired1, create=False) =", st.get("expired1", create=False))
    print("  get(fresh1, create=False) =", st.get("fresh1", create=False) is not None)
ttl_edge()
print("[ttl-edge] done")

# 5. 并发 get+save 多线程
def concurrency():
    st2 = mb.SqliteSessionStore(tmp + "/sessions2.sqlite3")
    errors = []
    def worker(i):
        try:
            for k in range(20):
                sid = "s%d" % (i % 8)
                s = st2.get(sid)
                s.add("q%d" % k, {"ok": True, "title": "词%d" % k, "intent": "definition"})
                st2.history(sid)
                if k % 5 == 0:
                    st2.reset("s%d" % (i % 8))
        except Exception as e:
            errors.append(repr(e))
    ts = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
    [t.start() for t in ts]; [t.join() for t in ts]
    print("  errors:", errors[:5] if errors else "none", "| count =", st2.count())
concurrency()
print("[concurrency] done")

# 6. TTL=0 边界
def ttl_zero():
    st3 = mb.SqliteSessionStore(tmp + "/sessions3.sqlite3", ttl_days=0)
    s = st3.get("sid0")
    s.add("q", {"ok": True, "title": "词", "intent": "definition"})
    print("  ttl=0: get(create=False) =", st3.get("sid0", create=False),
          "| history =", st3.history("sid0"))
ttl_zero()
print("[ttl-zero] done")

# 7. count 里 gc 之后 lock 的重入（RLock 应没问题）
w("count", lambda: print("  count =", st.count()))

st.close()
shutil.rmtree(tmp, ignore_errors=True)
print("\ntmp cleaned")
