# -*- coding: utf-8 -*-
"""MiniBrain QA 缺陷修复验收（F-01 ~ F-25 对应 qa_internal_test.md 的 Q-01 ~ Q-25）。

只读主库副本/临时库；断言的是「修复后的期望行为」，全部 PASS 表示 25 条缺陷已修复。
用法：python _eval/qa_fix_verify.py
"""
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402

MAIN_DB = BASE / "data" / "mini_brain.sqlite3"
RESULTS = []


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass


def check(fid, title, fn):
    try:
        ok, detail = fn()
    except Exception as e:
        ok, detail = False, "probe error: %s: %s" % (type(e).__name__, e)
    RESULTS.append((fid, ok, title, detail))
    print("[%s] %s %s :: %s" % ("PASS" if ok else "FAIL", fid, title, detail))


def temp_con(td, name="qa_fix.sqlite3"):
    return mb.init_db(pathlib.Path(td) / name)


def copy_main(td):
    p = pathlib.Path(td) / "main_copy.sqlite3"
    shutil.copy2(str(MAIN_DB), str(p))
    return mb.init_db(p)


def post(port, path, data, token="qa", raw=False):
    """返回 (http_status, json_body)；4xx 也正常返回而不抛异常。raw=True 时 data 原样作为请求体。"""
    body = data if raw else json.dumps(data, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=body, method="POST",
                                 headers={"X-Token": token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def dangling_count(con):
    return sum([
        con.execute("SELECT count(*) FROM term_facts WHERE term_id NOT IN (SELECT id FROM terms)").fetchone()[0],
        con.execute("SELECT count(*) FROM term_relations WHERE src_id NOT IN (SELECT id FROM terms)").fetchone()[0],
        con.execute("SELECT count(*) FROM term_links WHERE src_id NOT IN (SELECT id FROM terms)"
                    " OR dst_id NOT IN (SELECT id FROM terms)").fetchone()[0],
        con.execute("SELECT count(*) FROM terms_fts WHERE rowid NOT IN (SELECT id FROM terms)").fetchone()[0],
    ])


# ---------------- F-01 P0 ----------------
def f01():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "丙素：虚构激素。特征是丙素不足会导致甲病发作。\n甲病：虚构疾病。特征是甲病会发热。\n")
        old = con.execute("SELECT id FROM terms WHERE title='丙素'").fetchone()[0]
        before = mb.ask(con, "甲病的根本原因是什么")
        httpd = QuietServer(("127.0.0.1", 0), mb.make_handler(con, "qa"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            code, fb = post(httpd.server_address[1], "/api/feedback",
                            {"query": "丙素的定义是什么", "definition": "反馈覆盖：丙素不足会导致甲病发作。",
                             "auto_add": True})
        finally:
            httpd.shutdown(); httpd.server_close()
        new = con.execute("SELECT id FROM terms WHERE title='丙素'").fetchone()[0]
        dang = dangling_count(con)
        after = mb.ask(con, "甲病的根本原因是什么")
        n_fb = con.execute("SELECT count(*) FROM feedback WHERE auto_added=1").fetchone()[0]
        con.close()
    ok = (code == 200 and fb.get("auto_added") is True and old == new and dang == 0
          and n_fb == 1 and not before["refused"] and not after["refused"]
          and "丙素" in (after.get("reply") or ""))
    return ok, "id %s→%s；悬挂行=%d；覆盖后 甲病根本原因 refused=%s；feedback=%d" % (
        old, new, dang, after.get("refused"), n_fb)


# ---------------- F-02 ----------------
def f02():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        r1 = mb.feed(con, json.dumps([{"title": "乙", "definition": "丁", "confidence": "high"}], ensure_ascii=False))
        r2 = mb.feed(con, json.dumps([{"title": "丙", "definition": "丁", "aliases": [1, 2]}], ensure_ascii=False))
        n = con.execute("SELECT count(*) FROM terms").fetchone()[0]
        row = con.execute("SELECT confidence, aliases FROM terms WHERE title='乙'").fetchone()
        titles = [r[0] for r in con.execute("SELECT title FROM terms ORDER BY id")]
        con.close()
    ok = (r1["added"] == 1 and r2["added"] == 1 and n == 2
          and row["confidence"] == 1.0 and any("confidence" in w for w in r1["warnings"]))
    return ok, "added=%s/%s titles=%s confidence=%s warnings=%s" % (
        r1["added"], r2["added"], titles, row["confidence"], r1["warnings"])


# ---------------- F-03 ----------------
def f03():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        httpd = QuietServer(("127.0.0.1", 0), mb.make_handler(con, "qa"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        res = []
        try:
            for body in (b"[1,2]", b'"str"', b"{bad"):
                res.append(post(httpd.server_address[1], "/api/ask", body, raw=True))
        finally:
            httpd.shutdown(); httpd.server_close()
        con.close()
    ok = all(c == 400 and b.get("ok") is False for c, b in res)
    return ok, "HTTP %s" % [(c, b.get("error")) for c, b in res]


# ---------------- F-04 ----------------
def f04():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "迹与行列式的特征值表示：线性代数中迹等于特征值之和，关键词：迹。\n")
        r_syn = mb.ask(con, "的")
        kw = (mb._kw_match("迹", "的"), mb._kw_match("物理", "水"))
        con.close()
    with tempfile.TemporaryDirectory() as td:
        con = copy_main(td)
        qs = ("的", "水是什么", "a", "e", "7")
        r_main = [(q, mb.ask(con, q)) for q in qs]
        con.close()
    ok = (r_syn["refused"] and kw == (False, False)
          and all(r["refused"] for _, r in r_main))
    return ok, "合成库 ask('的')=%s；_kw_match=%s；主库=%s" % (
        r_syn["refused"], kw, [(q, r["refused"], r["score"]) for q, r in r_main])


# ---------------- F-05 ----------------
def f05():
    with tempfile.TemporaryDirectory() as td:
        con = copy_main(td)
        qs = ("2025", "水2024年是什么", "九章四号2023年的成果是什么")
        rs = [(q, mb.ask(con, q)) for q in qs]
        con.close()
    ok = all(r["refused"] for _, r in rs)
    return ok, ", ".join("%s→refused=%s score=%s" % (q, r.get("refused"), r.get("score")) for q, r in rs)


# ---------------- F-06 ----------------
def f06():
    facts = mb.extract_facts("面积12,000平方公里，重量3,500吨。", "")
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "甲城：虚构城市，面积1200平方公里。\n丁城：虚构城市，面积12,000平方公里。\n")
        r = mb.ask(con, "甲城和丁城哪个面积更大")
        con.close()
    fmap = {f["attr"]: f["value_num"] for f in facts}
    ok = (fmap.get("area") == 12000.0 and fmap.get("mass") == 3500000.0
          and (r.get("compare") or {}).get("winner") == "丁城")
    return ok, "抽取=%s；winner=%s；%s" % (
        [(f["attr"], f["value_text"], f["value_num"]) for f in facts],
        (r.get("compare") or {}).get("winner"), (r.get("reply") or "").splitlines()[0][:80])


# ---------------- F-07 ----------------
def f07():
    facts = mb.extract_facts("冬季平均气温-30℃，极限低温-55℃。", "")
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "冷湖：虚构湖泊，冬季平均气温-30℃。\n暖湖：虚构湖泊，冬季平均气温-10℃。\n")
        r = mb.ask(con, "冷湖和暖湖哪个温度更低")
        con.close()
    ok = ([f["value_num"] for f in facts] == [-30.0, -55.0]
          and (r.get("compare") or {}).get("winner") == "冷湖"
          and "冷湖 比 暖湖 低 20 ℃" in (r.get("reply") or ""))
    return ok, "抽取=%s；winner=%s；%s" % (
        [(f["value_text"], f["value_num"]) for f in facts],
        (r.get("compare") or {}).get("winner"), (r.get("reply") or "").splitlines()[0])


# ---------------- F-08 ----------------
def f08():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "效甲：虚构引擎，效率60%，功率100千瓦。\n效乙：虚构引擎，效率85%，功率80千瓦。\n"
                     "透甲：虚构镜片，透光率30%-50%。\n透乙：虚构镜片，透光率80%。\n")
        r1 = mb.ask(con, "效甲和效乙哪个效率更高")
        r2 = mb.ask(con, "透甲和透乙哪个透光率更高")
        con.close()
    rf = mb.extract_facts("透光率30%-50%。", "")
    ok = ("25 个百分点" in (r1.get("reply") or "") and "高 25 瓦" not in (r1.get("reply") or "")
          and r2.get("refused") and len(rf) == 1 and rf[0]["value_num"] is None
          and rf[0]["value_text"] == "30%-50%"
          and mb._fmt_diff("efficiency", 15) == "15 个百分点"
          and mb._fmt_diff("transmittance", 30) == "30 个百分点")
    return ok, "效率=%s | 透光率 refused=%s | 范围=%s | diff=%s/%s" % (
        (r1.get("reply") or "").splitlines()[0][:70], r2.get("refused"),
        [(f["value_num"], f["value_text"]) for f in rf],
        mb._fmt_diff("efficiency", 15), mb._fmt_diff("transmittance", 30))


# ---------------- F-09 ----------------
def f09():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "甲城：虚构城市，面积1200平方公里。\n乙城：虚构城市，面积3500平方公里。\n"
                     "丙城：虚构城市，面积9000平方公里。\n")
        r = mb.ask(con, "甲城、乙城和丙城哪个面积最大")
        con.close()
    cmp_ = r.get("compare") or {}
    ok = (not r["refused"] and cmp_.get("winner") == "丙城" and len(cmp_.get("items", [])) == 3
          and "丙城" in (r.get("reply") or "") and "9000平方公里" in (r.get("reply") or ""))
    return ok, "winner=%s items=%d；%s" % (
        cmp_.get("winner"), len(cmp_.get("items", [])), (r.get("reply") or "").splitlines()[0][:100])


