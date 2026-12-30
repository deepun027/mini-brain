"""把工作区已有的中文研习资料抽成结构化词条，投喂给 MiniBrain（训练=知识导入）。

用法：
  python feed_docs.py --dry-run            # 只看抽取质量，不写库
  python feed_docs.py                      # 导入默认库并执行问答验证
  python feed_docs.py --db <path>          # 导入指定库
"""

import argparse
import importlib.util
import json
import pathlib
import re
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_DB = pathlib.Path(__file__).resolve().parent / "data" / "mini_brain.sqlite3"
DOCS = [
    "z_hive_study_pack/study/topics/README.md",
    "z_hive_study_pack/study/topics/01_入口服务与胶囊.md",
    "z_hive_study_pack/study/topics/02_认知内核_D3_D5.md",
    "z_hive_study_pack/study/topics/03_语言词根与知识.md",
    "z_hive_study_pack/study/topics/04_训练语料与样本生成.md",
    "z_hive_study_pack/study/topics/05_数学公式与科学计算.md",
    "z_hive_study_pack/study/topics/06_代码与Web生成.md",
    "z_hive_study_pack/study/topics/07_3D图形与场景生成.md",
    "z_hive_study_pack/study/topics/08_感官语音与多模态.md",
    "z_hive_study_pack/study/topics/09_子脑裁剪与离线资产.md",
    "z_hive_study_pack/study/topics/10_专题08重复实现重构方案.md",
    "z_hive_study_pack/study/07_design_review.md",
    "z_hive_study_pack/study/04_api_routes.md",
    "z_hive_training_eval.md",
    "mini_brain/mini_brain_eval.md",
]

MD_MARK = re.compile(r"\*\*|__`|`|\[([^\]]+)\]\([^)]+\)|<[^>]+>")
VERB = re.compile(r"(?:是|为|指|包含|包括|暴露|提供|使用|通过|位于|由|把|将|共有|达到|支持|需要|采用|意味着|导致|对应)")
FEATURE_HINT = re.compile(r"(特征|证据|缺陷|风险|问题|不足|优先|实测|命中|拒答|分叉|迁移|保护|鉴权|沙盒)")
CODE_ID = re.compile(r"`([A-Za-z0-9_.\-]+)`")
# 泛化标题（无独立检索价值）
GENERIC = {
    "规模", "对外依赖", "模块明细", "样本", "收益", "迁移注意", "量化预期", "最高优先",
    "次高优先", "中等优先", "长期", "模块数", "端口", "被测", "隔离", "服务", "返回",
    "导入", "导入前", "接口返回", "命中率", "外联观察", "值得借鉴",
    "营销包装/短板", "仍不行", "自研最小可行架构", "运行时", "沙盒", "代码对象",
    "反汇编文件", "依赖子图", "适用范围", "目标", "结论", "限制", "包内明文外联域名",
    "Web API 路由", "web api 路", "概念", "定义", "关键词", "来源", "备注", "说明",
}
SPECIFIC = re.compile(r"(_m\d+|_z\.|/api/|\.zpak|\.py|\.md|\d+\s*(?:MB|GB|B|ms|s|条|个|份|组|处|行)|[A-Za-z_]{3,})")
KEY_TERMS = [
    "ZHSBPAK1", "HKDF", "HMAC", "marshal.loads", "hardware_fp", "max_sub_entities",
    "27.4", "27,387", "206.8", "3,109.6", "方尺", "_softmax", "validate_payload",
    "_hash_bucket", "_gelu", "_ln", "trigram", "unicode61", "bigram", "NFKC",
    "aliases", "SYNONYM_GROUPS", "单字兜底", "FTS5", "bm25", "terms_fts",
    "_LoopGuard", "audit_js_safe", "runoob.com", "5390", "5392", "75 MB", "87.9 MB",
    "_m41", "_m35", "_m64", "_m74", "_m28", "_ASTToGLSL", "subbrain_core.zpak",
]
PREDICATE = re.compile(r"(是|为|分两派|包含|导致|影响|意味着|耗时|改造|修复|命中|拒答|重复|暴露|替换|归一|兜底|实现|提供|支持|需要|位于|采用|通过|退化|不符|还原|失败|变好|成立)")
NOISE_ROW = re.compile(r"(https?://|类:|\bTOPICS\b|_z\._m\d+\s+\d+|\|\s*\d+\s*\||matched_by|\"ok\":)")
# 为自动抽取出的核心结论补检索别名（不改写定义，全部基于资料原文）
ALIAS_HINTS = {
    "保护机制形同虚设": "密钥保护, 硬件指纹, _K, run_subbrain.py",
    "本地服务无鉴权": "本地 API 鉴权, API 鉴权, SubBrainWebHandler",
    "同一进程不可重复实例化": "_K 清零, 重复实例化",
    "全局 monkeypatch 非线程安全": "_install_vfs, 线程安全",
    "字节码直接执行": "marshal.loads, 任意代码执行",
    "文档与实现有落差": "100% 本地离线, 在线胶囊, 外联",
    "训练数据与运行时代码混装": "全量解密, 启动耗时, 27 秒",
    "Z-Hive 实测 27,387": "启动耗时, 27 秒, 冷启动",
    "胜出角色": "五角色投票, 方尺, 角色裁决",
    "方尺": "五角色投票, 角色裁决, 胜出角色",
    "trigram": "FTS5 trigram, 中文不友好",
    "bigram": "预切 bigram, 倒排索引, 索引体积",
    "单字兜底": "单字查询, 蕨, 铃",
    "_softmax": "softmax eps 分叉, eps=1e-9",
    "validate_payload": "胶囊校验, 5 份重复",
    "_hash_bucket": "哈希分桶, 4 字节, 8 字节",
}


