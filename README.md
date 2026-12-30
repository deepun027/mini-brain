# MiniBrain · 最小可行知识问答原型

零第三方依赖的单文件中文知识问答原型：SQLite FTS5 预切 bigram 倒排召回 + 结构化词条 + 置信度阈值拒答 + AST 白名单沙盒 + 本地 token 鉴权。用最小实现对照重型多模块架构，验证"知识导入 / 拒答护栏 / 事实回复 / 可回归"这几条底线。

## 目录

```
mini_brain/
  mini_brain.py          # 单文件原型：词条库、召回、打分、拒答、沙盒、HTTP 工作台
  build_builtin_kb.py    # 从本地 Z-Hive 资产构建内置知识库 data/builtin_kb.sqlite3（需 Z-Hive 运行时）
  build_semantic_kb.py   # 构建语义泛化层 data/semantic_kb.sqlite3（拼音表/标题拼音键/语料同义/共现近邻，纯标准库）
  causal_seeds.json      # 人工校订的跨词条因果边（附原文证据句，重建不丢）
  feed_docs.py           # 把研习资料抽成结构化词条
  feed_math_master.py    # 解析 MATH-MASTER 公式 / 难题档案并入库
  mini_brain_eval.md     # 首轮实测报告（命中率、耗时、失败案例）
  _eval/
    web_feed_exp.py      # 联网搜索 → 结构化投喂 → 95 问前后对比
    regression_suite.py  # 固化拒答护栏 / 命中回归 / 因果 / 多跳 / 幂等断言
    synthetic_chain_suite.py  # 合成库链式推理专项覆盖（多跳/截断/属性跨跳/环检测）
    feed_chain_bridges.py     # 主库补充桥接词条并重建因果图
    web_feed_eval.md     # 联网投喂实测报告（修复前）
    web_feed_eval_v2.md  # 四条改进落地后的复测报告
    p0_facts_compare.md / p1_causal.md / p2_multihop.md / p3_causal_synthetic_chain.md
    qa_internal_test.md  # 内部 QA 缺陷报告（Q-01~Q-25）
    qa_repro.py / qa_fix_verify.py  # 缺陷复现集 / 修复验收（F-01~F-25）
    qa_fix_report.md     # 修复与回归报告
   lexicon_fix_verify.py  # 词典库（39,994 条 / 5398）修复验收
   lexicon_fix_report.md  # 词典库同步修复报告
   builtin_kb_verify.py   # 内置知识库 + 内置精确计算验收（56 项）
   builtin_kb_report.md   # 内置知识层落地报告
   semantic_kb_verify.py  # 语义泛化层验收（61 项：拼音纠错/语料同义/共现近邻/护栏/性能）
   semantic_kb_report.md  # 语义泛化层落地报告
```

## 快速开始

```bash
cd mini_brain
python mini_brain.py --selftest                 # 内置自测：19/19 命中 + 10/10 拒答
python mini_brain.py --serve --port 5392        # 本地工作台 http://127.0.0.1:5392（默认库自动挂载内置知识库）
python mini_brain.py --ask "100以内有多少个质数"  # 内置精确计算，不依赖投喂
python mini_brain.py --ask "贝叶斯公式是什么"
python mini_brain.py --feed "星弦引擎：一种虚构的柔性计算架构，代号 XC-7。"
python mini_brain.py --db data/your.sqlite3 --selftest   # 隔离库测试（不自动挂内置库）
python mini_brain.py --db data/your.sqlite3 --builtin data/builtin_kb.sqlite3 --ask "五谷丰登是什么意思"
python build_semantic_kb.py --force             # 重建语义层（首次联网下载 Unicode Unihan 读音表并缓存）
```

## 核心设计

