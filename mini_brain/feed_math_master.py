# -*- coding: utf-8 -*-
"""把 MATH-MASTER 公式与推理全集导出文本精确解析为 MiniBrain 结构化词条并投喂。

用法：
    python feed_math_master.py [--db PATH] [--dry-run] [--file PATH]

不修改源资料，只读取并按原有字段结构入库；每个条目保留公式、适用条件与验证等级，
可溯源到原文条目编号与 id。
"""
import argparse
import importlib.util
import json
import pathlib
import re
import time

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
DEFAULT_FILE = pathlib.Path(
    r"D:\Desktop\Documents\xwechat_files\wxid_q6cqeznvvmu622_9b6a\msg\file"
    r"\2026-12\MATH-MASTER_公式与推理全集_修正版.txt"
)
DEFAULT_DB = HERE / "data" / "mini_brain.sqlite3"
SOURCE = "MATH-MASTER 公式与推理全集"

PART_RE = re.compile(r"^第([一二三四五])部分\s*(.*)$")
SUB_RE = re.compile(r"^([一二三四五六七])\.(\d+)\s*(.+)$")
ITEM_RE = re.compile(r"^\[(\d+)\]\s*(.+?)\s*[（(]([^）)]+)[）)]\s*$")
CASE_RE = re.compile(r"^【案例\s*(\d+)】\s*(.+)$")
FIELD_RE = re.compile(r"^\s{2}([^\s：:]{2,14})\s*[：:]\s*(.*)$")
BULLET_RE = re.compile(r"^\s*·\s*(.+)$")
RULE_RE = re.compile(r"^\s*(选用规则|调用示例)\s*[：:]\s*(.*)$")


def _load_mb():
    spec = importlib.util.spec_from_file_location("mini_brain", HERE / "mini_brain.py")
    mb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mb)
    return mb


def split_blocks(text):
    """按大节/小节/条目边界切块，返回 (part, sub, kind, head, lines)。"""
    blocks = []
    part = sub = part_title = ""
    cur = None

    def flush():
        nonlocal cur
        if cur is not None:
            blocks.append(cur)
            cur = None

    for raw in text.splitlines():
        s = raw.rstrip()
        if not s.strip():
            continue
        if s.startswith("=") or s.startswith("-"):
            flush()
            continue
        m = PART_RE.match(s.strip())
        if m:
            flush()
            part, part_title, sub = m.group(1), m.group(2), ""
            continue
        m = SUB_RE.match(s.strip())
        if m:
            flush()
            sub = m.group(3)
            continue
        m = ITEM_RE.match(s.strip())
        if m:
            flush()
            cur = {"part": part, "part_title": part_title, "sub": sub, "kind": "item",
                   "head": s.strip(), "num": int(m.group(1)),
                   "title": m.group(2).strip(), "id": m.group(3).strip(), "lines": []}
            continue
        m = CASE_RE.match(s.strip())
        if m:
            flush()
            cur = {"part": part, "part_title": part_title, "sub": sub, "kind": "case",
                   "head": s.strip(), "num": int(m.group(1)),
                   "title": m.group(2).strip(), "id": "", "lines": []}
            continue
        if cur is not None:
            if s.startswith("命令：") or s.startswith("重新导出") or s.startswith("或使用独立"):
                continue
            cur["lines"].append(s)
    flush()
    return blocks


def parse_fields(lines):
    """把块内行解析为 {字段: 字符串}，多行列表用 '；' 拼合。"""
    fields = {}
    last = None
    for s in lines:
        b = BULLET_RE.match(s)
        if b:
            if last:
                fields[last] = (fields[last] + "；" + b.group(1).strip()) if fields[last] else b.group(1).strip()
            continue
        r = RULE_RE.match(s)
        if r:
            k, v = r.group(1), r.group(2).strip()
            fields[k] = (fields[k] + "；" + v) if fields.get(k) else v
            last = k
            continue
        f = FIELD_RE.match(s)
        if f:
            k, v = f.group(1).strip(), f.group(2).strip()
            fields[k] = (fields[k] + "；" + v) if fields.get(k) else v
            last = k
            continue
        # 机器符号核验的缩进明细（left/right/value/核验详情等）
        if last and re.match(r"^\s{4}[A-Za-z_一-鿿]+[:：]", s):
            kv = s.strip()
            fields[last] = (fields[last] + "；" + kv) if fields.get(last) else kv
    return {k: v.strip("； ") for k, v in fields.items() if v.strip("； ")}


