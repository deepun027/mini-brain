# -*- coding: utf-8 -*-
"""P3：向主库补充 5 个桥接词条，补出真实跨词条因果边；随后重建 term_links（含 causal_seeds.json）。

桥接词条均为基础医学/生物学常识，且每条的原因分句都指向主库已有词条：
  幽门螺杆菌 → 慢性胃炎 → 胃溃疡
  朊病毒 → 克雅氏病
  水熊虫 → 隐生
  端粒 → 细胞衰老

用法：
  python _eval/feed_chain_bridges.py
  python _eval/feed_chain_bridges.py --db _eval/p3_probe.sqlite3
"""
import argparse
import json
import pathlib
import sys

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402

MAIN_DB = BASE / "data" / "mini_brain.sqlite3"

BRIDGE_TEXT = (
    "慢性胃炎：胃黏膜的慢性炎症。幽门螺杆菌感染导致胃黏膜慢性炎症，形成慢性胃炎。\n"
    "胃溃疡：胃黏膜被胃酸和胃蛋白酶消化形成的溃疡。慢性胃炎可进一步导致胃溃疡。\n"
    "克雅氏病：一种罕见的致死性海绵状脑病。朊病毒错误折叠并聚积导致克雅氏病。\n"
    "隐生：水熊虫等生物在干旱等逆境下进入的代谢近乎停止的休眠状态。"
    "水熊虫在干旱时脱去体内绝大部分水分进入隐生状态。\n"
    "细胞衰老：细胞停止分裂并进入持久性生长停滞的状态。"
    "端粒缩短到临界长度时细胞停止分裂进入衰老。\n"
)
SOURCE = "百科补充：基础医学与生物学"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=str, default=str(MAIN_DB))
    args = ap.parse_args()
    con = mb.init_db(pathlib.Path(args.db))
    r = mb.feed(con, BRIDGE_TEXT, source=SOURCE)
    n_links = mb.links_rebuild(con)
    print("feed:", json.dumps(r, ensure_ascii=False))
    print("rebuild links:", n_links, "| terms:",
          con.execute("SELECT count(*) FROM terms").fetchone()[0], "| relations:",
          con.execute("SELECT count(*) FROM term_relations").fetchone()[0])
    for row in con.execute(
            "SELECT s.title, d.title, l.rel, l.confidence, l.source FROM term_links l "
            "JOIN terms s ON s.id=l.src_id JOIN terms d ON d.id=l.dst_id "
            "WHERE l.rel!='mention' ORDER BY s.title, d.title"):
        print("  %s --%s/%.2f--> %s [%s]" % (row[0], row[2], row[3], row[1], row[4]))
    con.close()


if __name__ == "__main__":
    main()
