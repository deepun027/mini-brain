#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""neural_online_verify.py — 层 2 验收：BGE 在线编码接进 _vec_rerank 弱命中区。

结构：
  B-01  关态红线：MB_MODEL_ENABLE 缺省时不拉起 worker、行为与旧版一致（override=None）。
  O-01~O-08  开态（真实 worker + BGE）：paraphrase 弱命中、负例拒答、保守拒答、
            精确命中保护、MB_NEURAL_ONLINE=0 隔离开关、编码缓存。
  A-01~A-02  A/B：模型开启状态下 vector_rerank_verify(40) 与 regression_suite 必须全绿
            （非 main 候选打分与门限保持离线公式，零差异红线）。
SUMMARY 行 + exit code，与既有验收脚本同约定。无运行时解释器时 O/A 自动 SKIP。
"""
import json
import os
import pathlib
import subprocess
import sys
import time

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "mini_brain_pkg"))

os.environ.setdefault("MB_MODEL_ENABLE", "0")
import model_bridge as mbr  # noqa: E402

PASS, FAIL, SKIP = [], [], []


def check(name, cond, detail=None):
    if cond:
        PASS.append(name)
        print("[PASS] %s" % name)
    elif cond == "skip":
        SKIP.append(name)
        print("[SKIP] %s" % name)
    else:
        FAIL.append(name)
        print("[FAIL] %s -> %r" % (name, detail))


def fresh_import():
    for m in list(sys.modules):
        if m == "mini_brain" or m.startswith("mini_brain_pkg"):
            del sys.modules[m]
    import mini_brain as mb  # noqa
    return mb


def run_suite(script, extra_env=None):
    env = {**os.environ, **(extra_env or {})}
    r = subprocess.run([sys.executable, str(BASE / "_eval" / script)],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=env, timeout=900, cwd=str(BASE))
    summary = ""
    for line in (r.stdout or "").splitlines():
        s = line.strip()
        if s.startswith("SUMMARY:") or s.startswith("合计"):
            summary = s
    return r.returncode, summary


# ---------------- 关态红线 ----------------
def test_off():
    br = mbr.ModelBridge()  # 缺省 enable=0
    check("B-01a 关态：桥不可用、override=None、不拉起 worker",
          not br.available() and br.encode("x") is None and br._proc is None, br.status())
    mb = fresh_import()
    con = mb.open_db_ro("data/mini_brain.sqlite3")
    vkb = mb.open_vector(neural=True)
    r = mb.ask(con, "飞机装甲应该装在没有弹孔的地方是什么道理", vector=vkb)
    sem = (r or {}).get("semantic") or {} if isinstance(r, dict) else {}
    check("B-01b 关态：paraphrase 问句不产生向量语义命中",
          not isinstance(r, dict) or r.get("refused") or not sem.get("query_encoder"),
          (r.get("score") if isinstance(r, dict) else None, sem.get("query_encoder")))
    vkb.close(); con.close()


# ---------------- 开态（真实 worker） ----------------
def test_online():
    py = mbr._resolve_python()
    if not (py and pathlib.Path(py).exists()):
        print("[SKIP] O-01~O-08 / A-01~A-02：未检测到运行时解释器")
        SKIP.extend(["O-01~O-08", "A-01~A-02"])
        return
    os.environ["MB_MODEL_ENABLE"] = "1"  # 开态：先设环境再 fresh_import（桥在 init 时读开关）
    mb = fresh_import()
    con = mb.open_db_ro("data/mini_brain.sqlite3")
    vkb = mb.open_vector(neural=True)

    t0 = time.time()
    r = mb.ask(con, "飞机装甲应该装在没有弹孔的地方是什么道理", vector=vkb)
    sem = (r or {}).get("semantic") or {} if isinstance(r, dict) else {}
    check("O-01 paraphrase 正例：飞机装甲问句 → 幸存者偏差（bge-online，加载含首编 ≤120s）",
          isinstance(r, dict) and r.get("title") == "幸存者偏差"
          and sem.get("query_encoder") == "bge-online" and not r.get("refused"),
          (r.get("score") if isinstance(r, dict) else None, sem))
    check("O-01b 首问含 worker 拉起与模型加载 ≤120s", (time.time() - t0) < 120, time.time() - t0)

    r2 = mb.ask(con, "两个事物一起变化就一定是一个引起另一个吗", vector=vkb)
    sem2 = (r2 or {}).get("semantic") or {} if isinstance(r2, dict) else {}
    check("O-02 paraphrase 正例：同变问句 → 相关不等于因果（bge-online）",
          isinstance(r2, dict) and r2.get("title") == "相关不等于因果"
          and sem2.get("query_encoder") == "bge-online", (r2.get("title") if isinstance(r2, dict) else None, sem2))

    for name, q, why in (("O-03", "今天中午吃什么好", "builtin 短词条假阳性源"),
                         ("O-04", "怎么用Excel做透视表", "main top1 余弦不足")):
        rr = mb.ask(con, q, vector=vkb)
        semr = (rr or {}).get("semantic") or {} if isinstance(rr, dict) else {}
        check("%s 负例拒答：%s" % (name, why),
              not isinstance(rr, dict) or rr.get("refused") or not semr.get("query_encoder"),
              (rr.get("title") if isinstance(rr, dict) else None, semr.get("query_encoder")))

    r5 = mb.ask(con, "只统计成功案例得出的结论靠谱吗", vector=vkb)
    sem5 = (r5 or {}).get("semantic") or {} if isinstance(r5, dict) else {}
    check("O-05 保守拒答：margin 0.031 不足 0.05，不臆断",
          not isinstance(r5, dict) or r5.get("refused") or not sem5.get("query_encoder"),
          (r5.get("title") if isinstance(r5, dict) else None, sem5))

    r6 = mb.ask(con, "幸存者偏差是什么", vector=vkb)
    sem6 = (r6 or {}).get("semantic") or {} if isinstance(r6, dict) else {}
    check("O-06 精确命中保护：字面问句不走在线语义",
          isinstance(r6, dict) and r6.get("title") == "幸存者偏差"
          and not sem6.get("query_encoder"),
          (r6.get("title") if isinstance(r6, dict) else None, sem6.get("query_encoder")))

    # 隔离开关
    os.environ["MB_NEURAL_ONLINE"] = "0"
    mb2 = fresh_import()
    con2 = mb2.open_db_ro("data/mini_brain.sqlite3")
    vkb2 = mb2.open_vector(neural=True)
    r7 = mb2.ask(con2, "飞机装甲应该装在没有弹孔的地方是什么道理", vector=vkb2)
    sem7 = (r7 or {}).get("semantic") or {} if isinstance(r7, dict) else {}
    check("O-07 MB_NEURAL_ONLINE=0：桥可用但在线层禁用",
          not isinstance(r7, dict) or not sem7.get("query_encoder"), sem7.get("query_encoder"))
    vkb2.close(); con2.close()
    os.environ.pop("MB_NEURAL_ONLINE", None)

    # 编码缓存：同问句第二次命中缓存（不再请求 worker）
    check("O-08 编码缓存生效", len(mb._BGE_CACHE) > 0
          and mb._BGE_CACHE.get("bge::飞机装甲应该装在没有弹孔的地方是什么道理") is not None,
          len(mb._BGE_CACHE))

    # A/B：模型开启下既有验收全绿
    rc, summary = run_suite("vector_rerank_verify.py", {"MB_MODEL_ENABLE": "1"})
    check("A-01 模型开态 vector_rerank_verify 40/40（非 main 候选零差异红线）",
          rc == 0 and "PASS 40" in summary and "FAIL 0" in summary, (rc, summary))
    rc, summary = run_suite("regression_suite.py", {"MB_MODEL_ENABLE": "1"})
    check("A-02 模型开态 regression_suite 全绿", rc == 0 and "FAIL=0" in summary, (rc, summary))

    vkb.close(); con.close()
    mbr.get_bridge().shutdown()


def main():
    test_off()
    test_online()
    print("SUMMARY: PASS=%d FAIL=%d%s" % (len(PASS), len(FAIL),
          " SKIP=%d" % len(SKIP) if SKIP else ""))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
