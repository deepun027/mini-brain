# -*- coding: utf-8 -*-
"""MiniBrain 内部 QA 缺陷复现集（只读主库副本/临时库，不触碰 5392/5398，不修改 mini_brain.py 与 data/*）。

用法：python _eval/qa_repro.py
每个 Q-xx 对应 qa_internal_test.md 中的同编号缺陷：脚本输出 [REPRO] 表示缺陷可复现。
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
        pass  # 服务端异常已由复现点捕获，避免刷屏


def check(qid, title, fn):
    try:
        ok, detail = fn()
    except Exception as e:  # 探针自身异常不遮蔽
        ok, detail = False, "probe error: %s: %s" % (type(e).__name__, e)
    RESULTS.append((qid, ok, title, detail))
    print("[%s] %s %s :: %s" % ("REPRO" if ok else "MISS ", qid, title, detail))


def temp_con(td, name="qa.sqlite3"):
    return mb.init_db(pathlib.Path(td) / name)


def copy_main(td):
    p = pathlib.Path(td) / "main_copy.sqlite3"
    shutil.copy2(str(MAIN_DB), str(p))
    return mb.init_db(p)


def post(port, path, data, token="qa"):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=data, method="POST",
                                 headers={"X-Token": token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:  # 4xx/5xx 也是正常响应，不当作断连
        return e.code, json.loads(e.read().decode("utf-8"))


# ---------------- Q-01 P0 ----------------
def q01():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "丙素：虚构激素。特征是丙素不足会导致甲病发作。\n甲病：虚构疾病。特征是甲病会发热。\n")
        old = con.execute("select id from terms where title='丙素'").fetchone()[0]
        before = mb.ask(con, "甲病的根本原因是什么")
        httpd = QuietServer(("127.0.0.1", 0), mb.make_handler(con, "qa"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            _, fb = post(httpd.server_address[1], "/api/feedback",
                         json.dumps({"query": "丙素的定义是什么", "definition": "反馈覆盖的定义", "auto_add": True},
                                    ensure_ascii=False).encode("utf-8"))
            new = con.execute("select id from terms where title='丙素'").fetchone()[0]
            rel = con.execute("select count(*) from term_relations where src_id=?", (old,)).fetchone()[0]
            lnk = con.execute("select count(*) from term_links where src_id=? or dst_id=?", (old, old)).fetchone()[0]
            fts = con.execute("select count(*) from terms_fts where rowid=?", (old,)).fetchone()[0]
            after = mb.ask(con, "甲病的根本原因是什么")
        finally:
            httpd.shutdown(); httpd.server_close()
        con.close()
        ok = (not before["refused"] and after["refused"] and old != new and rel >= 1 and lnk >= 1 and fts == 1
              and fb.get("auto_added") is True)
        return ok, "old_id=%s new_id=%s 旧行残留: relations=%d links=%d fts=%d; 甲病根本原因 覆盖前=%s 覆盖后=refused(%s)" % (
            old, new, rel, lnk, fts, before.get("title") or before.get("multihop", {}).get("end"), after.get("reason", "")[:34])


# ---------------- Q-02 P1 ----------------
def q02():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        errs = []
        for tag, payload in [
            ("confidence=high", [{"title": "乙", "definition": "丁", "confidence": "high"}]),
            ("aliases=[1,2]", [{"title": "丙", "definition": "丁", "aliases": [1, 2]}]),
        ]:
            try:
                mb.feed(con, json.dumps(payload, ensure_ascii=False))
            except Exception as e:
                errs.append("%s -> %s: %s" % (tag, type(e).__name__, str(e)[:60]))
        n = con.execute("select count(*) from terms").fetchone()[0]
        con.close()
        return len(errs) == 2, "; ".join(errs) + " | 入库条数=%d" % n


# ---------------- Q-03 P1 ----------------
def q03():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        httpd = QuietServer(("127.0.0.1", 0), mb.make_handler(con, "qa"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        res = []
        try:
            port = httpd.server_address[1]
            for body in (b"[1,2]", b'"str"'):
                try:
                    post(port, "/api/ask", body)
                    res.append("no-exception")
                except Exception as e:
                    res.append("%s: %s" % (type(e).__name__, str(e)[:60]))
        finally:
            httpd.shutdown(); httpd.server_close()
        con.close()
        return (len(res) == 2 and all("RemoteDisconnected" in r for r in res)), "; ".join(res)


# ---------------- Q-04 P1 ----------------
def q04():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "迹与行列式的特征值表示：线性代数中迹等于特征值之和，关键词：迹。\n")
        r_syn = mb.ask(con, "的")
        kw = (mb._kw_match("迹", "的"), mb._kw_match("物理", "水"))
        con.close()
    with tempfile.TemporaryDirectory() as td:
        con = copy_main(td)
        r_main = [(q, mb.ask(con, q)) for q in ("的", "水是什么", "a", "e", "7")]
        con.close()
    detail = "合成库 ask('的') refused=%s score=%s title=%s; _kw_match('迹','的')=%s _kw_match('物理','水')=%s; 主库: %s" % (
        r_syn["refused"], r_syn["score"], r_syn.get("title"), kw[0], kw[1],
        ", ".join("%s→%s(%s)" % (q, r.get("title"), r["score"]) for q, r in r_main))
    ok = (not r_syn["refused"] and r_syn["score"] >= 0.7 and kw == (True, True)
          and all(not r["refused"] for _, r in r_main))
    return ok, detail


# ---------------- Q-05 P1 ----------------
def q05():
    with tempfile.TemporaryDirectory() as td:
        con = copy_main(td)
        rs = [(q, mb.ask(con, q)) for q in ("2025", "水2024年是什么", "九章四号2023年的成果是什么")]
        con.close()
    detail = ", ".join("%s→%s score=%s" % (q, r.get("title"), r["score"]) for q, r in rs)
    return all(not r["refused"] for _, r in rs), detail


# ---------------- Q-06 P1 ----------------
def q06():
    facts = mb.extract_facts("面积12,000平方公里，重量3,500吨。", "")
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "甲城：虚构城市，面积1200平方公里。\n丁城：虚构城市，面积12,000平方公里。\n")
        r = mb.ask(con, "甲城和丁城哪个面积更大")
        con.close()
    detail = "extract=%s; compare winner=%s line=%s" % (
        [(f["attr"], f["value_text"], f["value_num"]) for f in facts],
        (r.get("compare") or {}).get("winner"),
        ((r.get("reply") or r.get("reason") or "").splitlines() or [""])[0][:90])
    bad = any(f["value_num"] == 0.0 for f in facts) and (r.get("compare") or {}).get("winner") == "甲城"
    return bad, detail


# ---------------- Q-07 P1 ----------------
def q07():
    facts = mb.extract_facts("冬季平均气温-30℃，极限低温-55℃。", "")
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "冷湖：虚构湖泊，冬季平均气温-30℃。\n暖湖：虚构湖泊，冬季平均气温-10℃。\n")
        r = mb.ask(con, "冷湖和暖湖哪个温度更低")
        con.close()
    detail = "extract=%s; compare winner=%s line=%s" % (
        [(f["value_text"], f["value_num"]) for f in facts],
        (r.get("compare") or {}).get("winner"),
        ((r.get("reply") or r.get("reason") or "").splitlines() or [""])[0][:90])
    return (all(f["value_num"] > 0 for f in facts) and len(facts) == 2
            and (r.get("compare") or {}).get("winner") == "暖湖"), detail


# ---------------- Q-08 P1 ----------------
def q08():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "效甲：虚构引擎，效率60%，功率100千瓦。\n效乙：虚构引擎，效率85%，功率80千瓦。\n"
                     "透甲：虚构镜片，透光率30%-50%。\n透乙：虚构镜片，透光率80%。\n")
        r1 = mb.ask(con, "效甲和效乙哪个效率更高")
        r2 = mb.ask(con, "透甲和透乙哪个透光率更高")
        tf = mb.extract_facts("透光率30%-50%。", "")
        con.close()
    return (("25 瓦" in (r1.get("reply") or "")) and ("30 瓦" in (r2.get("reply") or ""))
            and len(tf) == 2), "效率: %s | 透光率: %s | 范围抽取=%s" % (
        ((r1.get("reply") or r1.get("reason") or "").splitlines() or [""])[0][:80],
        ((r2.get("reply") or r2.get("reason") or "").splitlines() or [""])[0][:80],
        [(f["value_text"], f["value_num"]) for f in tf])


# ---------------- Q-09 P1 ----------------
def q09():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "甲城：虚构城市，面积1200平方公里。\n乙城：虚构城市，面积3500平方公里。\n"
                     "丙城：虚构城市，面积9000平方公里。\n")
        r = mb.ask(con, "甲城、乙城和丙城哪个面积最大")
        con.close()
    line = (r.get("reply") or "").splitlines()[0]
    ok = (not r["refused"]) and ("丙城" not in (r.get("reply") or "")) and (r.get("compare") or {}).get("winner") == "乙城"
    return ok, "intent=%s winner=%s line=%s" % (r.get("intent"), (r.get("compare") or {}).get("winner"), line[:100])


# ---------------- Q-10 P1 ----------------
def q10():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "丙素：虚构激素。特征是丙素不会导致甲病发作。\n甲病：虚构疾病。特征是甲病会发热。\n")
        rel = [tuple(x) for x in con.execute("select cue,cause,effect from term_relations")]
        lnk = [tuple(x) for x in con.execute("select rel,confidence from term_links where rel in ('causes','caused_by')")]
        r = mb.ask(con, "甲病的根本原因是什么")
        con.close()
    ok = (not r["refused"]) and "根本原因：丙素" in (r.get("reply") or "") and any(x[1] == "丙素不" for x in rel)
    return ok, "relations=%s links=%s reply=%s" % (rel, lnk, (r.get("reply") or "").replace("\n", " / ")[:120])


# ---------------- Q-11 P1 ----------------
def q11():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "甲器：虚构仪器，1998年首次发现，2020年量产。\n乙器：虚构仪器，2001年首次发现，2015年量产。\n")
        r1 = mb.ask(con, "甲器和乙器哪个首次发现更晚")
        r2 = mb.ask(con, "甲器和乙器哪个量产更早")
        con.close()
    l1, l2 = (r1.get("reply") or "").splitlines()[0], (r2.get("reply") or "").splitlines()[0]
    ok = ("甲器" in l1 and "2020年" in l1 and "甲器" in l2 and "1998年" in l2)
    return ok, "首次发现: %s | 量产: %s" % (l1[:78], l2[:78])


# ---------------- Q-12 P1 ----------------
def q12():
    import time
    t = time.perf_counter()
    r = mb.run_sandbox("s = 'a' * 100000000\nprint(len(s))")
    dt = time.perf_counter() - t
    r2 = mb.run_sandbox("x = [0] * 10000000\nprint(len(x))")
    return bool(r.get("ok")) and bool(r2.get("ok")), "'a'*1e8 -> ok=%s prints=%s %.2fs; [0]*1e7 -> ok=%s" % (
        r.get("ok"), r.get("prints"), dt, r2.get("ok"))


# ---------------- Q-13 P2 ----------------
def q13():
    with tempfile.TemporaryDirectory() as td:
        con = copy_main(td)
        ra = mb.ask(con, "哈希分桶为什么")
        rb = mb.ask(con, "5 份重复的根本原因是什么")
        con.close()
    ok = (ra.get("refused") and "_hash_bucket" in (ra.get("reason") or "")
          and rb.get("refused") and "validate_payload" in (rb.get("reason") or ""))
    return ok, "Q=哈希分桶为什么 reason=%s | Q=5 份重复的根本原因是什么 reason=%s" % (
        ra.get("reason"), rb.get("reason"))


# ---------------- Q-14 P2 ----------------
def q14():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        j1 = json.dumps([{"title": "测试条", "domain": "域A", "definition": "定义内容第一版"}], ensure_ascii=False)
        j2 = json.dumps([{"title": "测试条", "domain": "域B", "definition": "定义内容第一版"}], ensure_ascii=False)
        mb.feed(con, j1)
        u2 = mb.feed(con, j2)["updated"]
        u3 = mb.feed(con, j2)["updated"]
        dom = con.execute("select domain from terms where title='测试条'").fetchone()[0]
        con.close()
    return u2 == 1 and u3 == 1 and dom == "域A", "仅改 domain: 第一次 updated=%d, 重放 updated=%d, 实际 domain=%s" % (u2, u3, dom)


# ---------------- Q-15 P2 ----------------
def q15():
    with tempfile.TemporaryDirectory() as td:
        p = pathlib.Path(td) / "c.sqlite3"
        con = mb.init_db(p)
        mb.feed(con, "丙素：虚构激素。特征是丙素不足会导致甲病发作。\n甲病：虚构疾病。特征是甲病会发热。\n")
        con.close()
        subprocess.run([sys.executable, str(BASE / "mini_brain.py"), "--db", str(p), "--clear"],
                       capture_output=True, text=True, encoding="utf-8")
        import sqlite3
        con = sqlite3.connect(str(p))
        counts = {t: con.execute("select count(*) from " + t).fetchone()[0]
                  for t in ("terms", "term_facts", "term_relations", "term_links")}
        con.close()
    return counts["terms"] == 0 and (counts["term_relations"] > 0 or counts["term_links"] > 0), str(counts)


# ---------------- Q-16 P2 ----------------
def q16():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        t2 = "原子条：这是第一句足够长的定义内容说明。这是第二句足够长的特征补充说明。"
        mb.feed(con, t2, atomic=True)
        mb.feed(con, "原子条：这是第一句足够长的定义内容说明。", atomic=True)
        titles = [r[0] for r in con.execute("select title from terms order by id")]
        con.close()
    return "原子条·事实2" in titles, "缩短为 1 句后 titles=%s" % titles


# ---------------- Q-17 P2 ----------------
def q17():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "甲城：虚构城市，面积1200平方公里，2024年人口500万。\n")
        r_bad = mb.ask(con, "甲城2024年人口多少")
        r_ok = mb.ask(con, "甲城是什么")
        row = dict(con.execute("select * from terms where title='甲城'").fetchone())
        s, reasons = mb.score_term("甲城2024年人口多少", row)
        con.close()
    return r_bad["refused"] and not r_ok["refused"] and "编号后缀冲突" in " ".join(reasons), (
        "甲城2024年人口多少 -> refused=%s score=%s reasons=%s | 对照 甲城是什么 -> %s" % (
            r_bad["refused"], r_bad.get("score"), reasons, r_ok.get("title")))


# ---------------- Q-18 P2 ----------------
def q18():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "戊药：虚构药物。特征是戊药扩张血管使血压下降。\n")
        r_short = mb.ask(con, "戊药为什么会使血压下降")
        r_long = mb.ask(con, "戊药为什么在临床上被广泛用于高血压急症患者时会使血压明显下降呢")
        con.close()
    return (not r_short["refused"]) and r_long["refused"], "短问句 refused=%s | 长问句 refused=%s reason=%s" % (
        r_short["refused"], r_long["refused"], r_long.get("reason"))


# ---------------- Q-19 P2 ----------------
def q19():
    cc = mb.extract_causes("丙素不足导致甲病发作，丁素不足导致乙病发作。", "")
    ok = len(cc) == 1 and "丁素不足" in cc[0]["effect"]
    return ok, "抽取条数=%d %s" % (len(cc), [(c["cause"], c["effect"]) for c in cc])


# ---------------- Q-20 P2 ----------------
def q20():
    cc = mb.extract_causes("公式 E=mc^2 导致能量释放。", "")
    with tempfile.TemporaryDirectory() as td:
        con = copy_main(td)
        n = 0
        for r in con.execute("select cause, effect from term_relations"):
            if mb._MATH_SYM.search(r["cause"] + r["effect"]) or mb._BOILER.search(r["cause"] + r["effect"]):
                n += 1
        con.close()
    return len(cc) == 1, "合成显式公式句抽取=%s; 主库含公式符号/套话的因果边=%d 条" % (
        [(c["cue"], c["cause"], c["effect"]) for c in cc], n)


# ---------------- Q-21 P2 ----------------
def q21():
    f = mb.extract_facts("效率９５％。", "")
    f2 = mb.extract_facts("效率95%。", "")
    return len(f) == 0 and len(f2) == 1, "全角 %s | 半角 %s" % (f, [(x["attr"], x["value_num"]) for x in f2])


# ---------------- Q-22 P2 ----------------
def q22():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "丁炉：虚构装置。特征是1998年首次发现，2010年量产。\n乙酶：虚构酶。特征是1998年首次发现。\n")
        r = mb.ask(con, "丁炉和乙酶哪个更大")
        con.close()
    return (r.get("intent") == "compare") and (r.get("compare") or {}).get("attr") == "year", (
        "attr=%s line=%s" % ((r.get("compare") or {}).get("attr"),
                             ((r.get("reply") or r.get("reason") or "").splitlines() or [""])[0][:90]))


# ---------------- Q-23 P2 ----------------
def q23():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        httpd = QuietServer(("127.0.0.1", 0), mb.make_handler(con, "qa"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            code, resp = post(httpd.server_address[1], "/api/sandbox", b"{bad json")
        finally:
            httpd.shutdown(); httpd.server_close()
        con.close()
    return code == 200 and resp.get("ok") is True and resp.get("ast_safe") is True, "HTTP %s %s" % (code, resp)


# ---------------- Q-24 P2 ----------------
def q24():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        r1 = mb.feed(con, "标" * 61 + "：这是足够长的定义内容")
        r2 = mb.feed(con, "标题X：")
        titles = [x[0] for x in con.execute("select title from terms")]
        con.close()
    return (r1["added"] == 0 and r1["warnings"] == [] and r2["added"] == 0 and not titles), (
        "61字标题:%s 空定义:%s 入库 titles=%s" % (r1, r2, titles))


# ---------------- Q-25 P2 ----------------
def q25():
    with tempfile.TemporaryDirectory() as td:
        con = temp_con(td)
        mb.feed(con, "甲物：虚构物品，富含维生素，可生食。\n乙物：虚构物品，常与其他物品成对出现。\n")
        n0_f = con.execute("select count(*) from term_facts").fetchone()[0]
        ret_f = mb.facts_rebuild(con)
        ret_r = mb.relations_rebuild(con)
        n1_f = con.execute("select count(*) from term_facts").fetchone()[0]
        n_rel = con.execute("select count(*) from term_relations").fetchone()[0]
        n_terms = con.execute("select count(*) from terms").fetchone()[0]
        con.close()
    return ret_f == n_terms and n1_f == 0 and n_rel == 0 and ret_r == n_terms, (
        "terms=%d 但 facts=%d relations=%d；facts_rebuild 返回=%d，relations_rebuild 返回=%d" % (
            n_terms, n1_f, n_rel, ret_f, ret_r))


CHECKS = [
    ("Q-01", "P0 反馈自动入库覆盖既有词条：DELETE terms 不清理 facts/relations/links/fts，悬挂边使他人因果链失效", q01),
    ("Q-02", "P1 parse_feed JSON 字段类型未校验：confidence 非数值/aliases 非字符串 → ValueError/TypeError 未捕获", q02),
    ("Q-03", "P1 HTTP 请求体非 dict：/api/ask 抛 AttributeError，连接被断开无响应", q03),
    ("Q-04", "P1 单字查询兜底得分过高 + _kw_match 短关键词比值恒真 → 任意单字符高置信答出无关词条", q04),
    ("Q-05", "P1 纯数字/含数字问句靠数字 bigram 高分误命中不相关词条", q05),
    ("Q-06", "P1 千分位逗号截断数字（12,000→0.0 平方公里）→ 比较结论相反", q06),
    ("Q-07", "P1 负温度丢失负号 → 温度比较方向相反", q07),
    ("Q-08", "P1 效率/透光率比较差值单位错为「瓦」；30%-50% 范围被拆为两条并静默取最大值", q08),
    ("Q-09", "P1 比较器只取前两个实体，三实体「最大」漏掉真正最大者", q09),
    ("Q-10", "P1 否定因果句（不会导致）被抽成正向因果边并作为根本原因输出", q10),
    ("Q-11", "P1 多事件年份词条比较忽略事件词（首次发现/量产），取 min/max 答错", q11),
    ("Q-12", "P1 AST 沙盒无内存/规模上限，字符串与列表乘法炸弹放行（1e8 约 100MB）", q12),
    ("Q-13", "P2 拒答 reason 回显内部规范标题（别名/关键词 → 正式标题）", q13),
    ("Q-14", "P2 feed 更新路径漏写 domain 字段，仅改 domain 时 updated 恒为 1 且字段不变", q14),
    ("Q-15", "P2 --clear 不清 term_facts/term_relations/term_links，残留悬挂关系", q15),
    ("Q-16", "P2 atomic=True 词条缩短后旧「·事实N」条目不清理", q16),
    ("Q-17", "P2 标题后紧跟年份/数字触发 hard_conflict，合法问句被误拒答（score cap 0.30）", q17),
    ("Q-18", "P2 显式因果边存在但因问句焦点稀释被拒答", q18),
    ("Q-19", "P2 单句多因果只抽第一条且 effect 吞并后一句", q19),
    ("Q-20", "P2 显式因果路径缺公式/套话过滤（隐含路径有），主库已有脏边", q20),
    ("Q-21", "P2 extract_facts 不做 NFKC：全角数字/百分号 ９５％ 抽不出事实", q21),
    ("Q-22", "P2 「更大/更小」泛尺寸回退到 year 等非尺寸属性仍以 compare 作答", q22),
    ("Q-23", "P2 /api/sandbox 非法 JSON 请求体被静默当作空代码返回 ok=True", q23),
    ("Q-24", "P2 行模式标题超过 60 字或空定义被静默丢弃且无 warning", q24),
    ("Q-25", "P2 facts_rebuild/relations_rebuild 返回值是「处理词条数」而非文档所述「补齐条数」", q25),
]


def main():
    print("MiniBrain 内部 QA 缺陷复现集（只读主库副本/临时库；不触碰 5392/5398）\n")
    for qid, title, fn in CHECKS:
        check(qid, title, fn)
    repro = sum(1 for _, ok, _, _ in RESULTS if ok)
    sev = {"P0": [0, 0], "P1": [0, 0], "P2": [0, 0]}
    for qid, ok, title, _ in RESULTS:
        s = title.split()[0]
        sev[s][0] += 1
        sev[s][1] += int(ok)
    print("\n合计 %d 个缺陷用例：复现 %d，未复现 %d" % (len(RESULTS), repro, len(RESULTS) - repro))
    print("按级别: " + " | ".join("%s %d/%d" % (k, v[1], v[0]) for k, v in sev.items()))
    return 0 if repro == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
