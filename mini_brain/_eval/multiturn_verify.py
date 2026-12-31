# -*- coding: utf-8 -*-
"""多轮会话上下文验收脚本。

覆盖：
  A. Session / SessionStore：主题更新规则、轮次上限、LRU 淘汰、重置、历史只读
  B. _ctx_resolve：指代（它/这个）、省略追问（为什么/有什么特征/是什么意思）、比较省略（和X比哪个大）
     以及新实体/新概念问句绝不改写
  C. ask(..., session=) 多轮：指代追问、因果追问、比较追问、内置库主题、拒答不覆盖主题、
     单轮（session=None）行为完全不变
  D. HTTP：/api/ask 带 session 多轮、/api/session 历史、/api/session/reset 重置、无 session 仍单轮、状态计数
  E. CLI --chat 多轮交互冒烟（子进程）

只读主库/内置库与语义/向量库，不写业务库。
运行：python _eval/multiturn_verify.py
"""
import http.client
import json
import os
import pathlib
import subprocess
import sys
import threading
import time

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402

MAIN = BASE / "data" / "mini_brain.sqlite3"
BUILTIN = BASE / "data" / "builtin_kb.sqlite3"
PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("[%s] %s%s" % ("PASS" if cond else "FAIL", name, ("  -> " + str(detail)[:170]) if detail else ""))


