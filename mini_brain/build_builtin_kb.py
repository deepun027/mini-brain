# -*- coding: utf-8 -*-
"""从 Z-Hive 包内数据资产构建 MiniBrain 内置知识库 data/builtin_kb.sqlite3。

只读取资产数据（不执行包内字节码）；构建脚本需要 numpy + torch，请用 Z-Hive 自带运行时运行：
    "D:/Desktop/Z-Hive_v1.1_子脑开箱即用版/runtime/python.exe" build_builtin_kb.py --force

内置内容（来源全部在本地 Z-Hive 包内，生成的 sqlite 不入 Git）：
  - 26 个内置学科（教材图谱 v1.5-26disc-cosmos3d）
  - 115 个学科概念支柱 + 3 个种子概念 = 118 个概念支柱
  - 21,465 条百科/成语/诗词/典籍语料（encyc 15,453 / idiom 4,798 / classic 895 / verse 319）
  - 52 条 Web 教程 + 34 条 Python 教程
说明：~70 MB 主要是 12 个 torch 小模型的权重；MiniBrain 坚持零第三方依赖，不移植权重。
小模型承担的意图分流/数学计算，由内置规则路由 + 精确计算求解器（mini_brain.try_calc）替代。
"""
import argparse
import json
import pathlib
import re
import shutil
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _zpak_read as zr  # noqa: E402
import mini_brain as mb  # noqa: E402

DEFAULT_DB = HERE / "data" / "builtin_kb.sqlite3"
SOURCE = "Z-Hive 内置资产"
ATLAS_KEY = "25eb41662da3fb95"
SEED_KEY = "5b6d73a837031f2d"
WEB_TUTORIAL_KEY = "13483d86d635d726"
PY_TUTORIAL_KEY = "aa1e9fe4325f41f8"


def _load_torch_zip(A, key, tmpdir):
    import torch
    p = pathlib.Path(tmpdir) / (key + ".zip")
    p.write_bytes(A[key])
    return torch.load(str(p), map_location="cpu", weights_only=True)


class Builder:
    def __init__(self):
        self.items = []
        self.titles = set()
        self.skipped_dup = 0
        self.skipped_bad = 0

    def add(self, title, domain, definition, keywords="", aliases="", features=""):
        title = re.sub(r"\s+", " ", str(title or "")).strip()
        definition = re.sub(r"\s+", " ", str(definition or "")).strip()
        if not title or not definition or len(title) > 80 or len(definition) > 4000:
            self.skipped_bad += 1
            return False
        if title in self.titles:
            self.skipped_dup += 1
            return False
        self.titles.add(title)
        self.items.append({
            "title": title, "domain": domain, "keywords": str(keywords or "").strip(),
            "aliases": str(aliases or "").strip(), "definition": definition,
            "features": str(features or "").strip(), "source": SOURCE,
            "version": "v1.5-26disc-cosmos3d" if domain.startswith("内置学科") else "",
            "valid_from": "", "confidence": 1.0,
        })
        return True


def _base_cn(c):
    return re.sub(r"\s*[（(]L\d+[)）]\s*$", "", str(c.get("discipline_cn") or "")).strip()


