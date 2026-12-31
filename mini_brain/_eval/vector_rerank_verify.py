# -*- coding: utf-8 -*-
"""向量语义「全量重排 / 纠错」验收脚本。

覆盖：
  A. _vec_gate 统一护栏（实词数/覆盖率/余弦/综合分/间隔）
  B. 描述式问句「标题包含」误命中被向量纠错（6 条完形）
  C. 弱直接命中纠错（液态→水银、动物→鱼）与向量来源契约
  D. 精确命中/解释/比较/数字问句不被改写；弱证据负例保持原判
  E. 词典库 100 条完形：重排后 Top-1 明显高于纯词法
  F. 主库+内置：向量重排不绕过内置事实追问门控，且保留 layer=builtin
  G. vector=None 旧行为、确定性与耗时
  H. HTTP /api/ask 返回向量重排结果（mode=rerank）

只读主库/内置库/词典库与 data/vector_kb.sqlite3、data/semantic_kb.sqlite3，不写业务库。
运行：python _eval/vector_rerank_verify.py
"""
import http.client
import json
import os
import pathlib
import random
import sqlite3
import sys
import threading
import time

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402

VEC = BASE / "data" / "vector_kb.sqlite3"
MAIN = BASE / "data" / "mini_brain.sqlite3"
BUILTIN = BASE / "data" / "builtin_kb.sqlite3"
LEXICON = BASE / "data" / "zh_lexicon.sqlite3"
PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("[%s] %s%s" % ("PASS" if cond else "FAIL", name, ("  -> " + str(detail)[:170]) if detail else ""))


