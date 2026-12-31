# -*- coding: utf-8 -*-
"""P0 + P1 + P2 最小验证验收脚本（多步规划 / 神经向量 / LLM 生成桥接）。

覆盖：
  A. P0 多步问答规划：拆分规则（分别/多句/逗号追问 + 不误拆负例）、端到端多步、部分命中、
     全拒答、会话主题继承、单问句不触发 plan
  B. P1 神经向量层：库结构/量化、描述式问法命中、负例护栏、词法与 PPMI 旧路径不变、
     完形对比（PPMI vs 神经向量）、冷加载与单次检索耗时
  C. P2 LLM 生成桥接：工具 schema、工具执行、抽取式降级、mock LLM 忠实回答通过、
     幻觉回答被 grounding 拦截回退、拒绝时不调用 LLM、不可达降级、HTTP 接口与 CLI

只读主库/内置库/语义/向量/神经库；mock LLM 只在本地临时端口，不访问外网。
运行：python _eval/p0p1p2_verify.py
"""
import http.client
import http.server
import json
import os
import pathlib
import random
import sqlite3
import subprocess
import sys
import threading
import time

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402
import llm_bridge as lb  # noqa: E402

MAIN = BASE / "data" / "mini_brain.sqlite3"
LEX = BASE / "data" / "zh_lexicon.sqlite3"
BUILTIN = BASE / "data" / "builtin_kb.sqlite3"
NEURAL = BASE / "data" / "neural_kb.sqlite3"
PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("[%s] %s%s" % ("PASS" if cond else "FAIL", name, ("  -> " + str(detail)[:200]) if detail else ""))


def ok_title(r):
    return r.get("title", "") if r.get("ok") else ""


