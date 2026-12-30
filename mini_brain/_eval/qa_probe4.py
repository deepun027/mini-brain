# -*- coding: utf-8 -*-
"""QA 探针 4：幂等/更新一致性、HTTP 反馈闭环、沙盒、长问句焦点。"""
import json
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402


def show(tag, v):
    print("[%s] %s" % (tag, json.dumps(v, ensure_ascii=False, default=str)[:420]))


print("===== A. feed 更新一致性：domain 变更 / 事实与关系同步 =====")
with tempfile.TemporaryDirectory() as td:
    con = mb.init_db(pathlib.Path(td) / "a.sqlite3")
    j1 = json.dumps([{"title": "测试条", "domain": "域A", "definition": "定义内容第一版"}], ensure_ascii=False)
    show("feed1", mb.feed(con, j1))
    j2 = json.dumps([{"title": "测试条", "domain": "域B", "definition": "定义内容第一版"}], ensure_ascii=False)
    show("feed2(仅domain改域B)", mb.feed(con, j2))
    show("domain实际值", con.execute("select domain from terms where title='测试条'").fetchone()[0])
    show("feed3(同j2重放)", mb.feed(con, j2))
    show("feed4(同j2重放)", mb.feed(con, j2))

    # 关系/事实/链接更新
    mb.feed(con, "丙素：虚构激素。特征是丙素不足会导致甲病发作。\n甲病：虚构疾病。特征是甲病会发热。\n")
    show("links(before)", [tuple(r) for r in con.execute("select src_id,dst_id,rel from term_links")])
    show("feed改丙素定义(去掉因果)", mb.feed(con, "丙素：虚构激素。特征是丙素是一种激素。\n"))
    show("links(after)", [tuple(r) for r in con.execute("select src_id,dst_id,rel from term_links")])
    show("relations(after)", [tuple(r) for r in con.execute("select src_id,cue,cause,effect from term_relations")])

    # 重建幂等
    n0 = con.execute("select count(*) from term_facts").fetchone()[0]
    r0 = con.execute("select count(*) from term_relations").fetchone()[0]
    l0 = con.execute("select count(*) from term_links").fetchone()[0]
    show("facts_rebuild", mb.facts_rebuild(con))
    show("relations_rebuild", mb.relations_rebuild(con))
    show("links_rebuild", mb.links_rebuild(con))
    n1 = con.execute("select count(*) from term_facts").fetchone()[0]
    r1 = con.execute("select count(*) from term_relations").fetchone()[0]
    l1 = con.execute("select count(*) from term_links").fetchone()[0]
    show("counts facts/rel/links", [[n0, n1], [r0, r1], [l0, l1]])
    # 悬挂 id 检查
    show("悬挂 facts", con.execute("select count(*) from term_facts where term_id not in (select id from terms)").fetchone()[0])
    show("悬挂 links", con.execute("select count(*) from term_links where src_id not in (select id from terms) or dst_id not in (select id from terms)").fetchone()[0])
    con.close()

print("\n===== B. feed atomic=True 边界 =====")
with tempfile.TemporaryDirectory() as td:
    con = mb.init_db(pathlib.Path(td) / "b.sqlite3")
    t2 = "原子条：这是第一句足够长的定义内容说明。这是第二句足够长的特征补充说明。"
    show("atomic feed(2句)", mb.feed(con, t2, atomic=True))
    show("titles", [r[0] for r in con.execute("select title from terms order by id")])
    t1 = "原子条：这是第一句足够长的定义内容说明。"
    show("atomic feed(缩短为1句)", mb.feed(con, t1, atomic=True))
    show("titles after shrink", [r[0] for r in con.execute("select title from terms order by id")])
    show("atomic feed(重放t1)", mb.feed(con, t1, atomic=True))
    con.close()

print("\n===== C. --clear 后残留检查（临时库） =====")
with tempfile.TemporaryDirectory() as td:
    p = pathlib.Path(td) / "c.sqlite3"
    con = mb.init_db(p)
    mb.feed(con, "丙素：虚构激素。特征是丙素不足会导致甲病发作。\n甲病：虚构疾病。特征是甲病会发热。\n")
    con.close()
    out = subprocess.run([sys.executable, str(BASE / "mini_brain.py"), "--db", str(p), "--clear"],
                         capture_output=True, text=True, encoding="utf-8")
    show("CLI --clear", out.stdout.strip() or out.stderr[-200:])
    con = sqlite3.connect(str(p)); con.row_factory = sqlite3.Row
    for t in ("terms", "terms_fts", "term_facts", "term_relations", "term_links"):
        show("after clear count " + t, con.execute("select count(*) from " + t).fetchone()[0])
    con.close()