def main():
    vec = mb.open_vector(VEC)
    sem = mb.open_semantic()
    lex = mb.open_db_ro(LEXICON)
    bi = mb.open_db_ro(BUILTIN)
    main_con = mb.open_db_ro(MAIN)
    check("A-00 向量库/语义库可加载", vec is not None and sem is not None and vec.dim >= 32,
          (vec.dim if vec else None))

    # ---------- A. 统一护栏 ----------
    check("A-01 护栏：实词少于 2 个拒绝",
          mb._vec_gate(["画圆"], [(0.95, 0.9, 1.0, "圆规", "lexicon")]) is None)
    check("A-02 护栏：两词查询覆盖率不足 0.85 拒绝",
          mb._vec_gate(["导电", "金属"], [(0.90, 0.9, 0.60, "印制电路板", "lexicon")]) is None)
    check("A-03 护栏：综合分低于 0.72 拒绝",
          mb._vec_gate(["a", "b"], [(0.71, 0.9, 1.0, "x", "lexicon")]) is None)
    check("A-04 护栏：余弦低于 0.55 拒绝",
          mb._vec_gate(["a", "b"], [(0.80, 0.54, 1.0, "x", "lexicon")]) is None)
    check("A-05 护栏：与第二名间隔不足 0.04 拒绝",
          mb._vec_gate(["a", "b"], [(0.90, 0.9, 1.0, "x", "lexicon"),
                                    (0.88, 0.9, 1.0, "y", "lexicon")]) is None)
    g = mb._vec_gate(["a", "b"], [(0.90, 0.9, 1.0, "x", "lexicon"),
                                  (0.50, 0.5, 0.5, "y", "lexicon")])
    check("A-06 护栏：通过时返回 (sc, cos, cov, title, margin)",
          g is not None and g[3] == "x" and abs(g[4] - 0.40) < 1e-6, g)

    # ---------- B. 描述句内标题误命中 → 向量纠错 ----------
    corrections = [
        ("因激动而说不出话来是什么", "语塞", "说不出话来"),
        ("具有细胞核的生物是什么", "真核生物", "细胞核"),
        ("长期养成的、根深蒂固的不良习性是什么", "劣根性", "根深蒂固"),
        ("哀悼德高望重的人是什么", "泰山其颓", "德高望重"),
        ("一种汉字文化圈的记谱法是什么", "工尺", "汉字文化圈"),
        ("不好意思告诉别人的疾病，如性病之类是什么", "暗疾", "不好意思"),
    ]
    lat = []
    for i, (q, want, old) in enumerate(corrections):
        t0 = time.perf_counter()
        r = mb.ask(lex, q, semantic=sem, vector=vec)
        lat.append((time.perf_counter() - t0) * 1000)
        sv = r.get("semantic") or {}
        mb_list = (r.get("evidence") or {}).get("matched_by") or []
        ok = (r.get("ok") and r.get("title") == want and sv.get("type") == "vector"
              and sv.get("mode") == "rerank" and (sv.get("replaced") or {}).get("title") == old
              and sv.get("to") == want
              and mb_list and str(mb_list[0]).startswith("向量语义(")
              and str(r.get("reply", "")).startswith("（向量语义检索")
              and float(r.get("score", 0)) <= 0.88)
        check("B-01.%d 描述句纠错：%s → %s（原词法误命中 %s）" % (i + 1, q, want, old), ok,
              {"title": r.get("title"), "score": r.get("score"), "mode": sv.get("mode"),
               "replaced": sv.get("replaced")})

    r_old = mb.ask(lex, "因激动而说不出话来是什么", semantic=sem, vector=None)
    check("B-02 vector=None 时保持词法原判（说不出话来）",
          r_old.get("ok") and r_old.get("title") == "说不出话来"
          and (r_old.get("semantic") or {}).get("type") != "vector", r_old.get("title"))
    r_old2 = mb.ask(lex, "具有细胞核的生物是什么", semantic=sem, vector=None)
    check("B-03 vector=None 时保持词法原判（细胞核）",
          r_old2.get("ok") and r_old2.get("title") == "细胞核"
          and (r_old2.get("semantic") or {}).get("type") != "vector", r_old2.get("title"))
    r1 = mb.ask(lex, "因激动而说不出话来是什么", semantic=sem, vector=vec)
    r2 = mb.ask(lex, "因激动而说不出话来是什么", semantic=sem, vector=vec)
    check("B-04 重排结果确定可复现",
          (r1.get("title"), r1.get("score")) == (r2.get("title"), r2.get("score")))

    # ---------- C. 弱直接命中纠错（原「标题包含」低分命中）----------
    weak_cases = [
        ("常温下呈液态的金属是什么", "水银", "液态"),
        ("用鳃呼吸的动物是什么", "鱼", "动物"),
    ]
    for i, (q, want, old) in enumerate(weak_cases):
        r = mb.ask(lex, q, semantic=sem, vector=vec)
        sv = r.get("semantic") or {}
        ok = (r.get("ok") and r.get("title") == want and sv.get("type") == "vector"
              and sv.get("mode") == "rerank" and (sv.get("replaced") or {}).get("title") == old)
        check("C-01.%d 弱直接命中纠错：%s → %s（原 %s）" % (i + 1, q, want, old), ok,
              {"title": r.get("title"), "score": r.get("score"), "replaced": sv.get("replaced")})
    r_w = mb.ask(lex, "用鳃呼吸的动物是什么", semantic=sem, vector=None)
    check("C-02 vector=None 时弱命中仍为原词法结果（动物）",
          r_w.get("ok") and r_w.get("title") == "动物"
          and "标题包含" in " ".join((r_w.get("evidence") or {}).get("matched_by") or []),
          r_w.get("title"))
    # 同题、词法仅正文间接命中：保持「标注为向量命中」的旧契约
    r_same = mb.ask(lex, "用来画圆的工具是什么", semantic=sem, vector=vec)
    svs = r_same.get("semantic") or {}
    check("C-03 同题非直接命中仍标注 vector（契约兼容，无 replaced）",
          r_same.get("ok") and r_same.get("title") == "圆规"
          and svs.get("type") == "vector" and svs.get("mode") == "rerank"
          and "replaced" not in svs,
          {"title": r_same.get("title"), "mode": svs.get("mode")})

    # ---------- D. 护栏：不改写精确命中/负例/解释比较数字问句 ----------
    r_exact = mb.ask(lex, "番茄是什么", semantic=sem, vector=vec)
    check("D-01 精确/别名命中不被向量改写",
          r_exact.get("ok") and r_exact.get("title") == "番茄"
          and (r_exact.get("semantic") or {}).get("type") != "vector",
          (r_exact.get("title"), (r_exact.get("semantic") or {}).get("type")))
    r_exact2 = mb.ask(lex, "苹果是什么", semantic=sem, vector=vec)
    check("D-02 精确标题命中不被向量改写（苹果）",
          r_exact2.get("ok") and r_exact2.get("title") == "苹果"
          and (r_exact2.get("semantic") or {}).get("type") != "vector", r_exact2.get("title"))

    negs = [
        ("会变色的爬行动物是什么", "爬行动物"),
        ("能导电的金属是什么", "双金属"),
        ("太阳系中最大的行星是什么", "阋神星"),
        ("最大的海洋动物是什么", "动物"),
        ("水凝固成的固体是什么", "固体"),
        ("用来写字的工具是什么", "十字螺丝刀"),
    ]
    for i, (q, want_title) in enumerate(negs):
        r_new = mb.ask(lex, q, semantic=sem, vector=vec)
        r_base = mb.ask(lex, q, semantic=sem, vector=None)
        ok = (r_new.get("title") == want_title and r_base.get("title") == want_title
              and (r_new.get("semantic") or {}).get("type") != "vector")
        check("D-03.%d 弱证据负例不被向量接管：%s" % (i + 1, q), ok,
              {"new": r_new.get("title"), "base": r_base.get("title"),
               "sem": (r_new.get("semantic") or {}).get("type")})

    q_why = "水在0度以下为什么会结冰"
    check("D-04 解释型问句不参与向量重排",
          mb._vec_rerank(lex, q_why, mb.normalize(q_why), 0.42, time.perf_counter(), vec) is None)
    q_cmp = "地球和火星哪个更大"
    check("D-05 比较型问句不参与向量重排",
          mb._vec_rerank(lex, q_cmp, mb.normalize(q_cmp), 0.42, time.perf_counter(), vec) is None)
    q_num = "1000以内最大的质数是什么"
    check("D-06 带数字问句不参与向量重排",
          mb._vec_rerank(lex, q_num, mb.normalize(q_num), 0.42, time.perf_counter(), vec) is None)
    r_cur = mb.ask(lex, "番茄是什么", semantic=sem, vector=None)
    check("D-07 精确命中结果为 current 时 _vec_rerank 返回 None",
          mb._vec_rerank(lex, "番茄是什么", mb.normalize("番茄是什么"), 0.42,
                         time.perf_counter(), vec, current=r_cur) is None)
    check("D-08 vector 未加载时 _vec_rerank 恒为 None",
          mb._vec_rerank(lex, "因激动而说不出话来是什么",
                         mb.normalize("因激动而说不出话来是什么"), 0.42,
                         time.perf_counter(), None) is None)

    # ---------- E. 词典库 100 条完形 Top-1 提升 ----------
    con = sqlite3.connect(str(LEXICON))
    rows = con.execute(
        "select title,definition from terms where length(title) between 2 and 4 "
        "and length(definition) between 8 and 50").fetchall()
    con.close()
    random.seed(7)
    sample = random.sample(rows, 100)
    base_ok = new_ok = 0
    for title, d in sample:
        q = "%s是什么" % d
        rb = mb.ask(lex, q, semantic=sem, vector=None)
        rn = mb.ask(lex, q, semantic=sem, vector=vec)
        base_ok += 1 if (rb.get("ok") and rb.get("title") == title) else 0
        new_ok += 1 if (rn.get("ok") and rn.get("title") == title) else 0
    check("E-01 完形集 Top-1：向量重排后 >=94/100 且不低于纯词法（实测 base=%d new=%d）"
          % (base_ok, new_ok), new_ok >= 94 and new_ok >= base_ok, {"base": base_ok, "new": new_ok})

    # ---------- F. 主库 + 内置库集成 ----------
    r_main = mb.ask(main_con, "人体血液中运输氧气的细胞是什么", builtin=bi,
                    semantic=sem, vector=vec)
    svm = r_main.get("semantic") or {}
    check("F-01 主库+内置：向量重排命中 红血球 且 layer=builtin",
          r_main.get("ok") and r_main.get("title") == "红血球"
          and svm.get("type") == "vector" and svm.get("mode") in ("rerank", "fallback")
          and (r_main.get("evidence") or {}).get("layer") == "builtin",
          {"title": r_main.get("title"), "mode": svm.get("mode"),
           "layer": (r_main.get("evidence") or {}).get("layer")})
    r_fact = mb.ask(main_con, "人体血液中运输氧气的细胞有多少", builtin=bi,
                    semantic=sem, vector=vec)
    check("F-02 向量重排不得绕过内置事实追问门控（「有多少」不拿百科定义硬答）",
          not (r_fact.get("ok") and (r_fact.get("semantic") or {}).get("type") == "vector"),
          {"ok": r_fact.get("ok"), "title": r_fact.get("title")})
    r_wg = mb.ask(main_con, "五谷丰登是什么意思", builtin=bi, semantic=sem, vector=vec)
    check("F-03 内置精确命中不被向量改写（五谷丰登）",
          r_wg.get("ok") and r_wg.get("title") == "五谷丰登"
          and (r_wg.get("evidence") or {}).get("layer") == "builtin"
          and (r_wg.get("semantic") or {}).get("type") is None,
          (r_wg.get("title"), (r_wg.get("semantic") or {}).get("type")))
    r_q = mb.ask(main_con, "量子石榴石谐振腔是什么", builtin=bi, semantic=sem, vector=vec)
    check("F-04 主库精确命中（量子石榴石谐振腔）保持主库优先",
          r_q.get("ok") and r_q.get("title") == "量子石榴石谐振腔"
          and (r_q.get("evidence") or {}).get("layer") is None,
          (r_q.get("title"), (r_q.get("evidence") or {}).get("layer")))

    # ---------- G. 耗时 ----------
    avg = sum(lat) / len(lat)
    # 模型开态（MB_MODEL_ENABLE=1）每问多一次 BGE 在线编码往返（约 30-80ms，冷启动另计），
    # 性能预算随模式缩放：离线 250ms（实测均值 ~10-20ms，偶发负载抖动可达 ~200ms）/ 在线 500ms
    budget = 500 if os.environ.get("MB_MODEL_ENABLE") == "1" else 250
    check("G-01 描述句纠错平均耗时 < %dms%s" % (budget, "（模型开态）" if budget > 200 else ""),
          avg < budget, "%.1f ms/问" % avg)

    # ---------- H. HTTP ----------
    token = "rerank-test-token"
    srv = mb.ThreadingHTTPServer(("127.0.0.1", 0), mb.make_handler(lex, token, None, sem, vec))
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        body = json.dumps({"text": "具有细胞核的生物是什么"}, ensure_ascii=False).encode("utf-8")
        c.request("POST", "/api/ask", body=body,
                  headers={"X-Token": token, "Content-Type": "application/json"})
        resp = c.getresponse()
        obj = json.loads(resp.read().decode("utf-8"))
        c.close()
        check("H-01 HTTP /api/ask 返回向量重排结果（真核生物，mode=rerank）",
              resp.status == 200 and obj.get("ok") and obj.get("title") == "真核生物"
              and (obj.get("semantic") or {}).get("mode") == "rerank",
              {"title": obj.get("title"), "mode": (obj.get("semantic") or {}).get("mode")})
    finally:
        srv.shutdown()
        srv.server_close()

    for c in (lex, bi, main_con):
        c.close()
    sem.close()
    vec.close()
    print("\n合计 %d 项：PASS %d，FAIL %d" % (len(PASS) + len(FAIL), len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
