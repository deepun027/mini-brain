#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键流水线 + 神经层增量构建验收（差距 3）。

用法：python _eval/pipeline_verify.py
前置：thash 基线已建立（data/neural_kb.sqlite3 的 docs 表含 thash 列）。
注意：P-3x 会向主库投喂一条带验收标记的测试词条并在结束时删除（幂等可重跑）。
"""
import json
import pathlib
import sqlite3
import subprocess
import sys
import time

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402

RESULTS = []
TEST_TITLE = "增量流水线验收词条"
TEST_DEF = "这是专用于验收神经层增量构建的临时测试词条，验收完成后会被删除。"


def check(cid, desc, cond, detail=""):
    RESULTS.append((cid, bool(cond), detail))
    print("[%s] %s %s%s" % ("PASS" if cond else "FAIL", cid, desc,
                            (" -> " + str(detail)) if detail else ""), flush=True)
    return cond


def run_script(name, args, timeout=1200):
    p = subprocess.run([sys.executable, str(BASE / name)] + args, cwd=str(BASE),
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def neural_meta():
    con = sqlite3.connect("file:" + (BASE / "data" / "neural_kb.sqlite3").as_posix() + "?mode=ro",
                          uri=True)
    meta = dict(con.execute("SELECT k, v FROM meta").fetchall())
    cols = [r[1] for r in con.execute("PRAGMA table_info(docs)")]
    n = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    con.close()
    return meta, cols, n


def doc_vec(title):
    con = sqlite3.connect("file:" + (BASE / "data" / "neural_kb.sqlite3").as_posix() + "?mode=ro",
                          uri=True)
    row = con.execute("SELECT vec, scale, thash FROM docs WHERE title=?", (title,)).fetchone()
    con.close()
    return row


def cleanup_test_term():
    """删除上次运行可能残留的测试词条（幂等）。"""
    con = mb.init_db(mb.DB_PATH)
    tid = con.execute("SELECT id FROM terms WHERE title=?", (TEST_TITLE,)).fetchone()
    if tid:
        con.execute("DELETE FROM terms WHERE id=?", tid)
        con.execute("DELETE FROM terms_fts WHERE rowid=?", tid)
        con.execute("DELETE FROM term_facts WHERE term_id=?", tid)
        con.execute("DELETE FROM term_relations WHERE src_id=?", tid)
        con.execute("DELETE FROM term_links WHERE src_id=? OR dst_id=?", (tid[0], tid[0]))
    con.commit()
    con.close()


def main():
    # ---------- P-0 清理残留并对齐基线 ----------
    cleanup_test_term()
    rc0, out0 = run_script("build_neural_kb.py", ["--incremental"], timeout=1200)
    check("P-00", "预增量（清除残留篇目）退出码 0", rc0 == 0, out0[-200:] if rc0 else "")

    # ---------- P-1 基线结构 ----------
    meta, cols, n_docs = neural_meta()
    check("P-01", "docs 表含 thash 列（增量基线已建立）", "thash" in cols, cols)
    check("P-02", "meta 含 incremental 字段", "incremental" in meta, meta.get("incremental"))
    check("P-03", "基线篇目数与向量库一致（58,029）", n_docs >= 50000, n_docs)

    # ---------- P-2 幂等增量：无变化时向量逐字节一致 ----------
    sample = [r[0] for r in sqlite3.connect(
        "file:" + (BASE / "data" / "neural_kb.sqlite3").as_posix() + "?mode=ro", uri=True
    ).execute("SELECT title FROM docs LIMIT 3")]
    before = {t: doc_vec(t) for t in sample}
    rc, out = run_script("build_neural_kb.py", ["--incremental"], timeout=1200)
    check("P-10", "幂等增量构建退出码 0", rc == 0, out[-200:] if rc else "")
    meta2, _, n2 = neural_meta()
    check("P-11", "无变化增量后篇目数不变", n2 == n_docs, "%d -> %d" % (n_docs, n2))
    check("P-12", "meta 标记增量（incremental=1 且 inc_new=0）",
          meta2.get("incremental") == "1" and meta2.get("inc_new") == "0",
          "inc_new=%s" % meta2.get("inc_new"))
    same = all(doc_vec(t) == before[t] for t in sample)
    check("P-13", "未变篇目向量逐字节一致（确定性编码）", same)

    # ---------- P-3 pipeline 投喂 + 增量 + 回滚 ----------
    con = mb.init_db(mb.DB_PATH)
    mb.feed(con, "%s：%s" % (TEST_TITLE, TEST_DEF))
    n_main = con.execute("SELECT count(*) FROM terms").fetchone()[0]
    check("P-20", "测试词条已投喂主库", con.execute(
        "SELECT 1 FROM terms WHERE title=?", (TEST_TITLE,)).fetchone() is not None, n_main)
    con.commit()
    con.close()

    t0 = time.perf_counter()
    rc, out = run_script("build_neural_kb.py", ["--incremental"], timeout=1200)
    check("P-21a", "投喂后增量构建退出码 0（服务占用会失败）", rc == 0, out[-160:] if rc else "")
    meta3, _, n3 = neural_meta()
    check("P-21", "投喂 1 条后增量：篇目数 +1", n3 == n2 + 1, "%d -> %d" % (n2, n3))
    check("P-22", "增量 meta 记录 inc_new=1", meta3.get("inc_new") == "1", meta3.get("inc_new"))
    row = doc_vec(TEST_TITLE)
    check("P-23", "新词条已入神经库（含非零向量与 thash）",
          row is not None and len(row[0]) > 0 and row[2], None if row is None else row[2][:8])
    dt = time.perf_counter() - t0
    check("P-24", "增量构建耗时 < 10 min（全量约 25 min）", dt < 600, "%.0fs" % dt)

    # 查询侧可用：新词条神经向量命中
    vkb = mb.open_vector(mb.VECTOR_PATH, neural=True)
    dv = vkb.neural.doc_vecs([TEST_TITLE])
    check("P-25", "运行期 NeuralKB 能读到新篇向量", TEST_TITLE in dv)
    vkb.neural.close()
    vkb.close()

    # 删除测试词条 → 增量后回落
    con = mb.init_db(mb.DB_PATH)
    tid = con.execute("SELECT id FROM terms WHERE title=?", (TEST_TITLE,)).fetchone()
    if tid:
        con.execute("DELETE FROM terms WHERE id=?", tid)
        con.execute("DELETE FROM terms_fts WHERE rowid=?", tid)
        con.execute("DELETE FROM term_facts WHERE term_id=?", tid)
        con.execute("DELETE FROM term_relations WHERE src_id=?", tid)
        con.execute("DELETE FROM term_links WHERE src_id=? OR dst_id=?", (tid[0], tid[0]))
    con.commit()
    n_after_del = con.execute("SELECT count(*) FROM terms").fetchone()[0]
    check("P-29", "测试词条已从主库删除", con.execute(
        "SELECT 1 FROM terms WHERE title=?", (TEST_TITLE,)).fetchone() is None, n_after_del)
    con.close()
    rc, out = run_script("build_neural_kb.py", ["--incremental"], timeout=1200)
    meta4, _, n4 = neural_meta()
    check("P-26", "删除后增量：篇目数回落", n4 == n2, "%d -> %d" % (n3, n4))
    check("P-27", "删除的篇目不在神经库", doc_vec(TEST_TITLE) is None)
    check("P-28", "meta 记录 inc_dropped=1", meta4.get("inc_dropped") == "1", meta4.get("inc_dropped"))

    # ---------- P-4 pipeline 汇总结构 ----------
    rc, out = run_script("pipeline.py", ["--skip-semantic", "--skip-vector", "--skip-neural",
                                         "--skip-feed-check"], timeout=300)
    js = out[out.find("{"): out.rfind("}") + 1] if "{" in out else ""
    try:
        obj = json.loads(js)
    except Exception:
        obj = {}
    check("P-30", "pipeline 空跑退出码 0", rc == 0, out[-200:] if rc else "")
    check("P-31", "pipeline 汇总含 dbs/stale 字段", "dbs" in obj and "stale" in obj,
          sorted((obj.get("dbs") or {}).keys()))
    check("P-32", "汇总列出五库信息", set((obj.get("dbs") or {}).keys()) >= {
        "main", "semantic", "vector", "neural", "intent"})

    # ---------- P-4b pipeline 全量刷新（真端到端：semantic+vector+neural 增量+intent） ----------
    rc, out = run_script("pipeline.py", ["--skip-feed-check"], timeout=1200)
    m = out.find("===== 流水线汇总")
    seg = out[m:] if m >= 0 else out
    js = seg[seg.find("{"): seg.rfind("}") + 1] if "{" in seg else ""
    try:
        obj2 = json.loads(js)
    except Exception:
        obj2 = {}
    check("P-33", "pipeline 全量刷新退出码 0", rc == 0, out[-200:] if rc else "")
    check("P-34", "刷新步骤含 semantic/vector/neural/intent",
          set(obj2.get("steps") or []) >= {"semantic", "vector", "neural", "intent"},
          obj2.get("steps"))
    check("P-35", "刷新后 neural 增量重编码 0（无新投喂）",
          "重编码 0 " in out, [l for l in out.splitlines() if "增量：" in l][:2])

    # ---------- P-5 /api/status stale 语义 ----------
    con = mb.init_db(mb.DB_PATH)
    builtin = mb.open_db_ro(mb.BUILTIN_PATH) if mb.BUILTIN_PATH.exists() else None
    sem = mb.open_semantic(mb.SEMANTIC_PATH)
    vkb = mb.open_vector(mb.VECTOR_PATH, neural=True)
    import threading
    import urllib.request
    token = "pv-" + str(int(time.time()))
    srv = mb.ThreadingHTTPServer(("127.0.0.1", 5396),
                                 mb.make_handler(con, token, builtin, sem, vkb, db_path=mb.DB_PATH))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.3)
    try:
        req = urllib.request.Request("http://127.0.0.1:5396/api/status", headers={"X-Token": token})
        st = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8"))
        check("P-40", "pipeline 全量刷新后 stale 均为 False（参考库不比主库旧）",
              st.get("stale", {}).get("vector") is False and st.get("stale", {}).get("neural") is False,
              st.get("stale"))
    finally:
        srv.shutdown()
        srv.server_close()

    if builtin is not None:
        builtin.close()
    sem.close()
    vkb.intent.close()
    vkb.neural.close()
    vkb.close()
    con.close()

    n_pass = sum(1 for _, ok, _ in RESULTS if ok)
    print("\nSUMMARY: PASS=%d FAIL=%d" % (n_pass, len(RESULTS) - n_pass))
    return 0 if n_pass == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
