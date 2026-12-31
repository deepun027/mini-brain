# -*- coding: utf-8 -*-
"""Test 1: feed / parse_feed 边界探测"""
import sys, json, shutil, tempfile, traceback
sys.path.insert(0, r'C:/Users/admin/WorkBuddy/2026-12-30-20-25-56/mini_brain')
import mini_brain as mb

tmp = tempfile.mkdtemp(prefix="mb_test1_")
import pathlib
db = pathlib.Path(tmp) / "kb.sqlite3"

con = mb.init_db(db)

def run(name, text, atomic=False):
    try:
        r = mb.feed(con, text, atomic=atomic)
        print(f"[{name}] OK -> {json.dumps(r, ensure_ascii=False)}")
    except Exception as e:
        print(f"[{name}] CRASH: {type(e).__name__}: {e}")
        traceback.print_exc(limit=3)

# 1. 空标题
run("empty-title", "：这是一个定义\n")
# 2. 超长标题(>60字)
run("long-title", "超" * 61 + "：定义内容")
# 3. 纯标点定义
run("punct-def", "测试词：！！！？？？")
# 4. JSON 缺字段
run("json-missing", json.dumps([
    {"title": "甲", "definition": "甲的定义"},
    {"definition": "缺标题"},
    {"title": "缺定义"},
    {},
], ensure_ascii=False))
# 5. confidence 负数 / >1 / 字符串 / 布尔
run("json-conf", json.dumps([
    {"title": "负置信", "definition": "d", "confidence": -0.5},
    {"title": "超置信", "definition": "d", "confidence": 1.5},
    {"title": "字符置信", "definition": "d", "confidence": "abc"},
    {"title": "布尔置信", "definition": "d", "confidence": True},
], ensure_ascii=False))
# 6. valid_until 非法格式（JSON 路径）
run("json-bad-valid", json.dumps([
    {"title": "非法日期", "definition": "d", "valid_until": "2027-13-45"},
    {"title": "倒序日期", "definition": "d", "valid_until": "31-12-2027"},
    {"title": "日期对象", "definition": "d", "valid_until": 20271231},
], ensure_ascii=False))
# 7. aliases 含英文逗号
run("alias-comma", json.dumps([
    {"title": "逗号别名", "definition": "d", "aliases": "a,b,c"},
], ensure_ascii=False))
# 8. 同一批文本重复标题
run("dup-title", "重复词：第一个定义\n重复词：第二个定义")
# 9. 竖线分隔
run("pipe-sep", "竖线词|竖线定义内容")
# 10. CRLF 行尾
run("crlf", "回车词：回车定义\r\n\r\n第二行词：第二定义\r\n")
# 11. 行内 置信:2.5 / 置信:-1 超范围（正则只认 [01]，2.5 应不匹配 -> 1.0）
run("inline-conf", "置信词：定义内容 置信:2.5\n置信词2：定义内容 置信:-0.5")
# 12. atomic=True + 重复标题
run("atomic-dup", "原子词：这是一句超过十个字的定义。这是第二句同样超过十个字。", atomic=True)

# 检查落库内容
print("\n--- 落库检查 ---")
for r in con.execute("SELECT id,title,confidence,valid_until,aliases FROM terms"):
    print(dict(r))

shutil.rmtree(tmp, ignore_errors=True)
print("\ntmp cleaned")
