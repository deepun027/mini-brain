"""selftest 与命令行入口。"""

import argparse
import json
import pathlib
import sqlite3
import tempfile
from http.server import ThreadingHTTPServer
from .ask import ask
from .config import BUILTIN_PATH, DB_PATH, NEURAL_PATH, SEMANTIC_PATH, VECTOR_PATH
from .kb import feed, init_db
from .normalize import normalize, plain_norm
from .rank import fts_candidates, score_term
from .sandbox import open_db_ro, run_sandbox
from .semantic import open_semantic
from .server import SELFTEST_CASES, SELFTEST_FEED, load_token, make_handler
from .session import SessionStore, SqliteSessionStore
from .model_bridge import get_bridge
from .vector import _intent_hint, open_vector


def selftest():
    assert plain_norm("西红柿") == plain_norm("圣女果") == plain_norm("番茄") == "番茄"
    assert plain_norm("ｘｃ－７") == plain_norm("XC-7") == "xc7"
    with tempfile.TemporaryDirectory() as td:
        con = init_db(pathlib.Path(td) / "test.sqlite3")
        fr = feed(con, SELFTEST_FEED)
        print("导入结果:", fr)
        hits = 0; expected_hits = 0; refuses = 0; expected_refuses = 0
        for q, should_hit in SELFTEST_CASES:
            r = ask(con, q)
            if not should_hit:
                assert "top_candidate" not in r, "拒答响应不应泄露候选标题"
            ok = (not r["refused"]) == should_hit
            if should_hit:
                expected_hits += 1
                hits += int(ok)
            else:
                expected_refuses += 1
                refuses += int(ok)
            tag = "命中" if not r["refused"] else "拒答"
            print("  [%s] %-34s score=%.3f %-6s %s" % (
                "OK" if ok else "FAIL", q, r["score"], tag,
                r.get("title", r.get("reason", ""))[:46]))
        print("命中率 %d/%d，未知拒答率 %d/%d" % (hits, expected_hits, refuses, expected_refuses))
        # 校验倒排召回与全表精排的 top1 一致（不允许漏召回）
        all_rows = [dict(r) for r in con.execute("SELECT * FROM terms").fetchall()]
        mismatch = []
        for q, should_hit in SELFTEST_CASES:
            cand = fts_candidates(con, normalize(q))
            best = max(all_rows, key=lambda r: score_term(q, r, 0.0)[0])
            r = ask(con, q)
            if should_hit and (not r["refused"]) and r["title"] != best["title"]:
                mismatch.append((q, r["title"], best["title"]))
        print("FTS 召回一致性:", "OK" if not mismatch else mismatch)
        r_fact = ask(con, "水的化学式是什么")
        assert r_fact["intent"] == "fact" and "补充事实" in r_fact["reply"], "事实型问句应输出 features 证据"
        r_again = feed(con, SELFTEST_FEED)
        assert r_again["added"] == 0 and r_again["updated"] == 0, "重复投喂应幂等且无无效 FTS 重写"
        fts_before = con.execute("SELECT coalesce(sum(length(block)),0) FROM terms_fts_data").fetchone()[0]
        feed(con, SELFTEST_FEED)
        fts_after = con.execute("SELECT coalesce(sum(length(block)),0) FROM terms_fts_data").fetchone()[0]
        assert fts_after <= fts_before, "重复投喂不应造成 FTS 段膨胀"
        print("事实回复 / 幂等 / FTS 段维护:", "OK", "(%d -> %d B)" % (fts_before, fts_after))
        # P0：结构化事实抽取 + 多对象比较
        feed(con, "甲城：虚构城市，面积1200平方公里，平均海拔80米。\n"
                  "乙城：虚构城市，面积3500平方公里，平均海拔450米。\n")
        n_facts = con.execute("SELECT count(*) FROM term_facts WHERE value_num IS NOT NULL").fetchone()[0]
        assert n_facts >= 4, "应抽取到数值事实"
        r_cmp = ask(con, "甲城和乙城哪个面积更大")
        assert r_cmp["intent"] == "compare" and r_cmp["compare"]["winner"] == "乙城", r_cmp
        r_cmp2 = ask(con, "甲城和乙城哪个海拔更高")
        assert r_cmp2["intent"] == "compare" and r_cmp2["compare"]["winner"] == "乙城", r_cmp2
        r_cmp3 = ask(con, "甲城和乙城哪个更深")
        assert r_cmp3["refused"] and r_cmp3["intent"] == "compare", r_cmp3
        assert ask(con, "水是什么")["intent"] != "compare"
        print("比较执行器: OK | %s | 拒答缺属性: OK" % r_cmp["reply"].splitlines()[0])
        # P1：因果解释（显式因果边、两跳衰减、无依据拒答、隐含因果句式）
        feed(con, "丙素：虚构激素。特征是丙素不足会导致乙酶活性下降。\n"
                  "乙酶：虚构酶。特征是1998年首次发现。乙酶活性下降源于丙基因突变。\n"
                  "甲病：虚构疾病。特征是乙酶活性下降会导致甲病发作。\n"
                  "丁炉：虚构装置。特征是丁炉加热到相变温度后自动恢复原状。\n"
                  "戊药：虚构药物。特征是戊药扩张血管使血压下降。\n"
                  "丁素：虚构激素。特征是缺乏丁素会导致丙素不足。\n"
                  "己物：虚构物品，外形常被比作甲病发作时的样子。\n")
        n_rel = con.execute("SELECT count(*) FROM term_relations").fetchone()[0]
        assert n_rel >= 5, "应抽取到因果边（含隐含句式）"
        r_cau = ask(con, "甲病为什么会发作")
        assert r_cau["intent"] == "causal" and not r_cau["refused"], r_cau
        assert "乙酶活性下降" in r_cau["reply"], r_cau["reply"]
        tr = r_cau["causal"]["trace"]
        assert len(tr) == 2 and tr[1]["entity"] == "乙酶", tr
        assert tr[1]["confidence"] < tr[0]["confidence"], tr
        assert "丙基因突变" in r_cau["reply"], r_cau["reply"]
        r_cau2 = ask(con, "番茄为什么是甜的")
        assert r_cau2["refused"] and r_cau2["intent"] == "causal", r_cau2
        # 隐含因果：后 / 使 句式现在也能作为显式边命中
        r_cau3 = ask(con, "丁炉为什么能恢复原状")
        assert (not r_cau3["refused"]) and r_cau3["intent"] == "causal", r_cau3
        assert r_cau3["causal"]["explicit"] is True and r_cau3["causal"]["cue"] == "后", r_cau3
        assert "恢复原状" in r_cau3["reply"], r_cau3
        r_imp = ask(con, "戊药为什么会使血压下降")
        assert (not r_imp["refused"]) and r_imp["intent"] == "causal", r_imp
        assert r_imp["causal"]["cue"] == "使" and "血压下降" in r_imp["reply"], r_imp
        r_cau4 = ask(con, "甲病二号为什么会发作")
        assert r_cau4["refused"] and r_cau4["intent"] == "causal", r_cau4
        print("因果解释: OK | 一跳因=%s | 二跳因=%s(%.2f->%.2f) | 隐含句式 后/使 OK | 无依据拒答"
              % (r_cau["causal"]["cause"], tr[1]["cause"], tr[0]["confidence"], tr[1]["confidence"]))
        # P2：多跳查找（根本原因链、两实体因果链路、属性跨跳、无链路拒答）
        n_link = con.execute("SELECT count(*) FROM term_links").fetchone()[0]
        assert n_link >= 3, "应构建关系图 term_links"
        r_m1 = ask(con, "乙酶的根本原因是什么")
        assert r_m1["intent"] == "multihop" and not r_m1["refused"], r_m1
        assert r_m1["multihop"]["mode"] == "root_cause" and r_m1["multihop"]["hops"] == 2, r_m1
        assert "丁素" in r_m1["reply"] and "丙素" in r_m1["reply"], r_m1["reply"]
        assert r_m1["multihop"]["chain"][1]["confidence"] < r_m1["multihop"]["chain"][0]["confidence"]
        r_m2 = ask(con, "丁素怎么导致乙酶活性下降")
        assert r_m2["intent"] == "multihop" and not r_m2["refused"], r_m2
        assert r_m2["multihop"]["mode"] == "path" and r_m2["multihop"]["hops"] == 2, r_m2
        assert r_m2["multihop"]["start"] == "丁素" and r_m2["multihop"]["end"] == "乙酶", r_m2
        r_m3 = ask(con, "甲病的原因涉及的酶是哪一年发现的")
        assert r_m3["intent"] == "multihop" and not r_m3["refused"], r_m3
        assert r_m3["multihop"]["mode"] == "attr_hop" and "1998" in r_m3["reply"], r_m3
        r_m4 = ask(con, "番茄怎么导致甲病")
        assert r_m4["refused"] and r_m4["intent"] == "multihop", r_m4
        r_m5 = ask(con, "己物和甲病有什么关系")
        assert r_m5["intent"] == "multihop" and not r_m5["refused"], r_m5
        assert r_m5["multihop"]["mode"] == "mention_path" and r_m5["score"] <= 0.65, r_m5
        assert "未标注因果" in r_m5["reply"], r_m5["reply"]
        print("多跳查找: OK | 根本原因链 %d 跳=%s | 关系链路 %d 跳=%s→%s | 属性跨跳=%s | 提及关联(非因果)"
              % (r_m1["multihop"]["hops"], r_m1["multihop"]["end"],
                 r_m2["multihop"]["hops"], r_m2["multihop"]["start"], r_m2["multihop"]["end"],
                 r_m3["multihop"]["value"]))
        # 内置精确计算（不依赖内置库/权重，空库也应可答）
        r_pc = ask(con, "100以内有多少个质数")
        assert r_pc["intent"] == "calc" and r_pc["calc"]["answer"] == 25 and "25" in r_pc["reply"], r_pc
        assert ask(con, "100以内的质数有哪些")["calc"]["kind"] == "prime_list"
        assert ask(con, "360的质因数分解")["calc"]["answer"] == "2^3 × 3^2 × 5"
        assert ask(con, "12和18的最大公约数")["calc"]["answer"] == 6
        assert ask(con, "23*17+5等于多少")["calc"]["answer"] == 396
        assert ask(con, "97是不是质数")["calc"]["answer"] is True
        assert ask(con, "水是什么")["intent"] != "calc"
        print("内置精确计算: OK | 100以内质数=%d | 最大值/因数/公约数/四则 均通过" % r_pc["calc"]["answer"])
        print("沙盒正面用例:", run_sandbox("total = 0\nfor i in range(1, 11):\n    total += i\nprint(total)\n", "total"))
        print("沙盒拦截用例:", run_sandbox("import os\nos.system('echo hi')"))
        con.close()


