# -*- coding: utf-8 -*-
"""语义泛化层（拼音纠错 / 语料同义 / 共现近邻）验收脚本。

只读主库、内置库、词典库与 data/semantic_kb.sqlite3；不写入任何业务库。
运行：python _eval/semantic_kb_verify.py
"""
import pathlib
import sys
import time

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402

SEM = BASE / "data" / "semantic_kb.sqlite3"
MAIN = BASE / "data" / "mini_brain.sqlite3"
BUILTIN = BASE / "data" / "builtin_kb.sqlite3"
LEXICON = BASE / "data" / "zh_lexicon.sqlite3"
PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("[%s] %s%s" % ("PASS" if cond else "FAIL", name, ("  -> " + str(detail)[:140]) if detail else ""))


def _ro_write_fails(con):
    try:
        con.execute("INSERT INTO meta(key, value) VALUES ('x', 'y')")
        return False
    except Exception:
        return True


def main():
    check("S-00 语义库文件存在", SEM.exists(), SEM)
    sem = mb.open_semantic(SEM)
    check("S-01 open_semantic 只读打开 + 写入失败", sem is not None and _ro_write_fails(sem.con))
    check("S-02 open_semantic 不存在路径返回 None", mb.open_semantic(BASE / "data" / "nope.sqlite3") is None)
    check("S-03 语义库体积 < 20MB", SEM.stat().st_size < 20 * 1048576, "%.2f MB" % (SEM.stat().st_size / 1048576.0))

    # ---------- A. 语义库结构与规模 ----------
    con_s = sem.con
    n_py = con_s.execute("SELECT count(*) FROM pinyin").fetchone()[0]
    py = dict(con_s.execute("SELECT ch, py FROM pinyin"))
    check("A-01 拼音表覆盖 >= 40000 字", n_py >= 40000, n_py)
    check("A-02 拼音抽样（多音/易错字）",
          py.get("星") == "xing" and py.get("铃") == "ling" and py.get("玲") == "ling"
          and py.get("熵") == "shang" and py.get("商") == "shang"
          and py.get("擎") == "qing" and py.get("惊") == "jing",
          {k: py.get(k) for k in ("星", "铃", "玲", "熵", "商", "擎", "惊")})
    one = lambda sql, *a: con_s.execute(sql, a).fetchone()[0]
    check("A-03 标题精确拼音键（雾铃草/光合作用/勾股定理）",
          one("SELECT count(*) FROM title_py WHERE key='wu ling cao' AND kind='exact' AND title='雾铃草'") == 1
          and one("SELECT count(*) FROM title_py WHERE key='guang he zuo yong' AND kind='exact' AND title='光合作用'") == 1
          and one("SELECT count(*) FROM title_py WHERE key='gou gu ding li' AND kind='exact' AND title='勾股定理'") == 1)
    check("A-04 标题单音节通配键（xing xian yin * → 星弦引擎）",
          con_s.execute("SELECT title FROM title_py WHERE key='xing xian yin *' AND kind='near'").fetchall()
          and "星弦引擎" in [r[0] for r in con_s.execute(
              "SELECT title FROM title_py WHERE key='xing xian yin *' AND kind='near'")])
    kinds = {r[0]: r[1] for r in con_s.execute("SELECT kind, count(*) FROM alias GROUP BY kind")}
    check("A-05 语料同义边：redirect / pattern / cluster 三类齐全",
          kinds.get("redirect", 0) >= 2000 and kinds.get("pattern", 0) >= 30
          and kinds.get("cluster", 0) >= 500, kinds)
    for skey, canon in (("三文鱼", "鲑鱼"), ("七巧节", "七夕"), ("三角尺", "三角板"),
                        ("上元节", "元宵节"), ("三文治", "三明治")):
        n = one("SELECT count(*) FROM alias WHERE skey=? AND canonical=?", skey, canon)
        check("A-06 同义边 %s → %s" % (skey, canon), n >= 1, n)
    check("A-07 别名 手机 → 手提电话（短释义并列学习）",
          one("SELECT count(*) FROM alias WHERE skey='手机' AND canonical='手提电话'") >= 1)
    check("A-08 共现近邻 打雷 → 闪电（cooc >= 3）",
          one("SELECT count(*) FROM related WHERE term='打雷' AND nbr='闪电' AND cooc >= 3") == 1,
          [tuple(r) for r in con_s.execute("SELECT nbr, cooc, pmi FROM related WHERE term='打雷'")])
    check("A-09 歧义/无共现词 九章算术 不产生近邻",
          one("SELECT count(*) FROM related WHERE term='九章算术'") == 0)
    meta = dict(con_s.execute("SELECT key, value FROM meta"))
    check("A-10 meta 版本与规模字段", meta.get("version") == "semantic-v1"
          and int(meta.get("pinyin_chars", 0)) >= 40000, meta.get("version"))
    title_exact = one("SELECT count(DISTINCT title) FROM title_py WHERE kind='exact'")
    check("A-11 已建拼音键标题数 >= 40000", title_exact >= 40000, title_exact)
    check("A-12 词典库已知真词不会被当成错别字改写（世纪 → 世纪不是任何已知标题）",
          one("SELECT count(*) FROM title_py WHERE title='世纪' AND kind='exact'") >= 1)

    # ---------- B. 主库 + 内置库 + 语义层 ----------
    main_con = mb.open_db_ro(MAIN)
    bcon = mb.open_db_ro(BUILTIN)
    lex_con = mb.open_db_ro(LEXICON) if LEXICON.exists() else None
    _ = sem.pinyin_table()  # 预热拼音表，便于测耗时

    def ask_sem(con, q, with_builtin=True):
        return mb.ask(con, q, builtin=bcon if with_builtin else None, semantic=sem)

    # (问句, 期望标题, 期望语义类型, 期望层)
    main_cases = [
        ("雾玲草是什么", "雾铃草", "pinyin_exact", None),
        ("量子石榴石协振腔是什么", "量子石榴石谐振腔", "pinyin_exact", None),
        ("星弦引惊是什么", "星弦引擎", "pinyin_near", None),
        ("光和作用是什么", "光合作用", "pinyin_exact", "builtin"),
        ("五谷丰灯是什么意思", "五谷丰登", "pinyin_exact", "builtin"),
        ("勾股定锂是什么", "勾股定理", "pinyin_exact", "builtin"),
        ("三角尺是什么", "三角板", "alias", "builtin"),
        ("七巧节是什么", "七夕", "alias", "builtin"),
        ("三文鱼是什么", "鲑鱼", "alias", "builtin"),
        ("上元节是什么", "元宵节", "alias", "builtin"),
        ("三文治是什么", "三明治", "alias", "builtin"),
        ("手机是什么", "手提电话", "alias", "builtin"),
        ("麦粉是什么", "面粉", "alias", "builtin"),
    ]
    lat = []
    for i, (q, title, typ, layer) in enumerate(main_cases, 1):
        t = time.perf_counter()
        r = ask_sem(main_con, q)
        lat.append((time.perf_counter() - t) * 1000)
        sv = (r.get("semantic") or {}).get("type")
        lv = r.get("evidence", {}).get("layer")
        ok = (not r.get("refused")) and r.get("title") == title and sv == typ and lv == layer
        check("B-%02d 语义命中 %s → %s" % (i, q, title), ok,
              "title=%s sem=%s layer=%s score=%s" % (r.get("title"), sv, lv, r.get("score")))

    # 共现近邻兜底：打雷 → 闪电
    r = ask_sem(main_con, "打雷是怎么回事")
    sv = r.get("semantic") or {}
    check("B-30 共现近邻 打雷是怎么回事 → 闪电（相关标注、降权）",
          (not r.get("refused")) and r.get("title") == "闪电" and sv.get("type") == "related"
          and r.get("score") <= 0.75 and "语义近邻" in (r.get("reply") or "")
          and sv.get("note") == "共现关联，非严格同义",
          "title=%s score=%s reply=%s" % (r.get("title"), r.get("score"), (r.get("reply") or "")[:40]))
    # 近邻不得抢走精确命中
    r = ask_sem(main_con, "量子是什么")
    check("B-31 精确标题命中不被共现近邻改写（量子 → 量子，非 量子力学）",
          (not r.get("refused")) and r.get("title") == "量子" and not r.get("semantic"),
          (r.get("title"), (r.get("semantic") or {}).get("type")))
    r = ask_sem(main_con, "手机卡是什么")
    check("B-32 精确标题命中不被别名改写（手机卡 → 手机卡）",
          (not r.get("refused")) and r.get("title") == "手机卡" and not r.get("semantic"), r.get("title"))
    r = ask_sem(main_con, "星弦引擎是什么")
    check("B-33 直接精确命中仍走原链路（星弦引擎）",
          (not r.get("refused")) and r.get("title") == "星弦引擎" and r.get("score") == 1.0
          and not r.get("semantic"), (r.get("title"), r.get("score")))
    for q, title in (("中心极限定理是什么", "中心极限定理"), ("逆熵钟摆定律是什么", "逆熵钟摆定律"),
                     ("本地服务无鉴权是什么", "本地服务无鉴权")):
        r = ask_sem(main_con, q)
        check("B-34 同音归一后已精确命中不改标语义纠错：%s" % q,
              (not r.get("refused")) and r.get("title") == title and r.get("score") == 1.0
              and not r.get("semantic"),
              "title=%s score=%s sem=%s" % (r.get("title"), r.get("score"), (r.get("semantic") or {}).get("type")))

    # ---------- C. 词典库（4 万条） ----------
    if lex_con is not None:
        lex_cases = [
            ("光合租用是什么", "光合作用", "pinyin_near"),
            ("五谷丰灯是什么意思", "五谷丰登", "pinyin_exact"),
            ("勾股定锂是什么", "勾股定理", "pinyin_exact"),
        ]
        for i, (q, title, typ) in enumerate(lex_cases, 1):
            t = time.perf_counter()
            r = mb.ask(lex_con, q, semantic=sem)
            ms = (time.perf_counter() - t) * 1000
            ok = (not r.get("refused")) and r.get("title") == title and (r.get("semantic") or {}).get("type") == typ
            check("C-%02d 词典库语义纠错 %s → %s（%.1fms）" % (i, q, title, ms), ok,
                  "title=%s sem=%s score=%s" % (r.get("title"), (r.get("semantic") or {}).get("type"), r.get("score")))
        r = mb.ask(lex_con, "手机是什么", semantic=sem)
        check("C-04 词典库精确词条不被别名抢答（手机 → 手机）",
              (not r.get("refused")) and r.get("title") == "手机" and not r.get("semantic"), r.get("title"))
        r = mb.ask(lex_con, "水是什么", semantic=sem)
        check("C-05 词典库单字精确命中（水）",
              (not r.get("refused")) and r.get("title") == "水" and not r.get("semantic"), r.get("title"))
        r = mb.ask(lex_con, "zzxq不存在", semantic=sem)
        check("C-06 词典库未知英文串拒答", bool(r.get("refused")), r.get("score"))

    # ---------- D. 护栏与门控（语义层不得绕过） ----------
    guards = [
        "不存在的概念 xyz123 是什么",
        "量子蓝牙石榴 9981",
        "星弦引擎-9981 太空微波炉是什么",
        "月亮二号是什么",
        "勾股定里 9527 是什么",
        "蓝釉菌丝纳米量子陀螺 404 是什么",
        "雾铃草二号火星基地 2027 是什么",
        "黑巧克力是谁发明的",
        "鑫",
    ]
    for i, q in enumerate(guards, 1):
        r = ask_sem(main_con, q)
        check("D-%02d 护栏拒答：%s" % (i, q), bool(r.get("refused")),
              "refused=%s title=%s sem=%s" % (r.get("refused"), r.get("title"), (r.get("semantic") or {}).get("type")))
    # 同音真词不误纠：世纪是词典真词，内置库没有世纪，也不该被拼音改写成同音词
    r = ask_sem(main_con, "世纪是什么")
    check("D-10 真词同音不误纠（世纪拒答而非改写成同音词）", bool(r.get("refused")),
          "refused=%s title=%s sem=%s" % (r.get("refused"), r.get("title"), (r.get("semantic") or {}).get("type")))
    r = ask_sem(main_con, "实际是什么")
    check("D-11 真词同音不误纠（实际不产生拼音纠错标注）",
          (r.get("semantic") or {}).get("type") != "pinyin_exact",
          "title=%s sem=%s" % (r.get("title"), (r.get("semantic") or {}).get("type")))

    # ---------- E. 不传 semantic 时保持旧行为 ----------
    r = mb.ask(main_con, "雾玲草是什么", builtin=bcon)
    check("E-01 不传语义层：雾玲草仍按旧链路拒答（无 semantic 字段）",
          bool(r.get("refused")) and "semantic" not in r, r.get("score"))
    r = mb.ask(main_con, "星弦引惊是什么", builtin=bcon)
    check("E-02 不传语义层：星弦引惊不会切到 星弦引擎",
          "semantic" not in r and r.get("title") != "星弦引擎", r.get("title"))

    # ---------- F. 性能 ----------
    avg = sum(lat) / max(len(lat), 1)
    check("F-01 主库语义命中平均耗时 < 100ms", avg < 100, "%.1f ms/问（含主库拒答全表精排的少数用例）" % avg)
    if lex_con is not None:
        t = time.perf_counter()
        for q in ("光合租用是什么", "五谷丰灯是什么意思", "勾股定锂是什么"):
            mb.ask(lex_con, q, semantic=sem)
        lms = (time.perf_counter() - t) * 1000 / 3
        check("F-02 词典库语义纠错平均耗时 < 60ms", lms < 60, "%.1f ms/问" % lms)

    for c in (main_con, bcon, lex_con, sem.con if sem else None):
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
    print("\n合计 %d 项：PASS %d，FAIL %d" % (len(PASS) + len(FAIL), len(PASS), len(FAIL)))
    if FAIL:
        print("FAIL 项：", FAIL)
        sys.exit(1)


if __name__ == "__main__":
    main()
