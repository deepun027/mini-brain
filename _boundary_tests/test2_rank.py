# -*- coding: utf-8 -*-
"""Test 2: score_term 边界探测"""
import sys, json, shutil, tempfile
sys.path.insert(0, r'C:/Users/admin/WorkBuddy/2026-12-30-20-25-56/mini_brain')
import mini_brain as mb

tmp = tempfile.mkdtemp(prefix="mb_test2_")
import pathlib
con = mb.init_db(pathlib.Path(tmp) / "kb.sqlite2")

def mkrow(title, **kw):
    base = dict(title=title, domain="自定义资料", keywords="", aliases="",
                definition=kw.get("definition", title + "的定义说明"), features="",
                source="用户导入", version="", valid_from="", valid_until="", confidence=1.0)
    base.update(kw)
    return base

def sc(q, row):
    try:
        s, reasons = mb.score_term(q, row)
        print(f"q={q!r} title={row['title']!r} -> score={s:.4f} reasons={reasons}")
    except Exception as e:
        import traceback; traceback.print_exc(limit=3)
        print(f"q={q!r} CRASH {type(e).__name__}: {e}")

# 过期边界：valid_until=今天 23:59:59 / 昨天 / 明天 / 非法格式 / 空串
import time
today = time.strftime("%Y-%m-%d")
yesterday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
tomorrow = time.strftime("%Y-%m-%d", time.localtime(time.time() + 86400))
sc("过期词", mkrow("过期词", valid_until=today))          # 当天应仍有效
sc("过期词", mkrow("过期词", valid_until=yesterday))
sc("过期词", mkrow("过期词", valid_until=tomorrow))
sc("过期词", mkrow("过期词", valid_until="2027-13-99"))    # 非法格式
sc("过期词", mkrow("过期词", valid_until="garbage!!"))
sc("过期词", mkrow("过期词", valid_until="2027-12-31 24:00:00"))  # 24点非法

# confidence=0 词条
sc("零置信词", mkrow("零置信词", confidence=0))
sc("零置信词", mkrow("零置信词", confidence=0.0))
sc("零置信词", mkrow("零置信词", confidence=-1.5))  # 负置信
# confidence=None 风格（sqlite NULL）
import sqlite3
sc("空置信词", dict(mkrow("空置信词"), confidence=None))

# 版本冲突
sc("星弦引擎2025版", mkrow("星弦引擎", version="2025版", definition="星弦引擎是2025版产品"))
sc("星弦引擎2026版", mkrow("星弦引擎", version="2026版", definition="星弦引擎是2026版产品"))
sc("星弦引擎", mkrow("星弦引擎", version="2025版"))

# 序号/数字冲突是否误伤正常词条
sc("星弦引擎二号", mkrow("星弦引擎"))
sc("星弦引擎2号", mkrow("星弦引擎"))
sc("星弦引擎二号", mkrow("星弦引擎二号"))
sc("星弦引擎2024年人口多少", mkrow("星弦引擎2024年", definition="星弦引擎2024年人口一百万"))
sc("蛟龙一号是什么", mkrow("华龙一号"))

shutil.rmtree(tmp, ignore_errors=True)
print("\ntmp cleaned")