def clean(line):
    s = line.strip()
    s = re.sub(r"^[-*+•]\s*", "", s)
    s = re.sub(r"^\d+[.)]\s*", "", s)
    s = MD_MARK.sub(lambda m: m.group(1) or "", s)
    s = s.replace("\\|", "|").replace("&nbsp;", " ")
    return re.sub(r"\s+", " ", s).strip()


def extract_title_def(body, doc_tag):
    """从一行正文抽出 (标题, 定义, 关键词)。"""
    # 1) 显式「术语：定义」或「术语: 定义」
    m = re.match(r"^([^:：|]{2,28})\s*[:：]\s*(.{12,})$", body)
    if m:
        title, definition = m.group(1).strip(), m.group(2).strip()
        if not re.match(r"^(http|www\.|/api/|\d+\.\d+)", title):
            return title, definition
    # 2) 从行内反引号标识符取标题
    ids = CODE_ID.findall(body)
    if ids and 12 <= len(body) <= 300:
        key = ids[0]
        if len(key) >= 2:
            return key, body
    # 3) 从「<主语> 是/为/包含...」取标题
    parts = VERB.split(body, maxsplit=1)
    if len(parts) == 2 and 2 <= len(parts[0].strip()) <= 24:
        title = parts[0].strip(" ，,。、；;()（）")
        if title and len(title) >= 2:
            return title, body
    return None


def extract_items(path):
    doc_tag = path.stem
    items = []
    term_count = {}
    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    in_code = False
    for raw in lines:
        s = raw.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        # 关键术语捕获：覆盖正文与表格行中的核心事实句
        if not s.startswith("#") and not s.startswith(">") and not s.startswith("|") and not s.startswith("<!--"):
            sentence = clean(raw.replace("|", " "))
            if (16 <= len(sentence) <= 320 and '{"ok' not in sentence
                    and ": {" not in sentence and PREDICATE.search(sentence)
                    and not NOISE_ROW.search(sentence)):
                for term in KEY_TERMS:
                    if term.lower() in sentence.lower() and term_count.get(term, 0) < 3:
                        term_count[term] = term_count.get(term, 0) + 1
                        title = term if not term[0].isdigit() else "Z-Hive 实测 " + term
                        if len(sentence) > 260:
                            cut = re.search(r"[。；;]", sentence[100:260])
                            if cut:
                                sentence = sentence[:100 + cut.end()]
                        items.append({
                            "title": title,
                            "domain": "研习资料",
                            "keywords": ", ".join(list(dict.fromkeys(CODE_ID.findall(sentence)))[:6]),
                            "aliases": "",
                            "definition": sentence + "（来源：" + doc_tag + "）",
                            "features": sentence if FEATURE_HINT.search(sentence) else "",
                            "source": doc_tag,
                        })
                        break
        if in_code or not s or s.startswith("|") or s.startswith("#") or s.startswith("```"):
            continue
        if s.startswith("<!--") or "mermaid" in s.lower() or s.startswith("---") or s.startswith(">"):
            continue
        body = clean(raw)
        if len(body) < 16 or len(body) > 400 or NOISE_ROW.search(body):
            continue
        if body.startswith("http") or body.startswith("[") or '{"ok' in body or ": {" in body:
            continue
        # 过长按句号裁切，保留首句完整语义
        if len(body) > 260:
            cut = re.search(r"[。；;]", body[100:260])
            if cut:
                body = body[:100 + cut.end()]
        got = extract_title_def(body, doc_tag)
        if not got:
            continue
        title, definition = got
        title = title.strip(" *`\"'“”")
        if not title or len(title) > 28 or "来源" in title or "→" in title:
            continue
        # 句子型标题截断到第一个逗号/分号前
        if "，" in title or "; " in title:
            head = re.split(r"[，;]", title, maxsplit=1)[0].strip()
            if len(head) >= 3:
                title = head
        low = title.lower().strip(" 。，、；:")
        if low in GENERIC or len(title) < 3 or title.isdigit():
            continue
        if not (SPECIFIC.search(title) or len(title) >= 5):
            continue
        if len(definition) < 12:
            continue
        kws = [k for k in dict.fromkeys(CODE_ID.findall(body)) if 2 <= len(k) <= 32]
        items.append({
            "title": title,
            "domain": "研习资料",
            "keywords": ", ".join(kws[:6]),
            "aliases": "",
            "definition": definition + "（来源：" + doc_tag + "）",
            "features": definition if FEATURE_HINT.search(definition) else "",
            "source": doc_tag,
        })
    return items


