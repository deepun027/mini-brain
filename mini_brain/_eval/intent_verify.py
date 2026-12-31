#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""意图近邻分类验收（差距 1）：结构 / 分类正确性 / 阈值门 / 正则优先 / 端到端补位 / 负例护栏。

用法：python _eval/intent_verify.py
前置：data/vector_kb.sqlite3 + data/neural_kb.sqlite3 + data/intent_kb.sqlite3（build_intent_kb.py）。
"""
import io
import json
import pathlib
import subprocess
import sys
import time

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402

RESULTS = []


def check(cid, desc, cond, detail=""):
    RESULTS.append((cid, bool(cond), detail))
    print("[%s] %s %s%s" % ("PASS" if cond else "FAIL", cid, desc,
                            (" -> " + str(detail)) if detail else ""), flush=True)
    return cond


def main():
    p_intent = mb.INTENT_PATH
    if not p_intent.exists():
        print("缺少 %s，请先运行 python build_intent_kb.py" % p_intent)
        return 1
    # ---------- A. 结构与元数据 ----------
    ik = mb.IntentKB(p_intent)
    meta = dict(ik.con.execute("SELECT k, v FROM meta").fetchall())
    counts = json.loads(meta.get("intents") or "{}")
    check("I-01", "意图库 meta 完整（dim/model/min_cos/min_margin）",
          ik.dim >= 64 and "min_cos" in meta and "min_margin" in meta, meta.get("dim"))
    check("I-02", "六类意图 exemplar 均非空",
          all(counts.get(k, 0) > 0 for k in ("definition", "usage", "fact", "causal", "compare", "calc")),
          counts)
    n_frame = int(meta.get("framevocab") or 0)
    check("I-03", "问式词表已编码（framevocab >= 100）", n_frame >= 100, n_frame)
    n_inst = int(meta.get("instances") or 0)
    check("I-04", "模板实例数合理（每模板多实体展开，instances >= 500）", n_inst >= 500, n_inst)
    for kw in ("什么", "为什么", "怎么回事", "是谁", "干嘛", "区别", "最大公约数"):
        check("I-05" if kw == "什么" else "", "问式词在 framevocab：%s" % kw, kw in ik._framevocab())
    check("I-06", "<NUM> 数字归并 token 在问式词表", "<NUM>" in ik._framevocab())

    # ---------- B. 分类正确性（挂载 neural 的 VectorKB） ----------
    vkb = mb.open_vector(mb.VECTOR_PATH, neural=True)
    if vkb is None or vkb.neural is None:
        print("缺少向量/神经库，B/C 段跳过")
        return 1
    check("I-10", "--neural 时意图库自动挂载", getattr(vkb, "intent", None) is not None)

    CLS = [
        ("圆规是什么", "definition"), ("质数是怎么回事", "definition"), ("黑洞是个什么东西", "definition"),
        ("通货膨胀是什么意思", "definition"), ("光合作用指的是什么", "definition"), ("讲讲敦煌", "definition"),
        ("圆规是干嘛用的", "usage"), ("指南针是怎么工作的", "usage"), ("望远镜有什么用途", "usage"),
        ("抗生素是干什么用的", "usage"), ("胰岛素有什么用", "usage"), ("锂电池能用来干什么", "usage"),
        ("长城是谁修的", "fact"), ("咖啡因是谁发现的", "fact"), ("敦煌是什么时候出现的", "fact"),
        ("《论语》是谁写的", "fact"), ("望远镜是谁发明的", "fact"), ("胰岛素的创始人是谁", "fact"),
        ("幽门螺杆菌为什么不会被胃酸杀死", "causal"), ("冰川是怎么形成的", "causal"),
        ("通货膨胀产生的原因是什么", "causal"), ("地震是如何产生的", "causal"),
        ("地球和火星哪个大", "compare"), ("咖啡和茶有什么区别", "compare"),
        ("恒星和行星的区别是什么", "compare"), ("胰岛素和二甲双胍有什么不同", "compare"),
        ("100以内有多少个质数", "calc"), ("12和18的最大公约数", "calc"), ("97是质数吗", "calc"),
        ("2的10次方", "calc"), ("123加456等于几", "calc"),
    ]
    n_ok = 0
    t0 = time.perf_counter()
    margin_min = 1.0
    for q, expect in CLS:
        h = vkb.intent.classify(q, vkb)
        if h and h["intent"] == expect:
            n_ok += 1
            margin_min = min(margin_min, h["margin"])
        else:
            print("  [分类不符] %s -> %s (expect %s)" % (q, h and h["intent"], expect), flush=True)
    dt = (time.perf_counter() - t0) * 1000.0 / len(CLS)
    check("I-11", "31 个分类问句 ≥29 个正确", n_ok >= 29, "%d/%d" % (n_ok, len(CLS)))
    check("I-12", "正确项最小 margin ≥ 0.05（阈值门）", margin_min >= 0.05, round(margin_min, 3))
    check("I-13", "单次分类平均耗时 < 30ms", dt < 30.0, "%.1f ms/问" % dt)
    # 噪声/低置信回退
    noise = ["随便说点什么", "asdf qwer", "今天天气怎么样"]
    n_none = sum(1 for q in noise if vkb.intent.classify(q, vkb) is None)
    check("I-14", "噪声问句近邻不强行归类（≥2/3 返回 None）", n_none >= 2, "%d/3" % n_none)
    h = vkb.intent.classify("100以内有多少个质数", vkb)
    check("I-15", "分类结果带 scores 分布与阈值字段",
          h and "scores" in h and "min_cos" in h and "min_margin" in h)

    # ---------- C. 正则优先 / 接线 ----------
    check("I-20", "无 vector 时 hint=None（旧链路零影响）", mb._intent_hint("圆规是什么", None) is None)
    check("I-21", "_hint_allows_desc 阈值判断", mb._hint_allows_desc(
        {"intent": "usage", "margin": 0.12}) and not mb._hint_allows_desc(
        {"intent": "usage", "margin": 0.08}) and not mb._hint_allows_desc(
        {"intent": "causal", "margin": 0.30}))
    # 残余安全判定：纯问式残余放行，真实内容词残余拦截
    check("I-22", "残余安全：实体+纯问式 → True",
          mb._hint_residue_safe("冰箱是用来做什么的", "冰箱", vkb) is True)
    check("I-23", "残余安全：含真实内容词残余 → False",
          mb._hint_residue_safe("量子石榴石谐振腔是什么", "量子", vkb) is False)
    # skip_set 覆盖问式词与停用词
    ss = vkb.intent.skip_set()
    check("I-24", "skip_set 含问式词与停用词", "什么" in ss and "干嘛" in ss and "的" in ss)

    # ---------- D. 端到端补位（主库+内置） ----------
    con = mb.init_db(mb.DB_PATH)
    builtin = mb.open_db_ro(mb.BUILTIN_PATH) if mb.BUILTIN_PATH.exists() else None
    sem = mb.open_semantic(mb.SEMANTIC_PATH)

    def ask(q):
        return mb.ask(con, q, builtin=builtin, semantic=sem, vector=vkb)

    # 口语化用途问法命中内置库词条（旧链路全部拒答）
    E2E = [("冰箱是用来做什么的", "冰箱"), ("火箭是干什么用的", "火箭"), ("电梯是用来做什么的", "电梯"),
           ("洗衣机有什么用", "洗衣机"), ("望远镜是怎么工作的", "望远镜"), ("空调是用来干嘛的", "空调")]
    n_hit = 0
    for q, title in E2E:
        r = ask(q)
        ev = r.get("evidence") or {}
        lbl = [x for x in (ev.get("matched_by") or []) if "意图" in str(x)]
        if r.get("ok") and r.get("title") == title and ev.get("layer") == "builtin":
            n_hit += 1
            if not lbl:
                check("", "命中需带意图放行标注（%s）" % q, False)
        else:
            print("  [端到端未命中] %s -> %s (%s)" % (q, r.get("title"), ev.get("layer")), flush=True)
    check("I-30", "口语化用途问法 6/6 命中内置库（旧链路拒答）", n_hit == len(E2E), "%d/6" % n_hit)
    check("I-31", "命中带意图放行标注", all(
        any("意图" in str(x) for x in ((ask(q).get("evidence") or {}).get("matched_by") or []))
        for q, _ in E2E[:2]))

    # 释义类问法行为不变
    r = ask("黑洞是什么")
    check("I-32", "「黑洞是什么」仍命中内置库", r.get("ok") and r.get("title") == "黑洞"
          and (r.get("evidence") or {}).get("layer") == "builtin")
    # 计算问句仍走 calc
    r = ask("100以内有多少个质数")
    check("I-33", "计算问句仍 intent=calc", r.get("intent") == "calc")
    # 因果问句仍走主库因果（正则路由不变）
    r = ask("幽门螺杆菌为什么不会被胃酸杀死")
    check("I-34", "因果问句仍命中主库因果", r.get("ok") and "尿素酶" in str(r.get("reply")))
    # 伪造专名负例：主库测试词条精确命中（非内置短标题借答）
    r = ask("量子石榴石谐振腔是什么")
    check("I-35", "伪造专名不被内置短标题借答", r.get("title") == "量子石榴石谐振腔"
          and (r.get("evidence") or {}).get("layer") is None)
    r = ask("太阳系最大的行星是什么")
    check("I-36", "弱证据比较问句不因意图放行而改判",
          (not r.get("ok")) or r.get("title") == "太阳", r.get("title"))
    r = ask("幽门螺杆菌是什么？它为什么不会被胃酸杀死")
    check("I-37", "多步规划不受意图层影响", r.get("intent") == "plan" and r.get("ok"))
    # CLI --intent
    p = subprocess.run([sys.executable, str(BASE / "mini_brain.py"), "--neural",
                        "--intent", "圆规是干嘛用的"], capture_output=True, text=True,
                       encoding="utf-8", cwd=str(BASE), timeout=180)
    out = p.stdout[p.stdout.find("{"):] if "{" in p.stdout else ""
    try:
        obj = json.loads(out)
    except Exception:
        obj = {}
    check("I-40", "CLI --intent 输出分类 JSON", obj.get("intent") == "usage", obj.get("intent"))
    p = subprocess.run([sys.executable, str(BASE / "mini_brain.py"), "--intent", "圆规是干嘛用的"],
                       capture_output=True, text=True, encoding="utf-8", cwd=str(BASE), timeout=180)
    out = p.stdout[p.stdout.find("{"):] if "{" in p.stdout else ""
    try:
        obj = json.loads(out)
    except Exception:
        obj = {}
    check("I-41", "无 --neural 时 CLI --intent 回退提示", obj.get("intent") is None
          and "正则路由" in str(obj.get("note")))

    # ---------- E. HTTP /api/status 意图与 stale 字段 ----------
    import threading
    token = "it-" + str(int(time.time()))
    srv = mb.ThreadingHTTPServer(("127.0.0.1", 5397),
                                 mb.make_handler(con, token, builtin, sem, vkb, db_path=mb.DB_PATH))
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    time.sleep(0.3)
    try:
        import urllib.request
        req = urllib.request.Request("http://127.0.0.1:5397/api/status", headers={"X-Token": token})
        st = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8"))
        check("I-50", "/api/status 暴露 intent/intent_intents", st.get("intent") is True
              and len(st.get("intent_intents") or []) >= 6)
        check("I-51", "/api/status 暴露 stale 字段", isinstance(st.get("stale"), dict))
    finally:
        srv.shutdown()
        srv.server_close()

    # ---------- F. 会话/多轮不回归 ----------
    sess = mb.SessionStore().get("it1")
    r1 = mb.ask(con, "火星是什么", builtin=builtin, semantic=sem, vector=vkb, session=sess)
    r2 = mb.ask(con, "它有什么特征", builtin=builtin, semantic=sem, vector=vkb, session=sess)
    check("I-60", "多轮指代追问仍工作", r2.get("ok") and (r2.get("context") or {}).get("kind") == "pronoun")

    ik.close()
    vkb.intent.close()
    vkb.neural.close()
    vkb.close()
    if builtin is not None:
        builtin.close()
    sem.close()
    con.close()

    n_pass = sum(1 for _, ok, _ in RESULTS if ok)
    print("\nSUMMARY: PASS=%d FAIL=%d" % (n_pass, len(RESULTS) - n_pass))
    return 0 if n_pass == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
