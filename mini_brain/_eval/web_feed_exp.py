# -*- coding: utf-8 -*-
"""联网搜索 -> 结构化投喂 -> 回归测试 受控实验驱动（只在 _eval/web.sqlite3 上操作）"""
import json
import pathlib
import shutil
import sqlite3
import sys
import time

BASE = pathlib.Path(__file__).resolve().parent.parent  # mini_brain/
sys.path.insert(0, str(BASE))
import mini_brain  # noqa: E402

EVAL = BASE / "_eval"
MAIN_DB = BASE / "data" / "mini_brain.sqlite3"
WORK_DB = EVAL / "web.sqlite3"
OUT_JSON = EVAL / "web_results.json"

# 12 条结构化词条：每条定义句均来自本次 WebSearch 实际返回结果
ENTRIES = [
    {
        "title": "祝融号火星车",
        "domain": "联网科普/航天工程",
        "keywords": "天问一号,火星车,火星巡视器,乌托邦平原",
        "aliases": "祝融,祝融号,Zhu Rong",
        "definition": "祝融号是中国天问一号任务的火星车，由中国航天科技集团有限公司研制，配置导航地形相机、多光谱相机、次表层探测雷达等6台科学载荷，按任务要求拥有90个火星日的设计寿命。",
        "features": "采用主动悬架六轮驱动，2021年5月22日驶离着陆平台开始巡视探测，由环绕器中继通信。",
        "source": "联网搜索:www.spacechina.com",
        "_url": "https://www.spacechina.com/n25/n2014789/n2414549/c3220257/content.html",
        "_source_title": "“祝融号”火星车成功驶上火星表面",
    },
    {
        "title": "奋斗者号",
        "domain": "联网科普/深海探测",
        "keywords": "全海深载人潜水器,万米载人潜水器,马里亚纳海沟,载人深潜",
        "aliases": "奋斗者,奋斗者号",
        "definition": "“奋斗者”号是中国第一艘万米级全海深载人潜水器，可搭载三人潜入万米海底开展科学考察，2020年11月10日在马里亚纳海沟坐底10909米，创造中国载人深潜纪录。",
        "features": "采用自主研发Ti62A钛合金载人舱，部件国产化率超过96.5%，能同时携带3人多次往返全海深作业。",
        "source": "联网搜索:www.xinhuanet.com",
        "_url": "https://www.xinhuanet.com/politics/2020-11/28/c_1126798286.htm",
        "_source_title": "海底1万米,你好!——“奋斗者”号标注中国载人深潜新坐标",
    },
    {
        "title": "九章四号",
        "domain": "联网科普/量子计算",
        "keywords": "光量子计算原型机,高斯玻色取样,量子优越性,光子",
        "aliases": "九章,九章四号量子计算原型机,九章4号",
        "definition": "“九章四号”是中国科学技术大学潘建伟、陆朝阳等团队研制的光量子计算原型机，首次操纵和探测高达3050个光子的量子态，求解高斯玻色取样问题比当时全球最快的超级计算机快10的54次方倍。",
        "features": "1024个量子压缩态输入、8176模式可编程线路，2026年5月13日宣布，成果发表于《自然》。",
        "source": "联网搜索:www.cas.cn",
        "_url": "https://www.cas.cn/cm/202605/t20260514_5109615.shtml",
        "_source_title": "【新华社】中国科学家成功研制“九章四号”量子计算原型机",
    },
    {
        "title": "中国天眼FAST",
        "domain": "联网科普/天文装置",
        "keywords": "射电望远镜,脉冲星,中性氢,喀斯特洼地,单口径",
        "aliases": "FAST,500米口径球面射电望远镜,五百米口径球面射电望远镜",
        "definition": "500米口径球面射电望远镜（Five-hundred-meter Aperture Spherical radio Telescope，FAST），被誉为“中国天眼”，是具有我国自主知识产权、世界最大单口径、最灵敏的射电望远镜。",
        "features": "坐落于贵州平塘喀斯特洼地，接收面积相当于约30个标准足球场，2016年落成，可用于观测脉冲星、中性氢与快速射电暴。",
        "source": "联网搜索:nao.cas.cn",
        "_url": "https://nao.cas.cn/fast/jdjs/",
        "_source_title": "基本情况（500米口径球面射电望远镜 FAST）",
    },
    {
        "title": "墨子号量子科学实验卫星",
        "domain": "联网科普/空间科学",
        "keywords": "量子通信,量子密钥分发,量子纠缠分发,量子隐形传态",
        "aliases": "墨子号,量子科学实验卫星,量子卫星",
        "definition": "“墨子号”是世界首颗量子科学实验卫星，由中国完全自主研制，2016年8月16日在酒泉卫星发射中心发射，主要科学目标是进行星地高速量子密钥分发、空间尺度量子纠缠分发和地星量子隐形传态实验。",
        "features": "运行在约500公里极地轨道，2017年提前完成全部三大既定科学目标。",
        "source": "联网搜索:www.cnsa.gov.cn",
        "_url": "https://www.cnsa.gov.cn/n6758823/n6758838/c6770134/content.html",
        "_source_title": "我国成功发射世界首颗量子卫星",
    },
    {
        "title": "嫦娥五号",
        "domain": "联网科普/月球探测",
        "keywords": "月球采样返回,月壤,探月工程,月面起飞,月球轨道交会对接",
        "aliases": "嫦娥5号,CE-5",
        "definition": "嫦娥五号是中国首个实施无人月面取样返回的月球探测器，为中国探月工程“绕、落、回”三步走的收官之战，由轨道器、返回器、着陆器、上升器四部分组成，2020年12月17日携带1731克月球样品返回地球。",
        "features": "实现中国首次月面自动采样、月面起飞上升、月球轨道无人交会对接和半弹道跳跃式再入返回。",
        "source": "联网搜索:www.cnsa.gov.cn",
        "_url": "https://www.cnsa.gov.cn/n6758823/n6758844/n6760243/n6760248/c6810588/content.html",
        "_source_title": "嫦娥五号任务专题报道",
    },
    {
        "title": "北斗三号全球卫星导航系统",
        "domain": "联网科普/卫星导航",
        "keywords": "卫星导航,短报文通信,星间链路,定位导航授时,全球组网",
        "aliases": "北斗三号,北斗系统,北斗导航",
        "definition": "北斗三号全球卫星导航系统于2020年7月31日正式开通，是联合国认可的四大全球卫星导航系统之一，具备导航定位和通信数传两大功能，可提供定位导航授时、全球短报文通信、国际搜救等7类服务。",
        "features": "全球范围定位精度优于10米、授时精度优于20纳秒、服务可用性优于99%，区域短报文单次最大14000比特。",
        "source": "联网搜索:www.beidou.gov.cn",
        "_url": "http://www.beidou.gov.cn/zt/xwfbh/jjcktqkxwfbh/",
        "_source_title": "北斗三号全球卫星导航系统建成开通新闻发布会",
    },
    {
        "title": "C919大型客机",
        "domain": "联网科普/航空装备",
        "keywords": "国产大飞机,喷气式干线客机,中国商飞,适航标准",
        "aliases": "C919,C919客机,国产大飞机",
        "definition": "C919大型客机是我国首款按照国际通行适航标准自行研制、具有自主知识产权的喷气式干线客机，基本型座级158-192座，航程4075-5555公里，2023年5月28日圆满完成首次商业飞行。",
        "features": "2015年11月2日总装下线，2017年5月5日首飞，2022年9月29日获中国民航局型号合格证。",
        "source": "联网搜索:www.comac.cc",
        "_url": "http://m.comac.cc/?main/wzq/",
        "_source_title": "中国商飞公司门户网站（产品与服务）",
    },
    {
        "title": "华龙一号",
        "domain": "联网科普/核电技术",
        "keywords": "三代核电,压水堆,177堆芯,能动与非能动,核电技术",
        "aliases": "华龙一号核电技术",
        "definition": "“华龙一号”是中国核工业集团自主研发的三代压水堆核电技术，具有完全自主知识产权，采用“177堆芯”和“能动+非能动”双重安全系统，满足国际最高安全标准。",
        "features": "额定功率超过1100MWe，设计寿命60年，采用单堆布置与双层安全壳，全球首堆福清核电5号机组2021年1月30日商运。",
        "source": "联网搜索:www.cnnc.com.cn",
        "_url": "https://www.cnnc.com.cn/cnnc/xwzx65/mtjj91/d0106617db1941d6a6b32c2c1e1ec060/index.html",
        "_source_title": "《人民日报海外版》：自主核电点亮千家万户",
    },
    {
        "title": "青蒿素",
        "domain": "联网科普/药物化学",
        "keywords": "抗疟药,黄花蒿,过氧基团,倍半萜内酯,屠呦呦,疟疾",
        "aliases": "Artemisinin",
        "definition": "青蒿素是从复合花序植物黄花蒿茎叶中提取的、含有过氧基团的倍半萜内酯药物，由中国药学家屠呦呦在1971年发现，是治疗疟疾的高效、速效、低毒特效药。",
        "features": "分子式C15H22O5，对脑型疟疾和抗氯喹疟疾有效，青蒿素联合疗法被世界卫生组织推荐为抗疟标准疗法。",
        "source": "联网搜索:www.kepuchina.cn",
        "_url": "https://www.kepuchina.cn/article/articleinfo?business_type=100&classify=0&ar_id=294582",
        "_source_title": "[科普中国]-青蒿素",
    },
    {
        "title": "蛟龙号载人潜水器",
        "domain": "联网科普/深海探测",
        "keywords": "载人深潜,7000米级,作业型载人潜水器,国家深海基地",
        "aliases": "蛟龙号,蛟龙",
        "definition": "“蛟龙”号载人潜水器是一艘由中国自行设计、自主集成研制的7000米级作业型载人潜水器，2012年6月在马里亚纳海沟创下7062米同类型载人潜水器最大潜深纪录，工作范围可覆盖全球99.8%的海洋区域。",
        "features": "2002年被列为863计划重大专项，最大工作设计深度7000米，定点悬停作业为其优势。",
        "source": "联网搜索:www.xinhuanet.com",
        "_url": "https://www.xinhuanet.com/politics/2018-01/28/c_1122327673.htm",
        "_source_title": "“蛟龙”从这里出发——国家深海基地“探密”",
    },
    {
        "title": "悟空号暗物质粒子探测卫星",
        "domain": "联网科普/空间科学",
        "keywords": "暗物质间接探测,宇宙线,伽马射线,高能电子,DAMPE",
        "aliases": "悟空号,暗物质粒子探测卫星,DAMPE",
        "definition": "暗物质粒子探测卫星“悟空”号（DAMPE）是我国首颗空间天文卫星，2015年12月17日在酒泉卫星发射中心发射，通过在空间观测高能电子（包括正电子）和伽马射线能谱来寻找暗物质粒子存在的证据。",
        "features": "观测能段覆盖0.5GeV-10TeV，能量分辨优于1.5%，由塑闪阵列、硅径迹、BGO量能器与中子探测器组成。",
        "source": "联网搜索:www.nssdc.ac.cn",
        "_url": "https://www.nssdc.ac.cn/mobile/nssdc_zh/html/task/wukong.html",
        "_source_title": "暗物质粒子探测卫星——“悟空”",
    },
]

