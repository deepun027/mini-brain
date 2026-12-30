# -*- coding: utf-8 -*-
"""QA 探针 1：崩溃/异常输入、拒答护栏、解析边界（全部在临时目录/临时副本上运行）。"""
import json
import pathlib
import shutil
import sys
import tempfile
import traceback

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402

MAIN_DB = BASE / "data" / "mini_brain.sqlite3"


def try_call(name, fn):
    try:
        r = fn()
        print("[OK ] %-52s -> %s" % (name, repr(r)[:160]))
        return r
    except Exception as e:
        print("[EXP] %-52s -> %s: %s" % (name, type(e).__name__, str(e)[:120]))
        return ("EXC", type(e).__name__, str(e))


def main():
    with tempfile.TemporaryDirectory() as td:
        td = pathlib.Path(td)
        con = mb.init_db(td / "t.sqlite3")
        print("== 1. parse_feed / feed 边界 ==")
        for label, txt in [
            ("空字符串", ""),
            ("纯空白", "   \n\t \n"),
            ("非法JSON以[开头", "[{bad json"),
            ("空JSON数组", "[]"),
            ("JSON非数组[1,2]", "[1,2]"),
            ("JSON缺definition", json.dumps([{"title": "甲"}], ensure_ascii=False)),
            ("JSON confidence=high", json.dumps([{"title": "乙", "definition": "丁", "confidence": "high"}], ensure_ascii=False)),
            ("JSON aliases=[1,2]", json.dumps([{"title": "丙", "definition": "丁", "aliases": [1, 2]}], ensure_ascii=False)),
            ("JSON confidence=None", json.dumps([{"title": "丁1", "definition": "定义内容丁", "confidence": None}], ensure_ascii=False)),
            ("JSON title空白", json.dumps([{"title": "   ", "definition": "定义内容"}], ensure_ascii=False)),
            ("SQL注入样式标题", "a'b\"c%d_e：带 SQL 特殊字符的定义内容"),
            ("标题含NUL", "标题\x00A：含NUL的定义内容测试"),
            ("行模式超长标题(61字)", "标" * 61 + "：定义内容"),
            ("行模式空定义", "标题X："),
            ("行模式只有冒号", "：定义无标题"),
            ("emoji标题", "🧪🔬：emoji 标题定义"),
            ("重复标题同批次", "重复条：第一版定义。\n重复条：第二版定义。"),
        ]:
            try_call("feed(%s)" % label, lambda t=txt: mb.feed(con, t))
        print("terms 行数:", con.execute("select count(*) from terms").fetchone()[0])
        print("terms 列表:", [r[0] for r in con.execute("select title from terms")])

        print("\n== 2. ask 异常输入 ==")
        for label, q in [("None", None), ("空串", ""), ("纯空白", "  \t "), ("纯标点", "？。！……"),
                         ("emoji", "🧪🔬"), ("控制字符", "\x00\x01\x02"), ("超长重复", "雾铃草" * 5000),
                         ("纯数字", "2025"), ("单个ASCII", "a"), ("SQL字符", "' OR 1=1 --"),
                         ("百分下划线", "%_%_"), ("整数类型", 12345), ("列表类型", ["a", "b"])]:
            try_call("ask(%s)" % label, lambda qq=q: {k: v for k, v in mb.ask(con, qq).items() if k in ("refused", "score", "title", "reason")})
        con.close()

    print("\n== 3. 主库只读副本上的护栏探针 ==")
    with tempfile.TemporaryDirectory() as td:
        con = mb.init_db(td_path := pathlib.Path(td) / "m.sqlite3")
        con.close()
        shutil.copy2(str(MAIN_DB), str(td_path))
        con = mb.init_db(td_path)
        print("主库词条数:", con.execute("select count(*) from terms").fetchone()[0])
        probes = [
            "零", "龄", "a", "e", "1", "7", "2025", "2030年", "是什么", "为什么", "的",
            "雾铃草2025年有什么变化", "甲城2024年人口多少", "西红柿为什么是甜的", "圣女果的根本原因是什么",
            "月亮二号为什么", "水2030为什么", "星弦引擎2030年版本",
            "番茄为什么是甜的", "胰岛素为什么会导致糖尿病",
        ]
        for q in probes:
            r = mb.ask(con, q)
            brief = {k: r.get(k) for k in ("refused", "score", "intent", "title", "reason") if k in r}
            print("  Q=%-28s -> %s" % (q, json.dumps(brief, ensure_ascii=False)[:170]))
        # 找主库里标题/别名含数字的，测年份后缀误伤
        for q in ["嫦娥五号2020年发射的任务是什么", "九章四号2023年的成果是什么", "水2024年是什么"]:
            r = mb.ask(con, q)
            brief = {k: r.get(k) for k in ("refused", "score", "intent", "title", "reason") if k in r}
            print("  Q=%-28s -> %s" % (q, json.dumps(brief, ensure_ascii=False)[:170]))
        con.close()


if __name__ == "__main__":
    main()
