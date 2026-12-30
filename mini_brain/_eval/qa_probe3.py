# -*- coding: utf-8 -*-
"""QA 探针 3：抽取正确性 / 比较 / 因果 / 多跳（隔离临时库）。"""
import json
import pathlib
import sys
import tempfile

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402


def show(tag, v):
    print("[%s] %s" % (tag, json.dumps(v, ensure_ascii=False, default=str)[:400]))


print("===== A. extract_facts 边界 =====")
cases = [
    ("千分位逗号", "线速度1,200米，面积12,000平方公里，重量3,500吨。"),
    ("负温度", "冬季平均气温-30℃，极限低温-55℃。"),
    ("范围值", "透光率30%-50%。"),
    ("万/亿换算", "航程1.5万公里，重量3亿吨，面积5万平方公里，效率92.5%。"),
    ("单位换算km/m", "深度6000米，高度8.85公里，直径3厘米。"),
    ("中文数字", "深度三千零九米，重量五百吨。"),
    ("全角百分", "效率９５％。"),
    ("乘号/约值", "面积约1200平方公里，深度约50米。"),
]
for tag, s in cases:
    show(tag, [(f["attr"], f["value_text"], f["value_num"], f["unit"]) for f in mb.extract_facts(s, "")])

print("\n===== B. extract_causes 方向/否定/边界 =====")
cc = [
    ("否定不会导致", "丙素不会导致甲病。"),
    ("否定不能引起", "丙素不能引起甲病。"),
    ("否定由于不", "由于丙素不足不会导致甲病。"),
    ("倒装因为", "甲病发作，因为丙素不足。"),
    ("由于导致", "由于丙素不足，导致甲病发作。"),
    ("之所以", "甲病之所以发作是因为丙素不足。"),
    ("源于", "甲病发作源于丙素不足。"),
    ("原因是", "甲病发作的原因是丙素不足。"),
    ("使得", "丙素不足使得甲病发作。"),
    ("使", "丙素不足使甲病发作。"),
    ("让", "丙素不足让甲病发作。"),
    ("后", "装置加热后恢复原状。"),
    ("时", "细胞缩短到临界长度时停止分裂。"),
    ("公式噪声", "公式 E=mc^2 导致能量释放。"),
    ("多因果一句", "丙素不足导致甲病发作，丁素不足导致乙病发作。"),
]
for tag, s in cc:
    show(tag, [(c["cue"], c["cause"], c["effect"]) for c in mb.extract_causes(s, "")])

print("\n===== C. 合成库：比较 / 否定因果链 / 年份选择 / 多实体比较 =====")
with tempfile.TemporaryDirectory() as td:
    con = mb.init_db(pathlib.Path(td) / "s.sqlite3")
    feed_txt = (
        "甲城：虚构城市，面积1200平方公里，平均海拔80米。\n"
        "乙城：虚构城市，面积3500平方公里，平均海拔450米。\n"
        "丙城：虚构城市，面积9000平方公里，平均海拔1200米。\n"
        "甲器：虚构仪器，1998年首次发现，2020年量产。\n"
        "乙器：虚构仪器，2001年首次发现，2015年量产。\n"
        "冷湖：虚构湖泊，冬季平均气温-30℃。\n"
        "暖湖：虚构湖泊，冬季平均气温-10℃。\n"
        "透甲：虚构镜片，透光率30%-50%。\n"
        "透乙：虚构镜片，透光率80%。\n"
        "丙素：虚构激素。特征是丙素不会导致甲病。\n"
        "甲病：虚构疾病。特征是甲病发作表现为发热。\n"
        "丁炉：虚构装置。特征是1998年首次发现，2010年量产。\n"
        "戊药：虚构药物。特征是戊药扩张血管使血压下降。\n"
        "己素：虚构激素。特征是己素不足会导致戊药失效。\n"
        "庚物：虚构物品，外形常被比作甲病发作时的样子。\n"
    )
    fr = mb.feed(con, feed_txt)
    show("feed", fr)
    for q in [
        "甲城、乙城和丙城哪个面积最大",
        "丙城和甲城、乙城哪个面积最大",
        "甲器和乙器哪一年首次发现",
        "丁炉和乙器哪一年首次发现",
        "冷湖和暖湖哪个温度更低",
        "透甲和透乙哪个透光率更高",
        "甲城和丁炉哪个更大",
        "甲城比乙城面积小吗",
        "甲城和乙城谁的面积小",
        "甲城和乙城哪个面积更大",
    ]:
        r = mb.ask(con, q)
        brief = {k: r.get(k) for k in ("refused", "score", "intent", "title", "reason") if k in r}
        if r.get("reply"):
            brief["reply0"] = r["reply"].splitlines()[0]
        show("Q:" + q, brief)

    print("\n-- term_relations / term_links for 丙素/甲病 --")
    for r in con.execute("select src_id,cue,cause,effect,confidence from term_relations where src_id=(select id from terms where title='丙素')"):
        show("rel(丙素)", dict(r))
    for r in con.execute("select src_id,dst_id,rel,confidence from term_links where src_id=(select id from terms where title='丙素') or dst_id=(select id from terms where title='甲病')"):
        show("link", dict(r))
    show("Q:甲病的根本原因", {k: v for k, v in mb.ask(con, "甲病的根本原因是什么").items() if k in ("refused", "score", "intent", "reply", "reason")})

    print("\n-- 比较缺属性回退 --")
    con2 = mb.init_db(pathlib.Path(td) / "s2.sqlite3")
    mb.feed(con2, "丁炉：虚构装置。特征是1998年首次发现，2010年量产。\n乙酶：虚构酶。特征是1998年首次发现。\n")
    show("Q:丁炉和乙酶哪个更大", {k: v for k, v in mb.ask(con2, "丁炉和乙酶哪个更大").items() if k in ("refused", "score", "intent", "reply", "reason")})
    con2.close()

    print("\n-- 长因果问句（显式边存在但焦点稀释）--")
    for q in ["戊药为什么会使血压下降", "戊药为什么在患者服用之后会使血压明显下降呢",
              "戊药为什么会使血压下降请详细解释一下其中的机理"]:
        r = mb.ask(con, q)
        show("Q:" + q, {k: r.get(k) for k in ("refused", "score", "intent", "reason") if k in r} | {"explicit": r.get("causal", {}).get("explicit"), "reply0": (r.get("reply") or "").splitlines()[0][:90]})
    con.close()
