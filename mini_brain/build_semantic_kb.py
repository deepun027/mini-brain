# -*- coding: utf-8 -*-
"""构建 MiniBrain 语义泛化层 data/semantic_kb.sqlite3（纯标准库，零第三方依赖）。

四张表（只读参考层，运行时由 mini_brain.open_semantic 以 mode=ro 打开）：
  pinyin    汉字 -> 无声调拼音（来自 Unicode Unihan kMandarin，首次构建联网下载并缓存）
  title_py  各库标题的拼音精确键 / 单音节通配键（用于同音、近音错别字纠正）
  alias     从本地语料自动学习的同义/别称边（词典 redirect、又称/俗称句式、短释义并列）
  related   词条共现语义近邻（PMI 过滤，用于「打雷 → 闪电」这类关联概念召回）

数据全部来自本地已有库（主库 / 内置库 / 词典库）+ Unicode 公共数据，生成的 sqlite 不入 Git。

用法：
  python build_semantic_kb.py --force
  python build_semantic_kb.py --force --unihan /path/to/Unihan.zip
"""
import argparse
import collections
import hashlib
import io
import json
import math
import os
import pathlib
import re
import sqlite3
import sys
import tempfile
import time
import unicodedata
import urllib.request
import zipfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mini_brain as mb  # noqa: E402

DATA = HERE / "data"
MAIN_DB = DATA / "mini_brain.sqlite3"
BUILTIN_DB = DATA / "builtin_kb.sqlite3"
LEXICON_DB = DATA / "zh_lexicon.sqlite3"
OUT_DB = DATA / "semantic_kb.sqlite3"
UNIHAN_URL = "https://www.unicode.org/Public/UCD/latest/ucd/Unihan.zip"
UNIHAN_CACHE = DATA / "cache" / "Unihan.zip"

# 词典里把词条指向「复姓/名词」这类元词性的 redirect 不适合做同义扩展
META_STOP = set(
    "复姓 姓氏 名词 动词 形容词 副词 代词 量词 数词 介词 连词 助词 叹词 拟声词 缩写 简称 别称 "
    "同义词 反义词 方言 外来语 音译 总称 统称 泛称 敬称 谦称 蔑称 俗称 通称 旧称 古称 新称 "
    "也作 亦作 同义 近义 相关词".split()
)
ALIAS_PAT = re.compile(
    r"(?:又称|亦称|俗称|通称|简称|也叫|又叫|又名|别称|全称|别名|别号)"
    r"\s*(?:为|作|叫|称|是)?\s*[：:]?\s*[「“\"『]?([\u4e00-\u9fffA-Za-z0-9·]{1,16})"
)
# 共现近邻里需要过滤的泛词/功能词（避免「一种 / 因为 / 作用」这类噪声邻居）
REL_STOP = set(
    "一种 一个 一样 因为 所以 但是 如果 就是 不是 使用 用于 产生 发生 主要 非常 就像 可能 或者 以及 等等 "
    "作用 功能 方法 方式 过程 现象 变化 时候 东西 事情 地方 可以 能够 进行 通过 由于 作为 具有 包括 属于 "
    "成为 称为 简称 又称 意思 定义 概念 什么 怎么 如何 这 那 我们 他们 自己 人家 大家 有时 有的 某些 各种 "
    "多个 很多 许多 一般来说 通常 往往 好像 例如 比如 还有 而且 并且 只是 只有 需要 必须 应该 表示 是指 "
    "叫做 之一 部分 方面 情况 条件 结果 原因 基础 基本 一般 不同 相同 有关 相关 关系 之间 事物 物体 物质 "
    "人类 人们 世界 中国 国家 地区 时间 空间 数量 程度 单位 系统 结构 形式 类型 种类 性质 特征 特点 意义 "
    "内容 信息 数据 问题 答案 例子 实例 应用 研究 科学 技术 文化 历史 社会 生活 工作 学习 教育 语言 文字".split()
)
REL_MIN_COOC = 3
REL_MIN_PMI = 6.0
REL_DF_CAP = 0.02
REL_TOP_PER_TERM = 10
NEAR_MIN_SYL = 3
NEAR_MAX_SYL = 8
EXACT_MAX_SYL = 12