# ---------------- F-10 ----------------
def f10():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "丙素：虚构激素。特征是丙素不会导致甲病发作。\n甲病：虚构疾病。特征是甲病会发热。\n")
        rel = [tuple(x) for x in con.execute("SELECT cue,cause,effect FROM term_relations")]
        lnk = [tuple(x) for x in con.execute("SELECT rel FROM term_links WHERE rel IN ('causes','caused_by')")]
        r = mb.ask(con, "甲病的根本原因是什么")
        con.close()
    ok = (rel == [] and lnk == [] and r["refused"] and "根本原因：丙素" not in (r.get("reply") or ""))
    return ok, "relations=%s links=%s ask refused=%s" % (rel, lnk, r["refused"])


# ---------------- F-11 ----------------
def f11():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "甲器：虚构仪器，1998年首次发现，2020年量产。\n乙器：虚构仪器，2001年首次发现，2015年量产。\n")
        r1 = mb.ask(con, "甲器和乙器哪个首次发现更晚")
        r2 = mb.ask(con, "甲器和乙器哪个量产更早")
        con.close()
    l1, l2 = (r1.get("reply") or "").splitlines()[0], (r2.get("reply") or "").splitlines()[0]
    ok = ("1998年" in l1 and "2001年" in l1 and "乙器 比 甲器 晚 3 年" in l1
          and "2020年" in l2 and "2015年" in l2 and "乙器 比 甲器 早 5 年" in l2)
    return ok, "首次发现: %s | 量产: %s" % (l1[:78], l2[:78])


