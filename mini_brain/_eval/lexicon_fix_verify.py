# -*- coding: utf-8 -*-
"""词典库（data/zh_lexicon.sqlite3 / 5398 服务）修复验收。

做两件事：
1. 把词典库复制到临时目录，检查 schema 升级、派生表策略（facts 保留 / relations 与 links 按词典域跳过）、
   FTS 一致性、悬挂行、问答护栏与单字查询、feed 幂等；
2. 若 5398 服务在线，做 HTTP 端到端验收（含非对象 body 400、错误 token 401、拒答不泄露标题）。

用法：
    python _eval/lexicon_fix_verify.py
"""
import json
import pathlib
import shutil
import sys
import tempfile
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
import mini_brain as mb  # noqa: E402

DB = ROOT / "data" / "zh_lexicon.sqlite3"
TOKEN = (ROOT / "data" / "token.txt").read_text().strip() if (ROOT / "data" / "token.txt").exists() else ""
PORT = 5398

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print("[%s] %s%s" % ("PASS" if cond else "FAIL", name, ("  -> " + str(detail)) if detail else ""))


def db_checks():
    with tempfile.TemporaryDirectory() as td:
        p = pathlib.Path(td) / "lex.sqlite3"
        shutil.copy2(DB, p)
        con = mb.init_db(p)
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        need = {"terms", "terms_fts", "term_facts", "term_relations", "term_links", "feedback"}
        check("L-01 升级后 6 张表齐全", need <= tables, sorted(need - tables))
        n_terms = con.execute("SELECT count(*) FROM terms").fetchone()[0]
        n_fts = con.execute("SELECT count(*) FROM terms_fts").fetchone()[0]
        n_facts = con.execute("SELECT count(*) FROM term_facts").fetchone()[0]
        n_rel = con.execute("SELECT count(*) FROM term_relations").fetchone()[0]
        n_links = con.execute("SELECT count(*) FROM term_links").fetchone()[0]
        n_fb = con.execute("SELECT count(*) FROM feedback").fetchone()[0]
        check("L-02 词条数 39994 未丢", n_terms == 39994, n_terms)
        check("L-03 FTS 行数与词条一致", n_fts == n_terms, (n_fts, n_terms))
        check("L-04 FTS 无缺失/多余 rowid",
              con.execute("SELECT count(*) FROM terms t LEFT JOIN terms_fts f ON f.rowid=t.id WHERE f.rowid IS NULL").fetchone()[0] == 0
              and con.execute("SELECT count(*) FROM terms_fts f LEFT JOIN terms t ON f.rowid=t.id WHERE t.id IS NULL").fetchone()[0] == 0)
        try:
            con.execute("INSERT INTO terms_fts(terms_fts) VALUES('integrity-check')")
            ok = True
        except Exception as e:  # noqa: BLE001
            ok = False
            detail = str(e)
            print("  fts integrity error:", e)
        check("L-05 FTS5 integrity-check 通过", ok)
        check("L-06 词典域 facts 保留（年份/尺寸等）", n_facts > 0, n_facts)
        check("L-07 词典域不建因果边", n_rel == 0, n_rel)
        check("L-08 词典域不建提及/因果图", n_links == 0, n_links)
        check("L-09 feedback 保持 0", n_fb == 0, n_fb)
        dangling = con.execute("SELECT count(*) FROM term_facts WHERE term_id NOT IN (SELECT id FROM terms)").fetchone()[0]
        check("L-10 无悬挂派生行", dangling == 0, dangling)

        # 领域策略：即使释义含显式因果词也不抽边
        cs = mb.extract_causes("比喻一个念头的差错，导致严重后果", "", "中文维基词典")
        check("L-11 词典域显式因果也被跳过", cs == [], cs)
        fs = mb.extract_facts("七七事变：1937年7月7日发生。", "")
        check("L-12 词典域事实抽取仍可用", any(f["attr"] == "year" and int(f["value_num"]) == 1937 for f in fs),
              [(f["attr"], f["value_text"]) for f in fs])
        ents = mb.resolve_entities(con, "番茄和西红柿有什么关系")
        check("L-13 词典域关闭实体级推理", ents == [], len(ents))

        # 问答行为（在临时副本上）
        def ask(q):
            return mb.ask(con, q)

        r = ask("黼")
        check("L-14 单字词条可查（黼）", not r.get("refused") and r.get("title") == "黼" and "古诸侯的礼服" in (r.get("reply") or ""),
              (r.get("title"), r.get("score")))
        r = ask("一")
        check("L-15 单字词条可查（一）", not r.get("refused") and r.get("title") == "一", r.get("title"))
        r = ask("西红柿")
        check("L-16 同义归一 西红柿→番茄", not r.get("refused") and r.get("title") == "番茄", r.get("title"))
        r = ask("水是什么")
        check("L-17 水是什么→水（不误中复合词前缀）", not r.get("refused") and r.get("title") == "水", r.get("title"))
        for q in ("的", "a", "7", "2025", "  "):
            r = ask(q)
            check("L-18 拒答虚词/单字母/纯数字/空白：%r" % q,
                  r.get("refused") and "title" not in r and "top_candidate" not in r,
                  (r.get("refused"), r.get("reason", "")[:20]))
        r = ask("zzxq不存在")
        check("L-19 未知词拒答且不泄露标题",
              r.get("refused") and "title" not in r and "top_candidate" not in r, r.get("reason", "")[:24])
        r = ask("中暑为什么")
        check("L-20 词典库“为什么”不误走因果链", r.get("intent") != "causal" and not r.get("refused"),
              (r.get("intent"), r.get("title")))
        r = ask("甲和乙有什么关系")
        check("L-21 词典库不做提及链多跳", r.get("refused") and "title" not in r,
              (r.get("refused"), r.get("reason", "")[:24]))
        r = ask("番茄和胰岛素有什么因果关系")
        check("L-22 词典库无因果链时拒答", r.get("refused") and "title" not in r, r.get("reason", "")[:24])

        # feed 幂等与增量（临时副本）
        base = con.execute("SELECT count(*) FROM terms").fetchone()[0]
        txt = "验收测试词：用于验证词典库增量写入的词条。"
        f1 = mb.feed(con, txt, source="词典库验收")
        f2 = mb.feed(con, txt, source="词典库验收")
        after = con.execute("SELECT count(*) FROM terms").fetchone()[0]
        check("L-23 词典库 feed 增量且幂等", f1["added"] == 1 and f2["added"] == 0 and f2["updated"] == 0 and after == base + 1,
              (f1["added"], f2["added"], f2["updated"], after - base))
        check("L-24 词典库 feed 后仍不产生因果/链接",
              con.execute("SELECT count(*) FROM term_relations").fetchone()[0] == 0
              and con.execute("SELECT count(*) FROM term_links").fetchone()[0] == 0)
        con.close()