print("\n===== D. HTTP 反馈闭环（临时库 + 随机端口，不触碰 5392/5398） =====")
with tempfile.TemporaryDirectory() as td:
    con = mb.init_db(pathlib.Path(td) / "d.sqlite3")
    mb.feed(con, "番茄：一种常见蔬果，富含番茄红素，特征是可生食也可烹饪。\n"
                 "丙素：虚构激素。特征是丙素不足会导致甲病发作。\n"
                 "甲病：虚构疾病。特征是甲病会发热。\n")
    old_id = con.execute("select id from terms where title='番茄'").fetchone()[0]
    srv = mb.make_handler, None
    from http.server import ThreadingHTTPServer
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), mb.make_handler(con, "qa-token"))
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()

    def post(path, body_bytes, token="qa-token"):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=body_bytes,
                                     method="POST", headers={"X-Token": token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")[:200]
        except Exception as e:
            return "ERR", "%s: %s" % (type(e).__name__, str(e)[:100])

    show("反馈覆盖既有词条 番茄", post("/api/feedback", json.dumps({"query": "番茄是什么", "definition": "反馈覆盖的定义内容", "auto_add": True}, ensure_ascii=False).encode("utf-8")))
    new_id = con.execute("select id from terms where title='番茄'").fetchone()[0]
    show("番茄 id old->new", [old_id, new_id])
    show("残留 term_facts(old_id)", con.execute("select count(*) from term_facts where term_id=?", (old_id,)).fetchone()[0])
    show("残留 term_relations(old_id)", con.execute("select count(*) from term_relations where src_id=?", (old_id,)).fetchone()[0])
    show("残留 term_links(old_id)", con.execute("select count(*) from term_links where src_id=? or dst_id=?", (old_id, old_id)).fetchone()[0])
    show("悬挂 links(全库)", con.execute("select count(*) from term_links where src_id not in (select id from terms) or dst_id not in (select id from terms)").fetchone()[0])
    show("残留 terms_fts(old_id)", con.execute("select count(*) from terms_fts where rowid=?", (old_id,)).fetchone()[0])
    show("新词条 links(作src/dst)", con.execute("select count(*) from term_links where src_id=? or dst_id=?", (new_id, new_id)).fetchone()[0])
    show("反馈新增词问 番茄是什么", post("/api/ask", json.dumps({"text": "番茄是什么"}, ensure_ascii=False).encode("utf-8")))

    # 非 dict JSON body
    show("POST /api/ask body=[1,2]", post("/api/ask", b"[1,2]"))
    show("POST /api/ask body=\"str\"", post("/api/ask", b'"str"'))
    show("POST /api/sandbox 非法JSON", post("/api/sandbox", b"{bad"))
    show("POST /api/ask text=list", post("/api/ask", json.dumps({"text": ["a", "b"]}).encode("utf-8")))
    httpd.shutdown()
    httpd.server_close()
    con.close()

print("\n===== E. 沙盒 =====")
def sb(label, code, expr=""):
    t = time.perf_counter()
    try:
        r = mb.run_sandbox(code, expr)
    except Exception as e:
        r = {"EXC": type(e).__name__, "msg": str(e)[:100]}
    dt = time.perf_counter() - t
    print("[%-26s] %.2fs %s" % (label, dt, json.dumps(r, ensure_ascii=False, default=str)[:170]))

sb("import", "import os\nos.system('echo hi')")
sb("属性访问", "x = ().__class__")
sb("while", "i=0\nwhile i<10:\n    i+=1")
sb("def递归", "def f(n):\n    return 1 if n<2 else f(n-1)+f(n-2)\nprint(f(30))")
sb("lambda", "f = lambda x: x+1")
sb("超大指数常量", "x = 2 ** 100000")
sb("指数二次方", "x = 9 ** 100\ny = x ** 100\nprint(len(str(y)))")
sb("字符串乘法1e8", "s = 'a' * 100000000\nprint(len(s))")
sb("字符串乘法10**8", "s = 'a' * (10 ** 8)\nprint(len(s))")
sb("列表乘法1e7", "x = [0] * 10000000\nprint(len(x))")
sb("range非常量", "n = 100000\nprint(len(list(range(10000000))))")
sb("for range(10**9)", "for i in range(10 ** 9):\n    pass\nprint('done')")
sb("嵌套循环", "c=0\nfor i in range(10000):\n    for j in range(10000):\n        c+=1\nprint(c)")
sb("空值", None)
sb("NUL字节", "x = 1\x00\ny = 2")
sb("超大整数字面量", "x = " + "9" * 5000)
sb("深层括号300", "x = " + "(" * 300 + "1" + ")" * 300)
sb("深层括号3000", "x = " + "(" * 3000 + "1" + ")" * 3000)
sb("长加法链2000", "x = " + "+".join(["1"] * 2000))
sb("__builtins__读取", "print(len(__builtins__))\nprint(__builtins__['print']('escape-stdout'))")
sb("call_expr正常", "total=0\nfor i in range(1,11):\n    total+=i", "total")
sb("call_expr查属性", "x=1", "x.__class__")