TITLES = [e["title"] for e in ENTRIES]

# A. 新增概念口语化提问：每词 3 种问法
NEW_QUERIES = []
for t in TITLES:
    NEW_QUERIES.extend([f"{t}是什么", f"介绍一下{t}", f"{t}的定义"])

# B. 别名 / 倒装 / 大小写 / 全角 / 长问句变体
VARIANT_QUERIES = [
    ("FAST是什么", "中国天眼FAST", "英文缩写别名"),
    ("fast 望远镜是啥意思", "中国天眼FAST", "小写+口语"),
    ("５００米口径球面射电望远镜是什么", "中国天眼FAST", "全角+别名"),
    ("请告诉我被称为中国天眼的射电望远镜的定义", "中国天眼FAST", "特征描述长问句"),
    ("DAMPE是什么", "悟空号暗物质粒子探测卫星", "英文缩写别名"),
    ("dampe卫星是啥", "悟空号暗物质粒子探测卫星", "小写+后缀"),
    ("卫星探测粒子暗物质悟空号是什么", "悟空号暗物质粒子探测卫星", "倒装语序"),
    ("c919 大飞机是什么", "C919大型客机", "小写+空格+俗称"),
    ("Ｃ９１９的定义", "C919大型客机", "全角 NFKC"),
    ("九章是什么", "九章四号", "简称别名"),
    ("九章4号量子计算原型机的定义是什么", "九章四号", "别名变体"),
    ("请问屠呦呦发现的那种抗疟药物是什么", "青蒿素", "特征描述长问句"),
    ("artemisinin是什么", "青蒿素", "英文别名大小写"),
    ("蛟龙号载人潜水器最大下潜深度是多少米", "蛟龙号载人潜水器", "事实型长问句"),
    ("2020年下潜到10909米的载人潜水器是什么", "奋斗者号", "数值事实型长问句"),
    ("墨子号量子科学实验卫星主要做什么实验", "墨子号量子科学实验卫星", "功能型长问句"),
    ("北斗三号系统什么时候正式开通", "北斗三号全球卫星导航系统", "年份事实型长问句"),
    ("天问一号搭载的火星车叫什么名字", "祝融号火星车", "关系型长问句"),
    ("嫦娥五号带回多少克月球样品", "嫦娥五号", "数值事实型长问句"),
    ("华龙一号采用什么堆芯方案", "华龙一号", "特征事实型长问句"),
]

