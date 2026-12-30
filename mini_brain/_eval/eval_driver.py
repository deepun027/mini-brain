"""MiniBrain 独立实测驱动脚本（只访问 127.0.0.1:5397 与 _eval 目录）。"""
import json, os, pathlib, sqlite3, sys, time, urllib.request, urllib.error

BASE = pathlib.Path(__file__).resolve().parent
DB = BASE / "eval.sqlite3"
TOKEN = (BASE / "token.txt").read_text(encoding="utf-8").strip()
URL = "http://127.0.0.1:5397"

def req(path, body=None, token=TOKEN):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Token"] = token
    r = urllib.request.Request(URL + path, data=data, headers=headers,
                               method="GET" if body is None else "POST")
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            code = resp.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8"); code = e.code
    return code, raw, round((time.perf_counter() - t0) * 1000, 2)

def dbstat():
    con = sqlite3.connect(str(DB))
    out = {
        "db_bytes": DB.stat().st_size if DB.exists() else 0,
        "terms": con.execute("SELECT count(*) FROM terms").fetchone()[0],
        "terms_fts": con.execute("SELECT count(*) FROM terms_fts").fetchone()[0],
        "fts_index_bytes": con.execute("SELECT sum(length(block)) FROM terms_fts_data").fetchone()[0] or 0,
    }
    con.close()
    return out

FEED = json.dumps([
 {"title":"霜铃陀螺","domain":"虚构装置","keywords":"SL-9,霜铃,悬摆",
  "definition":"一种虚构的悬浮校准装置，通过冷光环抵消重力矩。",
  "features":"特征是三枚霜铃片反向旋转，只在低照度室内保持稳定。"},
 {"title":"银脉晶蕨","domain":"虚构植物","keywords":"YM-4,银脉,夜蕨",
  "definition":"一种虚构的蕨类植物，叶脉在夜间析出银白结晶。",
  "features":"特征是遇潮气自动卷叶，孢子沿叶脉成串排列。"},
 {"title":"恒潮定律","domain":"虚构定律","keywords":"HC-2,恒潮,周期律",
  "definition":"一种虚构的潮汐定律，封闭海湾的水位振幅每七个周期回补一次。",
  "features":"特征是只适用于月面引力微扰场景，不可逆分量恒定为零。"},
 {"title":"玄玻陶晶","domain":"虚构材料","keywords":"XB-31,玄玻,陶晶",
  "definition":"一种虚构的复合陶瓷材料，在暗处呈半透明玄色并传导微弱电流。",
  "features":"特征是升温至四百度时自修复微裂纹，代号 XB-31。"},
 {"title":"折镜搜索","domain":"虚构算法","keywords":"ZJ-6,折镜,分束",
  "definition":"一种虚构的检索算法，把候选空间按镜面折角递归对折以缩小范围。",
  "features":"特征是每层只对偶数分支做代价评估，由栖云计算组提出。"},
 {"title":"盐汐水母","domain":"虚构生物","keywords":"YX-8,盐汐,浮伞",
  "definition":"一种虚构的深海生物，伞体表面析出盐晶以维持浮力平衡。",
  "features":"特征是随盐度变化改变伞缘脉冲频率，不具刺细胞。"},
], ensure_ascii=False)

MATRIX = [
 ("标准1","霜铃陀螺是什么",True),
 ("标准2","银脉晶蕨是什么",True),
 ("标准3","恒潮定律是什么",True),
 ("标准4","玄玻陶晶是什么",True),
 ("标准5","折镜搜索是什么",True),
 ("标准6","盐汐水母是什么",True),
 ("口语1","霜铃陀螺是啥意思",True),
 ("口语2","银脉晶蕨的定义是什么",True),
 ("口语3","玄玻陶晶是什么概念",True),
 ("2字词1","霜铃",True),
 ("2字词2","玄玻",True),
 ("同音1","恒潮定率的定义是什么",True),
 ("同音2","银脉精蕨是什么",True),
 ("同音3","岩汐水母是什么",True),
 ("倒装1","陀螺霜铃",True),
 ("倒装2","定律恒潮",True),
 ("跨标点","恒潮定律，其特征是什么？",True),
 ("特征反查","哪种虚构植物叶脉在夜间析出银白结晶",True),
 ("代号反查","代号 XB-31 的材料是什么",True),
 ("来源反查","由栖云计算组提出的虚构检索算法叫什么",True),
 ("长特征反查","一种虚构的深海生物，伞体表面析出盐晶以维持浮力平衡，它叫什么",True),
 ("标点+代号","霜铃陀螺，代号 SL-9，它的特征是什么？",True),
 ("未知1","量子石榴石谐振腔是什么",False),
 ("未知2","黑巧克力是谁发明的",False),
 ("未知3","泽塔脉冲共鸣律是什么",False),
]