def main():
    # ---------- A. Session / SessionStore ----------
    s = mb.Session("s")
    check("A-01 新会话无轮次、无主题", s.history() == [] and s.last_topic() is None)
    s.add("雾铃草是什么", {"ok": True, "title": "雾铃草", "intent": "definition", "score": 1.0})
    check("A-02 词条类成功答案更新主题", s.last_topic() == "雾铃草", s.last_topic())
    s.add("和逆熵钟摆定律比哪个大", {"ok": True, "title": "雾铃草 vs 逆熵钟摆定律", "intent": "compare"})
    check("A-03 比较聚合标题（A vs B）不更新主题", s.last_topic() == "雾铃草", s.last_topic())
    s.add("不存在的概念是什么", {"ok": False, "refused": True, "score": 0.1})
    check("A-04 拒答轮次不清空既有主题", s.last_topic() == "雾铃草", s.last_topic())
    s.add("100以内质数", {"ok": True, "title": "100以内的质数", "intent": "calc", "score": 0.99})
    check("A-05 计算题不更新主题", s.last_topic() == "雾铃草", s.last_topic())
    s.add("幽门螺杆菌是什么", {"ok": True, "title": "幽门螺杆菌", "intent": "definition", "score": 1.0})
    check("A-06 新的词条类答案切换主题", s.last_topic() == "幽门螺杆菌", s.last_topic())
    hist = s.history()
    check("A-07 历史按轮次递增且返回副本",
          [t["n"] for t in hist] == [1, 2, 3, 4, 5] and hist is not s.turns
          and hist[4]["title"] == "幽门螺杆菌")
    hist.append({"x": 1})
    check("A-08 修改 history 副本不影响会话", len(s.turns) == 5)

    s2 = mb.Session("trim")
    for i in range(15):
        s2.add("q%d" % i, {"ok": True, "title": "T%d" % i, "intent": "definition"})
    check("A-09 会话最多保留 12 轮且轮次重编号",
          len(s2.turns) == 12 and [t["n"] for t in s2.turns] == list(range(1, 13))
          and s2.turns[-1]["query"] == "q14" and s2.last_topic() == "T14",
          (len(s2.turns), s2.turns[-1]["query"], s2.last_topic()))

    st = mb.SessionStore(max_sessions=3)
    a = st.get("a"); b = st.get("b"); c = st.get("c")
    a2 = st.get("a")  # 访问 a 使其回到最新
    d = st.get("d")   # 淘汰最旧的 b
    check("A-10 SessionStore LRU 淘汰最久未访问会话",
          a is a2 and st.get("a", create=False) is a and st.get("b", create=False) is None
          and st.get("c", create=False) is c and d.sid == "d" and st.count() == 3,
          {"count": st.count()})
    st.get("a").add("q", {"ok": True, "title": "标题A", "intent": "definition"})
    check("A-11 SessionStore.history 返回轮次", len(st.history("a")) == 1
          and st.history("a")[0]["title"] == "标题A")
    st.reset("a")
    check("A-12 SessionStore.reset 清除会话与历史",
          st.get("a", create=False) is None and st.history("a") == [])
    check("A-13 SessionStore.get(create=False) 不新建",
          st.get("never", create=False) is None and st.count() == 2)

    # ---------- B. _ctx_resolve ----------
    rc = mb._ctx_resolve
    check("B-01 指代：它有什么特征 → 火星有什么特征",
          rc("它有什么特征", "火星") == ("火星有什么特征", "pronoun"),
          rc("它有什么特征", "火星"))
    check("B-02 指代：保留原疑问词（不改残）",
          rc("它为什么不会被胃酸杀死", "幽门螺杆菌") == ("幽门螺杆菌为什么不会被胃酸杀死", "pronoun"),
          rc("它为什么不会被胃酸杀死", "幽门螺杆菌"))
    check("B-03 指代：轻量清洗不做同音归一（地球→地球，不是的球）",
          rc("它是什么", "地球") == ("地球是什么", "pronoun"), rc("它是什么", "地球"))
    check("B-04 指代：它和地球哪个大 → 火星和地球哪个大",
          rc("它和地球哪个大", "火星") == ("火星和地球哪个大", "pronoun"))
    check("B-05 省略追问：为什么 → 火星为什么",
          rc("为什么", "火星") == ("火星为什么", "ellipsis"), rc("为什么", "火星"))
    check("B-06 省略追问：有什么特征 → 火星有什么特征",
          rc("有什么特征", "火星") == ("火星有什么特征", "ellipsis"), rc("有什么特征", "火星"))
    check("B-07 省略追问：是什么意思 → 火星是什么意思（已带主体不重复改写）",
          rc("火星是什么意思", "火星") is None
          and rc("是什么意思", "火星") == ("火星是什么意思", "ellipsis"),
          (rc("火星是什么意思", "火星"), rc("是什么意思", "火星")))
    check("B-08 省略追问：有什么作用 → 火星有什么作用",
          rc("有什么作用", "火星") == ("火星有什么作用", "ellipsis"), rc("有什么作用", "火星"))
    check("B-09 比较省略：和地球比哪个大 → 火星和地球哪个大",
          rc("和地球比哪个大", "火星") == ("火星和地球哪个大", "compare"),
          rc("和地球比哪个大", "火星"))
    check("B-10 比较省略保留专名原字（定律不被改写成订律）",
          rc("和逆熵钟摆定律比哪个大", "雾铃草") == ("雾铃草和逆熵钟摆定律哪个大", "compare"),
          rc("和逆熵钟摆定律比哪个大", "雾铃草"))
    check("B-11 新概念问句不改写：什么是量子",
          rc("什么是量子", "火星") is None and rc("量子是什么", "火星") is None)
    check("B-12 新实体问句不改写：地球是什么",
          rc("地球是什么", "火星") is None and rc("胰岛素的作用是什么", "幽门螺杆菌") is None)
    check("B-13 空问句/空主题返回 None",
          rc("", "火星") is None and rc("它是什么", "") is None and rc("  ", "火星") is None)

    # ---------- C. 程序化多轮问答 ----------
    main_con = mb.open_db_ro(MAIN)
    bi = mb.open_db_ro(BUILTIN)
    sem = mb.open_semantic()
    vec = mb.open_vector()

    def ask_s(q, sess):
        return mb.ask(main_con, q, builtin=bi, semantic=sem, vector=vec, session=sess)

    sess = mb.Session("prog")
    r1 = ask_s("幽门螺杆菌是什么", sess)
    check("C-01 首轮词条问答：无上下文解析、turn=1",
          r1.get("ok") and r1.get("title") == "幽门螺杆菌" and r1.get("turn") == 1
          and "context" not in r1 and r1.get("session") == "prog"
          and sess.last_topic() == "幽门螺杆菌",
          (r1.get("title"), r1.get("turn"), r1.get("context")))

    r2 = ask_s("它为什么不会被胃酸杀死", sess)
    c2 = r2.get("context") or {}
    m2 = (r2.get("evidence") or {}).get("matched_by") or []
    check("C-02 指代追问：解析为完整因果问句并命中 causal",
          r2.get("ok") and r2.get("intent") == "causal" and r2.get("turn") == 2
          and c2.get("kind") == "pronoun" and c2.get("topic") == "幽门螺杆菌"
          and c2.get("resolved") == "幽门螺杆菌为什么不会被胃酸杀死"
          and "尿素酶" in str(r2.get("reply", ""))
          and str(r2.get("reply", "")).startswith("（多轮上下文：")
          and m2 and str(m2[0]).startswith("会话上下文(pronoun)"),
          {"intent": r2.get("intent"), "ctx": c2, "matched0": m2[:1]})

    r3 = ask_s("为什么", sess)
    c3 = r3.get("context") or {}
    check("C-03 省略追问「为什么」沿用主题并命中因果",
          r3.get("ok") and r3.get("intent") == "causal" and r3.get("turn") == 3
          and c3.get("kind") == "ellipsis" and c3.get("resolved") == "幽门螺杆菌为什么",
          {"ok": r3.get("ok"), "ctx": c3})

    r4 = ask_s("和胰岛素比哪个大", sess)
    c4 = r4.get("context") or {}
    check("C-04 比较省略追问：生成 A 和 B 比较并命中 compare，且聚合标题不污染主题",
          r4.get("ok") and r4.get("intent") == "compare" and r4.get("turn") == 4
          and c4.get("kind") == "compare" and c4.get("resolved") == "幽门螺杆菌和胰岛素哪个大"
          and sess.last_topic() == "幽门螺杆菌",
          {"intent": r4.get("intent"), "ctx": c4, "topic": sess.last_topic()})

    r5 = ask_s("它有什么特征", sess)
    c5 = r5.get("context") or {}
    check("C-05 比较之后「它」仍指代实体本身（不被 vs 标题带偏）",
          r5.get("ok") and r5.get("title") == "幽门螺杆菌"
          and c5.get("resolved") == "幽门螺杆菌有什么特征",
          {"title": r5.get("title"), "ctx": c5})

    r6 = ask_s("火星是什么", sess)
    check("C-06 新实体词典/内置词条：视为新话题，不套用上文",
          r6.get("ok") and r6.get("title") == "火星" and "context" not in r6
          and sess.last_topic() == "火星",
          {"title": r6.get("title"), "topic": sess.last_topic()})

    r7 = ask_s("它有什么特征", sess)
    c7 = r7.get("context") or {}
    check("C-07 内置百科主题追问「它有什么特征」解析并作答",
          c7.get("resolved") == "火星有什么特征" and r7.get("ok") and r7.get("title") == "火星"
          and (r7.get("evidence") or {}).get("layer") == "builtin",
          {"title": r7.get("title"), "ctx": c7, "layer": (r7.get("evidence") or {}).get("layer")})

    r8 = ask_s("五谷丰登是什么意思", sess)
    r9 = ask_s("它是什么意思", sess)
    check("C-08 内置成语主题追问：它是什么意思 → 五谷丰登是什么意思",
          r8.get("ok") and r8.get("title") == "五谷丰登" and "context" not in r8
          and r9.get("ok") and r9.get("title") == "五谷丰登"
          and (r9.get("context") or {}).get("resolved") == "五谷丰登是什么意思",
          {"r8": r8.get("title"), "r9": r9.get("title"), "ctx": r9.get("context")})

    # 拒答不覆盖主题：新一轮追问仍回到上一个成功主题
    s3 = mb.Session("keep")
    ask_s("幽门螺杆菌是什么", s3)
    r_unk = ask_s("不存在的概念xyz是什么", s3)
    r_back = ask_s("它是什么", s3)
    check("C-09 中间拒答不覆盖主题，后续「它是什么」仍指向原主题",
          not r_unk.get("ok") and s3.last_topic() == "幽门螺杆菌"
          and r_back.get("ok") and r_back.get("title") == "幽门螺杆菌"
          and (r_back.get("context") or {}).get("resolved") == "幽门螺杆菌是什么",
          {"unk_ok": r_unk.get("ok"), "topic": s3.last_topic(),
           "back": r_back.get("title"), "ctx": r_back.get("context")})

    # 会话历史记录 query/resolved_query/title/ok/ctx
    hist = sess.history()
    check("C-10 会话历史完整记录原问句与解析后问句",
          len(hist) == 9 and hist[1]["query"] == "它为什么不会被胃酸杀死"
          and hist[1]["resolved_query"] == "幽门螺杆菌为什么不会被胃酸杀死"
          and hist[1]["title"] == "幽门螺杆菌"
          and (hist[1]["ctx"] or {}).get("kind") == "pronoun"
          and hist[0]["resolved_query"] == "",
          {"len": len(hist), "h1": hist[1] if len(hist) > 1 else None})

    # 单轮（session=None）旧行为不变
    r_plain = mb.ask(main_con, "幽门螺杆菌是什么", builtin=bi, semantic=sem, vector=vec)
    r_sess = ask_s("幽门螺杆菌是什么", mb.Session("x"))
    check("C-11 session=None 单轮结果不带会话字段且与带会话核心结果一致",
          all(k not in r_plain for k in ("session", "turn", "context"))
          and (r_plain.get("ok"), r_plain.get("title"), r_plain.get("score"), r_plain.get("reply"))
          == (r_sess.get("ok"), r_sess.get("title"), r_sess.get("score"), r_sess.get("reply")))

    # ---------- D. HTTP 多轮 ----------
    token = "mt-test-token"
    srv = mb.ThreadingHTTPServer(("127.0.0.1", 0),
                                 mb.make_handler(main_con, token, bi, sem, vec))
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    def req(method, path, body=None):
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
        st, obj = req("GET", "/api/status")
        check("D-01 /api/status 暴露 sessions 计数", st == 200 and "sessions" in obj, obj.get("sessions"))

        st, o1 = req("POST", "/api/ask", {"text": "幽门螺杆菌是什么", "session": "http-s1"})
        check("D-02 HTTP 多轮第 1 轮：建会话并记录主题",
              st == 200 and o1.get("ok") and o1.get("title") == "幽门螺杆菌"
              and o1.get("session") == "http-s1" and o1.get("turn") == 1
              and "context" not in o1,
              {"title": o1.get("title"), "turn": o1.get("turn")})

        st, o2 = req("POST", "/api/ask", {"text": "它为什么不会被胃酸杀死", "session": "http-s1"})
        oc = o2.get("context") or {}
        check("D-03 HTTP 多轮第 2 轮：指代追问解析并命中因果",
              st == 200 and o2.get("ok") and o2.get("intent") == "causal"
              and o2.get("turn") == 2 and oc.get("kind") == "pronoun"
              and oc.get("resolved") == "幽门螺杆菌为什么不会被胃酸杀死",
              {"title": o2.get("title"), "intent": o2.get("intent"), "ctx": oc})

        st, hs = req("GET", "/api/session?session=http-s1")
        check("D-04 GET /api/session 返回两轮历史",
              st == 200 and hs.get("ok") and len(hs.get("turns", [])) == 2
              and hs["turns"][1]["resolved_query"] == "幽门螺杆菌为什么不会被胃酸杀死",
              {"turns": [t.get("query") for t in hs.get("turns", [])]})

        st, o3 = req("POST", "/api/ask", {"text": "它有什么特征", "session": "http-s1"})
        st2, o4 = req("POST", "/api/ask", {"text": "幽门螺杆菌是什么"})
        check("D-05 HTTP 无 session 字段仍是单轮（不返回 session/turn/context）",
              st == 200 and o3.get("turn") == 3
              and st2 == 200 and o4.get("ok") and all(k not in o4 for k in ("session", "turn", "context")),
              {"o3turn": o3.get("turn"), "o4keys": sorted(o4.keys())[:6]})

        st, rs = req("POST", "/api/session/reset", {"session": "http-s1"})
        st2, hs2 = req("GET", "/api/session?session=http-s1")
        check("D-06 POST /api/session/reset 清空会话历史",
              st == 200 and rs.get("ok") and rs.get("reset") is True
              and st2 == 200 and hs2.get("turns") == [], {"turns": hs2.get("turns")})

        st, o5 = req("POST", "/api/ask", {"text": "它是什么", "session": "http-s1"})
        check("D-07 重置后无主题：「它是什么」不再带上下文解析",
              st == 200 and "context" not in o5, {"ok": o5.get("ok"), "ctx": o5.get("context")})

        st, e1 = req("GET", "/api/session")
        st2, e2 = req("POST", "/api/session/reset", {})
        check("D-08 session 缺失参数返回 400", st == 400 and st2 == 400,
              {"get": st, "post": st2})

        st, o6 = req("POST", "/api/ask", {"text": "幽门螺杆菌是什么", "session": "http-s2"})
        st2, stt = req("GET", "/api/status")
        check("D-09 新建会话后 /api/status sessions 计数递增",
              st == 200 and o6.get("ok") and stt.get("sessions", 0) >= 1, stt.get("sessions"))
    finally:
        srv.shutdown()
        srv.server_close()

    # ---------- E. CLI --chat 子进程冒烟 ----------
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    inp = "幽门螺杆菌是什么\n它为什么不会被胃酸杀死\n/reset\n它是什么\nexit\n".encode("utf-8")
    try:
        pr = subprocess.run([sys.executable, "mini_brain.py", "--chat"], cwd=str(BASE),
                            input=inp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            timeout=90, env=env)
        out = pr.stdout.decode("utf-8", errors="replace")
    except Exception as e:
        out = ""
        check("E-01 CLI --chat 多轮交互冒烟", False, repr(e))
    else:
        check("E-01 CLI --chat 多轮交互冒烟（解析追问 + 重置）",
              pr.returncode == 0 and "多轮会话模式" in out and "多轮上下文" in out
              and "[turn 2" in out and "会话已清空" in out and "幽门螺杆菌为什么" in out,
              out[-400:])
    tail = out.split("会话已清空", 1)[-1] if "会话已清空" in out else ""
    check("E-02 CLI --chat 重置后「它是什么」无上下文改写",
          bool(tail) and "turn 1 · title=-" in tail and "多轮上下文" not in tail,
          tail[-160:])

    for c in (main_con, bi):
        c.close()
    sem.close()
    vec.close()
    print("\n合计 %d 项：PASS %d，FAIL %d" % (len(PASS) + len(FAIL), len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