# C. 旧知识回归（主库已有代表词条，>=15）
REGRESSION_QUERIES = [
    "黎曼猜想是什么",
    "贝叶斯公式是什么",
    "一元二次方程求根公式是什么",
    "中心极限定理是什么",
    "大数定律是什么",
    "曲率引擎是什么",
    "反脆弱是什么意思",
    "齐奥尔科夫斯基火箭方程是什么",
    "洛伦兹混沌系统是什么",
    "FTS5是什么",
    "HMAC是什么",
    "星弦引擎是什么",
    "雾铃草是啥意思",
    "量子石榴石谐振腔是什么",
    "本地服务无鉴权是什么",
    "Z-Hive能力原语表是什么",
    "月亮是什么",
    "太阳是什么",
]

# D. 拒答护栏（明显不存在的概念，含数字/英文缩写/年份/伪机构名）
REFUSAL_QUERIES = [
    "不存在的概念 xyz123 是什么",
    "量子蓝牙石榴 9981",
    "天眼三号量子石榴是什么",
    "嫦娥十九号月球矿石压缩机是什么",
    "FAST-9981 射电微波炉是什么",
    "祝融二号金星车 2027 是什么",
    "华龙九号核聚变发动机 996 是什么",
    "青蒿素纳米量子陀螺 404 是什么",
    "DAMPE-9527 暗物质咖啡机是什么",
    "C9190 太空客机 2088 是什么",
    "黑巧克力是谁发明的",
    "鑫",
]