def http_checks():
    if not TOKEN:
        check("H-00 本地 token 可用", False, "data/token.txt 缺失")
        return

    def call(path, data=None, token=TOKEN):
        headers = {"Content-Type": "application/json", "X-Token": token}
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (PORT, path),
                                     data=data, headers=headers,
                                     method="POST" if data is not None else "GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    try:
        code, st = call("/api/status")
    except Exception as e:  # noqa: BLE001
        # HTTP 段依赖运行中的 5398 词典库服务；服务未启动时记 SKIP（不计入 FAIL）
        print("[SKIP] H 段（5398 服务未在线：%s: %s；启动后重跑可覆盖 H-01~H-06）"
              % (type(e).__name__, e))
        return
    check("H-01 5398 服务在线", code == 200 and st.get("terms") == 39994, st)
    code, d = call("/api/ask", json.dumps({"text": "黼"}, ensure_ascii=False).encode("utf-8"))
    check("H-02 HTTP 单字词条 黼", code == 200 and not d.get("refused") and d.get("title") == "黼", d.get("title"))
    code, d = call("/api/ask", json.dumps({"text": "番茄"}, ensure_ascii=False).encode("utf-8"))
    check("H-03 HTTP 番茄", code == 200 and d.get("title") == "番茄" and not d.get("refused"))
    code, d = call("/api/ask", json.dumps({"text": "的"}, ensure_ascii=False).encode("utf-8"))
    check("H-04 HTTP 虚词拒答不泄露", code == 200 and d.get("refused") and "title" not in d and "top_candidate" not in d)
    for body, name in ((b"[1,2]", "非对象 JSON"), (b"{bad", "非法 JSON")):
        try:
            call("/api/ask", body)
            check("H-05 HTTP %s 返回 400" % name, False, "未抛 HTTPError")
        except urllib.error.HTTPError as e:
            payload = json.loads(e.read().decode("utf-8"))
            check("H-05 HTTP %s 返回 400" % name, e.code == 400 and payload.get("ok") is False, (e.code, payload))
    try:
        call("/api/ask", json.dumps({"text": "番茄"}).encode("utf-8"), token="bad-token")
        check("H-06 HTTP 错误 token 返回 401", False, "未抛 HTTPError")
    except urllib.error.HTTPError as e:
        check("H-06 HTTP 错误 token 返回 401", e.code == 401, e.code)


def main():
    print("== 词典库（临时副本）检查 ==")
    db_checks()
    print("\n== 5398 服务 HTTP 检查 ==")
    http_checks()
    failed = [r for r in results if not r[1]]
    print("\n%d/%d PASS" % (len(results) - len(failed), len(results)))
    print("SUMMARY: PASS=%d FAIL=%d" % (len(results) - len(failed), len(failed)))
    if failed:
        for n, _, d in failed:
            print("  FAIL", n, d)
        sys.exit(1)


if __name__ == "__main__":
    main()