# ---------------- F-12 ----------------
def f12():
    r = mb.run_sandbox("s = 'a' * 100000000\nprint(len(s))")
    r2 = mb.run_sandbox("x = [0] * 10000000\nprint(len(x))")
    r3 = mb.run_sandbox("s = 'a' * (10 ** 8)\nprint(len(s))")
    ok_expr = mb.run_sandbox("total = 0\nfor i in range(1, 11):\n    total += i\nprint(total)\n", "total")
    ok = (not r.get("ok") and not r.get("ast_safe") and not r2.get("ok") and not r2.get("ast_safe")
          and not r3.get("ok") and ok_expr.get("ok") and ok_expr.get("result") == "55")
    return ok, "1e8 str=%s | 1e7 list=%s | (10**8) str=%s | 正常循环=%s" % (
        r.get("error"), r2.get("error"), r3.get("error"), ok_expr.get("ok"))


# ---------------- F-13 ----------------
def f13():
    with tempfile.TemporaryDirectory() as td:
        con = copy_main(td)
        ra = mb.ask(con, "哈希分桶为什么")
        rb = mb.ask(con, "5 份重复的根本原因是什么")
        con.close()
    ok = (ra.get("refused") and "_hash_bucket" not in (ra.get("reason") or "")
          and rb.get("refused") and "validate_payload" not in (rb.get("reason") or ""))
    return ok, "reason=%s | %s" % (ra.get("reason"), rb.get("reason"))