1. **中文召回**：NFKC + casefold + 停用词 + 同音/同义归一后预切字符 bigram，写入 FTS5 unicode61 独立倒排表；查询用 bigram OR 召回候选，再在应用层精排。
2. **边界与冲突判定**：ASCII 缩写要求字母数字边界；中文短别名仅认精确/高占比；问句数字、中文序号、年份、核心专名冲突分别降权，防止「真实专名 + 伪造后缀」误命中。
3. **拒答护栏**：低于阈值 0.42 直接拒答，不泄露候选、不编造定义。
4. **事实回复**：事实型问句从 `features` 抽取最相关事实句；`feed(atomic=True)` 可按「一事实一条目」拆原子词条。
5. **来源与版本**：来源域名分级加权（机构官网 > 权威媒体 > 百科科普 > 用户导入），支持 `version` / `valid_from` / `confidence` 字段。
6. **严格幂等**：重复投喂内容未变时跳过 FTS 重写，变更重放后自动 `optimize` 合并倒排段。
7. **结构化事实与比较**：`term_facts` 从正文抽取数值/单位/年份并按属性归一；`compare` 支持多对象数值比较，缺属性直接拒答。
8. **因果解释与多跳**：`term_relations` 抽显式/隐含因果句；`term_links` 关系图 + `causal_seeds.json` 人工校订边；`try_multihop` 支持根本原因链（≤3 跳）、两实体因果路径、属性跨跳与弱提及链（明确标注非因果）。
9. **安全**：AST 白名单沙盒（禁 Import/Attribute/While/递归，步数熔断）；服务仅绑定 127.0.0.1 并校验 `X-Token`。
10. **内置知识层（只读回退）**：`data/builtin_kb.sqlite3`（21,694 条，10.88 MB）含 26 学科总览、118 个概念支柱（115 图谱 + 3 种子）、百科 15,452 / 成语 4,798 / 诗词 319 / 典籍 895 / 教程 86。`ask()` 顺序为「内置精确计算 → 用户主库（含比较/因果/多跳）→ 内置库回退」；内置百科/成语/诗词/典籍/教程只答释义类问法，事实追问（谁发明/哪一年/为什么…）与「短标题嵌进未知专名」均不硬答；命中响带 `evidence.layer="builtin"`。
11. **内置精确计算 `try_calc`**：质数计数/列举/求和/最大最小/第 n 个/判定（筛法 + 试除逐项验算）、质因数分解、最大公约数/最小公倍数、阶乘、乘方、平方根、受限 AST 四则运算；空库也可答，`intent="calc"`。
12. **语义泛化层（只读参考库 `data/semantic_kb.sqlite3`）**：纯标准库离线构建，含四张表——`pinyin`（Unihan kMandarin 44,355 字无声调拼音）、`title_py`（三库 42,808 个标题的精确拼音键 65,867 条单音节通配键）、`alias`（7,981 条语料同义边：词典 redirect / 又称俗称句式 / 短释义并列，支持两跳传递）、`related`（16,636 条 PMI 共现近邻）。`ask(..., semantic=...)` 在词法 `_ask_kb` 前做精确别名/拼音纠错（避免 4 万条词典库 OOV 全表精排），主库只有模糊命中或无命中时再走内置库 + 语义兜底；命中带 `semantic{type,from,to,label}` 与 `matched_by` 前缀，纠错/别名封顶 0.90，共现近邻封顶 0.75 且回复首行标注「语义近邻，非严格同义」。真词同音不误纠（问句本身是任一词库标题时跳过拼音纠错）、带数字问句跳过近邻、内置语料事实追问门控不被语义层绕过；不传 `semantic` 时保持旧链路完全不变。

## 回归结果（2026-12-30）

| 项目 | 结果 |
|---|---|
| 内置自测 | 命中 19/19，未知拒答 10/10，FTS/事实/比较/因果/多跳 OK |
| 联网投喂 95 问 | 新增概念 36/36，变体 20/20，旧知识 18/18 零退化 |
| 拒答护栏 | 10/12 → 10/12（与基线持平，新增误命中 0） |
| 固化回归集 | 拒答 23/25（剩 2 条基线既有），命中 74/74，因果 9/9，主库多跳 7/7，合成库链式推理 18/18，幂等 OK |
| 内部 QA 缺陷 | 25/25 已修复（P0 1 / P1 11 / P2 13），`qa_fix_verify.py` 25/25 PASS；回归与两批联网评测不退化 |
| 词典库（5398） | 升级六表、39994 词条/FTS 一致、facts 177、relations/links 按词典域跳过；`lexicon_fix_verify.py` 35/35 PASS |
| 内置知识层 | `builtin_kb.sqlite3` 21,694 条 / 10.88 MB；`builtin_kb_verify.py` 56/56 PASS（空库+内置命中 9/9、拒答门控 11/11、内置计算 21/21、主库优先与护栏 3/3）；既有回归与 5392/5398 HTTP 全部通过 |
| 语义泛化层 | `semantic_kb.sqlite3` 13.22 MB（拼音 44,355 字 / 标题拼音键 42,808 / 同义边 7,981 / 共现近邻 16,636）；`semantic_kb_verify.py` 61/61 PASS；主库语义命中平均 50ms/问、词典库语义纠错平均 1.1ms/问；既有回归（自测/QA/词典/内置/固化回归 23/25·74/74·9/9·7/7·18/18）全部保持；86 条回归问句在服务链路（内置+语义）下旧有结果零变化（仅 7 条无内置时拒答的查询由内置库按原逻辑作答） |

## 说明

- 所谓"训练"实为**知识导入**：写入结构化词条与倒排索引，不更新模型权重。
- 因果解释依赖显式/隐含因果句式与人工校订边；多跳链路受真实语料覆盖限制，链式算法由 `_eval/synthetic_chain_suite.py` 合成库专项覆盖。
- 词典域（中文维基词典 / HiveLexicon，如 5398 词典库）只做字词检索：保留 facts 抽取，**不建因果边与提及图、不做 compare/因果/多跳**；单字查询用 SQL `LIKE` 预筛 + 精确复核。
- 内置库由本地 Z-Hive 资产只读抽取生成，运行时不需要 Z-Hive/torch；torch 小模型权重不移植（意图分流/计算由规则路由 + `try_calc` 替代）。
- 定制独立库默认隔离、不自动挂内置库；需要时显式加 `--builtin data/builtin_kb.sqlite3`，`--no-builtin` 可关闭回退。
- 语义泛化层同样不入 Git（`data/semantic_kb.sqlite3`），重建见 `build_semantic_kb.py`：拼音来自 Unicode Unihan（首次构建联网下载到 `data/cache/Unihan.zip`，已 gitignore），同义边与共现近邻来自本地三库语料，均为规则/统计离线抽取，不含神经网络权重；拼音表取 Unihan 主读音（多音字只保留主读音），共现近邻是统计关联而非严格同义。
- 运行时数据库与投喂语料不入库，请按 `feed_*.py` 脚本自行构建；内置库不入 Git，重建见 `build_builtin_kb.py`（需本地 Z-Hive 运行时与不入库的 `_zpak_read.py`）。
