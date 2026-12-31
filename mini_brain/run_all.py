# -*- coding: utf-8 -*-
"""MiniBrain 统一验收入口：自动运行 _eval 下的全部正式验收脚本并汇总。

用法：
  python run_all.py              # 全量（15 个验收脚本；lexicon H 段依赖 5398 服务，未在线自动 SKIP）
  python run_all.py --quick      # 核心 5 个（回归/多轮/重排/持久化/保鲜）
  python run_all.py --list       # 仅列出脚本

判定：脚本退出码 0 且输出中 FAIL 计数为 0 视为通过；输出中的
「PASS=n FAIL=m」「合计 n 项：PASS x，FAIL y」等格式会被提取展示。
GUARD FAIL 为 regression_suite 基线既有（单文件拆分前即存在），单独标注不判失败。
"""
import argparse
import pathlib
import re
import subprocess
import sys
import time

BASE = pathlib.Path(__file__).resolve().parent

CORE = [
    "regression_suite.py",
    "multiturn_verify.py",
    "vector_rerank_verify.py",
    "session_persist_verify.py",
    "freshness_verify.py",
]
FULL = CORE + [
    "builtin_kb_verify.py",
    "semantic_kb_verify.py",
    "vector_kb_verify.py",
    "intent_verify.py",
    "pipeline_verify.py",
    "p0p1p2_verify.py",
    "lexicon_fix_verify.py",
    "qa_fix_verify.py",
    "synthetic_chain_suite.py",
    "batch3_verify.py",
    "scan_fix_verify.py",
    "round2_verify.py",
    "model_worker_verify.py",
    "neural_online_verify.py",
    "llm_local_verify.py",
]


def parse_result(out):
    """从输出提取 (PASS, FAIL) 计数，提取不到返回 (None, None)。"""
    m = re.search(r"PASS=(\d+)\s+FAIL=(\d+)", out)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"PASS\s*(\d+)[^\d]*FAIL\s*(\d+)", out)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"PASS\s+(\d+)，\s*FAIL\s+(\d+)", out)
    if m:
        return int(m.group(1)), int(m.group(2))
    return None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="只跑核心 5 个")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()
    scripts = CORE if args.quick else FULL
    if args.list:
        print("\n".join(scripts))
        return

    rows, total_pass = [], 0
    t_all = time.perf_counter()
    for name in scripts:
        p = BASE / "_eval" / name
        if not p.exists():
            rows.append((name, "MISSING", 0, 0, 0.0))
            continue
        t0 = time.perf_counter()
        try:
            r = subprocess.run([sys.executable, str(p)], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=600)
        except subprocess.TimeoutExpired:
            dt = time.perf_counter() - t0
            rows.append((name, "FAIL", 0, 0, dt))
            print("  %-32s %-6s pass=%-4s fail=%-3s %5.1fs%s" % (name, "TIMEOUT", 0, 0, dt, ""))
            continue
        dt = time.perf_counter() - t0
        out = (r.stdout or "") + (r.stderr or "")
        passed, failed = parse_result(out)
        guard_fail = out.count("GUARD FAIL")
        # 提取不到 SUMMARY 计数一律判 FAIL：无 SUMMARY 行的失败（如崩溃/断言失效）曾被静默放过
        ok = r.returncode == 0 and failed == 0 and "Traceback" not in out
        rows.append((name, "PASS" if ok else "FAIL", passed or 0, failed or 0, dt))
        if ok and passed:
            total_pass += passed
        print("  %-32s %-6s pass=%-4s fail=%-3s %5.1fs%s" % (
            name, rows[-1][1], passed, failed, dt,
            "  (GUARD FAIL %d = 基线既有)" % guard_fail if guard_fail else ""))

    print("\n===== run_all 汇总 =====")
    n_ok = sum(1 for r in rows if r[1] == "PASS")
    print("脚本: %d/%d 通过 | 验收项累计: %d | 总耗时 %.0fs" % (
        n_ok, len(rows), total_pass, time.perf_counter() - t_all))
    if n_ok != len(rows):
        for r in rows:
            if r[1] != "PASS":
                print("  [FAIL] %s" % r[0])
        sys.exit(1)


if __name__ == "__main__":
    main()