# ---------------- F-14 ----------------
def f14():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        j1 = json.dumps([{"title": "测试条", "domain": "域A", "definition": "定义内容第一版"}], ensure_ascii=False)
        j2 = json.dumps([{"title": "测试条", "domain": "域B", "definition": "定义内容第一版"}], ensure_ascii=False)
        a = mb.feed(con, j1)
        b = mb.feed(con, j2)
        c = mb.feed(con, j2)
        dom = con.execute("SELECT domain FROM terms WHERE title='测试条'").fetchone()[0]
        con.close()
    ok = a["added"] == 1 and b["updated"] == 1 and c["updated"] == 0 and dom == "域B"
    return ok, "added=%d 改domain updated=%d 重放 updated=%d domain=%s" % (
        a["added"], b["updated"], c["updated"], dom)


# ---------------- F-15 ----------------
def f15():
    with tempfile.TemporaryDirectory() as td:
        p = pathlib.Path(td) / "c.sqlite3"
        con = mb.init_db(p)
        mb.feed(con, "丙素：虚构激素。特征是丙素不足会导致甲病发作。\n甲病：虚构疾病。特征是甲病会发热。\n")
        con.close()
        subprocess.run([sys.executable, str(BASE / "mini_brain.py"), "--db", str(p), "--clear"],
                       capture_output=True, text=True, encoding="utf-8")
        import sqlite3
        con = sqlite3.connect(str(p))
        counts = {t: con.execute("SELECT count(*) FROM " + t).fetchone()[0]
                  for t in ("terms", "terms_fts", "term_facts", "term_relations", "term_links", "feedback")}
        con.close()
    ok = all(v == 0 for v in counts.values())
    return ok, str(counts)


# ---------------- F-16 ----------------
def f16():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        full = "原子条：这是第一句足够长的定义内容说明。这是第二句足够长的特征补充说明。"
        mb.feed(con, full, atomic=True)
        r = mb.feed(con, "原子条：这是第一句足够长的定义内容说明。", atomic=True)
        titles = [x[0] for x in con.execute("SELECT title FROM terms ORDER BY id")]
        dang = dangling_count(con)
        con.close()
    ok = titles == ["原子条", "原子条·事实1"] and r.get("removed") == 1 and dang == 0
    return ok, "titles=%s removed=%s dangling=%d" % (titles, r.get("removed"), dang)


# ---------------- F-17 ----------------
def f17():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "甲城：虚构城市，面积1200平方公里，2024年人口500万。\n"
                     "星弦引擎：一种虚拟架构，代号 XC-7。\n")
        rb = mb.ask(con, "甲城2024年人口多少")
        rb2 = mb.ask(con, "甲城2024年的数据")
        rg = mb.ask(con, "星弦引擎2030是什么")
        rw = mb.ask(con, "星弦引擎二号是什么")
        con.close()
    ok = (not rb["refused"] and not rb2["refused"] and rg["refused"] and rw["refused"])
    return ok, "甲城2024年人口多少=%s(%.2f) | 甲城2024年的数据=%s | 星弦引擎2030=%s | 二号=%s" % (
        not rb["refused"], rb["score"], not rb2["refused"], rg["refused"], rw["refused"])


