#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键知识流水线：投喂 → 语义层 → 向量层 → 神经向量层（增量）。

把此前需要手动串联的「投喂后刷新三层参考库」收敛成一条命令：

    python pipeline.py --feed-file 知识.txt          # 投喂 + 全部重建（神经层增量，秒级）
    python pipeline.py                              # 不投喂，只刷新三层参考库
    python pipeline.py --neural-full                # 神经层强制全量重建（换模型/首次建 thash 基线）
    python pipeline.py --skip-semantic --skip-vector  # 只跑神经层增量

步骤：
  1) feed（可选）：文本/文件 → 主库（mini_brain.feed，严格幂等）
  2) semantic：build_semantic_kb.py --force（纯标准库，重建快）
  3) vector：build_vector_kb.py（构建期 numpy/scipy，约 26 s）
  4) neural：build_neural_kb.py --incremental（正文 md5 未变的篇目沿用旧向量，只编码新增/变更；
     旧库缺 thash 列时自动退回全量建立基线；--neural-full 强制全量）
  5) 汇总：各库词条数 / 大小 / mtime，并给出主库是否比参考库新（stale）的提示

子构建脚本会按需自动切到带依赖的解释器（MB_VEC_PY / MB_NEURAL_PY 或本地 Z-Hive 运行时），
本脚本本身只用标准库。
"""
import argparse
import json
import pathlib
import subprocess
import sys
import time

BASE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

SEMANTIC_DB = BASE / "data" / "semantic_kb.sqlite3"
VECTOR_DB = BASE / "data" / "vector_kb.sqlite3"
NEURAL_DB = BASE / "data" / "neural_kb.sqlite3"
INTENT_DB = BASE / "data" / "intent_kb.sqlite3"


def _run(name, args, step, t0):
    print("[%s] $ python %s %s" % (step, name, " ".join(args)), flush=True)
    p = subprocess.run([sys.executable, str(BASE / name)] + args, cwd=str(BASE))
    if p.returncode != 0:
        raise SystemExit("[%s] 构建失败（exit %d），流水线中止" % (step, p.returncode))
    print("[%s] 完成 %.1fs" % (step, time.perf_counter() - t0), flush=True)


def _db_info(path):
    p = pathlib.Path(path)
    if not p.exists():
        return None
    try:
        import sqlite3
        con = sqlite3.connect("file:" + p.as_posix() + "?mode=ro", uri=True)
        n = con.execute("SELECT count(*) FROM terms").fetchone()[0]
        con.close()
    except Exception:
        n = None
    return {"path": str(p), "mb": round(p.stat().st_size / 1048576.0, 2),
            "terms": n, "mtime": p.stat().st_mtime}


def main():
    ap = argparse.ArgumentParser(description="MiniBrain 一键知识流水线（投喂 → 三层参考库刷新）")
    ap.add_argument("--db", default=str(BASE / "data" / "mini_brain.sqlite3"),
                    help="主库路径（投喂目标，默认 data/mini_brain.sqlite3）")
    ap.add_argument("--feed", default=None, help="投喂文本（多行词条，与 --feed-file 二选一）")
    ap.add_argument("--feed-file", default=None, help="从文件投喂词条")
    ap.add_argument("--skip-feed-check", action="store_true", help="跳过投喂参数校验提示")
    ap.add_argument("--skip-semantic", action="store_true", help="跳过语义层重建")
    ap.add_argument("--skip-vector", action="store_true", help="跳过向量层重建")
    ap.add_argument("--skip-neural", action="store_true", help="跳过神经向量层增量")
    ap.add_argument("--skip-revalidate", action="store_true", help="跳过投喂前的保鲜巡检")
    ap.add_argument("--neural-full", action="store_true",
                    help="神经向量层强制全量重建（默认增量；换模型或首次建 thash 基线时用）")
    args = ap.parse_args()

    t_all = time.perf_counter()
    summary = {"steps": []}

    # 0) 保鲜巡检（差距6）：投喂/重建前先扫过期与低置信词条，计数进汇总
    if not args.skip_revalidate:
        try:
            import revalidate
            rep = revalidate.scan(args.db)
            summary["revalidate"] = {"counts": rep["counts"],
                                     "expired_titles": [x["title"] for x in rep["expired"]][:20],
                                     "low_conf_titles": [x["title"] for x in rep["low_conf"]][:20]}
            summary["steps"].append("revalidate")
            c = rep["counts"]
            print("[revalidate] 过期 %d / 低置信 %d / 可重抓 %d（共 %d 条）"
                  % (c["expired"], c["low_conf"], c["refreshable"], c["total"]), flush=True)
            if c["expired"]:
                print("[revalidate] 过期词条示例：%s（运行 revalidate.py --report 查看全量）"
                      % "、".join(x["title"] for x in rep["expired"][:5]), flush=True)
        except (Exception, SystemExit) as e:
            # revalidate.scan 对缺列/不存在库抛 SystemExit（BaseException），首次建库主路径不能因此中断
            summary["revalidate"] = {"error": str(e)[:160]}

    # 1) 投喂（可选）
    if args.feed or args.feed_file:
        if args.feed:
            txt = args.feed
        else:
            # Windows 记事本默认 GBK/ANSI 编码：utf-8 失败时回退 gb18030，避免直接崩溃
            try:
                txt = pathlib.Path(args.feed_file).read_text(encoding="utf-8")
            except UnicodeDecodeError:
                try:
                    txt = pathlib.Path(args.feed_file).read_text(encoding="gb18030")
                    print("[feed] %s 非 UTF-8，已按 GBK 解码" % args.feed_file, flush=True)
                except UnicodeDecodeError as e:
                    raise SystemExit("[feed] 无法解码 %s（utf-8/gb18030 均失败）：%s" % (args.feed_file, e))
        t0 = time.perf_counter()
        import mini_brain as mb
        db_path = pathlib.Path(args.db)
        con = mb.init_db(db_path)
        try:
            r = mb.feed(con, txt)
        finally:
            con.close()
        summary["feed"] = r
        summary["steps"].append("feed")
        print("[feed] 完成 %.1fs：%s" % (time.perf_counter() - t0, json.dumps(r, ensure_ascii=False)),
              flush=True)
    elif not args.skip_feed_check:
        print("[feed] 未提供 --feed/--feed-file，跳过投喂（只刷新参考库）", flush=True)

    # 2) 语义层（纯标准库，重建快）
    if not args.skip_semantic:
        t0 = time.perf_counter()
        _run("build_semantic_kb.py", ["--force"], "semantic", t0)
        summary["steps"].append("semantic")

    # 3) 向量层（构建期 numpy/scipy，脚本内部自动切解释器）
    if not args.skip_vector:
        t0 = time.perf_counter()
        _run("build_vector_kb.py", [], "vector", t0)
        summary["steps"].append("vector")

    # 4) 神经向量层（增量优先）
    if not args.skip_neural:
        t0 = time.perf_counter()
        if args.neural_full or not NEURAL_DB.exists():
            a = ["--force"]
        else:
            a = ["--incremental"]
        _run("build_neural_kb.py", a, "neural", t0)
        summary["steps"].append("neural")

    # 5) 意图库：问式词表/实体向量来自 neural_kb 词表，神经库重建后需同步重建（秒级、无需 torch）
    if not args.skip_neural and INTENT_DB.exists():
        t0 = time.perf_counter()
        _run("build_intent_kb.py", [], "intent", t0)
        summary["steps"].append("intent")

    # 6) 汇总 + 保鲜提示
    summary["dbs"] = {}
    for key, p in (("main", args.db), ("semantic", SEMANTIC_DB), ("vector", VECTOR_DB),
                   ("neural", NEURAL_DB), ("intent", INTENT_DB)):
        info = _db_info(p)
        if info:
            summary["dbs"][key] = info
    main_mt = summary["dbs"].get("main", {}).get("mtime", 0)
    # stale 判定与 /api/status 同口径：主库最新词条时间 vs 参考库 built_at。
    # 不能用文件 mtime——服务运行期间的任何写入（feedback 等）都会 touch 主库文件造成误报。
    def _ref_built(path):
        try:
            import sqlite3
            c2 = sqlite3.connect("file:" + pathlib.Path(path).as_posix() + "?mode=ro", uri=True)
            b = dict(c2.execute("SELECT k, v FROM meta").fetchall()).get("built_at") or ""
            c2.close()
            return time.mktime(time.strptime(b, "%Y-%m-%d %H:%M:%S"))
        except Exception:
            return 0.0
    main_created = 0.0
    try:
        import sqlite3
        c2 = sqlite3.connect("file:" + pathlib.Path(args.db).as_posix() + "?mode=ro", uri=True)
        main_created = float(c2.execute("SELECT COALESCE(max(created_at), 0) FROM terms").fetchone()[0] or 0)
        c2.close()
    except Exception:
        pass
    stale = {}
    for key in ("vector", "neural"):
        built = _ref_built(summary["dbs"].get(key, {}).get("path", ""))
        if main_created > 0 and built > 0:
            stale[key] = main_created > built
    summary["stale"] = stale

    print("\n===== 流水线汇总（%.1fs） =====" % (time.perf_counter() - t_all), flush=True)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    for key, bad in stale.items():
        if bad:
            print("提示：%s 参考库比主库旧，投喂后建议重跑 pipeline（本次已在流水线中刷新）" % key,
                  flush=True)


if __name__ == "__main__":
    main()
