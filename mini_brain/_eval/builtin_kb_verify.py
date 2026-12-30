# -*- coding: utf-8 -*-
"""内置知识库（Z-Hive 教材图谱 / 百科语料 / 教程）+ 内置精确计算 验收脚本。

只读内置库与主库；用户库用临时空库，验证「不做任何投喂即可回答」。
运行：python _eval/builtin_kb_verify.py
"""
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import time

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402

BUILTIN = BASE / "data" / "builtin_kb.sqlite3"
MAIN = BASE / "data" / "mini_brain.sqlite3"
PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("[%s] %s%s" % ("PASS" if cond else "FAIL", name, ("  -> " + str(detail)[:120]) if detail else ""))


def main():
    check("B-00 内置库文件存在", BUILTIN.exists(), BUILTIN)
    con = mb.open_db_ro(BUILTIN)
    one = lambda sql, *a: con.execute(sql, a).fetchone()[0]

    # 1) 结构与规模
    n_terms = one("SELECT count(*) FROM terms")
    n_fts = one("SELECT count(*) FROM terms_fts")
    n_disc = one("SELECT count(*) FROM terms WHERE domain='内置学科'")
    n_pillar = one("SELECT count(*) FROM terms WHERE domain LIKE '内置学科·%'")
    doms = {r["domain"]: r["c"] for r in con.execute(
        "SELECT domain, count(*) c FROM terms GROUP BY domain")}
    check("B-01 内置词条总数 21694", n_terms == 21694, n_terms)
    check("B-02 FTS 行数与词条一致", n_fts == n_terms, (n_fts, n_terms))
    check("B-03 26 个内置学科总览", n_disc == 26, n_disc)
    check("B-04 118 个概念支柱（115 图谱 + 3 种子）", n_pillar == 118, n_pillar)
    check("B-05 百科 15452 / 成语 4798 / 诗词 319 / 典籍 895",
          doms.get("内置百科") == 15452 and doms.get("内置成语") == 4798
          and doms.get("内置诗词") == 319 and doms.get("内置典籍") == 895,
          {k: doms.get(k) for k in ("内置百科", "内置成语", "内置诗词", "内置典籍")})
    check("B-06 教程 86 条", doms.get("内置教程") == 86, doms.get("内置教程"))
    check("B-07 内置库不建因果/提及图", one("SELECT count(*) FROM term_relations") == 0
          and one("SELECT count(*) FROM term_links") == 0)
    try:
        hit = con.execute("SELECT rowid FROM terms_fts WHERE terms_fts MATCH '量子' LIMIT 1").fetchone()
        sqlite_ok = con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        fts_ok = hit is not None and sqlite_ok
    except sqlite3.DatabaseError:
        fts_ok = False
    check("B-08 SQLite 完整性 + FTS5 可检索", fts_ok)
    check("B-09 内置库只读打开（写入应失败）", _ro_write_fails(con))

    tmpdir = pathlib.Path(tempfile.mkdtemp(prefix="mb_b_verify_", dir=str(BASE / "_eval")))
    empty = mb.init_db(tmpdir / "empty.sqlite3")
    main_con = mb.init_db(MAIN)
    try:
        # 2) 不做任何投喂：空用户库 + 内置库回退
        cases = [
            ("理想气体状态方程是什么", "内置学科·大学化学", "理想气体状态方程", "PV = nRT"),
            ("大学化学是什么", "内置学科", "大学化学", "概念支柱"),
            ("五谷丰登是什么意思", "内置成语", "五谷丰登", "丰收"),
            ("登鹳雀楼是谁写的", "内置诗词", "登鹳雀楼（王之涣）", "更上一层楼"),
            ("学而时习之是什么意思", "内置典籍", "子曰：「学而时习之，不亦", "不亦说乎"),
            ("量子是什么", "内置百科", "量子", "物理实体"),
            ("HTML 基础与文档结构讲什么", "内置教程", "HTML 基础与文档结构", "HTML"),
            ("床前明月光下一句", "内置诗词", "静夜思（李白）", "疑是地上霜"),
            ("反脆弱是什么", "内置学科·综合知识种子", "反脆弱", "塔勒布"),
        ]
        for i, (q, dom, title, kw) in enumerate(cases, 1):
            t = time.perf_counter()
            r = mb.ask(empty, q, builtin=con)
            ms = (time.perf_counter() - t) * 1000
            ok = (not r.get("refused")) and r.get("domain") == dom and r.get("title") == title \
                and kw in r.get("reply", "") and r.get("evidence", {}).get("layer") == "builtin"
            check("B-1%d 空库+内置命中：%s" % (i, q), ok,
                  "%.1fms dom=%s title=%s" % (ms, r.get("domain"), r.get("title")))

        # 3) 空库 + 内置：防止短词条硬答伪造/事实追问
        guards = ["量子石榴石谐振腔是什么", "黑巧克力是谁发明的", "黑巧克力为什么是黑的",
                  "番茄为什么是甜的", "zzxq不存在", "今天天气怎么样", "不存在的概念 xyz123 是什么",
                  "月亮二号是什么", "勾股定里 9527 是什么", "量子论是谁提出的", "帮我写一首诗"]
        for i, q in enumerate(guards, 1):
            r = mb.ask(empty, q, builtin=con)
            ok = bool(r.get("refused")) and "title" not in r and "top_candidate" not in r \
                and "知识库为空" not in r.get("reason", "")
            check("B-2%d 空库+内置拒答无泄漏：%s" % (i, q), ok,
                  "score=%s reason=%s" % (r.get("score"), r.get("reason", "")[:26]))

        # 4) 主库 + 内置：主库优先、内置兜底、主库护栏不退化
        r_main = mb.ask(main_con, "星弦引擎是什么", builtin=con)
        check("B-30 主库词条优先（layer 非 builtin）",
              (not r_main["refused"]) and r_main.get("title") == "星弦引擎"
              and r_main.get("evidence", {}).get("layer") != "builtin", r_main.get("title"))
        r_b = mb.ask(main_con, "五谷丰登是什么意思", builtin=con)
        check("B-31 主库未收录时回退内置", (not r_b["refused"]) and r_b.get("domain") == "内置成语"
              and r_b.get("evidence", {}).get("layer") == "builtin", r_b.get("title"))
        r_g = mb.ask(main_con, "黑巧克力是谁发明的", builtin=con)
        check("B-32 主库拒答护栏 + 内置门控：事实追问仍拒答",
              bool(r_g.get("refused")) and "title" not in r_g, r_g.get("reason", "")[:26])

        # 5) 内置精确计算（不依赖任何库/权重）
        calc_cases = [
            ("100以内有多少个质数", "prime_count", 25, "25 个"),
            ("100以内的质数有哪些", "prime_list", "len25", "97"),
            ("1到100之间有多少个质数", "prime_count", 25, None),
            ("小于50的质数", "prime_list", "len15", None),
            ("100以内最大的质数", "prime_max", 97, "97"),
            ("100以内最小的质数", "prime_min", 2, None),
            ("100以内所有质数的和是多少", "prime_sum", 1060, "1060"),
            ("100以内的质数和是多少", "prime_sum", 1060, "1060"),
            ("第10个质数是多少", "nth_prime", 29, "29"),
            ("97是不是质数", "prime_test", True, "是质数"),
            ("100是质数吗", "prime_test", False, "不是质数"),
            ("1是不是质数", "prime_test", False, "既不是质数也不是合数"),
            ("360的质因数分解", "factorize", "2^3 × 3^2 × 5", "360"),
            ("12和18的最大公约数", "gcd", 6, "6"),
            ("4和6的最小公倍数", "lcm", 12, "12"),
            ("10的阶乘", "factorial", 3628800, "3628800"),
            ("2的10次方", "power", 1024, "1024"),
            ("9的平方", "power", 81, "81"),
            ("根号144", "sqrt", 12, "144"),
            ("23*17+5等于多少", "arith", 396, "396"),
            ("计算 (1+2)*3^2", "arith", 27, "27"),
        ]
        for i, (q, kind, ans, kw) in enumerate(calc_cases, 1):
            r = mb.ask(empty, q)  # 不传 builtin，纯内置计算
            c = r.get("calc") or {}
            got_ans = c.get("answer")
            if isinstance(ans, str) and ans.startswith("len"):
                ans_ok = isinstance(got_ans, list) and len(got_ans) == int(ans[3:])
            else:
                ans_ok = got_ans == ans
            ok = (r.get("intent") == "calc" and not r.get("refused") and c.get("kind") == kind
                  and ans_ok and (kw is None or kw in r.get("reply", "")))
            check("B-4%02d 内置计算：%s" % (i, q), ok,
                  "kind=%s ans=%s" % (c.get("kind"), str(c.get("answer"))[:30]))
        non_calc = ["洛伦兹混沌系统2030是什么", "星弦引擎-9981 太空微波炉是什么",
                    "甲城2024年人口多少", "月亮二号是什么", "水的化学式是什么"]
        noise = [q for q in non_calc if mb.ask(empty, q).get("intent") == "calc"]
        check("B-50 非计算问句不误触发计算", not noise, noise)

        # 6) 性能抽样
        t = time.perf_counter()
        for q, _, _, _ in cases:
            mb.ask(empty, q, builtin=con)
        avg_ms = (time.perf_counter() - t) * 1000 / len(cases)
        check("B-60 内置回退平均耗时 < 120ms", avg_ms < 120, "%.1f ms/问" % avg_ms)
    finally:
        empty.close()
        main_con.close()
        con.close()
        shutil.rmtree(tmpdir, ignore_errors=True)

    print("\n合计 %d 项：PASS %d，FAIL %d" % (len(PASS) + len(FAIL), len(PASS), len(FAIL)))
    if FAIL:
        print("FAIL 项：", FAIL)
        sys.exit(1)


def _ro_write_fails(con):
    try:
        con.execute("INSERT INTO feedback(query,definition,auto_added,created_at) VALUES ('x','y',0,0)")
        return False
    except sqlite3.OperationalError:
        return True


if __name__ == "__main__":
    main()