def pick(d, *keys):
    for k in keys:
        if d.get(k):
            return d[k].strip()
    return ""


def make_term(block):
    f = parse_fields(block["lines"])
    part, sub = block["part"], block["sub"]
    section = block.get("part_title") or ""
    title = block["title"].strip()
    ident = block["id"]
    tags = pick(f, "标签")
    domain = pick(f, "领域")

    if "公式库" in section and block["kind"] == "item":
        # 第一部分：公式库
        formula = pick(f, "公式")
        rng = pick(f, "变量与取值范围")
        cond = pick(f, "适用条件")
        verify = pick(f, "验证结果")
        status = pick(f, "状态")
        machine = pick(f, "机器符号核验")
        definition = "公式：" + formula
        if rng:
            definition += "。变量与取值范围：" + rng
        if cond and cond != "无":
            definition += "。适用条件：" + cond
        if verify:
            definition += "。验证结果：" + verify
        if status:
            definition += "。状态：" + status
        if "通过" in machine:
            definition += "。机器符号核验：" + machine
        features = "；".join(x for x in (cond, verify, machine[:120] if machine else "", tags) if x and x != "无")
        kw = ",".join(x for x in (ident, domain, tags.replace("；", ",")) if x)
        aliases = ident
        dom = "公式库/" + (domain or "未分类")
        return {"title": title, "domain": dom, "keywords": kw, "aliases": aliases,
                "definition": definition, "features": features, "source": SOURCE}

    if "推理" in section and block["kind"] == "item":
        # 第二部分：推理任务规则
        rule = pick(f, "选用规则")
        ex = pick(f, "调用示例")
        definition = "推理规则：" + rule
        if ex:
            definition += "。调用示例：" + ex
        kw = ",".join(x for x in (title, block["head"] and sub, domain) if x)
        aliases = title
        return {"title": "推理规则：" + title, "domain": "推理规则",
                "keywords": kw, "aliases": aliases,
                "definition": definition, "features": rule, "source": SOURCE}

    if "推理" in section and block["kind"] == "case":
        # 第二部分：分步推理实测案例
        task = pick(f, "任务类型")
        question = pick(f, "题目")
        steps = pick(f, "分步过程")
        result = pick(f, "结果")
        verify = pick(f, "验证结果")
        level = pick(f, "验证等级")
        limit = pick(f, "适用限制")
        definition = "题目：" + question
        if result:
            definition += "。结果：" + result
        if steps:
            definition += "。分步过程：" + steps
        if verify:
            definition += "。验证结果：" + verify
        if level:
            definition += "。验证等级：" + level
        features = "；".join(x for x in (limit, verify, task, level) if x)
        kw = ",".join(x for x in (task, question[:40], "案例%d" % block["num"]) if x)
        aliases = "案例%d" % block["num"]
        return {"title": "实测案例%d：%s" % (block["num"], task or title),
                "domain": "实测案例", "keywords": kw, "aliases": aliases,
                "definition": definition, "features": features, "source": SOURCE}

    if "知识库" in section and block["kind"] == "item":
        # 第三部分：数学知识库
        defi = pick(f, "数学定义")
        formulas = pick(f, "相关公式")
        cond = pick(f, "适用条件")
        methods = pick(f, "方法")
        note = pick(f, "备注")
        verify = pick(f, "验证结果")
        status = pick(f, "状态")
        definition = "数学定义：" + defi
        if formulas:
            definition += "。相关公式：" + formulas
        if methods:
            definition += "。方法：" + methods
        if note:
            definition += "。备注：" + note
        if verify:
            definition += "。验证结果：" + verify
        if status:
            definition += "。状态：" + status
        features = "；".join(x for x in (cond, verify, tags, note) if x)
        kw = ",".join(x for x in (ident, domain, tags.replace("；", ",")) if x)
        return {"title": title, "domain": "知识库/" + (domain or "未分类"),
                "keywords": kw, "aliases": ident,
                "definition": definition, "features": features, "source": SOURCE}

    if "难题档案" in section and block["kind"] == "item":
        # 第四部分：独立难题档案
        status = pick(f, "当前研究状态")
        bg = pick(f, "问题背景")
        defi = pick(f, "数学定义")
        formulas = pick(f, "相关公式")
        idea = pick(f, "解题思路")
        proof = pick(f, "证明过程")
        verify = pick(f, "验证结果")
        rec = pick(f, "研究状态记录")
        definition = "当前研究状态：" + status
        if bg:
            definition += "。问题背景：" + bg
        if defi:
            definition += "。数学定义：" + defi
        if formulas:
            definition += "。相关公式：" + formulas
        if idea:
            definition += "。解题思路：" + idea
        if proof:
            definition += "。证明过程：" + proof[:400]
        if verify:
            definition += "。验证结果：" + verify
        features = "；".join(x for x in (status, rec, verify, domain) if x)
        kw = ",".join(x for x in (ident, domain, "开放问题") if x)
        return {"title": title, "domain": "难题档案", "keywords": kw, "aliases": ident,
                "definition": definition, "features": features, "source": SOURCE}
    return None