def load_items():
    seen = {}
    out = []
    for rel in DOCS:
        p = ROOT / rel
        if not p.exists():
            print("跳过缺失文件:", rel)
            continue
        for it in extract_items(p):
            for hint, als in ALIAS_HINTS.items():
                if hint in it["title"]:
                    it["aliases"] = als
                    break
            key = it["title"]
            if key in seen:
                # 同名不同定义：加文档后缀避免覆盖
                if seen[key]["definition"] == it["definition"]:
                    continue
                it["title"] = key + "·" + it["source"][:8]
                if it["title"] in seen:
                    continue
            seen[it["title"]] = it
            out.append(it)
    return out


TEST_QUERIES = [
    "加密包格式是什么",
    "ZHSBPAK1 的头部包含什么",
    "启动为什么要 27 秒",
    "五角色投票的实际效果如何",
    "_softmax 有什么分叉",
    "validate_payload 重复了多少份",
    "run_subbrain.py 的密钥保护有什么问题",
    "本地 API 有没有鉴权",
    "FTS5 trigram 对中文有哪些问题",
    "预切 bigram 索引体积是多少",
    "MiniBrain 单字兜底怎么做的",
    "西红柿是什么",
    "量子石榴石谐振腔是什么",
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--db", type=str, default=str(DEFAULT_DB))
    args = ap.parse_args()

    spec = importlib.util.spec_from_file_location("mb", pathlib.Path(__file__).with_name("mini_brain.py"))
    mb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mb)

    items = load_items()
    print("抽取词条:", len(items))
    for it in items[:8]:
        print("  ", it["title"], "->", it["definition"][:70])
    if args.dry_run:
        return

    con = mb.init_db(pathlib.Path(args.db))
    before = con.execute("SELECT count(*) FROM terms").fetchone()[0]
    t0 = time.perf_counter()
    res = mb.feed(con, json.dumps(items, ensure_ascii=False))
    dt = (time.perf_counter() - t0) * 1000
    idx = con.execute("SELECT sum(length(block)) FROM terms_fts_data").fetchone()[0]
    print("导入结果:", res, "耗时 %.2f ms" % dt, "词条 %d -> %d" % (before, res["total"]),
          "FTS索引 %d B" % idx)

    print("=== 真实资料问答验证 ===")
    hit = 0
    for q in TEST_QUERIES:
        r = mb.ask(con, q)
        tag = "命中" if not r["refused"] else "拒答"
        if not r["refused"]:
            hit += 1
        print("  [%s] %-32s score=%.3f  %s" % (
            tag, q, r["score"],
            (r.get("title", "") + " | " + r.get("reply", "")[:64]) if not r["refused"] else r["reason"]))
    print("命中 %d/%d" % (hit, len(TEST_QUERIES)))
    con.close()


if __name__ == "__main__":
    main()
