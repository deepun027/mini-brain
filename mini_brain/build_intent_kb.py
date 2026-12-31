#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建意图 exemplar 库 data/intent_kb.sqlite3（意图分流模型化：近邻分类补正则的位）。

- 意图信号主要在问式虚词里（什么/为什么/是谁/怎么回事…），这些词被向量层停用词过滤、
  不在 neural_kb 词表——因此本脚本额外用 bge 编码 ~160 个问式词/功能字/<NUM> 存入
  framevocab 表，运行期查表优先级：framevocab → neural_kb 词表（运行期不需要 torch）。
- exemplar：每类意图若干问句模板，以实体池展开成多条 exemplar 并**逐模板均值池化**
  （消掉实体语义、只留问式信号）；切词用 mini_brain._intent_fmm（与运行期同规则，改动须同步）。
- 正则优先：意图近邻只在正则没覆盖或正则误判时按阈值（min_cos/min_margin）补位。
- 构建期需要 torch/transformers（自动切 Z-Hive 运行时或 MB_NEURAL_PY，与 build_neural_kb.py 相同）。
"""
import argparse
import array
import json
import math
import os
import pathlib
import sqlite3
import sys
import time

BASE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import mini_brain as mb  # noqa: E402
import build_neural_kb as bn  # noqa: E402  (复用 HF 环境 / 模型加载 / 编码函数)

DATA = BASE / "data"
DEFAULT_OUT = DATA / "intent_kb.sqlite3"
NEURAL_DB = DATA / "neural_kb.sqlite3"
VECTOR_DB = DATA / "vector_kb.sqlite3"
DEFAULT_MODEL = bn.DEFAULT_MODEL
RUNTIME_CANDIDATES = [
    os.environ.get("MB_NEURAL_PY") or "",
    "D:/Desktop/Z-Hive_v1.1_子脑开箱即用版/runtime/python.exe",
    str(BASE / "runtime" / "python.exe"),
]


def _ensure_runtime():
    """构建期需要 torch/transformers；探测逻辑与 build_neural_kb 相同，但 re-exec 必须指向本脚本
    （直接复用 bn._ensure_runtime 会 execv 到 build_neural_kb.py 触发神经库重建）。"""
    try:
        import numpy  # noqa: F401
        import torch  # noqa: F401
        import transformers  # noqa: F401
        return
    except Exception:
        pass
    if os.environ.get("MB_NEURAL_REEXEC") == "1":
        raise SystemExit("构建意图库需要 numpy/torch/transformers：请用装好这些的 Python 运行"
                         "（或设置环境变量 MB_NEURAL_PY 指向该解释器）。运行期不需要它们。")
    for cand in RUNTIME_CANDIDATES:
        if cand and pathlib.Path(cand).exists():
            os.environ["MB_NEURAL_REEXEC"] = "1"
            os.execv(cand, [cand, str(pathlib.Path(__file__).resolve())] + sys.argv[1:])
    raise SystemExit("未找到可用的 torch/transformers 构建环境：请安装，或用 MB_NEURAL_PY 指定解释器。")

# 中性实体池：跨领域、常见，用于把模板展开成多条 exemplar 后均值池化（消实体偏置）
ENTITIES = ["圆规", "幽门螺杆菌", "质数", "光合作用", "长城", "咖啡因",
            "通货膨胀", "黑洞", "胰岛素", "敦煌"]
ENTITIES_B = ["DNA", "火山", "柠檬酸", "指南针", "望远镜", "卫星", "抗生素", "锂电池"]

# 问式词/功能字表（构建期用 bge 编码存 framevocab，运行期查表；运行期切词同样用到这些词）
FRAME_WORDS = [
    # 问式多字词
    "什么", "什么意思", "是什么意思", "啥意思", "是什么", "是啥", "是个啥", "是个什么东西",
    "什么东西", "啥东西", "什么叫", "指的是什么", "指的是", "指什么", "什么概念", "什么意思呀",
    "定义", "含义", "意思", "概念", "介绍", "解释", "解释一下", "讲讲", "说说", "谈一谈",
    "介绍一下", "简单介绍", "到底是什么", "分别是什么", "是怎么回事", "是怎么回事儿",
    "为什么", "为啥", "为何", "为什么会出现", "为什么会有", "为什么会", "为什么能", "为什么重要",
    "为什么不容易", "怎么", "怎样", "如何", "怎么回事", "怎么形成的", "怎么产生的", "如何产生",
    "是怎么形成的", "是如何产生的", "是怎么工作的", "怎么工作", "怎么用", "怎么使用", "怎么样",
    "原因", "原因是什么", "成因", "形成原因", "产生原因", "背后的原理", "原理", "原理是什么",
    "形成", "产生", "发生", "导致", "造成", "影响", "起作用", "来源", "由来", "由来是什么",
    "用途", "用处", "作用", "功能", "有什么用", "有什么用途", "有什么作用", "有什么用处",
    "有什么功能", "是干什么用的", "是干嘛用的", "是干什么的", "是用来做什么的", "能用来干什么",
    "干嘛", "干什么", "用来", "什么时候会用到", "工作原理", "是怎么运作的", "工作", "运作", "运行", "运转",
    "是谁", "谁", "谁发明的", "谁发现的", "谁提出的", "谁写的", "谁创建的", "谁修的", "谁造的",
    "发明", "发现", "提出", "创造", "创建", "作者", "作者是谁", "创始人", "创始人是谁",
    "哪一年", "哪年", "哪一年发现的", "什么时候", "何时", "什么时候出现的", "最早出现在什么时候",
    "出现", "诞生", "诞生于何时", "出自", "出自哪里", "哪里", "在哪里", "发源地", "年代", "历史",
    "有多少年的历史", "有哪些", "有什么", "哪些", "有多少", "是多少", "是几", "多少个",
    "区别", "区别是什么", "不同", "不同点", "差异", "相同点", "共同点", "优势", "劣势", "缺点",
    "对比", "相比", "相比起来", "比较", "比较一下", "哪个", "哪一个", "哪种", "哪个更好",
    "哪个更大", "哪个更", "更好", "更大", "更强", "还是", "和", "与", "跟", "比", "比起来",
    "分别", "各自", "孰优孰劣", "有什么区别", "有什么不同", "有什么差异", "有什么相同点",
    # 计算问式
    "质数", "素数", "质因数", "分解质因数", "最大公约数", "最小公倍数", "公约数", "公倍数",
    "阶乘", "平方根", "算术平方根", "立方", "立方根", "次方", "乘方", "因数", "约数", "倍数",
    "等于", "等于多少", "等于几", "是多少", "是不是", "是不是质数", "判定", "以内", "第几",
    "第几个", "最大", "最小", "加", "减", "乘", "除", "加上", "减去", "乘以", "除以",
    "求", "计算", "算", "结果", "答案",
    # 数字归并 token 与常见功能字
    "<NUM>",
    "的", "了", "是", "有", "会", "能", "被", "把", "让", "使", "在", "于", "对", "为", "和",
    "个", "些", "这", "那", "它", "们", "吗", "呢", "吧", "啊", "呀", "哦", "嘛", "呗", "哦",
    "很", "更", "最", "都", "也", "就", "还", "又", "再", "才", "只", "请", "给我", "我", "你",
    "他", "她", "看", "下", "一下", "一种", "一个", "一些", "种", "类", "条", "位", "名",
    "讲", "说", "谈", "聊", "问", "想", "知道", "了解", "告诉", "到底", "究竟", "到底怎么样",
    "干", "搞", "弄", "做", "用", "工", "造", "修", "盖", "建",
    "用来做什么", "做什么", "做什么的", "干嘛的", "干什么用的",
]

# 意图模板库：{x} 按实体池展开、按模板均值池化；calc 为直接例句（数字本身是意图信号）
INTENT_TEMPLATES = {
    "definition": [
        "{x}是什么",
        "{x}是什么意思",
        "{x}指的是什么",
        "{x}是个什么东西",
        "什么叫{x}",
        "{x}的定义",
        "给我解释一下{x}",
        "简单介绍一下{x}",
        "{x}是个啥",
        "{x}是怎么回事",
        "讲讲{x}",
        "{x}是什么概念",
        "{x}的含义是什么",
        "请问{x}是什么",
        "{x}到底指的是什么",
        "说说{x}是什么",
    ],
    "usage": [
        "{x}是干什么用的",
        "{x}有什么用途",
        "{x}有什么作用",
        "{x}是用来做什么的",
        "{x}能用来干什么",
        "{x}的用途是什么",
        "{x}有什么用",
        "{x}的功能是什么",
        "{x}是用来干嘛的",
        "{x}有什么功能",
        "什么时候会用到{x}",
        "{x}有什么用处",
        "{x}是怎么工作的",
        "{x}是干嘛用的",
    ],
    "fact": [
        "{x}是谁发明的",
        "{x}是谁发现的",
        "{x}是谁提出的",
        "{x}是什么时候出现的",
        "{x}是哪一年发现的",
        "{x}的作者是谁",
        "{x}是谁写的",
        "{x}诞生于何时",
        "{x}是在哪里出现的",
        "{x}的发源地在哪里",
        "{x}是谁创建的",
        "{x}最早出现在什么时候",
        "{x}出自哪里",
        "{x}的创始人是谁",
    ],
    "causal": [
        "{x}为什么会出现",
        "{x}是怎么形成的",
        "{x}产生的原因是什么",
        "{x}的原理是什么",
        "为什么会有{x}",
        "{x}是如何产生的",
        "{x}形成的原因",
        "{x}为什么重要",
        "{x}背后的原理是什么",
        "解释一下{x}为什么会发生",
        "{x}为什么能起作用",
        "{x}的成因是什么",
        "{x}为什么会造成这种影响",
        "{x}为什么不容易被破坏",
    ],
    "compare": [
        "{x}和{y}有什么区别",
        "{x}与{y}有什么不同",
        "{x}和{y}哪个更好",
        "{x}相比{y}有什么优势",
        "{x}跟{y}的区别是什么",
        "{x}和{y}哪个更大",
        "对比一下{x}和{y}",
        "{x}和{y}有什么相同点",
        "{x}与{y}有什么差异",
        "{x}和{y}比怎么样",
        "{x}和{y}哪个更常用",
    ],
    "calc": [
        "100以内有多少个质数",
        "100以内的质数有哪些",
        "12和18的最大公约数是多少",
        "6和8的最小公倍数",
        "7是不是质数",
        "97是质数吗",
        "84分解质因数",
        "144的算术平方根是多少",
        "5的阶乘等于多少",
        "2的10次方是多少",
        "123加456等于几",
        "1024除以8等于多少",
        "99乘13等于多少",
        "17减9等于几",
        "第20个质数是多少",
        "比100小的最大质数是几",
        "360一共有多少个因数",
        "8的立方是多少",
    ],
}


def _intent_pool(text, frame, tokv, dim):
    """与运行期 IntentKB.classify 完全同规则：_intent_fmm 切词去重 +
    framevocab 优先、neural 词表兜底，逐 token 向量均值归一。"""
    toks, seen = [], set()
    for t in mb._intent_fmm(str(text or ""), frame, tokv):
        if t not in seen:
            seen.add(t)
            toks.append(t)
    if not toks:
        return None, 0
    qv = [0.0] * dim
    n_hit = 0
    for t in toks:
        a = frame.get(t)
        if a is not None:
            vec = list(a)
        else:
            nt = tokv.get(t)
            if nt is None or nt[2] is None:
                continue
            arr = array.array("b")
            arr.frombytes(nt[2])
            s = float(nt[3])
            vec = [s * x for x in arr]
        n_hit += 1
        for i in range(dim):
            qv[i] += vec[i]
    n = math.sqrt(sum(x * x for x in qv))
    if n <= 1e-9 or n_hit == 0:
        return None, 0
    return [x / n for x in qv], len(seen)


def _mean_pool(vecs, dim):
    """多条 exemplar 向量均值后再归一化（模板级：消掉实体语义、只留问式信号）。"""
    if not vecs:
        return None
    m = [0.0] * dim
    for v in vecs:
        for i in range(dim):
            m[i] += v[i]
    n = math.sqrt(sum(x * x for x in m))
    if n <= 1e-9:
        return None
    return [x / n for x in m]


def build(out_path=DEFAULT_OUT, neural_db=NEURAL_DB, model_name=DEFAULT_MODEL,
          min_cos=0.50, min_margin=0.05):
    # torch 运行时切换（re-exec 指向本脚本）+ HF 环境复用 build_neural_kb（仅构建期需要）
    bn._setup_hf_env()
    _ensure_runtime()
    if not pathlib.Path(neural_db).exists():
        raise SystemExit("缺少 %s：实体向量从神经向量库词表读取，请先构建神经向量层" % neural_db)
    if not pathlib.Path(VECTOR_DB).exists():
        raise SystemExit("缺少 %s：请先运行 build_vector_kb.py" % VECTOR_DB)
    t0 = time.perf_counter()
    nk = mb.NeuralKB(neural_db)
    tokv = nk.tokens()
    dim = int(nk.dim)
    if dim <= 0:
        raise SystemExit("神经向量库 dim 异常")
    vkb = mb.open_vector(VECTOR_DB)
    if vkb is None:
        raise SystemExit("向量语义库无法打开：%s" % VECTOR_DB)
    vocab, _trie = vkb._ensure()
    print("词表 %d / 词向量 %d / dim=%d；编码问式词表 %d 项…" % (
        len(vocab), len(tokv), dim, len(FRAME_WORDS)), flush=True)
    tok, model = bn._load_model(model_name)
    fvecs = bn._encode(tok, model, FRAME_WORDS, 24, 64)
    frame = {}
    for w, v in zip(FRAME_WORDS, fvecs):
        frame[w] = array.array("f", [float(x) for x in v])
    print("问式词表编码完成 %.1fs；池化 exemplar…" % (time.perf_counter() - t0), flush=True)

    rows = []  # (intent, text, blob, kind, n_inst)
    for intent, templates in INTENT_TEMPLATES.items():
        for tpl in templates:
            if "{x}" in tpl or "{y}" in tpl:
                insts = []
                if "{y}" in tpl:
                    for x in ENTITIES:
                        for y in ENTITIES_B:
                            if y == x:
                                continue
                            insts.append(tpl.replace("{x}", x).replace("{y}", y))
                else:
                    insts = [tpl.replace("{x}", x) for x in ENTITIES]
                vecs = []
                for s in insts:
                    v, _ = _intent_pool(s, frame, tokv, dim)
                    if v is not None:
                        vecs.append(v)
                v = _mean_pool(vecs, dim)
                if v is None:
                    print("  跳过（无有效向量）：%s" % tpl, flush=True)
                    continue
                blob = array.array("f", v).tobytes()
                rows.append((intent, tpl, blob, "template-mean", len(vecs)))
            else:
                v, _ = _intent_pool(tpl, frame, tokv, dim)
                if v is None:
                    print("  跳过（无有效向量）：%s" % tpl, flush=True)
                    continue
                blob = array.array("f", v).tobytes()
                rows.append((intent, tpl, blob, "direct", 1))
        print("  [%s] %d 条 exemplar" % (intent, sum(1 for r in rows if r[0] == intent)), flush=True)

    counts = {k: sum(1 for r in rows if r[0] == k) for k in INTENT_TEMPLATES}
    n_inst = sum(r[4] for r in rows)
    meta = {
        "model": "bge-frame:" + model_name,
        "dim": str(dim),
        "intents": json.dumps(counts, ensure_ascii=False),
        "exemplars": str(len(rows)),
        "instances": str(n_inst),
        "framevocab": str(len(frame)),
        "pooling": "_intent_fmm(不过滤问式词, 数字→<NUM>) + framevocab 优先/neural 词表兜底均值；模板按实体展开后均值",
        "min_cos": str(min_cos),
        "min_margin": str(min_margin),
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    nk.close()
    vkb.close()

    out_path = pathlib.Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    if tmp.exists():
        tmp.unlink()
    con = sqlite3.connect(str(tmp))
    con.execute("PRAGMA journal_mode=OFF")
    con.execute("CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT)")
    con.execute("CREATE TABLE exemplars(intent TEXT, text TEXT, vec BLOB, kind TEXT, n_inst INTEGER)")
    con.execute("CREATE TABLE framevocab(term TEXT PRIMARY KEY, vec BLOB)")
    con.executemany("INSERT INTO exemplars VALUES (?,?,?,?,?)", rows)
    con.executemany("INSERT INTO framevocab(term, vec) VALUES (?,?)",
                    [(w, array.array("f", a).tobytes()) for w, a in frame.items()])
    con.executemany("INSERT INTO meta(k, v) VALUES (?, ?)", list(meta.items()))
    con.commit()
    con.close()
    if out_path.exists():
        out_path.unlink()
    os.replace(tmp, out_path)
    print("完成：%s（%d exemplar / %d 实例 / framevocab %d / %.2f KB，%.1fs）" % (
        out_path, len(rows), n_inst, len(frame), out_path.stat().st_size / 1024.0,
        time.perf_counter() - t0), flush=True)
    return out_path


def main():
    ap = argparse.ArgumentParser(description="构建意图 exemplar 库 data/intent_kb.sqlite3")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--neural-db", default=str(NEURAL_DB))
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--min-cos", type=float, default=0.50,
                    help="近邻接受下限：查询与 exemplar 的最低余弦")
    ap.add_argument("--min-margin", type=float, default=0.05,
                    help="近邻接受间隔：最优意图与次优意图的最低余弦差")
    args = ap.parse_args()
    build(args.out, args.neural_db, args.model, args.min_cos, args.min_margin)


if __name__ == "__main__":
    main()