def load_terms(path):
    text = path.read_text(encoding="utf-8-sig", errors="ignore")
    blocks = split_blocks(text)
    terms, skipped = [], []
    for b in blocks:
        t = make_term(b)
        if t is None:
            skipped.append(b["head"])
            continue
        if not t["definition"] or len(t["definition"]) < 8:
            skipped.append(b["head"] + " [概览行/无正文，已忽略]")
            continue
        terms.append(t)
    # 同名条目（公式库与知识库交叉收录）合并，避免 UNIQUE 覆盖导致信息丢失
    merged = {}
    for t in terms:
        k = t["title"]
        if k not in merged:
            merged[k] = dict(t)
            continue
        o = merged[k]
        o["definition"] += " ｜ " + t["definition"]
        o["features"] = "；".join(x for x in (o["features"], t["features"]) if x)
        o["keywords"] = ",".join(dict.fromkeys(
            [x for x in (o["keywords"] + "," + t["keywords"]).split(",") if x]))
        o["aliases"] = ",".join(dict.fromkeys(
            [x for x in (o["aliases"] + "," + t["aliases"]).split(",") if x]))
        o["domain"] = "公式与知识库/" + (t["domain"].split("/", 1)[-1] if "/" in t["domain"] else t["domain"])
    return list(merged.values()), skipped


PROBES = [
    "一元二次方程求根公式是什么",
    "贝叶斯公式的适用条件是什么",
    "奇异值分解是什么",
    "黎曼猜想解决了吗",
    "P与NP问题的当前研究状态",
    "哥德巴赫猜想是什么",
    "f-prob-bayes 是什么",
    "重要极限 sin x / x 怎么证",
    "推理规则：equation 怎么执行",
    "实测案例1 的结果是什么",
    "函数的导数是什么",
    "费马小定理是什么",
    "拉格朗日中值定理公式",
    "控制收敛定理的适用条件",
    "不存在的概念 xyz123 是什么",
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", type=pathlib.Path, default=DEFAULT_FILE)
    ap.add_argument("--db", type=pathlib.Path, default=DEFAULT_DB)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    mb = _load_mb()
    terms, skipped = load_terms(a.file)
    print("解析到词条 %d 条，跳过 %d 块" % (len(terms), len(skipped)))
    if skipped:
        for s in skipped[:6]:
            print("  跳过:", s[:100])

    titles = [t["title"] for t in terms]
    dups = sorted({x for x in titles if titles.count(x) > 1})
    if dups:
        print("警告：标题重复", dups[:10])

    if a.dry_run:
        for i, t in enumerate(terms[:6], 1):
            print("\n[%d] %s | %s | kw=%s | alias=%s" % (i, t["title"], t["domain"], t["keywords"], t["aliases"]))
            print("    ", t["definition"][:180])
        return

    con = mb.init_db(a.db)
    before = con.execute("SELECT count(*) FROM terms").fetchone()[0]
    t0 = time.perf_counter()
    res = mb.feed(con, json.dumps(terms, ensure_ascii=False), source=SOURCE)
    dt = (time.perf_counter() - t0) * 1000
    after = con.execute("SELECT count(*) FROM terms").fetchone()[0]
    idx = con.execute("SELECT sum(length(block)) FROM terms_fts_data").fetchone()[0]
    print("导入: 新增 %d 条，总词条 %d -> %d，耗时 %.2f ms，FTS 索引 %d B" %
          (res["added"], before, after, dt, idx or 0))
    print("\n=== 真实问题验证 ===")
    hit = refuse = 0
    for q in PROBES:
        r = mb.ask(con, q)
        if r["refused"]:
            refuse += 1
            tag = "拒答"
        else:
            hit += 1
            tag = "命中 " + r["title"]
        print("  %-34s -> %-34s score=%.3f %s" % (q, tag, r["score"], r.get("evidence", {}).get("matched_by", [])))
    print("命中 %d/%d，拒答 %d" % (hit, hit + refuse, refuse))
    con.close()


if __name__ == "__main__":
    main()