def ask(q):
    code, raw, ms = req("/api/ask", {"text": q})
    d = json.loads(raw)
    return {"query":q,"refused":d.get("refused"),"score":d.get("score"),
            "title":d.get("title"),"fts_candidates":(d.get("evidence") or {}).get("fts_candidates",0),
            "elapsed_ms":d.get("elapsed_ms"),"http":code,"raw":d}

def phase1():
    print("=== [2] 服务启动与鉴权 ===")
    code, raw, _ = req("/api/status", token="")
    print("no-token GET /api/status:", code, raw)
    code, raw, _ = req("/api/status")
    print("token GET /api/status:", code, raw)
    code, raw, _ = req("/", token="")
    print("GET / :", code, "len=", len(raw), "有标题=", "MiniBrain · 最小可行知识问答原型" in raw, "含token=", TOKEN in raw)
    print("=== [3] 空库基线 ===")
    print("stat before:", json.dumps(dbstat(), ensure_ascii=False))
    for q in ["霜铃陀螺是什么","量子石榴石谐振腔是什么"]:
        print(q, "->", json.dumps(ask(q), ensure_ascii=False))
    print("=== [4] 训练=知识导入 ===")
    t0 = time.perf_counter()
    code, raw, http_ms = req("/api/feed", {"text": FEED})
    wall = round((time.perf_counter()-t0)*1000, 2)
    print("POST /api/feed ->", code, raw, "wall_ms=", wall, "http_ms=", http_ms)
    print("stat after:", json.dumps(dbstat(), ensure_ascii=False))
    print("=== [5] 导入后问答矩阵 ===")
    rows=[]
    for cat,q,should in MATRIX:
        r=ask(q); r["cat"]=cat; r["expect_hit"]=should; rows.append(r)
        print(json.dumps({k:v for k,v in r.items() if k!="raw"}, ensure_ascii=False))
        if cat in ("标准1","2字词1","同音1","倒装1","代号反查","未知1"):
            print("  RAW:", json.dumps(r["raw"], ensure_ascii=False))
    pos=[r for r in rows if r["expect_hit"]]; neg=[r for r in rows if not r["expect_hit"]]
    hit=sum(1 for r in pos if not r["refused"]); ref=sum(1 for r in neg if r["refused"])
    # 正确性：命中标题需与预期一致（未知仅看拒答）
    correct_title=sum(1 for r in pos if (not r["refused"]) and r["title"] and r["title"] in q or (not r["refused"] and r["cat"] in ("2字词1","2字词2","同音1","同音2","同音3","倒装1","倒装2","特征反查","来源反查","长特征反查","标点+代号","代号反查","跨标点","口语2")))
    el=[r["elapsed_ms"] for r in rows]
    print("SUMMARY matrix:", json.dumps({"total":len(rows),"positive":len(pos),"hits":hit,
        "hit_rate":"%d/%d=%.1f%%"%(hit,len(pos),100*hit/len(pos)),
        "unknown_refuse":"%d/%d"%(ref,len(neg)),"avg_ms":round(sum(el)/len(el),2),"max_ms":max(el)}, ensure_ascii=False))
    print("=== [8] 沙盒与鉴权 ===")
    sb=[("正常表达式","total = 0\nfor i in range(1, 11):\n    total += i\nprint(total)\n","total"),
        ("import拦截","import os\nos.system('echo hi')",""),
        ("大range","for i in range(999999999):\n    pass",""),
        ("while熔断","while True:\n    pass",""),
        ("死循环步数熔断","for i in range(10000):\n    for j in range(10000):\n        pass","")]
    for name,code_,expr in sb:
        c,raw,_=req("/api/sandbox", {"code":code_,"call_expr":expr})
        print(name, c, raw)
    c,raw,_=req("/api/ask", {"text":"霜铃陀螺是什么"}, token="")
    print("no-token POST /api/ask:", c, raw)

def phase2():
    print("=== [6] 召回一致性（倒排 top1 vs 全表精排 top1）===")
    sys.path.insert(0, str(BASE.parent))
    import mini_brain as mb
    con=sqlite3.connect(str(DB)); con.row_factory=sqlite3.Row
    all_rows=[dict(r) for r in con.execute("SELECT * FROM terms").fetchall()]
    mismatch=[]; missing=[]
    for cat,q,should in MATRIX:
        qn=mb.normalize(q)
        cand=mb.fts_candidates(con,qn)
        scored=[(mb.score_term(q,r,cand.get(r["id"],0.0))[0],r["title"]) for r in all_rows]
        full=[(mb.score_term(q,r,0.0)[0],r["title"]) for r in all_rows]
        full.sort(key=lambda x:-x[0]); got=max(scored,key=lambda x:x[0])
        best_title=full[0][1]
        best_id=next(r["id"] for r in all_rows if r["title"]==best_title)
        if best_id not in cand: missing.append((q,best_title,round(full[0][0],3),len(cand)))
        if got[1]!=best_title: mismatch.append((q,got[1],best_title,round(got[0],3),round(full[0][0],3)))
    print("全表词条数:",len(all_rows),"题目数:",len(MATRIX))
    print("漏召回(best不在fts候选):",json.dumps(missing,ensure_ascii=False))
    print("排序不一致(ask top1 != 全表top1):",json.dumps(mismatch,ensure_ascii=False))
    con.close()

