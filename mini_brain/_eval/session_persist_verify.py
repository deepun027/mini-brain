#!/usr/bin/env python3
"""会话持久化验收（差距4）：SqliteSessionStore 落盘 / 重启恢复 / TTL / 并发 / HTTP 端到端。

运行：python _eval/session_persist_verify.py
输出：SUMMARY: PASS=<n> FAIL=<m>
"""
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "_eval"))

import mini_brain as mb  # noqa: E402

_PASS = [0]
_FAIL = [0]


def check(cid, name, cond, detail=""):
    if cond:
        _PASS[0] += 1
        print("PASS %s %s" % (cid, name))
    else:
        _FAIL[0] += 1
        print("FAIL %s %s %s" % (cid, name, detail))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def api(url, token, method="GET", body=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"X-Token": token,
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def main():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="mb_sess_"))
    con = mb.init_db(tmp / "t.sqlite3")
    mb.feed(con, json.dumps([
        {"title": "青霉素", "definition": "青霉素是一种抗生素，由弗莱明发现。"},
        {"title": "阿司匹林", "definition": "阿司匹林是一种解热镇痛抗血小板药。"},
    ], ensure_ascii=False))

    # ---------- A 内存后端行为不变 ----------
    mem = mb.SessionStore(max_sessions=2)
    s = mem.get("u1")
    mb.ask(con, "青霉素是什么", session=s)
    check("S-01", "内存后端 add/history 不变", len(s.history()) == 1 and s.last_topic() == "青霉素")
    mem.get("u2"); mem.get("u3")
    check("S-02", "内存后端 LRU 上限", mem.count() == 2 and mem.get("u1", create=False) is None)
    mem.reset("u2")
    check("S-03", "内存后端 reset", mem.count() == 1)

    # ---------- B SQLite 落盘与重启恢复 ----------
    sdb = tmp / "sessions.sqlite3"
    st1 = mb.SqliteSessionStore(sdb)
    s = st1.get("userA")
    mb.ask(con, "青霉素是什么", session=s)
    import sqlite3 as sq
    db1 = sq.connect(str(sdb))
    rows = db1.execute("SELECT count(*) FROM sessions").fetchone()[0]
    db1.close()
    check("S-04", "add 后落盘（表有行）", rows == 1)
    st2 = mb.SqliteSessionStore(sdb)  # 模拟重启：全新实例
    s2 = st2.get("userA", create=False)
    check("S-05", "重启恢复历史", s2 is not None and len(s2.history()) == 1,
          s2.history() if s2 else "None")
    check("S-06", "重启恢复主题", s2 is not None and s2.last_topic() == "青霉素",
          s2.last_topic() if s2 else "None")
    r2 = mb.ask(con, "它是由谁发现的", session=s2)
    check("S-07", "恢复后上下文改写仍工作",
          (r2.get("context") or {}).get("resolved") == "青霉素是由谁发现的",
          (r2.get("context") or {}).get("resolved"))
    check("S-08", "恢复后继续累加轮次", len(s2.history()) == 2)

    # ---------- C TTL ----------
    db1 = sq.connect(str(sdb))
    db1.execute("UPDATE sessions SET updated_at=? WHERE sid='userA'",
                (time.time() - 8 * 86400,))
    db1.commit(); db1.close()
    st3 = mb.SqliteSessionStore(sdb)  # 新实例（缓存为空）
    check("S-09", "TTL 过期：count 不计", st3.count() == 0, st3.count())
    check("S-10", "TTL 过期：get 不恢复", st3.get("userA", create=False) is None)
    # S-09 建立的 st3（TTL 7 天）已在 init gc 时物理删除该行，这里先重建再回拨
    st3.save(st3.get("userA"))
    db1 = sq.connect(str(sdb))
    db1.execute("UPDATE sessions SET updated_at=? WHERE sid='userA'",
                (time.time() - (8 * 86400 - 120),))  # 8 天 TTL 内（差 2 分钟）
    db1.commit(); db1.close()
    st4b = mb.SqliteSessionStore(sdb, ttl_days=8)
    check("S-11", "TTL 8 天时仍可恢复", st4b.get("userA", create=False) is not None)
    st4b.close()

    # ---------- D 并发写 ----------
    st5 = mb.SqliteSessionStore(tmp / "conc.sqlite3")
    errs = []

    def worker(i):
        try:
            mycon = mb.init_db(tmp / "t.sqlite3")  # sqlite3 连接不可跨线程共用，各线程独立
            ss = st5.get("w%d" % i)
            for k in range(5):
                mb.ask(mycon, "青霉素是什么", session=ss)
            mycon.close()
        except Exception as e:
            errs.append(str(e))

    ths = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    ok_all = all(len(st5.history("w%d" % i)) == 5 for i in range(6))
    check("S-12", "6 线程并发写完整", not errs and ok_all, errs[:2])
    check("S-13", "并发后 count 正确", st5.count() == 6, st5.count())

    # ---------- E reset / 接口一致性 ----------
    st5.reset("w0")
    check("S-14", "reset 删除落盘行", st5.history("w0") == [] and st5.count() == 5)
    check("S-15", "get(create=False) 不创建", st5.get("nope", create=False) is None)
    st5.close(); st3.close(); st2.close(); st1.close()

    # ---------- F HTTP 端到端：跨进程重启恢复 ----------
    port = free_port()
    args_common = ["--db", str(tmp / "t.sqlite3"), "--sessions-db", str(tmp / "http.sqlite3"),
                   "--serve", "--port", str(port)]
    tok = mb.load_token(tmp / "t.sqlite3")  # 服务与测试读同一 token 文件
    base = "http://127.0.0.1:%d" % port

    def wait_up():
        for _ in range(40):
            try:
                api(base + "/api/status", tok)
                return True
            except Exception:
                time.sleep(0.3)
        return False

    p1 = subprocess.Popen([sys.executable, str(BASE / "mini_brain.py")] + args_common,
                          cwd=str(BASE), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        check("S-16", "服务1启动", wait_up())
        r = api(base + "/api/ask", tok, "POST", {"text": "青霉素是什么", "session": "httpA"})
        check("S-17", "服务1问答+会话", r.get("ok") and r.get("turn") == 1, r.get("reason"))
        st = api(base + "/api/status", tok)
        check("S-18", "status 报持久化后端", st.get("sessions_backend") == "SqliteSessionStore",
              st.get("sessions_backend"))
    finally:
        p1.terminate()
        p1.wait(timeout=10)
    p2 = subprocess.Popen([sys.executable, str(BASE / "mini_brain.py")] + args_common,
                          cwd=str(BASE), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        check("S-19a", "服务2(重启)启动", wait_up())
        h = api(base + "/api/session?session=httpA", tok)
        check("S-19", "服务2(重启)恢复历史", h.get("ok") and len(h.get("turns") or []) == 1,
              h)
        r2 = api(base + "/api/ask", tok, "POST", {"text": "它是由谁发现的", "session": "httpA"})
        check("S-20", "重启后上下文续问",
              (r2.get("context") or {}).get("resolved") == "青霉素是由谁发现的",
              (r2.get("context") or {}).get("resolved"))
    finally:
        p2.terminate()
        p2.wait(timeout=10)

    # ---------- G 无会话旧行为不变 ----------
    r = mb.ask(con, "青霉素是什么")
    check("S-21", "session=None 单轮不变", r.get("ok") and "turn" not in r)
    cli_src = (BASE / "mini_brain_pkg" / "cli.py").read_text(encoding="utf-8")
    check("S-22", "内存后端默认 --serve 可选（--sessions-memory 存在且接 SessionStore）",
          "--sessions-memory" in cli_src and "SessionStore()" in cli_src,
          "cli.py 缺 --sessions-memory 参数或内存后端构造")

    con.close()
    shutil.rmtree(tmp, ignore_errors=True)
    print("SUMMARY: PASS=%d FAIL=%d" % (_PASS[0], _FAIL[0]))
    return 0 if _FAIL[0] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
