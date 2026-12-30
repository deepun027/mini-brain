# -*- coding: utf-8 -*-
"""向量语义层（PPMI-SVD 词向量 + 标题/定义句向量）验收脚本。

只读主库/内置库/词典库与 data/vector_kb.sqlite3、data/semantic_kb.sqlite3；不写入业务库。
运行：python _eval/vector_kb_verify.py
"""
import http.client
import json
import pathlib
import sys
import threading
import time

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402
import build_vector_kb as bv  # noqa: E402

VEC = BASE / "data" / "vector_kb.sqlite3"
MAIN = BASE / "data" / "mini_brain.sqlite3"
BUILTIN = BASE / "data" / "builtin_kb.sqlite3"
LEXICON = BASE / "data" / "zh_lexicon.sqlite3"
PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("[%s] %s%s" % ("PASS" if cond else "FAIL", name, ("  -> " + str(detail)[:150]) if detail else ""))


def _ro_write_fails(con):
    try:
        con.execute("INSERT INTO meta(k, v) VALUES ('x', 'y')")
        return False
    except Exception:
        return True


def main():
    check("V-00 向量库文件存在", VEC.exists(), VEC)
    vkb = mb.open_vector(VEC)
    check("V-01 open_vector 只读打开 + 写入失败",
          vkb is not None and _ro_write_fails(vkb.con))
    check("V-02 open_vector 不存在路径返回 None",
          mb.open_vector(BASE / "data" / "nope.sqlite3") is None)
    size_mb = VEC.stat().st_size / 1048576.0
    check("V-03 向量库体积 < 45MB", size_mb < 45, "%.2f MB" % size_mb)

    # ---------- A. 结构 / 规模 / 切词一致性 ----------
    con = vkb.con
    meta = dict(con.execute("SELECT k, v FROM meta").fetchall())
    one = lambda sql, *a: con.execute(sql, a).fetchone()[0]
    check("A-01 meta 完整（version/dim/docs/model/tokenizer）",
          meta.get("version") == "1" and int(meta.get("dim", 0)) >= 32
          and int(meta.get("docs", 0)) >= 50000 and "PPMI-SVD" in meta.get("model", "")
          and "FMM" in meta.get("tokenizer", ""), meta)
    n_vocab = one("SELECT count(*) FROM vocab")
    n_emb = one("SELECT count(*) FROM vocab WHERE vec IS NOT NULL")
    n_rare = one("SELECT count(*) FROM vocab WHERE vec IS NULL")
    n_docs = one("SELECT count(*) FROM docs")
    n_dt = one("SELECT count(*) FROM doc_terms")
    n_nbr = one("SELECT count(*) FROM nbr")
    check("A-02 词表规模（总表 >= 60000，向量词 >= 30000）",
          n_vocab >= 60000 and n_emb >= 30000 and n_rare >= 1,
          {"vocab": n_vocab, "embed": n_emb, "rare": n_rare})
    check("A-03 文档 / 倒排 / 同义扩展规模",
          n_docs >= 50000 and n_dt >= 300000 and n_nbr >= 100000,
          {"docs": n_docs, "doc_terms": n_dt, "nbr": n_nbr})
    dim = vkb.dim
    bad_len = one("SELECT count(*) FROM vocab WHERE vec IS NOT NULL AND length(vec) != ?", dim)
    check("A-04 词向量均为 int8 且长度 == dim", bad_len == 0, {"dim": dim, "bad": bad_len})
    # int8 归一化量化后模长约 127
    blobs = [r[0] for r in con.execute("SELECT vec FROM vocab WHERE vec IS NOT NULL LIMIT 50")]
    norms = []
    for b in blobs:
        a = __import__("array").array("b")
        a.frombytes(b)
        norms.append((sum(x * x for x in a)) ** 0.5)
    check("A-05 词向量量化模长在 [118, 129]", all(118 <= x <= 129 for x in norms),
          (round(min(norms), 1), round(max(norms), 1)))
    n_docs_bad = one("SELECT count(*) FROM docs WHERE length(vec) != ?", dim)
    check("A-06 句向量均为 int8 且长度 == dim", n_docs_bad == 0, n_docs_bad)

    # 低频实词入表（df==1）：不参与训练但有 idf / 倒排
    r_hua = con.execute("SELECT id, df, idf, vec FROM vocab WHERE term='画圆'").fetchone()
    check("A-07 低频实词「画圆」以 df=1、无向量入表",
          r_hua is not None and int(r_hua["df"]) == 1 and r_hua["vec"] is None
          and float(r_hua["idf"]) > 5.0,
          tuple(r_hua) if r_hua else None)
    yuan = con.execute("SELECT id FROM docs WHERE title='圆规' AND lib='lexicon'").fetchone()
    hit = con.execute("SELECT 1 FROM doc_terms WHERE tid=? AND doc=?",
                      (r_hua["id"], yuan["id"])).fetchone() if (r_hua and yuan) else None
    check("A-08 doc_terms 含 画圆 → 圆规 的倒排", hit is not None)

    # nbr 同义扩展抽样（词林同义级）
    def nbrs(t):
        return {r[0]: float(r[1]) for r in con.execute(
            "SELECT nbr, sim FROM nbr WHERE term=? ORDER BY sim DESC", (t,))}
    check("A-09 nbr 同义扩展（西红柿→番茄 0.95 / 马铃薯→土豆 0.95）",
          nbrs("西红柿").get("番茄", 0) >= 0.9 and nbrs("马铃薯").get("土豆", 0) >= 0.9,
          (list(nbrs("西红柿").items())[:3], list(nbrs("马铃薯").items())[:3]))
    check("A-10 nbr 仅保留同义/同类级（sim >= 0.72）",
          one("SELECT count(*) FROM nbr WHERE sim < 0.72") == 0)

    # 运行期与构建期切词完全一致
    check("A-11 停用词表运行期/构建期一致",
          mb._VEC_STOP == bv.VEC_STOP and mb._VEC_STOP_CHARS == bv.VEC_STOP_CHARS)
    vocab, trie = vkb._ensure()
    samples = ["用来画圆的工具是什么", "世界上最高的陆生动物是什么", "人体血液中运输氧气的细胞是什么",
               "会变色的爬行动物是什么", "水在摄氏温度零度以下凝结成的固体是什么",
               "绿色植物进行光合作用的细胞器是什么"]
    same = all(mb._vec_tokenize(q, trie) == bv._tokenize(q, trie) for q in samples)
    check("A-12 运行期与构建期切词结果一致（6 条样本）", same,
          [mb._vec_tokenize(q, trie) for q in samples[:3]])
    check("A-13 切词回归：未登录连续段不跨虚词产生「的细」「行」类噪声",
          mb._vec_tokenize("用来画圆的工具是什么", trie) == ["画圆", "工具"]
          and mb._vec_tokenize("世界上最高的陆生动物是什么", trie) == ["世界", "最高", "陆生", "动物"]
          and "的细" not in vocab and "上最" not in vocab)

    # ---------- B. 检索与作答（词典库） ----------
    lex = mb.open_db_ro(LEXICON)
    bi = mb.open_db_ro(BUILTIN)
    main_con = mb.open_db_ro(MAIN)
    sem = mb.open_semantic()
    vec = mb.open_vector()

    def ask_lex(q):
        return mb.ask(lex, q, semantic=sem, vector=vec)

    hits = [
        ("地球唯一的天然卫星是什么", "月球"),
        ("用来画圆的工具是什么", "圆规"),
        ("用于指示方向的工具是什么", "指南针"),
        ("水在摄氏温度零度以下凝结成的固体是什么", "冰块"),
        ("常温下呈液态的金属是什么", "水银"),
        ("世界上最高的陆生动物是什么", "长颈鹿"),
        ("用鳃呼吸的动物是什么", "鱼"),
    ]
    lat = []
    for i, (q, want) in enumerate(hits):
        t0 = time.perf_counter()
        r = ask_lex(q)
        lat.append((time.perf_counter() - t0) * 1000)
        sv = r.get("semantic") or {}
        mb_list = (r.get("evidence") or {}).get("matched_by") or []
        ok = (r.get("ok") and r.get("title") == want and sv.get("type") == "vector"
              and sv.get("to") == want and "query_tokens" in sv
              and float(r.get("score", 0)) >= mb.ACCEPT_SCORE and float(r.get("score", 0)) <= 0.88
              and mb_list and str(mb_list[0]).startswith("向量语义(")
              and str(r.get("reply", "")).startswith("（向量语义检索"))
        check("B-01.%d 向量命中 %s → %s" % (i + 1, q, want), ok,
              {"title": r.get("title"), "score": r.get("score"), "sem": sv.get("type"),
               "cos": sv.get("cos"), "cov": sv.get("coverage"), "margin": sv.get("margin")})

    r1 = ask_lex("用来画圆的工具是什么")
    r2 = ask_lex("用来画圆的工具是什么")
    check("B-02 同问重复检索结果确定一致",
          (r1.get("title"), r1.get("score"), (r1.get("semantic") or {}).get("cos"))
          == (r2.get("title"), r2.get("score"), (r2.get("semantic") or {}).get("cos")))

    r_novec = mb.ask(lex, "用来画圆的工具是什么", semantic=sem, vector=None)
    check("B-03 vector=None 时结果不带向量标注（旧行为不受影响）",
          (r_novec.get("semantic") or {}).get("type") != "vector"
          and not any("向量语义" in str(x) for x in ((r_novec.get("evidence") or {}).get("matched_by") or [])))

    check("B-04 向量命中平均耗时 < 150ms", sum(lat) / len(lat) < 150,
          "%.1f ms/问" % (sum(lat) / len(lat)))
    check("B-05 置信度封顶 0.88 且来自 (0.42 + 0.5*综合分)",
          all(float(ask_lex(q).get("score", 0)) <= 0.8801 for q, _ in hits[:3]))

    # 拒绝：无强证据/歧义问句不接管
    negs = ["会变色的爬行动物是什么", "能导电的金属是什么", "太阳系中最大的行星是什么",
            "最大的海洋动物是什么", "水凝固成的固体是什么", "用来看远处的东西是什么",
            "用来写字的工具是什么", "什么动物脖子最长", "脖子很长的动物是什么"]
    for i, q in enumerate(negs):
        r = mb._try_vector(lex, q, mb.normalize(q), 0.42, time.perf_counter(), vec)
        check("C-01.%d 弱证据/歧义问句不接管：%s" % (i + 1, q), r is None,
              (r or {}).get("title"))
    for i, q in enumerate(["星星为什么会发光", "水在0度以下为什么会结冰",
                           "氢和氦有什么区别", "月亮和地球哪个更大"]):
        r = mb._try_vector(lex, q, mb.normalize(q), 0.42, time.perf_counter(), vec)
        check("C-02.%d 解释/比较/数字问句不接管：%s" % (i + 1, q), r is None,
              (r or {}).get("title"))

    # 覆盖率门槛：两词查询必须近乎全覆盖（防止「能导电的金属→印制电路板」仅覆盖「导电」）
    toks, cand = mb._vec_search(vec, "能导电的金属是什么", vec.titles_for(lex), topn=3)
    check("C-03 两词查询仅覆盖一词时被覆盖率门槛拒绝",
          bool(cand) and len(toks) == 2 and cand[0][2] < 0.85,
          (toks, [(round(c[0], 2), round(c[2], 2), c[3]) for c in cand[:2]]))
    toks2, cand2 = mb._vec_search(vec, "太阳系中最大的行星是什么", vec.titles_for(lex), topn=3)
    m2 = (cand2[0][0] - cand2[1][0]) if len(cand2) > 1 else 1.0
    check("C-04 多行星候选分数接近（间隔 < 0.04）时拒绝",
          cand2 and m2 < 0.04, ([(round(c[0], 3), c[3]) for c in cand2[:3]], round(m2, 3)))

    # ---------- D. 内置库 / ask 集成 / 门控 ----------
    rb = mb._try_vector(bi, "人体血液中运输氧气的细胞是什么", mb.normalize("人体血液中运输氧气的细胞是什么"),
                        0.42, time.perf_counter(), vec)
    check("D-01 内置库向量命中：血液中运输氧气的细胞 → 红血球",
          rb is not None and rb.get("title") == "红血球", (rb or {}).get("title"))
    rb2 = mb._try_vector(bi, "绿色植物进行光合作用的细胞器是什么",
                         mb.normalize("绿色植物进行光合作用的细胞器是什么"), 0.42, time.perf_counter(), vec)
    check("D-02 内置库向量命中：光合作用的细胞器 → 叶绿体",
          rb2 is not None and rb2.get("title") == "叶绿体", (rb2 or {}).get("title"))

    ra = mb.ask(main_con, "人体血液中运输氧气的细胞是什么", builtin=bi, semantic=sem, vector=vec)
    check("D-03 ask 端到端：内置库向量回退命中红血球并标注 layer=builtin",
          ra.get("ok") and ra.get("title") == "红血球"
          and (ra.get("semantic") or {}).get("type") == "vector"
          and (ra.get("evidence") or {}).get("layer") == "builtin"
          and ra.get("score") <= 0.88,
          {"title": ra.get("title"), "score": ra.get("score"),
           "layer": (ra.get("evidence") or {}).get("layer")})

    rf = mb.ask(main_con, "人体血液中运输氧气的细胞有多少", builtin=bi, semantic=sem, vector=vec)
    check("D-04 向量结果不得绕过内置事实追问门控（「有多少」不拿百科定义硬答）",
          not (rf.get("ok") and (rf.get("semantic") or {}).get("type") == "vector"),
          {"ok": rf.get("ok"), "title": rf.get("title"), "sem": (rf.get("semantic") or {}).get("type")})

    rn = mb.ask(lex, "用来画圆的工具是什么", semantic=sem, vector=vec)
    check("D-05 主库阶段向量命中不标 builtin",
          rn.get("ok") and rn.get("title") == "圆规"
          and (rn.get("evidence") or {}).get("layer") is None)

    # HTTP 服务：/api/status 暴露向量层；/api/ask 返回向量标注
    token = "vec-test-token"
    srv = mb.ThreadingHTTPServer(("127.0.0.1", 0), mb.make_handler(lex, token, None, sem, vec))
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    def http_req(method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        headers = {"X-Token": token}
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        c.request(method, path, body=payload, headers=headers)
        resp = c.getresponse()
        data = resp.read().decode("utf-8")
        c.close()
        return resp.status, json.loads(data)

    try:
        st, obj = http_req("GET", "/api/status")
        check("D-06 /api/status 暴露 vector 字段与模型说明",
              st == 200 and obj.get("vector") is True and "PPMI-SVD" in obj.get("vector_model", ""),
              {"vector": obj.get("vector"), "model": obj.get("vector_model")})
        st, obj = http_req("POST", "/api/ask", {"text": "常温下呈液态的金属是什么"})
        check("D-07 HTTP /api/ask 返回向量标注结果（水银）",
              st == 200 and obj.get("ok") and obj.get("title") == "水银"
              and (obj.get("semantic") or {}).get("type") == "vector",
              {"title": obj.get("title"), "sem": (obj.get("semantic") or {}).get("type")})
    finally:
        srv.shutdown()
        srv.server_close()

    # 冷加载耗时
    t0 = time.perf_counter()
    v2 = mb.open_vector(VEC)
    v2._ensure()
    cold = time.perf_counter() - t0
    v2.close()
    check("D-08 向量库冷加载（73k 词表建 trie）< 2s", cold < 2.0, "%.2f s" % cold)

    for c in (lex, bi, main_con):
        c.close()
    sem.close()
    vec.close()
    vkb.close()
    print("\n合计 %d 项：PASS %d，FAIL %d" % (len(PASS) + len(FAIL), len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