def build_terms(A, tmpdir):
    b = Builder()

    # 1) 教材图谱：26 学科总览 + 115 概念支柱
    atlas = _load_torch_zip(A, ATLAS_KEY, tmpdir)
    concepts = sorted(atlas["concepts"],
                      key=lambda c: (int(re.sub(r"\D", "", c.get("level", "L0")) or 0), c.get("cid", "")))
    by_disc = {}
    for c in concepts:
        by_disc.setdefault(c.get("discipline", ""), []).append(c)
    for disc, cs in sorted(by_disc.items(), key=lambda kv: int(kv[1][0].get("level", "L0").lstrip("L") or 0)):
        base = _base_cn(cs[0])
        level = cs[0].get("level", "")
        group = cs[0].get("group", "")
        b.add(
            base, "内置学科",
            "Z-Hive 内置学科（%s · %s），共 %d 个概念支柱：%s。" % (
                level, group, len(cs), "、".join(c["title"] for c in cs)),
            keywords="%s,%s,%s" % (disc, level, "学科"),
            aliases="%s,%s" % (disc, base),
            features="稳定概念支柱：%s" % "；".join(
                "%s——%s" % (c["title"], c["principle"][:40]) for c in cs[:4]),
        )
    for c in concepts:
        base = _base_cn(c)
        b.add(
            c["title"], "内置学科·" + base, c.get("principle", ""),
            keywords=",".join(c.get("keywords") or []),
            aliases=c.get("cid", ""),
            features="所属学科：%s（%s）；领域组：%s；跨域桥接：%s；概念ID：%s" % (
                base, c.get("level", ""), c.get("group", ""),
                "、".join(c.get("cross_bridges") or []) or "无", c.get("cid", "")),
        )

    # 2) 种子概念（3 条）
    seed = json.loads(A[SEED_KEY].decode("utf-8"))
    for c in seed.get("concepts", []):
        title = re.sub(r"\s*[a-zA-Z_]+\s*=\s*$", "", str(c.get("title", ""))).strip()
        b.add(
            title, "内置学科·" + str(c.get("domain") or "种子"),
            c.get("principle", ""),
            keywords=",".join(c.get("keywords") or []),
            features="来源：" + str(c.get("source") or "Z-Hive 种子胶囊"),
        )

    # 3) 教程库（52 Web + 34 Python）
    n_tut = 0
    for key in (WEB_TUTORIAL_KEY, PY_TUTORIAL_KEY):
        obj = _load_torch_zip(A, key, tmpdir)
        for e in obj.get("entries", []):
            summary = "；".join(e.get("summary") or [])
            examples = e.get("examples") or []
            definition = summary
            if examples:
                definition += "。示例：" + str(examples[0])[:200]
            feats = "主题：" + "、".join(e.get("topics") or [])
            kws = ",".join((e.get("keywords") or []) + (e.get("topics") or [])[:8] + [e.get("lang", "")])
            if b.add(e.get("title", ""), "内置教程", definition, keywords=kws, features=feats):
                n_tut += 1

    # 4) 百科 / 成语 / 诗词 / 典籍语料（21,465 条）
    counts = {}
    for title, text, kind in atlas["encyc_rows"]:
        text = str(text or "").strip()
        title = str(title or "").strip()
        if kind == "encyc":
            ok = b.add(title, "内置百科", text)
        elif kind == "idiom":
            ok = b.add(title, "内置成语", text)
        elif kind == "verse":
            m = re.match(r"^(.*?)[（(]([^（）()]+)[)）]$", title)
            if m:
                name, author = m.group(1).strip(), m.group(2).strip()
                ok = b.add(title, "内置诗词", text, keywords="%s,%s" % (name, author))
            else:
                ok = b.add(title, "内置诗词", text)
        else:
            ok = b.add(title, "内置典籍", text)
        if ok:
            counts[kind] = counts.get(kind, 0) + 1

    meta = {
        "atlas_version": atlas.get("version"),
        "atlas_concepts": len(concepts),
        "disciplines": len(by_disc),
        "seed_concepts": len(seed.get("concepts", [])),
        "tutorial_terms": n_tut,
        "corpus_by_kind": counts,
    }
    return b, meta


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=pathlib.Path, default=DEFAULT_DB)
    ap.add_argument("--force", action="store_true", help="覆盖已有内置库")
    a = ap.parse_args()
    db = a.db
    if db.exists() and not a.force:
        raise SystemExit("内置库已存在：%s（加 --force 覆盖）" % db)

    t0 = time.perf_counter()
    tmpdir = tempfile.mkdtemp(prefix="zhive_bld_", dir=str(HERE / "_eval"))
    try:
        A = zr.load_assets()
        print("只读解包资产 %d 份，耗时 %.2f s" % (len(A), time.perf_counter() - t0))
        b, meta = build_terms(A, tmpdir)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    if db.exists():
        db.unlink()
    con = mb.init_db(db)
    t1 = time.perf_counter()
    r = mb.feed(con, json.dumps(b.items, ensure_ascii=False), source=SOURCE)
    con.execute("INSERT INTO terms_fts(terms_fts) VALUES('optimize')")
    con.execute("DELETE FROM term_relations")
    con.execute("DELETE FROM term_links")
    con.commit()
    con.execute("VACUUM")
    con.close()

    con = mb.init_db(db)
    from collections import Counter
    dom = Counter(r["domain"] for r in con.execute("SELECT domain FROM terms"))
    n_terms = con.execute("SELECT count(*) FROM terms").fetchone()[0]
    n_fts = con.execute("SELECT count(*) FROM terms_fts").fetchone()[0]
    n_facts = con.execute("SELECT count(*) FROM term_facts").fetchone()[0]
    n_rel = con.execute("SELECT count(*) FROM term_relations").fetchone()[0]
    n_link = con.execute("SELECT count(*) FROM term_links").fetchone()[0]
    ok_fts = "OK"
    try:
        con.execute("INSERT INTO terms_fts(terms_fts) VALUES('integrity-check')")
    except Exception as e:
        ok_fts = "FAIL: %s" % e
    con.close()

    print("导入结果:", {k: r[k] for k in ("added", "updated", "total")}, "warnings=%d" % len(r.get("warnings", [])))
    print("跳过：重复标题 %d，非法空项 %d" % (b.skipped_dup, b.skipped_bad))
    print("内置库:", db, "%.2f MB" % (db.stat().st_size / 1048576.0))
    print("terms=%d fts=%d facts=%d relations=%d links=%d fts_integrity=%s" % (
        n_terms, n_fts, n_facts, n_rel, n_link, ok_fts))
    print("领域分布:", dict(dom))
    print("来源元数据:", json.dumps(meta, ensure_ascii=False))
    print("构建总耗时 %.2f s" % (time.perf_counter() - t0))


if __name__ == "__main__":
    main()