def main():
    ap = argparse.ArgumentParser(description="MiniBrain 最小可行知识问答原型")
    ap.add_argument("--serve", action="store_true", help="启动本地 Web 工作台")
    ap.add_argument("--port", type=int, default=5392)
    ap.add_argument("--ask", type=str, help="单次问答")
    ap.add_argument("--feed", type=str, help="导入文本或多行词条")
    ap.add_argument("--feed-file", type=str, help="从文件导入词条")
    ap.add_argument("--clear", action="store_true", help="清空知识库与反馈表")
    ap.add_argument("--selftest", action="store_true", help="运行内置自测")
    ap.add_argument("--chat", action="store_true", help="多轮会话交互模式（回车提问，/reset 清空，exit 退出）")
    ap.add_argument("--db", type=str, help="指定独立 SQLite 库路径（隔离测试用）")
    ap.add_argument("--builtin", type=str, default=None,
                    help="内置只读知识库路径（默认 data/builtin_kb.sqlite3，仅默认库时自动加载）")
    ap.add_argument("--no-builtin", action="store_true", help="禁用内置知识库回退")
    ap.add_argument("--semantic", type=str, default=None,
                    help="语义泛化层路径（默认 data/semantic_kb.sqlite3，存在即自动加载）")
    ap.add_argument("--no-semantic", action="store_true", help="禁用语义泛化层")
    ap.add_argument("--vector", type=str, default=None,
                    help="向量语义库路径（默认 data/vector_kb.sqlite3，存在即自动加载）")
    ap.add_argument("--no-vector", action="store_true", help="禁用向量语义层")
    ap.add_argument("--neural", action="store_true",
                    help="启用神经向量层（P1：用 data/neural_kb.sqlite3 的预训练句向量替代 PPMI-SVD 打分）")
    ap.add_argument("--neural-db", type=str, default=None,
                    help="神经向量库路径（默认 data/neural_kb.sqlite3）")
    ap.add_argument("--intent-db", type=str, default=None,
                    help="意图 exemplar 库路径（默认 data/intent_kb.sqlite3，--neural 时自动挂载）")
    ap.add_argument("--no-intent", action="store_true", help="禁用意图近邻分类（只走正则路由）")
    ap.add_argument("--intent", type=str, default=None,
                    help="意图分类调试：只打印问句的意图近邻分类结果，不作答")
    ap.add_argument("--ask-llm", type=str, default=None,
                    help="P2：带 LLM 生成层问答（配置 MB_LLM_BASE_URL 等环境变量；未配置时抽取式降级）")
    ap.add_argument("--sessions-db", type=str, default=None,
                    help="会话持久化库路径（默认 主库同目录/sessions.sqlite3，--serve 时启用）")
    ap.add_argument("--sessions-memory", action="store_true",
                    help="--serve 时改用进程内存会话（重启不保留，旧行为）")
    ap.add_argument("--model-status", action="store_true",
                    help="模型桥状态（层 1）：开关/worker/解释器/就绪与故障计数")
    ap.add_argument("--model-ping", action="store_true",
                    help="拉起 worker 并做健康检查（需 MB_MODEL_ENABLE=1）")
    ap.add_argument("--model-encode", type=str, default=None,
                    help="编码一条文本并输出维度与前 4 维（需 MB_MODEL_ENABLE=1）")
    args = ap.parse_args()
    # --intent-db 透传给 open_vector（原来改 cli 模块全局变量，vector 读的是 config 绑定，静默失效）
    if args.intent_db:
        ipath = pathlib.Path(args.intent_db)
        if not ipath.exists():
            raise SystemExit("意图库不存在: %s" % ipath)
    if args.selftest:
        selftest(); return
    if args.model_status or args.model_ping or args.model_encode:
        br = get_bridge()  # 模型桥运维入口（不碰知识库）
        if args.model_encode:
            v = br.encode(args.model_encode)
            if v is None:
                print("None（不可用：开关未开或 worker 故障，--model-status 查看详情）")
            else:
                print("dim=%d head=%s" % (len(v), v[:4]))
            return
        if args.model_ping:
            r = br.ping()
            print(json.dumps(r, ensure_ascii=False) if r else "None（不可用）")
            return
        print(json.dumps(br.status(), ensure_ascii=False, indent=2))
        return
    db_path = pathlib.Path(args.db) if args.db else DB_PATH
    con = init_db(db_path)
    builtin_con = None
    if not args.no_builtin:
        if args.builtin:
            bp = pathlib.Path(args.builtin)
            if not bp.exists():
                raise SystemExit("内置知识库不存在: %s" % bp)
            builtin_con = open_db_ro(bp)
        elif args.db is None and BUILTIN_PATH.exists():
            builtin_con = open_db_ro(BUILTIN_PATH)
    semantic_kb = None
    if not args.no_semantic:
        if args.semantic:
            sp = pathlib.Path(args.semantic)
            if not sp.exists():
                raise SystemExit("语义泛化库不存在: %s" % sp)
            semantic_kb = open_semantic(sp)
        else:
            semantic_kb = open_semantic(SEMANTIC_PATH)
    vector_kb = None
    if not args.no_vector:
        if args.vector:
            vp = pathlib.Path(args.vector)
            if not vp.exists():
                raise SystemExit("向量语义库不存在: %s" % vp)
            vector_kb = open_vector(vp, neural=args.neural, neural_path=args.neural_db,
                                    intent_path=args.intent_db if args.intent_db else None)
        else:
            vector_kb = open_vector(VECTOR_PATH, neural=args.neural, neural_path=args.neural_db,
                                    intent_path=args.intent_db if args.intent_db else None)
    if builtin_con is not None:
        print("内置知识库已加载: %s（%d 条，只读）" % (
            args.builtin or BUILTIN_PATH, builtin_con.execute("SELECT count(*) FROM terms").fetchone()[0]))
    if semantic_kb is not None:
        print("语义泛化层已加载: %s（只读）" % semantic_kb.path)
    if vector_kb is not None:
        print("向量语义层已加载: %s（只读，%s）" % (vector_kb.path, vector_kb.model))
        if getattr(vector_kb, "neural", None) is not None:
            print("神经向量层已启用: %s（只读，%s）" % (vector_kb.neural.path, vector_kb.neural.model))
        elif args.neural:
            print("警告: 未找到神经向量库 %s，已回退 PPMI-SVD 向量" % (args.neural_db or NEURAL_PATH))
    if args.no_intent and vector_kb is not None and getattr(vector_kb, "intent", None) is not None:
        vector_kb.intent.close()
        vector_kb.intent = None
    if vector_kb is not None and getattr(vector_kb, "intent", None) is not None:
        print("意图近邻分类已启用: %s（min_cos=%.2f/min_margin=%.2f，正则优先、近邻补位）" % (
            vector_kb.intent.path, vector_kb.intent.min_cos, vector_kb.intent.min_margin))
    if args.clear:
        for tbl in ("terms", "terms_fts", "term_facts", "term_relations", "term_links", "feedback"):
            con.execute("DELETE FROM " + tbl)
        con.commit()
        print("已清空知识库")
    if args.feed or args.feed_file:
        txt = args.feed or pathlib.Path(args.feed_file).read_text(encoding="utf-8")
        print(json.dumps(feed(con, txt), ensure_ascii=False))
    if args.intent:
        hint = _intent_hint(args.intent, vector_kb)
        if hint is None:
            hint = {"intent": None,
                    "note": "意图库未挂载或近邻置信不足（min_cos/min_margin 未达标），走正则路由"}
        print(json.dumps(hint, ensure_ascii=False, indent=1))
    if args.ask:
        print(json.dumps(ask(con, args.ask, builtin=builtin_con, semantic=semantic_kb,
                             vector=vector_kb),
                         ensure_ascii=False, indent=1))
    if args.ask_llm:
        import llm_bridge
        r = ask(con, args.ask_llm, builtin=builtin_con, semantic=semantic_kb, vector=vector_kb)
        print(json.dumps(llm_bridge.answer_with_llm(args.ask_llm, r), ensure_ascii=False, indent=1))
    if args.chat:
        store = SessionStore()
        sess = store.get("cli")
        print("多轮会话模式：可接着问「它有什么特征」「为什么」「和地球比哪个大」；/reset 清空，exit 退出")
        while True:
            try:
                line = input("你> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not line:
                continue
            if line.lower() in ("exit", "quit", "q", "退出"):
                break
            if line in ("/reset", "reset"):
                store.reset("cli")
                sess = store.get("cli")
                print("（会话已清空）")
                continue
            r = ask(con, line, builtin=builtin_con, semantic=semantic_kb, vector=vector_kb,
                    session=sess)
            print(r.get("reply", "") if r.get("ok") else "拒答：%s" % r.get("reason", ""))
            print("  [turn %s · title=%s · score=%s%s]" % (
                r.get("turn"), r.get("title", "-"), r.get("score"),
                (" · 上下文→" + r["context"]["resolved"]) if r.get("context") else ""))
    if args.serve:
        token = load_token(db_path)
        if args.sessions_memory:
            sess_store = SessionStore()
        else:
            spath = args.sessions_db or (pathlib.Path(db_path).parent / "sessions.sqlite3")
            sess_store = SqliteSessionStore(spath)
        class _Srv(ThreadingHTTPServer):
            # Windows 下 SO_REUSEADDR 允许同端口双绑静默成僵尸，禁掉
            allow_reuse_address = False
        try:
            srv = _Srv(("127.0.0.1", args.port),
                       make_handler(con, token, builtin_con, semantic_kb, vector_kb,
                                    db_path=db_path, session_store=sess_store))
        except OSError as e:
            raise SystemExit("端口 %d 无法监听（%s）。可能已被其它实例占用，换 --port 试试" % (args.port, e))
        print("MiniBrain ready: http://127.0.0.1:%d/?token=%s" % (args.port, token), flush=True)
        print("API 需携带 X-Token: %s" % token, flush=True)
        if not args.sessions_memory:
            print("会话持久化: %s（TTL 7 天，重启自动恢复）" % sess_store.path, flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
            if sess_store is not None:
                sess_store.close()
    if semantic_kb is not None:
        semantic_kb.close()
    if vector_kb is not None:
        if getattr(vector_kb, "intent", None) is not None:
            vector_kb.intent.close()
        if getattr(vector_kb, "neural", None) is not None:
            vector_kb.neural.close()
        vector_kb.close()
    if builtin_con is not None:
        builtin_con.close()
    con.close()


if __name__ == "__main__":
    main()
