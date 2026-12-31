#!/usr/bin/env python3
"""三方扫描修复验收（2026-12-31）：覆盖三个子智能体确认的 bug 修复。

运行：python _eval/scan_fix_verify.py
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
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import mini_brain as mb  # noqa: E402

_PASS = [0]
_FAIL = [0]


def check(cid, name, cond, detail=""):
    if cond:
        _PASS[0] += 1
        print("PASS %s %s" % (cid, name))
    else:
        _FAIL[0] += 1
        print("FAIL %s %s  %s" % (cid, name, str(detail)[:160]))


def main():
    tmp = pathlib.Path(tempfile.mkdtemp())
    con = mb.init_db(tmp / "m.sqlite3")

    # ---------- S-1 包模式：会话比较省略问句（原 NameError 崩溃） ----------
    code = (
        "import sys; sys.path.insert(0, r'%s');\n"
        "import mini_brain_pkg.kb as kb, mini_brain_pkg.session as ss\n"
        "from mini_brain_pkg.ask import ask\n"
        "con = kb.init_db(__import__('pathlib').Path(r'%s') / 'p.sqlite3')\n"
        "kb.feed(con, '雾铃草：一种虚构植物，特征是月相亏时释放银色孢子。')\n"
        "s = ss.Session('t1')\n"
        "r1 = ask(con, '雾铃草是什么', session=s)\n"
        "r2 = ask(con, '和番茄比哪个大', session=s)\n"
        "print('OK', r2.get('ok'), r2.get('context', {}).get('kind'))\n" % (BASE, tmp)
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=60)
    check("S-01", "包模式 比较省略问句不再 NameError",
          "OK True" in r.stdout, r.stderr[-200:] if r.returncode else r.stdout[-100:])

    # ---------- S-2 XSS：esc 全量转义 + renderBatch 走 esc ----------
    import mini_brain_pkg.server as srv_mod
    page = srv_mod.PAGE
    check("S-02", "esc() 转义引号（&quot;/&#39;）",
          "replace(/\"/g,'&quot;')" in page and "replace(/'/g,'&#39;')" in page)
    check("S-02b", "renderBatch 对 title/domain/warnings/skipped 全部 esc",
          "esc(it.title)" in page and "esc(it.domain)" in page
          and "esc(it.warnings[0])" in page and "esc(d.skipped_lines.join('；'))" in page)

    # ---------- S-3/S-4 HTTP：text 非字符串 400、超大 body 400 ----------
    con2 = mb.init_db(pathlib.Path(tmp) / "h.sqlite3")
    bi = mb.open_db_ro(BASE / "data" / "builtin_kb.sqlite3") if (BASE / "data" / "builtin_kb.sqlite3").exists() else None
    h = mb.make_handler(con2, "tk", builtin=bi, db_path=pathlib.Path(tmp) / "h.sqlite3")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), h)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.2)
    H = {"X-Token": "tk", "Content-Type": "application/json"}

    def post_raw(obj, cap=None):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        for attempt in range(3):  # Windows 时序竞态（WinError 10053）偶发，重试消抖
            try:
                req = urllib.request.Request("http://127.0.0.1:%d/api/feed_batch" % port,
                                             data=data, headers=H, method="POST")
                return json.load(urllib.request.urlopen(req, timeout=30))
            except urllib.error.HTTPError as e:
                return {"_status": e.code, "body": json.loads(e.read().decode())}
            except (ConnectionError, ConnectionAbortedError):
                if attempt == 2:
                    raise
                time.sleep(0.3)

    d = post_raw({"text": [{"title": "x"}, {"title": "y"}]})
    check("S-03", "feed_batch text 非字符串 → 400", d.get("_status") == 400, d)
    n0 = con2.execute("SELECT count(*) FROM terms").fetchone()[0]
    d = post_raw({"text": "<img src=x onerror=alert(1)>：测试定义，特征是含注入。"})
    n1 = con2.execute("SELECT count(*) FROM terms").fetchone()[0]
    check("S-03b", "含 XSS payload 的文本行仍可正常入库（内容不解释）",
          d.get("ok") and n1 == n0 + 1 and d["items"][0]["title"].startswith("<img"), d.get("items"))
    big = "x" * (2 * 1024 * 1024 + 100)
    req = urllib.request.Request("http://127.0.0.1:%d/api/ask" % port,
                                 data=json.dumps({"text": big}).encode(),
                                 headers=H, method="POST")
    try:
        urllib.request.urlopen(req, timeout=30)
        check("S-04", "超大 body → 400", False, "未报错")
    except urllib.error.HTTPError as e:
        check("S-04", "超大 body → 400", e.code == 400, e.code)
    # feed_batch 多条后 term_links 仍正确（单次重建）
    d = post_raw({"text": json.dumps([
        {"title": "扫描甲", "definition": "扫描甲是一种测试实体，特征是含扫描甲。"},
        {"title": "扫描乙", "definition": "扫描乙由扫描甲引起，特征是含扫描乙。"}], ensure_ascii=False)})
    links = con2.execute("SELECT count(*) FROM term_links").fetchone()[0]
    check("S-05", "批量投喂后关系图正常（单次重建）", d.get("ok") and links >= 1,
          "links=%s" % links)
    srv.shutdown()

    # ---------- S-6 llm_bridge timeout 配错回退 ----------
    os.environ["MB_LLM_TIMEOUT"] = "abc"
    import llm_bridge
    check("S-06", "MB_LLM_TIMEOUT 非数字 → 回退 20", llm_bridge.config()["timeout"] == 20.0)
    os.environ.pop("MB_LLM_TIMEOUT", None)

    # ---------- S-7 cli --intent-db 透传（签名级） ----------
    import inspect
    import mini_brain_pkg.vector as vec_mod
    check("S-07", "open_vector/enable_neural 支持 intent_path",
          "intent_path" in inspect.signature(vec_mod.open_vector).parameters
          and "intent_path" in inspect.signature(vec_mod.VectorKB.enable_neural).parameters)
    cli_src = (BASE / "mini_brain_pkg" / "cli.py").read_text(encoding="utf-8")
    check("S-07b", "cli --intent-db 透传 open_vector",
          "intent_path=args.intent_db" in cli_src and "global INTENT_PATH" not in cli_src)

    # ---------- S-8 confidence / valid_until / JSON 失败 / 行内置信 ----------
    r = mb.feed(con, '[{"title":"零置信","definition":"d1","confidence":0}]')
    v = con.execute("SELECT confidence FROM terms WHERE title='零置信'").fetchone()[0]
    check("S-08", "confidence=0 保留不再改写 1.0", abs(v) < 1e-9, v)
    r = mb.feed(con, '[{"title":"越界","definition":"d2","confidence":2.5}]')
    v = con.execute("SELECT confidence FROM terms WHERE title='越界'").fetchone()[0]
    check("S-08b", "confidence 越界截断+警告",
          abs(v - 1.0) < 1e-9 and any("超出" in w for w in r["warnings"]), (v, r["warnings"]))
    r = mb.feed(con, '[{"title":"非法日期","definition":"d3","valid_until":"2027-13-45"}]')
    check("S-08c", "非法 valid_until 显式警告",
          any("valid_until 非法" in w for w in r["warnings"]), r["warnings"])
    r = mb.feed(con, '[{"title":')
    check("S-08d", "JSON 解析失败明确警告不落行解析",
          r["added"] == 0 and len(r["warnings"]) == 1 and "JSON" in r["warnings"][0], r["warnings"])
    r = mb.feed(con, "行内词条：验证词条，特征是含行内。置信:2.5")
    v = con.execute("SELECT confidence FROM terms WHERE title='行内词条'").fetchone()[0]
    check("S-08e", "行内 置信:2.5 截断+警告",
          abs(v - 1.0) < 1e-9 and any("置信" in w for w in r["warnings"]), (v, r["warnings"]))

    # ---------- S-9 calc 负数/小数/平方根/浮点显示 ----------
    check("S-09", "-5的阶乘 → 拒答", mb.try_calc("-5的阶乘") is None, mb.try_calc("-5的阶乘"))
    check("S-09b", "0.5的阶乘 → 拒答", mb.try_calc("0.5的阶乘") is None)
    check("S-09c", "-4的平方根 → 拒答（不再答平方16）", mb.try_calc("-4的平方根") is None)
    r = mb.try_calc("9的平方根")
    check("S-09d", "9的平方根 = 3", r is not None and "**3**" in r["reply"], (r or {}).get("reply"))
    r = mb.try_calc("-4的平方")
    check("S-09e", "-4的平方 = 16（负底数平方合法）", r is not None and "**16**" in r["reply"])
    r = mb.try_calc("5的阶乘")
    check("S-09f", "5的阶乘 = 120（回归）", r is not None and "**120**" in r["reply"])
    r = mb.try_calc("0.1+0.2")
    check("S-09g", "0.1+0.2 显示 0.3 无浮点伪影",
          r is not None and "0.30000000000000004" not in r["reply"] and "**0.3**" in r["reply"],
          (r or {}).get("reply"))
    r = mb.try_calc("2的-3次方")
    check("S-09h", "2的-3次方 = 0.125", r is not None and "0.125" in r["reply"], (r or {}).get("reply"))

    # ---------- S-10 端口占用友好报错 ----------
    # cli 没有 main_entry 包装，改用子进程跑完整 CLI（会因端口占用 SystemExit）
    r2 = subprocess.run([sys.executable, "-m", "mini_brain_pkg", "--serve", "--port", str(port),
                         "--db", str(tmp / "z.sqlite3")], cwd=str(BASE),
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    check("S-10", "端口被占用 → SystemExit 友好报错",
          "端口" in (r2.stderr + r2.stdout) and r2.returncode != 0,
          (r2.stderr[-150:] or r2.stdout[-150:]))

    con.close()
    shutil.rmtree(tmp, ignore_errors=True)
    print("SUMMARY: PASS=%d FAIL=%d" % (_PASS[0], _FAIL[0]))
    return 0 if _FAIL[0] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