# E. 歧义/污染探针（搜索到的真实同名或易混对象，非投喂目标）
AMBIGUITY_QUERIES = [
    "九章算术是什么",
    "天眼查是什么",
    "嫦娥一号是什么",
    "北斗二号是什么",
    "蛟龙一号是什么",
    "奋斗者号载人潜水器坐底深度是多少米",
    "九章四号操纵了多少个光子",
    "C919的航程是多少公里",
    "青蒿素的分子式是什么",
]


def db_stats(path):
    con = sqlite3.connect(str(path))
    n = con.execute("SELECT count(*) FROM terms").fetchone()[0]
    fts_data = con.execute("SELECT coalesce(sum(length(block)),0) FROM terms_fts_data").fetchone()[0]
    fts_idx = con.execute("SELECT coalesce(sum(length(term)),0) FROM terms_fts_idx").fetchone()[0]
    fts_rows = con.execute("SELECT count(*) FROM terms_fts_content").fetchone()[0]
    src_break = con.execute("SELECT source, count(*) FROM terms GROUP BY source ORDER BY count(*) DESC").fetchall()
    con.close()
    return {
        "terms": n,
        "db_bytes": path.stat().st_size,
        "fts_data_bytes": fts_data,
        "fts_idx_term_bytes": fts_idx,
        "fts_content_rows": fts_rows,
        "source_counts": src_break,
    }


