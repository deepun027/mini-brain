#!/usr/bin/env python3
"""知识保鲜验收（差距6）：valid_until 降权/标注、revalidate 巡检与重抓、status/pipeline 集成。

运行：python _eval/freshness_verify.py
输出：SUMMARY: PASS=<n> FAIL=<m>
"""
import json
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import mini_brain as mb  # noqa: E402
import revalidate  # noqa: E402

_PASS = [0]
_FAIL = [0]


def check(cid, name, cond, detail=""):
    if cond:
        _PASS[0] += 1
        print("PASS %s %s" % (cid, name))
    else:
        _FAIL[0] += 1
        print("FAIL %s %s %s" % (cid, name, detail))


def main():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="mb_fresh_"))
    db = tmp / "t.sqlite3"
    con = mb.init_db(db)

    today = time.strftime("%Y-%m-%d")
    yesterday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
    tomorrow = time.strftime("%Y-%m-%d", time.localtime(time.time() + 86400))
    feed_txt = json.dumps([
        {"title": "青霉素", "definition": "青霉素是一种抗生素，由弗莱明发现。"},
        {"title": "旧疫苗", "definition": "旧疫苗是一种灭活疫苗制剂。", "valid_until": yesterday},
        {"title": "新疫苗", "definition": "新疫苗是一种mRNA疫苗制剂。", "valid_until": tomorrow},
        {"title": "今天到期", "definition": "今天到期是一个边界测试词条。", "valid_until": today},
        {"title": "低置信条目", "definition": "低置信条目是测试词条。", "confidence": 0.35},
    ], ensure_ascii=False)
    r = mb.feed(con, feed_txt)
    check("F-01", "feed 接受 valid_until/confidence 入库", r.get("added") == 5, r)

    # ---------- 日期解析 ----------
    ts_day = mb._parse_valid_date("2026-06-01")
    ts_dt = mb._parse_valid_date("2026-06-01 12:30:00")
    check("F-02", "纯日期解析=当天 23:59:59",
          ts_day is not None and time.strftime("%H:%M:%S", time.localtime(ts_day)) == "23:59:59")
    check("F-03", "日期时间解析", ts_dt is not None
          and time.strftime("%H:%M", time.localtime(ts_dt)) == "12:30")
    check("F-04", "非法日期返回 None", mb._parse_valid_date("不是日期") is None
          and mb._parse_valid_date("") is None)

    # ---------- 打分层降权与标注 ----------
    def ask(q):
        return mb.ask(con, q)

    r_ok = ask("青霉素是什么")
    ok_hit = [x for x in ((r_ok.get("evidence") or {}).get("matched_by") or []) if "过期" in str(x)]
    check("F-05", "未过期词条正常命中无标注", r_ok.get("ok") and not ok_hit, ok_hit)

    r_old = ask("旧疫苗是什么")
    old_hit = [x for x in ((r_old.get("evidence") or {}).get("matched_by") or []) if "过期" in str(x)]
    check("F-06", "过期词条仍可命中并标注已过期", r_old.get("ok") and bool(old_hit), old_hit)
    check("F-07", "过期标注含日期与倍率", bool(old_hit) and "×0.6" in old_hit[0], old_hit)

    # 同分对比：未过期版本应明显更高（构造同文本、不同有效期）
    con.execute("UPDATE terms SET valid_until=? WHERE title='旧疫苗'", (tomorrow,))
    con.commit()
    r_fresh = mb.ask(con, "旧疫苗是什么")
    con.execute("UPDATE terms SET valid_until=? WHERE title='旧疫苗'", (yesterday,))
    con.commit()
    check("F-08", "过期得分×0.6 数值生效",
          float(r_fresh.get("score") or 0) > float(r_old.get("score") or 0)
          and float(r_old.get("score") or 0) < 1.0,  # 降权把本应封顶 1.0 的分数压到 1.0 以下
          "%s vs %s" % (r_fresh.get("score"), r_old.get("score")))

    r_today = ask("今天到期是什么")
    today_hit = [x for x in ((r_today.get("evidence") or {}).get("matched_by") or [])
                 if "过期" in str(x)]
    check("F-09", "截止当天 23:59:59 前仍有效", r_today.get("ok") and not today_hit, today_hit)

    # 过期降权把弱命中进一步压向门槛：对照实验——同一问句，未过期 vs 过期的分数差
    con.execute("UPDATE terms SET valid_until=? WHERE title='旧疫苗'", (tomorrow,))
    con.commit()
    r_vivid = ask("旧疫苗是一种什么样的制剂")
    con.execute("UPDATE terms SET valid_until=? WHERE title='旧疫苗'", (yesterday,))
    con.commit()
    r_weak = ask("旧疫苗是一种什么样的制剂")
    check("F-10", "过期降权参与置信度门槛（弱命中场景对照）",
          float(r_weak.get("score") or 0) < float(r_vivid.get("score") or 0),
          "过期=%s vs 未过期=%s" % (r_weak.get("score"), r_vivid.get("score")))

    # 无 valid_until 的旧词条不受影响
    r_plain = ask("低置信条目是什么")
    plain_hit = [x for x in ((r_plain.get("evidence") or {}).get("matched_by") or [])
                 if "过期" in str(x)]
    check("F-11", "旧词条（无 valid_until）不受影响", r_plain.get("ok") and not plain_hit, plain_hit)

    # ---------- revalidate 巡检 ----------
    rep = revalidate.scan(db)
    titles = {x["title"] for x in rep["expired"]}
    check("F-12", "scan 过期清单", titles == {"旧疫苗"}, titles)
    low = {x["title"] for x in rep["low_conf"]}
    check("F-13", "scan 低置信清单", low == {"低置信条目"}, low)
    check("F-14", "scan 计数", rep["counts"]["expired"] == 1
          and rep["counts"]["low_conf"] == 1 and rep["counts"]["total"] == 5, rep["counts"])
    js = json.dumps(rep, ensure_ascii=False)
    check("F-15", "scan 报告可 JSON 序列化", "expired" in js and "counts" in js)

    # ---------- revalidate --refresh（本地 mock 页面） ----------
    changed_body = ["<html><body><h1>旧疫苗</h1><p>旧疫苗已于2026年停产，"
                    "被新型联合疫苗替代，不再使用灭活工艺。</p></body></html>"]
    same_body = ["<html><body><h1>青霉素</h1><p>青霉素是一种抗生素，由弗莱明发现，"
                 "用于治疗细菌感染。</p></body></html>"]

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = (changed_body if self.path == "/old" else same_body)[0].encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url_old = "http://127.0.0.1:%d/old" % port
    url_same = "http://127.0.0.1:%d/same" % port
    con.execute("UPDATE terms SET source=? WHERE title='旧疫苗'", (url_old,))
    con.execute("UPDATE terms SET source=? WHERE title='青霉素'", (url_same,))
    con.commit()

    rr = revalidate.refresh(db, timeout=5.0)
    ch = {x["title"]: x for x in rr["refreshed"]["changed"]}
    check("F-16", "refresh：正文变化降置信", "旧疫苗" in ch
          and ch["旧疫苗"]["new_confidence"] < ch["旧疫苗"]["old_confidence"], ch.get("旧疫苗"))
    check("F-17", "refresh：正文未变记 ok",
          rr["refreshed"]["counts"]["ok"] >= 1 and "青霉素" not in ch, rr["refreshed"]["counts"])
    new_conf = con.execute("SELECT confidence FROM terms WHERE title='旧疫苗'").fetchone()[0]
    check("F-18", "refresh 降级落库", abs(float(new_conf) - ch["旧疫苗"]["new_confidence"]) < 1e-6,
          new_conf)
    # 下限保护
    con.execute("UPDATE terms SET confidence=0.3 WHERE title='旧疫苗'")
    con.commit()
    rr2 = revalidate.refresh(db, timeout=5.0)
    ch2 = {x["title"]: x for x in rr2["refreshed"]["changed"]}
    check("F-19", "refresh 置信下限 0.3", ch2["旧疫苗"]["new_confidence"] >= 0.3,
          ch2.get("旧疫苗"))
    srv.shutdown()

    # ---------- CLI 报告落盘 ----------
    out = tmp / "report.json"
    p = subprocess.run([sys.executable, str(BASE / "revalidate.py"), "--db", str(db),
                        "--out", str(out)], capture_output=True, text=True, timeout=120)
    check("F-20", "revalidate CLI 退出码 0", p.returncode == 0, p.stderr[-160:])
    check("F-21", "CLI 报告落盘", out.exists() and "expired" in out.read_text(encoding="utf-8"))

    # ---------- /api/status expired_terms ----------
    port2 = (lambda s: (s.bind(("127.0.0.1", 0)), s.getsockname()[1], s.close())[1])(socket.socket())
    token = mb.load_token(db)
    srv2 = subprocess.Popen(
        [sys.executable, str(BASE / "mini_brain.py"), "--db", str(db),
         "--serve", "--port", str(port2), "--sessions-memory"],
        cwd=str(BASE), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        base = "http://127.0.0.1:%d" % port2
        up = False
        for _ in range(40):
            try:
                req = urllib.request.Request(base + "/api/status", headers={"X-Token": token})
                with urllib.request.urlopen(req, timeout=3) as resp:
                    st = json.loads(resp.read().decode())
                up = True
                break
            except Exception:
                time.sleep(0.3)
        check("F-22", "服务启动", up)
        check("F-23", "status 报 expired_terms", st.get("expired_terms") == 1, st.get("expired_terms"))
    finally:
        srv2.terminate()
        srv2.wait(timeout=10)

    # ---------- pipeline 集成 ----------
    p = subprocess.run([sys.executable, str(BASE / "pipeline.py"), "--db", str(db),
                        "--skip-semantic", "--skip-vector", "--skip-neural",
                        "--skip-feed-check"], capture_output=True, text=True, timeout=300)
    seg = p.stdout[p.stdout.find("===== 流水线汇总"):]
    js = seg[seg.find("{"): seg.rfind("}") + 1] if "{" in seg else ""
    try:
        obj = json.loads(js)
    except Exception:
        obj = {}
    rv = obj.get("revalidate") or {}
    check("F-24", "pipeline 汇总含 revalidate", p.returncode == 0
          and rv.get("counts", {}).get("expired") == 1, rv)

    # ---------- 副作用清点：feed 幂等（在全新库上重复投喂，不受测试中途改库影响） ----------
    con2 = mb.init_db(tmp / "idem.sqlite3")
    mb.feed(con2, feed_txt)
    r2 = mb.feed(con2, feed_txt)
    check("F-25", "feed 幂等不受新字段影响", r2.get("added") == 0 and r2.get("updated") == 0, r2)
    con2.close()

    # ---------- F-6 文本行保鲜字段（行内 有效至/置信） ----------
    r3 = mb.feed(con, "保鲜词条庚：文本行保鲜字段验证词条，特征是含庚。有效至:2027-06-30 置信:0.8")
    vu3 = con.execute("SELECT valid_until, confidence FROM terms WHERE title='保鲜词条庚'").fetchone()
    check("F-26", "文本行 有效至/置信 解析入库",
          r3.get("added") == 1 and vu3 and vu3[0].startswith("2027-06-30")
          and abs(vu3[1] - 0.8) < 1e-9, str(tuple(vu3) if vu3 else None))
    r4 = mb.feed(con, "保鲜词条庚：文本行保鲜字段验证词条，特征是含庚。有效至:2027-12-31 置信:0.8")
    vu4 = con.execute("SELECT valid_until FROM terms WHERE title='保鲜词条庚'").fetchone()[0]
    check("F-27", "文本行续期（同内容新有效至 → updated）",
          r4.get("updated") == 1 and vu4.startswith("2027-12-31"), "%s %s" % (r4.get("updated"), vu4))
    # atomic 开启时原子子条目继承主条目有效期
    r5 = mb.feed(con, "保鲜词条辛：原子继承验证词条，特征是含辛。有效至:2027-06-30", atomic=True)
    at = con.execute("SELECT valid_until FROM terms WHERE title LIKE '保鲜词条辛·事实%' LIMIT 1").fetchone()
    check("F-28", "原子子条目继承主条目 valid_until", r5.get("added") >= 2 and at is not None
          and at[0].startswith("2027-06-30"), str(at))
    # ---------- F-6b revalidate 对不存在/缺列库的友好报错 ----------
    try:
        revalidate.scan(pathlib.Path(tmp) / "nope.sqlite3")
        check("F-29", "scan 不存在库 → 友好报错", False, "未报错")
    except SystemExit as e:
        check("F-29", "scan 不存在库 → 友好报错", "主库不存在" in str(e), str(e)[:60])
    try:
        revalidate.refresh(pathlib.Path(tmp) / "nope.sqlite3")
        check("F-30", "refresh 不存在库 → 友好报错", False, "未报错")
    except SystemExit as e:
        check("F-30", "refresh 不存在库 → 友好报错", "主库不存在" in str(e), str(e)[:60])

    con.close()
    shutil.rmtree(tmp, ignore_errors=True)
    print("SUMMARY: PASS=%d FAIL=%d" % (_PASS[0], _FAIL[0]))
    return 0 if _FAIL[0] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