# ---------------- F-18 ----------------
def f18():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "戊药：虚构药物。特征是戊药扩张血管使血压下降。\n")
        r_short = mb.ask(con, "戊药为什么会使血压下降")
        r_long = mb.ask(con, "戊药为什么在临床上被广泛用于高血压急症患者时会使血压明显下降呢")
        con.close()
    ok = (not r_short["refused"] and not r_long["refused"]
          and r_long.get("intent") == "causal" and "血压下降" in (r_long.get("reply") or ""))
    return ok, "短=%s 长=%s intent=%s" % (
        not r_short["refused"], not r_long["refused"], r_long.get("intent"))


# ---------------- F-19 ----------------
def f19():
    cc = mb.extract_causes("丙素不足导致甲病发作，丁素不足导致乙病发作。", "")
    pairs = [(c["cause"], c["effect"]) for c in cc]
    ok = pairs == [("丙素不足", "甲病发作"), ("丁素不足", "乙病发作")]
    return ok, "抽取条数=%d %s" % (len(cc), pairs)


# ---------------- F-20 ----------------
def f20():
    cc = mb.extract_causes("公式 E=mc^2 导致能量释放。", "")
    with tempfile.TemporaryDirectory() as td:
        con = copy_main(td)
        n = 0
        for r in con.execute("SELECT cause, effect FROM term_relations"):
            if mb._MATH_SYM.search(r["cause"] + r["effect"]) or mb._BOILER.search(r["cause"] + r["effect"]):
                n += 1
        con.close()
    ok = cc == [] and n == 0
    return ok, "合成公式句=%s；主库脏边=%d" % (cc, n)


# ---------------- F-21 ----------------
def f21():
    f = mb.extract_facts("效率９５％。", "")
    f2 = mb.extract_facts("效率95%。", "")
    ok = (len(f) == 1 and f[0]["attr"] == "efficiency" and f[0]["value_num"] == 95.0
          and len(f2) == 1 and f2[0]["value_num"] == 95.0)
    return ok, "全角 %s | 半角 %s" % ([(x["attr"], x["value_num"]) for x in f],
                                     [(x["attr"], x["value_num"]) for x in f2])


# ---------------- F-22 ----------------
def f22():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "丁炉：虚构装置。特征是1998年首次发现，2010年量产。\n乙酶：虚构酶。特征是1998年首次发现。\n")
        r = mb.ask(con, "丁炉和乙酶哪个更大")
        con.close()
    ok = r["refused"] and r.get("intent") == "compare" and "年份" not in (r.get("reply") or "")
    return ok, "refused=%s intent=%s reason=%s" % (r["refused"], r.get("intent"), r.get("reason"))


