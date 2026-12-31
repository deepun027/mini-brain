# -*- coding: utf-8 -*-
"""审计实验1: score_term 对照实验（排序倒挂/别名/来源/冲突）"""
import sys, shutil, tempfile, pathlib, traceback
sys.path.insert(0, r'C:/Users/admin/WorkBuddy/2026-12-30-20-25-56/mini_brain')
import mini_brain as mb

tmp = tempfile.mkdtemp(prefix="mb_a1_")

def mkrow(title, **kw):
    base = dict(title=title, domain="自定义资料", keywords="", aliases="",
                definition=kw.get("definition", title + "的定义说明"), features="",
                source="用户导入", version="", valid_from="", valid_until="", confidence=1.0)
    base.update(kw)
    return base

def cmp_rows(q, rows, label=""):
    print("=== %s  q=%r" % (label, q))
    scored = []
    for r in rows:
        try:
            s, reasons = mb.score_term(q, r)
            scored.append((s, r["title"], reasons))
        except Exception as e:
            print("  CRASH", type(e).__name__, e)
    for s, t, rs in sorted(scored, key=lambda x: -x[0]):
        print("  %.4f  %-14r  %s" % (s, t, rs))

# A. 精确命中 vs 关键词+正文证据 是否倒挂
cmp_rows("星弦引擎是什么", [
    mkrow("星弦引擎", definition="星弦引擎是一款推理框架"),
    mkrow("引擎", keywords="星弦", definition="引擎是动力装置，星弦引擎相关技术参见引擎条目"),
], "A1 精确vs关键词")

# A2 标题前缀命中 vs 别名精确命中
cmp_rows("蛟龙", [
    mkrow("蛟龙号载人潜水器"),
    mkrow("蛟龙号", aliases="蛟龙"),
], "A2 前缀vs别名")

# A3 短别名(1-2字)误命中
cmp_rows("我要了解祝融号的最新进展情况", [
    mkrow("祝融号", aliases="祝融"),
    mkrow("无关条目", keywords="祝融"),
], "A3 短别名长问句")

# A4 数字冲突 vs 一致
cmp_rows("甲城2024年人口多少", [
    mkrow("甲城", definition="甲城2024年人口一百万"),
    mkrow("甲城", definition="甲城2023年人口九十万"),  # 同标题不同内容(实际同库不允许重名,此处仅测打分)
], "A4 数字一致vs冲突")

# A5 版本冲突
cmp_rows("九章2026年进展", [
    mkrow("九章", version="2020", definition="九章是量子计算原型机"),
    mkrow("九章四号", version="2026", definition="九章四号是最新的量子计算原型机"),
], "A5 版本冲突")

# A6 来源加权
cmp_rows("天问一号是什么", [
    mkrow("天问一号", source="用户导入"),
    mkrow("天问一号任务", source="https://www.cnsa.gov.cn/x"),
], "A6 来源加权(官网包含式)")

# A7 序号冲突「嫦娥一号」vs「嫦娥五号」
cmp_rows("嫦娥一号是什么", [
    mkrow("嫦娥五号", definition="嫦娥五号是探月工程返回器"),
    mkrow("嫦娥一号", definition="嫦娥一号是绕月卫星"),
], "A7 序号冲突")

# A8 伪专名：真实词+假编号后缀
cmp_rows("月亮二号是什么", [
    mkrow("月亮"),
    mkrow("月亮二号"),
], "A8 伪序号")

# A9 拼音输入混淆造成的形近: core_gap
cmp_rows("华龙一号是什么", [mkrow("蛟龙一号")], "A9 core_gap")
cmp_rows("蛟龙一号是什么", [mkrow("蛟龙二号"), mkrow("华龙一号")], "A9b")

# A10 标题包含但比率极小(2字标题嵌在长问句)
cmp_rows("我在了解关于朊病毒研究的最新国际进展动态", [mkrow("朊病毒")], "A10 长问句包含标题")
cmp_rows("朊病毒", [mkrow("朊病毒研究进展报告", definition="朊病毒研究进展报告汇编")], "A10b 反向包含")

# A11 数字后缀「X2024」伪概念 vs 标题本身带数字
cmp_rows("星弦引擎2024", [mkrow("星弦引擎"), mkrow("星弦引擎2024", definition="星弦引擎2024年版本")], "A11")
cmp_rows("星弦引擎2030", [mkrow("星弦引擎2024", definition="星弦引擎2024年版本")], "A11b 问2030答2024")

# A12 问句以阿拉伯数字+号结尾
cmp_rows("嫦娥3号是什么", [mkrow("嫦娥三号"), mkrow("嫦娥一号")], "A12 阿拉伯数字+号")

shutil.rmtree(tmp, ignore_errors=True)
print("\ntmp cleaned")
