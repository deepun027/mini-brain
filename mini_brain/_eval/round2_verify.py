#!/usr/bin/env python3
"""第二轮三方扫描修复验收（2026-12-31）：语义正确性 + 工程修复覆盖。

运行：python _eval/round2_verify.py
输出：SUMMARY: PASS=<n> FAIL=<m>
"""
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import mini_brain as mb  # noqa: E402

_PASS = [0]
_FAIL = [0]


def check(cid, name, cond, detail=""):
    if cond:
        _PASS[0] += 1
        print("PASS %s %s" % (cid, name))
    else:
        _FAIL[0] += 1
        print("FAIL %s %s  %s" % (cid, name, str(detail)[:160]))


def main():
    tmp = pathlib.Path(tempfile.mkdtemp())
    con = mb.init_db(tmp / "m.sqlite3")

    # ---------- T-1 比较方向词「冷」 ----------
    mb.feed(con, '[{"title":"南极","definition":"南极是地球最南端的大陆，","features":"年平均气温为零下60摄氏度。"},'
                 '{"title":"撒哈拉","definition":"撒哈拉是世界最大的热沙漠，","features":"夏季白天气温可达35摄氏度。"}]')
    r = mb.ask(con, "南极和撒哈拉哪个更冷")
    win = str(r.get("title") or "")
    check("T-01", "「哪个更冷」winner=南极（温度反向词）", "南极" in win and not r.get("refused"),
          "%s score=%s" % (win, r.get("score")))
    r = mb.ask(con, "南极和撒哈拉哪个更热")
    win = str(r.get("title") or "")
    check("T-01b", "「哪个更热」winner=撒哈拉", "撒哈拉" in win, win)

    # ---------- T-2 calc 除零守卫 ----------
    check("T-02", "0的-2次方 → 拒答不崩", mb.try_calc("0的-2次方") is None, mb.try_calc("0的-2次方"))
    check("T-02b", "0和0的最大公约数 → 拒答", mb.try_calc("0和0的最大公约数") is None)
    r = mb.try_calc("0和5的最小公倍数")
    check("T-02c", "0和5的最小公倍数 → 0（不崩）", r is None or "**0**" in r.get("reply", ""),
          (r or {}).get("reply", ""))

    # ---------- T-3 指代伪词守卫 ----------
    import mini_brain_pkg.session as ss
    from mini_brain_pkg.ask import ask as pkg_ask
    import mini_brain_pkg.kb as pkg_kb
    con3 = pkg_kb.init_db(tmp / "p.sqlite3")
    pkg_kb.feed(con3, "火星：火星是太阳系第四颗行星，特征是有稀薄大气。")
    s = ss.Session("t3")
    pkg_ask(con3, "火星是什么", session=s)
    r = pkg_ask(con3, "其它行星有哪些", session=s)
    ctx = r.get("context") or {}
    check("T-03", "「其它行星」不被「它」盲替换", ctx.get("resolved") != "其火星行星有哪些"
          and "其火星" not in str(ctx.get("resolved")), json.dumps(ctx, ensure_ascii=False)[:80])
    r = pkg_ask(con3, "它有什么特征", session=s)
    check("T-03b", "正常指代「它」仍改写", (r.get("context") or {}).get("kind") == "pronoun",
          r.get("context"))

    # ---------- T-4/T-5 plan 拆分白名单 ----------
    mb.feed(con, "长江：长江是中国最长河流，特征是全长6300公里。")
    mb.feed(con, "黄河：黄河是中国第二长河流，特征是全长5464公里。")
    mb.feed(con, "月球：月球是地球唯一天然卫星，特征是直径3476公里。")
    r = mb.ask(con, "长江是什么，黄河是什么")
    plan = r.get("plan") or {}
    check("T-04", "逗号并列完整问句拆 2 步", r.get("intent") == "plan" and len(plan.get("steps") or []) == 2,
          "%s %s" % (r.get("intent"), [st.get("title") for st in plan.get("steps") or []]))
    r = mb.ask(con, "长江是什么？月球呢")
    plan = r.get("plan") or {}
    check("T-05", "「月球呢」尾句拆 2 步", r.get("intent") == "plan" and len(plan.get("steps") or []) == 2,
          [st.get("title") for st in plan.get("steps") or []])

    # ---------- T-6 多字比较维度省略 ----------
    pkg_kb.feed(con3, '[{"title":"北京","definition":"北京是中国的首都，","features":"常住人口约2180万。"},'
                      '{"title":"上海","definition":"上海是中国最大城市，","features":"常住人口约2480万。"}]')
    s = ss.Session("t6")
    pkg_ask(con3, "上海是什么", session=s)
    r = pkg_ask(con3, "和北京比哪个人口多", session=s)
    check("T-06", "「哪个人口多」多字维度比较改写",
          (r.get("context") or {}).get("kind") == "compare",
          json.dumps(r.get("context") or {}, ensure_ascii=False)[:80])

    # ---------- T-7 grounding 单位归一 ----------
    import llm_bridge
    chk = llm_bridge.grounding_check("长江全长约6300千米。", "长江全长6300公里。")
    check("T-07", "公里→千米 归一后 grounded", chk["grounded"], chk)
    chk = llm_bridge.grounding_check("长江全长约5000千米。", "长江全长6300公里。")
    check("T-07b", "数字被换算篡改 → 不 grounded", not chk["grounded"], chk)

    # ---------- T-8 年份+属性问句不再误判伪概念 ----------
    r = mb.ask(con, "长江2024年的人口数据")
    check("T-08", "「词条+年份+属性」不硬拒（hard_conflict 解除）",
          not (r.get("ok") and r.get("score", 1.0) <= 0.30 and "编号后缀" in str(r.get("reason", ""))),
          "score=%s reason=%s" % (r.get("score"), r.get("reason")))

    # ---------- T-9 区间下界 ----------
    r = mb.try_calc("10到50以内有多少个质数")
    check("T-09", "「10到50以内」计 11 个（下界不丢）", r is not None and "**11" in r.get("reply", ""),
          (r or {}).get("reply", ""))

    # ---------- T-10 sandbox 字符串指数增长熔断 ----------
    r = mb.run_sandbox("s = 'a'\nfor i in range(10000):\n    s = s + s\nprint(len(s))")
    check("T-10", "s=s+s 指数增长被数据熔断拦截", not r.get("ok")
          and ("DATA_LIMIT" in r.get("error", "") or "STEP_LIMIT" in r.get("error", "")), r.get("error"))
    r = mb.run_sandbox("s = 'a' * 100\nprint(len(s))")
    check("T-10b", "常量乘法正常执行", r.get("ok") and r.get("prints") == ["100"], r)

    # ---------- T-11 版本一致加分（对照实验） ----------
    mb.feed(con, '[{"title":"九章四号","definition":"九章四号是量子计算原型机，特征是光量子。","version":"2026"}]')
    r_ok = mb.ask(con, "九章2026年进展")
    r_bad = mb.ask(con, "九章2019年进展")
    s_ok = float(r_ok.get("score") or 0)
    s_bad = float(r_bad.get("score") or 0)
    check("T-11", "版本一致得分 > 版本冲突得分（加分生效）", s_ok > s_bad,
          "一致=%s 冲突=%s" % (s_ok, s_bad))

    # ---------- T-12 run_all 严格判定 + 验收脚本 SUMMARY（静态） ----------
    ra = (BASE / "run_all.py").read_text(encoding="utf-8")
    check("T-12", "run_all 提取不到 SUMMARY 判 FAIL", "failed == 0" in ra and "failed in (0, None)" not in ra)
    rg = subprocess.run([sys.executable, str(BASE / "_eval" / "regression_suite.py")],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    check("T-12b", "regression_suite 输出 SUMMARY 行", "SUMMARY: PASS=" in rg.stdout,
          rg.stdout[-120:])
    sy = subprocess.run([sys.executable, str(BASE / "_eval" / "synthetic_chain_suite.py")],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    check("T-12c", "synthetic_chain_suite 输出 SUMMARY 行", "SUMMARY: PASS=" in sy.stdout)

    # ---------- T-13 build_neural 换模型自动全量（静态） ----------
    bn = (BASE / "build_neural_kb.py").read_text(encoding="utf-8")
    check("T-13", "增量沿用前校验旧库 model 一致",
          'old_meta.get("model", "")' in bn and "model 已变更" in bn)

    # ---------- T-14 pipeline 首次建库主路径不再被 revalidate SystemExit 中断 ----------
    empty_db = tmp / "fresh.sqlite3"
    p = subprocess.run([sys.executable, str(BASE / "pipeline.py"), "--db", str(empty_db),
                        "--skip-semantic", "--skip-vector", "--skip-neural"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       cwd=str(BASE), timeout=120)
    check("T-14", "空库 pipeline 退出码 0（revalidate 异常被吞进汇总）", p.returncode == 0,
          (p.stderr or p.stdout)[-150:])

    # ---------- T-15 失效恒真断言已移除 ----------
    fv = (BASE / "_eval" / "freshness_verify.py").read_text(encoding="utf-8")
    sv = (BASE / "_eval" / "session_persist_verify.py").read_text(encoding="utf-8")
    check("T-15", "F-10/S-22 不再恒真",
          'check("F-10"' in fv and "          True," not in fv.split('check("F-10"')[1][:200]
          and "          True," not in sv.split('check("S-22"')[1][:200])

    con.close()
    con3.close()
    shutil.rmtree(tmp, ignore_errors=True)
    print("SUMMARY: PASS=%d FAIL=%d" % (_PASS[0], _FAIL[0]))
    return 0 if _FAIL[0] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