# ---------------- F-23 ----------------
def f23():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        httpd = QuietServer(("127.0.0.1", 0), mb.make_handler(con, "qa"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            code_bad, resp_bad = post(httpd.server_address[1], "/api/sandbox", b"{bad json", raw=True)
            code_ok, resp_ok = post(httpd.server_address[1], "/api/sandbox", {"code": "print(1+1)"})
        finally:
            httpd.shutdown(); httpd.server_close()
        con.close()
    ok = (code_bad == 400 and resp_bad.get("ok") is False
          and code_ok == 200 and resp_ok.get("ok") is True and resp_ok.get("prints") == ["2"])
    return ok, "非法 JSON: HTTP %s %s | 合法 JSON: HTTP %s prints=%s" % (
        code_bad, resp_bad.get("error"), code_ok, resp_ok.get("prints"))


# ---------------- F-24 ----------------
def f24():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        r1 = mb.feed(con, "标" * 61 + "：这是足够长的定义内容")
        r2 = mb.feed(con, "标题X：")
        titles = [x[0] for x in con.execute("SELECT title FROM terms")]
        con.close()
    ok = (r1["added"] == 0 and len(r1["warnings"]) >= 1
          and r2["added"] == 0 and len(r2["warnings"]) >= 1 and titles == [])
    return ok, "61字标题 warnings=%s | 空定义 warnings=%s" % (r1["warnings"], r2["warnings"])


# ---------------- F-25 ----------------
def f25():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "甲物：虚构物品，富含维生素，可生食。\n乙物：虚构物品，常与其他物品成对出现。\n")
        rf0 = mb.facts_rebuild(con)
        rr0 = mb.relations_rebuild(con)
        mb.feed(con, "丙城：虚构城市，面积1200平方公里。\n丙素：虚构激素。丙素不足会导致甲病发作。\n")
        rf1 = mb.facts_rebuild(con)
        rr1 = mb.relations_rebuild(con)
        nf = con.execute("SELECT count(*) FROM term_facts").fetchone()[0]
        nr = con.execute("SELECT count(*) FROM term_relations").fetchone()[0]
        con.close()
    ok = rf0 == 0 and rr0 == 0 and rf1 == 1 and rr1 == 1 and nf == 1 and nr == 1
    return ok, "无可抽词条返回 facts=%d rel=%d；有事实/因果词条返回 facts=%d rel=%d（表内 %d/%d）" % (
        rf0, rr0, rf1, rr1, nf, nr)


CHECKS = [
    ("F-01", "P0 反馈覆盖同一词条保留 id、清理并重建派生表、无悬挂行", f01),
    ("F-02", "parse_feed JSON 字段类型容错（confidence/aliases）并给出 warning", f02),
    ("F-03", "HTTP 请求体非 dict 返回 400 JSON，不再断连", f03),
    ("F-04", "单字虚词/非中文拒绝，_kw_match 要求 k 在问句中且不短于关键词", f04),
    ("F-05", "纯数字 / 含数字问句不再靠数字 bigram 误命中", f05),
    ("F-06", "千分位数字完整解析，比较结论正确", f06),
    ("F-07", "负温度保留负号，比较方向正确", f07),
    ("F-08", "效率/透光率差值单位为百分点；百分比范围保留区间且不参与确定值比较", f08),
    ("F-09", "三实体比较全部参与并取极值", f09),
    ("F-10", "否定因果句不生成正向边", f10),
    ("F-11", "多事件年份按问句事件词选择", f11),
    ("F-12", "沙盒拦截序列乘法内存炸弹并保持正常循环可用", f12),
    ("F-13", "拒答 reason 不回显内部规范标题", f13),
    ("F-14", "feed 更新写入 domain 并恢复严格幂等", f14),
    ("F-15", "--clear 清理全部派生表", f15),
    ("F-16", "atomic 缩短时清理旧「·事实N」子条目及派生行", f16),
    ("F-17", "标题后跟年份的合法问句不再误拒答，伪年份后缀仍拒答", f17),
    ("F-18", "长因果问句在唯一因果边时不再被焦点稀释拒答", f18),
    ("F-19", "单句多因果分别抽取且互不吞并", f19),
    ("F-20", "显式因果路径过滤公式/套话，主库无脏边", f20),
    ("F-21", "extract_facts 做 NFKC，全角数字/百分号可抽取", f21),
    ("F-22", "泛尺寸比较不回退到 year 等非尺寸属性", f22),
    ("F-23", "HTTP 非法 JSON 返回 400，合法 JSON 正常执行", f23),
    ("F-24", "行模式超长标题/空定义给出 warning", f24),
    ("F-25", "facts_rebuild/relations_rebuild 返回实际写入条数", f25),
]


def main():
    print("MiniBrain 内部 QA 缺陷修复验收（F-01~F-25 对应 Q-01~Q-25；只读主库副本/临时库）\n")
    for fid, title, fn in CHECKS:
        check(fid, title, fn)
    passed = sum(1 for _, ok, _, _ in RESULTS if ok)
    print("\n合计 %d 项：PASS %d，FAIL %d" % (len(RESULTS), passed, len(RESULTS) - passed))
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