def _toneless(s):
    out = []
    for ch in str(s or "").lower():
        if ch in "üǖǘǚǜ":
            out.append("v")
            continue
        base = "".join(c for c in unicodedata.normalize("NFD", ch) if not unicodedata.combining(c))
        out.append(base)
    py = "".join(out).strip()
    return py if re.fullmatch(r"[a-z]{1,7}", py) else ""


def load_unihan(zip_path=None):
    """解析 Unihan_Readings.txt 的 kMandarin，返回 {汉字: 无声调拼音}。"""
    p = pathlib.Path(zip_path) if zip_path else UNIHAN_CACHE
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        print("下载 Unihan 读音表: %s" % UNIHAN_URL)
        tmp = p.with_suffix(".part")
        with urllib.request.urlopen(UNIHAN_URL, timeout=120) as r, open(tmp, "wb") as f:
            while True:
                buf = r.read(1 << 16)
                if not buf:
                    break
                f.write(buf)
        os.replace(tmp, p)
    out = {}
    with zipfile.ZipFile(p) as z:
        name = next(n for n in z.namelist() if n.endswith("Unihan_Readings.txt"))
        with z.open(name) as f:
            for line in io.TextIOWrapper(f, encoding="utf-8"):
                if "\tkMandarin\t" not in line:
                    continue
                cp, _, val = line.rstrip("\n").split("\t", 2)
                ch = chr(int(cp[2:], 16))
                py = _toneless(val.split()[0])
                if py:
                    out[ch] = py
    return out, p


def _is_cjk_title(t):
    return 2 <= len(t) <= EXACT_MAX_SYL and all("\u4e00" <= c <= "\u9fff" for c in t)


def _alias_rows():
    """返回需要并入 alias 表的行：dict[(skey, canonical, kind)] = (surface, score)。"""
    rows = {}
    conns = {}
    for key, path in (("main", MAIN_DB), ("builtin", BUILTIN_DB), ("lexicon", LEXICON_DB)):
        if path.exists():
            c = sqlite3.connect(path)
            c.row_factory = sqlite3.Row
            conns[key] = c
    terms = {k: [(r["title"], str(r["definition"] or "")) for r in c.execute(
        "SELECT title, definition FROM terms")] for k, c in conns.items()}
    all_titles = {t for rows_ in terms.values() for t, _ in rows_}
    lex_titles = {t for t, _ in terms.get("lexicon", [])}

    def add(surface, canonical, kind, score):
        if not surface or not canonical or surface == canonical:
            return
        if not (2 <= len(surface) <= 16 and 2 <= len(canonical) <= 16):
            return
        if surface in META_STOP or canonical in META_STOP:
            return
        sk = mb.normalize(surface) or mb.plain_norm(surface)
        ck = mb.normalize(canonical) or mb.plain_norm(canonical)
        if len(sk) < 2 or sk == ck:
            return
        key = (sk, canonical, kind)
        old = rows.get(key)
        if old is None or score > old[1]:
            rows[key] = (surface, score)

    # 1) 词典 redirect：释义本身恰好是另一个词条标题（土豆 -> 马铃薯，三文鱼 -> 鲑鱼）
    n_redirect = 0
    for t, d in terms.get("lexicon", []):
        d = d.strip()
        if d and d != t and d in lex_titles and 2 <= len(t) <= 16 and 2 <= len(d) <= 16:
            add(t, d, "redirect", 0.86)
            add(d, t, "redirect", 0.86)
            n_redirect += 1

    # 2) 又称/俗称/简称/也叫… 句式（X 又称 Y => Y 是 X 的别称）
    n_pattern = 0
    for t, d in terms.get("builtin", []) + terms.get("lexicon", []) + terms.get("main", []):
        if not d:
            continue
        for m in ALIAS_PAT.finditer(d):
            for part in re.split(r"[或及和、/]", m.group(1)):
                part = part.strip()
                if part and part != t and part in all_titles:
                    add(part, t, "pattern", 0.80)
                    n_pattern += 1

    # 3) 短释义并列（手提电话：移动电话，行动电话，手机）
    n_cluster = 0
    for k in ("builtin", "lexicon"):
        for t, d in terms.get(k, []):
            d = d.strip()
            if not d or len(d) > 40 or re.search(r"[。；;！？!?]", d):
                continue
            d2 = re.sub(r"^[（(][^）)]*[）)]\s*", "", d)  # 去掉「(多用于港、澳)」这类前置括注
            segs = [s.strip() for s in re.split(r"[，,、/]", d2) if s.strip()]
            if len(segs) < 2 or len(segs) > 6:
                continue
            known = [s for s in segs if s in all_titles and s != t and 2 <= len(s) <= 16]
            if len(known) < 2:
                continue
            # 未收录片段允许是词典里也查不到的别称，但必须是短中文词（如「行动电话」），避免把例句当同义
            if any(s not in known and not (2 <= len(s) <= 8 and all("\u4e00" <= c <= "\u9fff" for c in s))
                   for s in segs):
                continue
            for s in known:
                add(s, t, "cluster", 0.72)
                add(t, s, "cluster", 0.72)
                n_cluster += 1
            if len(known) == len(segs):
                for i in range(len(known)):
                    for j in range(i + 1, len(known)):
                        add(known[i], known[j], "cluster", 0.70)
                        add(known[j], known[i], "cluster", 0.70)
                        n_cluster += 1

    for c in conns.values():
        c.close()
    print("alias 边：redirect %d / pattern %d / cluster %d（去重后 %d）" % (
        n_redirect, n_pattern, n_cluster, len(rows)))
    return rows, all_titles, terms