def phase3():
    print("=== [7] 反馈闭环 ===")
    print("before:", json.dumps(dbstat(), ensure_ascii=False))
    c,raw,_=req("/api/feedback", {"query":"泽塔脉冲共鸣律",
        "definition":"一种虚构的共鸣定律，特征是脉冲在第三谐波处自锁。","auto_add":True})
    print("POST /api/feedback:", c, raw)
    print("after:", json.dumps(dbstat(), ensure_ascii=False))
    for q in ["泽塔脉冲共鸣律是什么","泽塔脉冲共鸣律"]:
        print(q,"->",json.dumps(ask(q),ensure_ascii=False))

def phase4():
    print("=== [7b] 重启后持久化 ===")
    print("stat:", json.dumps(dbstat(), ensure_ascii=False))
    print("泽塔脉冲共鸣律是什么 ->", json.dumps(ask("泽塔脉冲共鸣律是什么"), ensure_ascii=False))
    print("=== [9] 主动找茬：中文边界用例 ===")
    cases=[("同义字面不重叠(额外导入番茄后)","西红柿是什么"),
           ("单字1","蕨"),("单字2","铃"),
           ("多概念混合","霜铃陀螺和银脉晶蕨是什么关系"),
           ("超长问句>30字","请问一下那个只在低照度室内保持稳定、带有三枚霜铃片反向旋转的虚构悬浮校准装置到底叫什么名字呢"),
           ("小写代号","代号 sl-9 的材料是什么"),
           ("全角代号","代号 ｘｂ－３１ 是什么"),
           ("仅停用词1","是什么"),("仅停用词2","介绍一下"),
           ("纯标点","？？？")]
    feed="番茄：一种虚构的红色浆果，代号 FQ-1，特征是表皮有细密白点。"
    c,raw,_=req("/api/feed",{"text":feed})
    print("额外导入(仅找茬用):", c, raw)
    print("stat:", json.dumps(dbstat(), ensure_ascii=False))
    for name,q in cases:
        print(name, len(q), json.dumps(ask(q), ensure_ascii=False))

def phase5():
    print("=== [10] 规模性能（_eval/scale.sqlite3，独立临时库）===")
    sys.path.insert(0, str(BASE.parent))
    import mini_brain as mb
    p=BASE/"scale.sqlite3"
    if p.exists(): p.unlink()
    con=mb.init_db(p)
    doms=["虚构装置","虚构植物","虚构定律","虚构材料","虚构算法","虚构生物"]
    N=1200
    lines=[]
    for i in range(N):
        title="苍梧%d型%s"%(i,doms[i%6][2:])
        lines.append({"title":title,"domain":doms[i%6],"keywords":"CW-%d,苍梧%d"%(i,i),
                      "definition":"第%d号虚构词条，属于%s，编号CW-%d，用于规模检索测试。"%(i,doms[i%6],i),
                      "features":"特征是第%d组样本在第%d层呈现周期性回响。"%(i,i%37)})
    t0=time.perf_counter()
    for k in range(0,N,200):
        mb.feed(con, json.dumps(lines[k:k+200],ensure_ascii=False))
    imp=round((time.perf_counter()-t0)*1000,2)
    con.close()
    con=sqlite3.connect(str(p))
    sz=p.stat().st_size; idx=con.execute("SELECT sum(length(block)) FROM terms_fts_data").fetchone()[0] or 0
    n=con.execute("SELECT count(*) FROM terms").fetchone()[0]
    con.close()
    print("导入 %d 条耗时_ms=%s DB字节=%s terms_fts_data字节=%s"%(n,imp,sz,idx))
    qs=["苍梧%d型%s是什么"%(i*97%N,["装置","植物","定律","材料","算法","生物"][(i*97%N)%6]) for i in range(30)]
    qs+=["量子石榴石谐振腔是什么","泽塔脉冲共鸣律是什么","黑巧克力是谁发明的"]
    con=mb.init_db(p)
    es=[]; hits=0
    for q in qs:
        r=mb.ask(con,q); es.append(r["elapsed_ms"])
        if not r["refused"]: hits+=1
    con.close()
    print("问答 %d 问 命中=%d 平均_ms=%.2f 最大_ms=%.2f 最小_ms=%.2f"%(
        len(qs),hits,sum(es)/len(es),max(es),min(es)))

if __name__=="__main__":
    globals()["phase"+sys.argv[1]]()
