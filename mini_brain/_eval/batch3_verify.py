# -*- coding: utf-8 -*-
"""第三批验收：工程化（模块包 + 单文件聚合 + 统一验收入口）+ 工作台三功能。

覆盖：
  A. 模块包与聚合产物：包可导入、符号集与单文件一致、聚合幂等、run_all 清单
  B. 知识图谱 /api/graph：命中/子串/未收录提示/深度边界/节点数上限
  C. 评测看板 /api/eval：运行统计（ask 后递增）、拒答计数、来源/领域分布、最近反馈
  D. 批量投喂 /api/feed_batch：逐条 added/updated、坏行跳过、summary 一致
  E. 工作台页面：tab 结构、图谱 SVG 容器、看板容器、批量投喂入口
  F. 包与单文件行为等价：同一问句两边 ask 结果一致

运行：python _eval/batch3_verify.py（使用主库副本 + 只读参考库，不写业务库）
"""
import copy
import hashlib
import http.client
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("[%s] %s%s" % ("PASS" if cond else "FAIL", name,
                         ("  -> " + str(detail)[:170]) if detail else ""))


PORT = 5396


def main():
    # ---------- A. 模块包与聚合产物 ----------
    import mini_brain as mb          # 单文件聚合产物
    import mini_brain_pkg            # 模块包
    from mini_brain_pkg import cli, ask as pkg_ask, server as pkg_server  # noqa: F401
    check("A-01 模块包可整体导入", mini_brain_pkg.__doc__ is not None)

    def top_syms(text):
        import ast as _ast
        syms = set()
        for n in _ast.parse(text).body:
            if isinstance(n, (_ast.FunctionDef, _ast.ClassDef)):
                syms.add(n.name)
            elif isinstance(n, _ast.Assign):
                for t in n.targets:
                    for x in ast_walk(t):
                        if isinstance(x, _ast.Name):
                            syms.add(x.id)
        return syms

    def ast_walk(node):
        yield node
        for c in iter_child_nodes(node):
            yield from ast_walk(c)

    def iter_child_nodes(node):
        import ast as _ast
        for name, value in _ast.iter_fields(node):
            if isinstance(value, _ast.AST):
                yield value
            elif isinstance(value, list):
                for v in value:
                    if isinstance(v, _ast.AST):
                        yield v

    pkg_dir = BASE / "mini_brain_pkg"
    pkg_syms = set()
    for f in pkg_dir.glob("*.py"):
        if f.stem != "__main__":
            pkg_syms |= top_syms(f.read_text(encoding="utf-8"))
    single = (BASE / "mini_brain.py").read_text(encoding="utf-8")
    check("A-02 聚合产物含包全部顶层符号", pkg_syms <= top_syms(single),
          sorted(pkg_syms - top_syms(single))[:6])

    # 聚合幂等：重跑 build_singlefile.py 后内容 hash 不变
    h1 = hashlib.sha256(single.encode("utf-8")).hexdigest()
    r = subprocess.run([sys.executable, str(BASE / "build_singlefile.py")],
                       capture_output=True, text=True, timeout=600)
    h2 = hashlib.sha256((BASE / "mini_brain.py").read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    check("A-03 build_singlefile 可重跑且产物稳定", r.returncode == 0 and h1 == h2,
          (r.stdout or r.stderr)[-120:])

    rl = subprocess.run([sys.executable, str(BASE / "run_all.py"), "--list"],
                        capture_output=True, text=True, timeout=60)
    names = [l.strip() for l in rl.stdout.splitlines() if l.strip().endswith(".py")]
    check("A-04 run_all 清单完整（含 batch3 共 15 个）", rl.returncode == 0 and len(names) >= 15
          and "batch3_verify.py" in names,
          len(names))
    check("A-05 run_all --quick 清单 5 个",
          subprocess.run([sys.executable, str(BASE / "run_all.py"), "--quick", "--list"],
                         capture_output=True, text=True).stdout.count("\n") == 5)

    # 包模式默认路径必须与单文件一致（BUG 修复回归：曾指向 mini_brain_pkg/data）
    rpath = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0, '.'); from mini_brain_pkg import config; print(config.BASE)"],
        capture_output=True, text=True, cwd=str(BASE), timeout=60)
    check("A-06 包模式 BASE 与单文件一致（指向 mini_brain/ 而非包内）",
          rpath.returncode == 0 and rpath.stdout.strip().endswith("mini_brain"),
          rpath.stdout.strip() or rpath.stderr[-120:])

    # ---------- 准备临时主库 + 服务 ----------
    tmp = tempfile.mkdtemp(prefix="mb_b3_")
    tmp_db = pathlib.Path(tmp) / "main.sqlite3"
    shutil.copy2(BASE / "data" / "mini_brain.sqlite3", tmp_db)
    con = mb.init_db(tmp_db)
    vec = mb.open_vector(BASE / "data" / "vector_kb.sqlite3")
    sem = mb.open_semantic()
    bi = mb.open_db_ro(BASE / "data" / "builtin_kb.sqlite3")
    token = "b3test-token"
    handler = mb.make_handler(con, token, builtin=bi, semantic=sem, vector=vec, db_path=tmp_db)
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.3)

    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
    HDR = {"X-Token": token, "Content-Type": "application/json"}

    def GET(path):
        from urllib.parse import quote
        conn.request("GET", quote(path, safe="/?&=%"), headers={"X-Token": token})
        return json.loads(conn.getresponse().read().decode("utf-8"))

    def POST(path, obj):
        conn.request("POST", path, body=json.dumps(obj, ensure_ascii=False).encode("utf-8"), headers=HDR)
        return json.loads(conn.getresponse().read().decode("utf-8"))

    try:
        # 找一个有 term_links 边的词条作图谱用例
        row = con.execute(
            "SELECT t.title FROM terms t JOIN term_links l ON l.src_id=t.id LIMIT 1").fetchone()
        root = row["title"] if row else con.execute("SELECT title FROM terms LIMIT 1").fetchone()["title"]

        # ---------- B. 知识图谱 ----------
        g = GET("/api/graph?term=" + root.replace(" ", "%20") + "&depth=2")
        check("B-01 /api/graph 命中根词条", g.get("ok") and g.get("term") == root, g.get("error"))
        check("B-02 /api/graph 返回节点与边结构", isinstance(g.get("nodes"), list)
              and len(g["nodes"]) >= 1 and isinstance(g.get("edges"), list),
              "%s nodes/%s edges" % (len(g.get("nodes", [])), len(g.get("edges", []))))
        check("B-03 /api/graph 节点含 title/domain/depth 字段",
              all({"title", "domain", "depth"} <= set(n) for n in g.get("nodes", [])))
        check("B-04 /api/graph 深度 clamp（99 → 3）",
              GET("/api/graph?term=%s&depth=99" % root.replace(" ", "%20")).get("depth") == 3)
        miss = GET("/api/graph?term=" + "___不存在词条xyz___")
        check("B-05 /api/graph 未收录词条 404 提示", not miss.get("ok")
              and "未收录" in str(miss.get("error")))

        # ---------- C. 评测看板 ----------
        e0 = GET("/api/eval")
        check("C-01 /api/eval runtime 字段齐全",
              {"queries", "refused", "avg_ms", "uptime_s", "feeds"} <= set(e0.get("runtime", {})))
        check("C-02 /api/eval status 与 /api/status 一致",
              e0.get("status", {}).get("terms") == GET("/api/status").get("terms"))
        check("C-03 /api/eval sources/domains/recent_feedback 结构",
              all("source" in s and "n" in s for s in e0.get("sources", []))
              and all("domain" in s and "n" in s for s in e0.get("domains", []))
              and all({"query", "definition", "auto_added"} <= set(f)
                      for f in e0.get("recent_feedback", [])))
        q_before = e0["runtime"]["queries"]
        r1 = POST("/api/ask", {"text": "星弦引擎是什么"})
        e1 = GET("/api/eval")
        check("C-04 ask 后 runtime.queries 递增且拒答计数正确",
              e1["runtime"]["queries"] == q_before + 1
              and e1["runtime"]["refused"] == e0["runtime"]["refused"] + (1 if r1.get("refused") else 0),
              "queries %s→%s" % (q_before, e1["runtime"]["queries"]))

        # ---------- D. 批量投喂 ----------
        fb = POST("/api/feed_batch", {"text": "第三批测试词甲：只用于第三批验收的临时词条，特征是含甲。\n"
                                                 "第三批测试词乙：只用于第三批验收的临时词条，特征是含乙。\n"
                                                 "这不是一条有效词条\n",
                                      "source": "b3验收"})
        st_map = {i["title"]: i["status"] for i in fb.get("items", [])}
        check("D-01 feed_batch 逐条 added",
              st_map.get("第三批测试词甲") == "added" and st_map.get("第三批测试词乙") == "added",
              st_map)
        check("D-02 feed_batch 坏行进 skipped_lines",
              len(fb.get("skipped_lines", [])) >= 1, fb.get("skipped_lines"))
        check("D-03 feed_batch summary 与逐条一致",
              fb["summary"]["added"] == 2
              and fb["summary"]["added"] + fb["summary"]["updated"] + fb["summary"]["skipped"]
              == len(fb["items"]))
        fb2 = POST("/api/feed_batch", {"text": "第三批测试词甲：幂等更新的定义，特征是更新后仍可答。", "source": "b3验收"})
        check("D-04 feed_batch 重复投喂幂等 updated",
              {i["title"]: i["status"] for i in fb2["items"]}.get("第三批测试词甲") == "updated"
              and fb2["summary"]["updated"] == 1, fb2["summary"])
        ask_fb = POST("/api/ask", {"text": "第三批测试词甲是什么"})
        check("D-05 批量投喂后词条可答", not ask_fb.get("refused")
              and ask_fb.get("title") == "第三批测试词甲", ask_fb.get("title"))
        # BUG 修复回归：「仅解析预览」必须不写库
        n_before = con.execute("SELECT count(*) FROM terms").fetchone()[0]
        pv = POST("/api/feed_batch", {"text": "预览专用词条丙：只解析不写入的验收词条，特征是含丙。",
                                      "source": "b3验收", "preview": True})
        n_after = con.execute("SELECT count(*) FROM terms").fetchone()[0]
        check("D-06 feed_batch preview 不写库且 status=preview",
              pv.get("preview") is True and n_after == n_before
              and all(i["status"] == "preview" for i in pv["items"]),
              "terms %s→%s" % (n_before, n_after))

        # ---------- E. 工作台页面 ----------
        conn.request("GET", "/", headers={"X-Token": token})
        page = conn.getresponse().read().decode("utf-8")
        check("E-01 页面含四个 tab",
              all(x in page for x in ['data-t="ask"', 'data-t="feed"', 'data-t="graph"', 'data-t="eval"']))
        check("E-02 页面含图谱渲染容器", 'id="gsWrap"' in page and "renderGraph" in page)
        check("E-03 页面含评测看板容器", 'id="ekpis"' in page and "loadEval" in page)
        check("E-04 页面含批量投喂入口", "/api/feed_batch" in page and 'id="bfBtn"' in page)
        check("E-05 页面不再泄漏 __TOKEN__ 占位符", "__TOKEN__" not in page)

        # ---------- F. 包与单文件等价 ----------
        q = "雾铃草是啥意思"
        r_pkg = pkg_ask.ask(con, q, builtin=bi, semantic=sem, vector=vec)
        r_single = mb.ask(con, q, builtin=bi, semantic=sem, vector=vec)
        check("F-01 包与单文件 ask 结果一致",
              r_pkg.get("title") == r_single.get("title")
              and round(float(r_pkg.get("score", 0)), 3) == round(float(r_single.get("score", 0)), 3),
              "%s vs %s" % (r_pkg.get("title"), r_single.get("title")))
        check("F-02 包与单文件拒答行为一致",
              bool(r_pkg.get("refused")) == bool(r_single.get("refused")))
    finally:
        srv.shutdown()
        conn.close()
        try:
            con.close()
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n===== 第三批验收 SUMMARY: PASS=%d FAIL=%d =====" % (len(PASS), len(FAIL)))
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