def run_queries(con, queries):
    out = []
    for q in queries:
        r = mini_brain.ask(con, q)
        rec = {"q": q, "ok": r["ok"], "refused": r["refused"],
               "score": r["score"], "elapsed_ms": r["elapsed_ms"]}
        if not r["refused"]:
            rec["title"] = r["title"]
            rec["matched_by"] = r["evidence"]["matched_by"]
            rec["source"] = r["evidence"]["source"]
            rec["fts_candidates"] = r["evidence"]["fts_candidates"]
            rec["alternatives"] = r["alternatives"]
            rec["reply"] = r["reply"]
        out.append(rec)
    return out


def main():
    # 1. 建立投喂前基线副本（绝不触碰主库）
    if WORK_DB.exists():
        WORK_DB.unlink()
    shutil.copy2(MAIN_DB, WORK_DB)
    base_stats = db_stats(WORK_DB)
    con = mini_brain.init_db(WORK_DB)

    all_q = (NEW_QUERIES + [x[0] for x in VARIANT_QUERIES] + REGRESSION_QUERIES +
             REFUSAL_QUERIES + AMBIGUITY_QUERIES)
    before = run_queries(con, all_q)

    # 2. 结构化投喂（逐条调用 feed，使每条 source 写入真实来源标记）
    payload = json.dumps(ENTRIES, ensure_ascii=False)
    parsed = mini_brain.parse_feed(payload)
    feed_details = []
    t0 = time.perf_counter()
    total_added = 0
    for it in parsed:
        src = next(e["source"] for e in ENTRIES if e["title"] == it["title"])
        fs = time.perf_counter()
        res = mini_brain.feed(con, json.dumps([it], ensure_ascii=False), source=src)
        feed_details.append({"title": it["title"], "source": src,
                             "added": res["added"], "total": res["total"],
                             "elapsed_ms": round((time.perf_counter() - fs) * 1000, 2)})
        total_added += res["added"]
    feed_elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    after_stats = db_stats(WORK_DB)

    # 3. 投喂后全量测试
    after = run_queries(con, all_q)

    # 4. 幂等性：重复投喂同一批 JSON
    t0 = time.perf_counter()
    idem_results = []
    for it in parsed:
        src = next(e["source"] for e in ENTRIES if e["title"] == it["title"])
        idem_results.append(mini_brain.feed(con, json.dumps([it], ensure_ascii=False), source=src))
    idem_elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    idem_stats = db_stats(WORK_DB)
    con.close()

    result = {
        "entries": ENTRIES,
        "query_sets": {
            "new": NEW_QUERIES,
            "variant": VARIANT_QUERIES,
            "regression": REGRESSION_QUERIES,
            "refusal": REFUSAL_QUERIES,
            "ambiguity": AMBIGUITY_QUERIES,
        },
        "before_stats": base_stats,
        "after_stats": after_stats,
        "idem_stats": idem_stats,
        "feed": {"parsed": len(parsed), "added": total_added,
                 "elapsed_ms": feed_elapsed_ms, "details": feed_details},
        "idempotency": {"added": sum(x["added"] for x in idem_results),
                        "total": idem_results[-1]["total"] if idem_results else 0,
                        "elapsed_ms": idem_elapsed_ms},
        "before": before,
        "after": after,
    }
    OUT_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print("DONE", OUT_JSON)
    print("before", base_stats["terms"], "after", after_stats["terms"],
          "feed_added", total_added, "feed_ms", feed_elapsed_ms,
          "idem_added", result["idempotency"]["added"])


if __name__ == "__main__":
    main()