class MockLLM(http.server.BaseHTTPRequestHandler):
    state = {"mode": "faithful", "requests": []}

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        MockLLM.state["requests"].append(body)
        prompt = body["messages"][-1]["content"]
        mode = MockLLM.state["mode"]
        if mode == "faithful":
            line = next((l for l in prompt.splitlines() if l.startswith("【")), "证据内容")
            ans = line + "。以上依据库中原文。"
        else:
            ans = "根据证据，需要经过 12345 道工序，由「张三丰」于 1899 年发明。"
        data = json.dumps({"choices": [{"message": {"role": "assistant", "content": ans}}]},
                          ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_p0():
    print("=== A. P0 多步问答规划 ===")
    pp = mb._plan_parts
    check("A-01 多句问号拆分：是什么？它为什么…",
          [p for p, _ in pp("幽门螺杆菌是什么？它为什么不会被胃酸杀死")]
          == ["幽门螺杆菌是什么", "它为什么不会被胃酸杀死"],
          pp("幽门螺杆菌是什么？它为什么不会被胃酸杀死"))
    check("A-02 多句问号拆分：连续省略追问",
          [p for p, _ in pp("幽门螺杆菌有什么特征？有什么用途")]
          == ["幽门螺杆菌有什么特征", "有什么用途"])
    check("A-03 「A 和 B 分别是什么」并列拆分",
          [p for p, _ in pp("火星和地球分别是什么")] == ["火星是什么", "地球是什么"])
    check("A-04 「X 的 A 和 B 分别是什么」属性并列拆分",
          [p for p, _ in pp("幽门螺杆菌的定义和危害分别是什么")]
          == ["幽门螺杆菌的定义是什么", "幽门螺杆菌的危害是什么"])
    check("A-05 逗号后接省略追问拆分",
          [p for p, _ in pp("幽门螺杆菌是什么，为什么不会被胃酸杀死")]
          == ["幽门螺杆菌是什么", "为什么不会被胃酸杀死"])
    check("A-06 单问句不拆", pp("幽门螺杆菌是什么") == [] and pp("100以内有多少个质数") == [])
    check("A-07 不误拆：「其特征是什么」单问",
          pp("逆熵钟摆定律，其特征是什么？") == [], pp("逆熵钟摆定律，其特征是什么？"))
    check("A-08 不误拆：含「和」的比较问句 / 带编号专名",
          pp("钱塘江和长江哪个长") == [] and pp("星弦引擎-9981 太空微波炉是什么") == [])
    check("A-09 不误拆：陈述句带逗号", pp("氧，是一种元素") == [])

    main = mb.open_db_ro(MAIN)
    bi = mb.open_db_ro(BUILTIN)
    sem = mb.open_semantic()
    vec = mb.open_vector()

    r = mb.ask(main, "幽门螺杆菌是什么？它为什么不会被胃酸杀死", builtin=bi, semantic=sem, vector=vec)
    p = r.get("plan") or {}
    st = p.get("steps") or []
    check("A-10 端到端两步：释义 + 因果追问",
          r.get("ok") and r.get("intent") == "plan" and len(st) == 2 and all(s["ok"] for s in st)
          and st[0]["title"] == "幽门螺杆菌"
          and st[1]["resolved"] == "幽门螺杆菌为什么不会被胃酸杀死"
          and "尿素酶" in r.get("reply", "") and "【多步问答 · 2 步】" in r.get("reply", ""),
          [(s["n"], s["query"], s.get("resolved", ""), s["ok"], s["title"]) for s in st])

    r = mb.ask(main, "幽门螺杆菌有什么特征？有什么用途", builtin=bi, semantic=sem, vector=vec)
    st = (r.get("plan") or {}).get("steps") or []
    check("A-11 端到端两步：省略追问解析到上文主题",
          r.get("ok") and len(st) == 2 and all(s["ok"] for s in st)
          and st[1]["resolved"] == "幽门螺杆菌有什么用途",
          [(s["query"], s.get("resolved", ""), s["ok"], s["title"]) for s in st])

    r = mb.ask(main, "火星和地球分别是什么", builtin=bi, semantic=sem, vector=vec)
    st = (r.get("plan") or {}).get("steps") or []
    check("A-12 端到端两步：「A 和 B 分别是什么」",
          r.get("ok") and [s["title"] for s in st] == ["火星", "地球"] and all(s["ok"] for s in st),
          [(s["query"], s["title"]) for s in st])

    r = mb.ask(main, "幽门螺杆菌的定义和危害分别是什么", builtin=bi, semantic=sem, vector=vec)
    st = (r.get("plan") or {}).get("steps") or []
    check("A-13 端到端两步：属性并列拆分且都落到同一主题",
          r.get("ok") and len(st) == 2 and all(s["ok"] and s["title"] == "幽门螺杆菌" for s in st),
          [(s["query"], s["ok"], s["title"]) for s in st])

    r = mb.ask(main, "100以内有多少个质数？100以内的质数有哪些", builtin=bi, semantic=sem, vector=vec)
    st = (r.get("plan") or {}).get("steps") or []
    check("A-14 端到端两步：精确计算子问句",
          r.get("ok") and len(st) == 2 and all(s["ok"] and s["intent"] == "calc" for s in st)
          and "25" in r.get("reply", ""),
          [(s["query"], s["title"], s["intent"]) for s in st])

    r = mb.ask(main, "火星是什么？黑巧克力是谁发明的", builtin=bi, semantic=sem, vector=vec)
    st = (r.get("plan") or {}).get("steps") or []
    check("A-15 部分命中：成功步骤作答、失败步骤明确标注未命中",
          r.get("ok") and len(st) == 2 and st[0]["ok"] and not st[1]["ok"]
          and "未收录/未命中（不编造）" in r.get("reply", ""),
          [(s["query"], s["ok"]) for s in st])

    r = mb.ask(main, "黑巧克力是谁发明的？火星殖民基地 2099 是什么", builtin=bi, semantic=sem, vector=vec)
    st = (r.get("plan") or {}).get("steps") or []
    check("A-16 全拒答：复合问句全部未命中时不编造、保持拒答",
          (not r.get("ok")) and r.get("refused") and r.get("intent") == "plan"
          and len(st) == 2 and not any(s["ok"] for s in st)
          and "不编造" in r.get("reason", ""),
          (r.get("ok"), r.get("refused"), r.get("reason")))
    check("A-17 拒答响应不泄露候选标题", "top_candidate" not in r)

    r = mb.ask(main, "幽门螺杆菌是什么", builtin=bi, semantic=sem, vector=vec)
    check("A-18 单问句不触发 plan 且字段不变",
          r.get("ok") and "plan" not in r and r.get("intent") == "definition" and r.get("title") == "幽门螺杆菌")

    r = mb.ask(main, "100以内有多少个质数", builtin=bi, semantic=sem, vector=vec)
    check("A-19 单句计算题维持 calc 语义", r.get("ok") and r.get("intent") == "calc" and "25" in r.get("reply", ""))

    s = mb.Session("plan-sess")
    r = mb.ask(main, "火星是什么？它有什么特征", builtin=bi, semantic=sem, vector=vec, session=s)
    hit = mb._ctx_resolve("为什么", s.last_topic())
    check("A-20 多步问答后会话主题继承最后成功的词条",
          r.get("ok") and s.last_topic() == "火星" and hit == ("火星为什么", "ellipsis"),
          (s.last_topic(), hit))

    r0 = mb.ask(main, "火星是什么", builtin=bi, semantic=sem, vector=vec)
    check("A-21 多步子结果与单问结果一致（同一内核）",
          r0.get("ok") and r0.get("title") == "火星" and r0.get("intent") == "definition")
    main.close(); bi.close()
    if sem: sem.close()


def test_p2():
    print("=== C. P2 LLM 生成桥接 ===")
    main = mb.open_db_ro(MAIN)
    bi = mb.open_db_ro(BUILTIN)
    sem = mb.open_semantic()
    vec = mb.open_vector()

    sch = lb.TOOL_SCHEMA
    fn = sch.get("function", {})
    check("C-01 工具 schema 可被 function-calling 使用",
          sch.get("type") == "function" and fn.get("name") == "mini_brain_ask"
          and fn.get("parameters", {}).get("required") == ["query"]
          and "query" in fn.get("parameters", {}).get("properties", {}))

    t = lb.run_tool("mini_brain_ask", {"query": "五谷丰登是什么意思"}, main, builtin=bi, semantic=sem, vector=vec)
    check("C-02 run_tool 命中并返回证据", t.get("ok") and t.get("title") == "五谷丰登" and t.get("evidence"))
    t2 = lb.run_tool("mini_brain_ask", {}, main, builtin=bi, semantic=sem, vector=vec)
    t3 = lb.run_tool("other", {"query": "x"}, main, builtin=bi, semantic=sem, vector=vec)
    check("C-03 run_tool 参数校验与未知工具", (not t2.get("ok")) and "必填" in t2.get("error", "")
          and (not t3.get("ok")) and "未知工具" in t3.get("error", ""))

    for k in ("MB_LLM_BASE_URL", "MB_LLM_API_KEY", "MB_LLM_MODEL", "MB_LLM_TIMEOUT"):
        os.environ.pop(k, None)
    q = "幽门螺杆菌是什么"
    r = mb.ask(main, q, builtin=bi, semantic=sem, vector=vec)
    a = lb.answer_with_llm(q, r)
    check("C-04 未配置 LLM 时抽取式作答", a.get("ok") and a.get("generator") == "extractive"
          and a.get("grounded") is True and "幽门螺杆菌" in a.get("answer", ""), a.get("generator"))

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockLLM)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ["MB_LLM_BASE_URL"] = "http://127.0.0.1:%d/v1" % srv.server_address[1]
    os.environ["MB_LLM_API_KEY"] = "mock-key"
    os.environ["MB_LLM_MODEL"] = "mock-llm"
    try:
        MockLLM.state["requests"].clear()
        MockLLM.state["mode"] = "faithful"
        a = lb.answer_with_llm(q, r)
        check("C-05 mock LLM 忠实回答：通过 grounding 并标注 generator=llm",
              a.get("ok") and a.get("generator") == "llm" and a.get("grounded") is True
              and a.get("grounding", {}).get("grounded") is True and "幽门螺杆菌" in a.get("answer", ""),
              (a.get("generator"), a.get("grounding")))

        MockLLM.state["mode"] = "hallucinate"
        a = lb.answer_with_llm(q, r)
        g = a.get("grounding") or {}
        check("C-06 幻觉回答（证据外数字/专名）被拦截并回退抽取式",
              a.get("generator") == "extractive(fallback)" and a.get("grounded") is True
              and a.get("llm_rejected", "").find("12345") >= 0
              and "12345" in g.get("unsupported_numbers", []) and "张三丰" in g.get("unsupported_quotes", [])
              and "幽门螺杆菌" in a.get("answer", ""), g)

        nreq = len(MockLLM.state["requests"])
        r_ref = mb.ask(main, "黑巧克力是谁发明的", builtin=bi, semantic=sem, vector=vec)
        a_ref = lb.answer_with_llm("黑巧克力是谁发明的", r_ref)
        check("C-07 拒答不调用 LLM（不让模型无证据自由发挥）",
              (not a_ref.get("ok")) and a_ref.get("refused") and a_ref.get("generator") == "none"
              and a_ref.get("answer") == "" and len(MockLLM.state["requests"]) == nreq,
              (a_ref.get("ok"), a_ref.get("generator"), len(MockLLM.state["requests"]) - nreq))

        os.environ["MB_LLM_BASE_URL"] = "http://127.0.0.1:9/v1"
        os.environ["MB_LLM_TIMEOUT"] = "2"
        a = lb.answer_with_llm(q, r)
        check("C-08 LLM 不可达时自动降级抽取式",
              a.get("generator") == "extractive" and "LLM 调用失败" in a.get("note", "")
              and "幽门螺杆菌" in a.get("answer", ""), a.get("note"))

        # HTTP：本地 MiniBrain 服务 + mock LLM
        os.environ["MB_LLM_BASE_URL"] = "http://127.0.0.1:%d/v1" % srv.server_address[1]
        MockLLM.state["mode"] = "faithful"
        token = "p0p1p2-token"
        vec_neural = mb.open_vector(neural=NEURAL.exists())
        srv2 = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                              mb.make_handler(main, token, bi, sem, vec_neural))
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        port = srv2.server_address[1]

        def req(method, path, body=None, tok=token):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
            hdr = {"X-Token": tok} if tok else {}
            data = None
            if body is not None:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                hdr["Content-Type"] = "application/json"
            c.request(method, path, data, hdr)
            resp = c.getresponse()
            txt = resp.read().decode("utf-8")
            c.close()
            try:
                return resp.status, json.loads(txt)
            except Exception:
                return resp.status, txt

        st, d = req("GET", "/api/status")
        check("C-09 /api/status 暴露神经向量开关与模型",
              st == 200 and "neural" in d and "neural_model" in d
              and (d["neural"] is (NEURAL.exists())),
              {k: d.get(k) for k in ("vector", "vector_model", "neural", "neural_model")})
        st, d = req("GET", "/api/tool/schema")
        check("C-10 /api/tool/schema 返回工具定义",
              st == 200 and d.get("tools", [{}])[0].get("function", {}).get("name") == "mini_brain_ask")
        st, d = req("POST", "/api/ask_llm", {"text": q})
        check("C-11 /api/ask_llm 走 LLM 生成并 grounding 通过",
              st == 200 and d.get("ok") and d.get("generator") == "llm" and d.get("grounded") is True
              and d.get("title") == "幽门螺杆菌", (st, d.get("generator"), d.get("grounded")))
        MockLLM.state["mode"] = "hallucinate"
        st, d = req("POST", "/api/ask_llm", {"text": q})
        check("C-12 /api/ask_llm 幻觉回退抽取式",
              st == 200 and d.get("generator") == "extractive(fallback)"
              and "llm_rejected" in d, d.get("generator"))
        st, d = req("POST", "/api/ask_llm", {"text": "黑巧克力是谁发明的"})
        check("C-13 /api/ask_llm 拒答保持拒答",
              st == 200 and d.get("ok") is False and d.get("refused") is True and d.get("generator") == "none")
        st, d = req("GET", "/api/status", tok="wrong")
        check("C-14 新接口同样受 X-Token 鉴权保护", st == 401)
        srv2.shutdown()
        srv2.server_close()
    finally:
        for k in ("MB_LLM_BASE_URL", "MB_LLM_API_KEY", "MB_LLM_MODEL", "MB_LLM_TIMEOUT"):
            os.environ.pop(k, None)
        srv.shutdown()
        srv.server_close()

    env = dict(os.environ)
    out = subprocess.run([sys.executable, str(BASE / "mini_brain.py"), "--ask-llm", "五谷丰登是什么意思"],
                         cwd=str(BASE), capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    txt = out.stdout or ""
    try:
        obj = json.loads(txt[txt.index("{"):])
    except Exception:
        obj = {}
    check("C-15 CLI --ask-llm 未配置时抽取式作答",
          out.returncode == 0 and obj.get("ok") and obj.get("generator") == "extractive"
          and obj.get("title") == "五谷丰登", (out.returncode, txt[-160:]))
    main.close(); bi.close()
    if sem: sem.close()


def test_p1():
    print("=== B. P1 神经向量层 ===")
    if not NEURAL.exists():
        check("B-00 神经向量库存在（先运行 build_neural_kb.py）", False, str(NEURAL))
        return
    con = sqlite3.connect(str(NEURAL))
    meta = dict(con.execute("SELECT k, v FROM meta").fetchall())
    n_docs = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    n_vocab = con.execute("SELECT count(*) FROM vocab").fetchone()[0]
    dl, ds = con.execute("SELECT length(vec), scale FROM docs LIMIT 1").fetchone()
    vl, vs = con.execute("SELECT length(vec), scale FROM vocab LIMIT 1").fetchone()
    con.close()
    check("B-01 神经库 meta：bge-small-zh-v1.5 / 512 维 / int8 / 语料与词表随投喂单调增长（基线 58029 篇 / 73329 词）",
          meta.get("model") == "BAAI/bge-small-zh-v1.5" and meta.get("dim") == "512"
          and str(n_docs) == meta.get("docs") and int(n_docs) >= 58029
          and str(n_vocab) == meta.get("vocab") and int(n_vocab) >= 73329
          and "int8" in meta.get("quant", ""), (meta, n_docs, n_vocab))
    check("B-02 向量量化存储：512 字节/行且每行有 scale",
          dl == 512 and vl == 512 and 0 < ds <= 1 and 0 < vs <= 1, (dl, ds, vl, vs))

    main = mb.open_db_ro(MAIN)
    lex = mb.open_db_ro(LEX)
    bi = mb.open_db_ro(BUILTIN)
    sem = mb.open_semantic()
    vecp = mb.open_vector()
    vecn = mb.open_vector(neural=True)
    check("B-03 默认 open_vector() 不启用神经层；neural=True 挂载 NeuralKB",
          getattr(vecp, "neural", None) is None
          and vecn is not None and vecn.neural is not None
          and vecn.neural.model == "BAAI/bge-small-zh-v1.5" and vecn.neural.dim == 512)

    t0 = time.perf_counter()
    toks, cand = mb._vec_search(vecn, "用来画圆的工具是什么", vecn.titles_for(lex), topn=3)
    ms_first = (time.perf_counter() - t0) * 1000
    check("B-04 神经检索候选与切词（画圆/工具 → 圆规，cos>0.5）",
          toks == ["画圆", "工具"] and cand and cand[0][3] == "圆规"
          and 0.5 < cand[0][1] < 1.0 and cand[0][0] > 0.85,
          (toks, [(c[3], round(c[0], 2), round(c[1], 2), round(c[2], 2)) for c in cand]))
    check("B-05 冷加载首查耗时 < 2s（含 73k 词向量表加载）", ms_first < 2000, round(ms_first, 1))

    lex_hits = [("用来画圆的工具是什么", "圆规"), ("地球唯一的天然卫星是什么", "月球"),
                ("用来指示方向的工具是什么", "指南针"), ("常温下呈液态的金属是什么", "水银"),
                ("世界上最高的陆生动物是什么", "长颈鹿"), ("用鳃呼吸的动物是什么", "鱼"),
                ("水在摄氏温度零度以下凝结成的固体是什么", "冰块"),
                ("因激动而说不出话来是什么", "语塞"),
                ("具有细胞核的生物是什么", "真核生物")]
    bad = []
    for q, gold in lex_hits:
        r = mb.ask(lex, q, semantic=sem, vector=vecn)
        ok = (r.get("ok") and r.get("title") == gold
              and (r.get("semantic") or {}).get("type") == "vector")
        if not ok:
            bad.append((q, r.get("title"), (r.get("semantic") or {}).get("type")))
    check("B-06 词典库描述式问法神经向量命中 9/9", not bad, bad)

    r = mb.ask(bi, "绿色植物进行光合作用的细胞器是什么", semantic=sem, vector=vecn)
    check("B-07 内置库：光合作用细胞器 → 叶绿体",
          r.get("ok") and r.get("title") == "叶绿体"
          and (r.get("semantic") or {}).get("type") == "vector",
          (r.get("title"), (r.get("semantic") or {}).get("type")))
    r = mb.ask(main, "人体血液中运输氧气的细胞是什么", builtin=bi, semantic=sem, vector=vecn)
    check("B-08 主库+内置：运输氧气细胞 → 红血球（layer=builtin）",
          r.get("ok") and r.get("title") == "红血球"
          and (r.get("semantic") or {}).get("type") == "vector"
          and (r.get("evidence") or {}).get("layer") == "builtin",
          (r.get("title"), (r.get("semantic") or {}).get("type"),
           (r.get("evidence") or {}).get("layer")))
    r = mb.ask(main, "人体血液中运输氧气的细胞有多少", builtin=bi, semantic=sem, vector=vecn)
    check("B-09 内置事实追问门控不被神经向量绕过",
          not (r.get("ok") and (r.get("semantic") or {}).get("type") == "vector"),
          (r.get("ok"), r.get("title")))

    r = mb.ask(lex, "会变色的爬行动物是什么", semantic=sem, vector=vecn)
    check("B-10 弱证据问句不被神经向量强行接管（会变色的爬行动物）",
          (r.get("semantic") or {}).get("type") != "vector", (r.get("title"), r.get("semantic")))
    r = mb.ask(lex, "最大的海洋动物是什么", semantic=sem, vector=vecn)
    check("B-11 弱证据问句不被神经向量强行接管（最大的海洋动物）",
          (r.get("semantic") or {}).get("type") != "vector", (r.get("title"), r.get("semantic")))
    r = mb.ask(lex, "水凝固成的固体是什么", semantic=sem, vector=vecn)
    check("B-12 并列打平/间隔不足的向量候选被拒（水凝固成的固体）",
          (r.get("semantic") or {}).get("type") != "vector", (r.get("title"), r.get("semantic")))
    r = mb.ask(main, "黑巧克力是谁发明的", builtin=bi, semantic=sem, vector=vecn)
    check("B-13 未知事实仍拒答（神经向量不制造幻觉）",
          (not r.get("ok")) and r.get("refused"), (r.get("ok"), r.get("title")))
    r = mb.ask(main, "五谷丰登是什么意思", builtin=bi, semantic=sem, vector=vecn)
    check("B-14 内置精确命中不被神经向量改写",
          r.get("ok") and r.get("title") == "五谷丰登" and (r.get("semantic") or {}).get("type") is None
          and (r.get("evidence") or {}).get("layer") == "builtin")
    r = mb.ask(main, "幽门螺杆菌是什么", builtin=bi, semantic=sem, vector=vecn)
    check("B-15 词法精确命中不进入神经向量", r.get("ok") and r.get("title") == "幽门螺杆菌"
          and (r.get("semantic") or {}).get("type") is None)

    con = sqlite3.connect(str(LEX))
    rows = con.execute("select title,definition from terms where length(title) between 2 and 4 "
                       "and length(definition) between 8 and 50").fetchall()
    con.close()
    random.seed(7)
    sample = random.sample(rows, 100)
    p_ok = n_ok = 0
    diffs = []
    for title, d in sample:
        q = "%s是什么" % d
        rp = mb.ask(lex, q, semantic=sem, vector=vecp)
        rn = mb.ask(lex, q, semantic=sem, vector=vecn)
        tp = rp.get("title") if rp.get("ok") else ""
        tn = rn.get("title") if rn.get("ok") else ""
        p_ok += tp == title
        n_ok += tn == title
        if tp != tn:
            diffs.append((title, tp, tn))
    check("B-16 词典库 100 条完形 Top-1：神经向量 >= PPMI 且 >= 95（PPMI=%d / 神经=%d）" % (p_ok, n_ok),
          n_ok >= 95 and n_ok >= p_ok, {"ppmi": p_ok, "neural": n_ok, "diffs": diffs[:8]})

    qs = ["用来画圆的工具是什么", "地球唯一的天然卫星是什么", "用来指示方向的工具是什么",
          "常温下呈液态的金属是什么", "世界上最高的陆生动物是什么", "用鳃呼吸的动物是什么",
          "因激动而说不出话来是什么", "具有细胞核的生物是什么", "会变色的爬行动物是什么",
          "用来写字的工具是什么"]
    t0 = time.perf_counter()
    for q in qs:
        mb.ask(lex, q, semantic=sem, vector=vecn)
    avg_ms = (time.perf_counter() - t0) * 1000.0 / len(qs)
    check("B-17 神经向量单次问答平均耗时 < 800ms", avg_ms < 800, "%.1f ms/问" % avg_ms)

    env = dict(os.environ)
    out = subprocess.run([sys.executable, str(BASE / "mini_brain.py"), "--neural", "--ask",
                          "用来画圆的工具是什么", "--db", str(LEX)],
                         cwd=str(BASE), capture_output=True, text=True, encoding="utf-8", env=env,
                         timeout=180)
    txt = out.stdout or ""
    try:
        obj = json.loads(txt[txt.index("{"):])
    except Exception:
        obj = {}
    check("B-18 CLI --neural 启用神经向量并命中圆规",
          out.returncode == 0 and "神经向量层已启用" in txt and obj.get("ok")
          and obj.get("title") == "圆规" and (obj.get("semantic") or {}).get("type") == "vector",
          (out.returncode, obj.get("title"), (obj.get("semantic") or {}).get("type")))
    out2 = subprocess.run([sys.executable, str(BASE / "mini_brain.py"), "--ask",
                           "用来画圆的工具是什么", "--db", str(LEX)],
                          cwd=str(BASE), capture_output=True, text=True, encoding="utf-8", env=env,
                          timeout=180)
    txt2 = out2.stdout or ""
    try:
        obj2 = json.loads(txt2[txt2.index("{"):])
    except Exception:
        obj2 = {}
    check("B-19 CLI 默认（不加 --neural）仍走 PPMI-SVD 旧路径且结果不变",
          out2.returncode == 0 and "神经向量层" not in txt2 and obj2.get("ok")
          and obj2.get("title") == "圆规", (obj2.get("title"), (obj2.get("semantic") or {}).get("type")))

    for v in (vecp, vecn):
        if v is not None and getattr(v, "neural", None) is not None:
            v.neural.close()
        if v is not None:
            v.close()
    main.close(); lex.close(); bi.close()
    if sem: sem.close()


if __name__ == "__main__":
    test_p0()
    test_p1()
    test_p2()
    print("\nSUMMARY: PASS=%d FAIL=%d" % (len(PASS), len(FAIL)))
    if FAIL:
        print("FAILED:", FAIL)
    sys.exit(1 if FAIL else 0)