def _build_trie(words):
    trie = {}
    for w in words:
        node = trie
        for ch in w:
            node = node.setdefault(ch, {})
        node["$"] = w
    return trie


def _trie_find(trie, text, max_len=10):
    out = set()
    n = len(text)
    for i in range(n):
        node = trie
        for j in range(i, min(n, i + max_len)):
            node = node.get(text[j])
            if node is None:
                break
            if "$" in node:
                out.add(node["$"])
    return out


def _related_rows(terms, all_titles):
    """词条共现语义近邻：定义中互相提及的词条视为共现，PMI 过滤后取每词 Top-N。"""
    docs = []
    for k in ("lexicon", "builtin"):
        docs.extend(terms.get(k, []))
    for k in ("main",):
        for t, d in terms.get(k, []):
            docs.append((t, d))
    matchable = {t for t in all_titles if 2 <= len(t) <= 10 and all("\u4e00" <= c <= "\u9fff" for c in t)}
    trie = _build_trie(matchable)
    pair = collections.Counter()
    df = collections.Counter()
    n_docs = 0
    for t, d in docs:
        ms = _trie_find(trie, d)
        ms.add(t)
        ms = {x for x in ms if x in matchable}
        if len(ms) < 2:
            continue
        n_docs += 1
        for x in ms:
            df[x] += 1
        lst = sorted(ms)
        for i in range(len(lst)):
            for j in range(i + 1, len(lst)):
                pair[(lst[i], lst[j])] += 1
    adj = collections.defaultdict(list)
    for (a, b), c in pair.items():
        if c < REL_MIN_COOC:
            continue
        pmi = math.log(c * n_docs / (df[a] * df[b]))
        if pmi < REL_MIN_PMI:
            continue
        for x, y in ((a, b), (b, a)):
            if y in REL_STOP or df[y] > REL_DF_CAP * n_docs:
                continue
            adj[x].append((y, c, round(pmi, 2)))
    rows = []
    for term, lst in adj.items():
        lst.sort(key=lambda x: (-x[1], -x[2], x[0]))
        for nbr, c, pmi in lst[:REL_TOP_PER_TERM]:
            rows.append((term, nbr, c, pmi))
    print("related 共现文档 %d，近邻边 %d" % (n_docs, len(rows)))
    return rows


def build(out_path, unihan_path=None, include_lexicon=True):
    t0 = time.perf_counter()
    py_map, unihan_file = load_unihan(unihan_path)
    print("Unihan kMandarin: %d 字，耗时 %.2f s" % (len(py_map), time.perf_counter() - t0))
    if not include_lexicon:
        global LEXICON_DB
        LEXICON_DB = pathlib.Path(str(LEXICON_DB) + ".disabled")

    alias_rows, all_titles, terms = _alias_rows()
    related_rows = _related_rows(terms, all_titles)

    # 标题拼音键：精确键 + 单音节通配键（近音纠错）
    exact = set()
    near = set()
    skipped_no_py = 0
    for t in all_titles:
        if not _is_cjk_title(t):
            continue
        syl = []
        for ch in t:
            p = py_map.get(ch)
            if not p:
                break
            syl.append(p)
        if len(syl) != len(t):
            skipped_no_py += 1
            continue
        py_key = " ".join(syl)
        exact.add((py_key, t, py_key, len(syl)))
        if NEAR_MIN_SYL <= len(syl) <= NEAR_MAX_SYL:
            for i in range(len(syl)):
                k = " ".join(syl[:i] + ["*"] + syl[i + 1:])
                near.add((k, t, py_key, len(syl)))
    print("title_py: exact %d / near %d（缺拼音标题 %d）" % (
        len(exact), len(near), skipped_no_py))

    # 写临时库后原子替换
    out_path = pathlib.Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="semantic_", suffix=".sqlite3", dir=str(out_path.parent))
    os.close(fd)
    try:
        con = sqlite3.connect(tmp_name)
        con.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
        con.execute("CREATE TABLE pinyin(ch TEXT PRIMARY KEY, py TEXT NOT NULL)")
        con.execute("CREATE TABLE title_py(key TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,"
                    " py TEXT NOT NULL, n_syl INTEGER NOT NULL)")
        con.execute("CREATE TABLE alias(skey TEXT NOT NULL, surface TEXT NOT NULL, canonical TEXT NOT NULL,"
                    " kind TEXT NOT NULL, score REAL NOT NULL, PRIMARY KEY(skey, canonical, kind))")
        con.execute("CREATE TABLE related(term TEXT NOT NULL, nbr TEXT NOT NULL, cooc INTEGER NOT NULL,"
                    " pmi REAL NOT NULL, PRIMARY KEY(term, nbr))")
        con.executemany("INSERT INTO pinyin(ch, py) VALUES (?,?)", sorted(py_map.items()))
        con.executemany("INSERT OR IGNORE INTO title_py(key, kind, title, py, n_syl) VALUES (?,?,?,?,?)",
                        [(k, "exact", t, py, n) for k, t, py, n in exact])
        con.executemany("INSERT OR IGNORE INTO title_py(key, kind, title, py, n_syl) VALUES (?,?,?,?,?)",
                        [(k, "near", t, py, n) for k, t, py, n in near])
        con.executemany("INSERT OR REPLACE INTO alias(skey, surface, canonical, kind, score) VALUES (?,?,?,?,?)",
                        [(sk, surface, canon, kind, score)
                         for (sk, canon, kind), (surface, score) in alias_rows.items()])
        con.executemany("INSERT OR REPLACE INTO related(term, nbr, cooc, pmi) VALUES (?,?,?,?)", related_rows)
        con.execute("CREATE INDEX idx_title_py_key ON title_py(key, kind)")
        con.execute("CREATE INDEX idx_title_py_title ON title_py(title)")
        con.execute("CREATE INDEX idx_alias_skey ON alias(skey, score DESC)")
        con.execute("CREATE INDEX idx_related_term ON related(term, cooc DESC)")
        meta = {
            "version": "semantic-v1",
            "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "unihan_file": str(unihan_file),
            "unihan_sha256": hashlib.sha256(pathlib.Path(unihan_file).read_bytes()).hexdigest(),
            "pinyin_chars": str(len(py_map)),
            "title_exact_keys": str(len(exact)),
            "title_near_keys": str(len(near)),
            "alias_edges": str(len(alias_rows)),
            "related_edges": str(len(related_rows)),
            "titles_total": str(len(all_titles)),
        }
        con.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)", sorted(meta.items()))
        con.commit()
        con.execute("VACUUM")
        con.close()
        os.replace(tmp_name, out_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    print("语义库: %s %.2f MB" % (out_path, out_path.stat().st_size / 1048576.0))
    print("meta:", json.dumps(meta, ensure_ascii=False))
    print("构建总耗时 %.2f s" % (time.perf_counter() - t0))


def main():
    ap = argparse.ArgumentParser(description="构建 MiniBrain 语义泛化层 semantic_kb.sqlite3")
    ap.add_argument("--out", default=str(OUT_DB), help="输出路径（默认 data/semantic_kb.sqlite3）")
    ap.add_argument("--unihan", default=None, help="本地 Unihan.zip 路径（默认联网下载并缓存）")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的语义库")
    ap.add_argument("--no-lexicon", action="store_true", help="不使用词典库（仅主库+内置库）")
    args = ap.parse_args()
    out = pathlib.Path(args.out)
    if out.exists() and not args.force:
        raise SystemExit("语义库已存在（%s），加 --force 覆盖" % out)
    build(out, args.unihan, include_lexicon=not args.no_lexicon)


if __name__ == "__main__":
    main()
