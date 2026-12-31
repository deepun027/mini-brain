# 第一批改进落地报告：意图近邻分类（差距 1）+ 一键流水线与神经层增量（差距 3）

日期：2026-12-31　分支：main

## 背景

针对「与 Z-Hive 差距」清单中的差距 1（意图分流靠正则）与差距 3（投喂后参考库需手动逐个重建），
本批落地：

1. **意图 exemplar 近邻分类**：正则永远优先，近邻只在正则没覆盖或误判时按阈值补位。
2. **一键知识流水线**：投喂 → 语义层 → 向量层 → 神经层（增量）→ 意图库同步 → 汇总/保鲜提示。

## 一、意图近邻分类

### 设计要点

- **问式词表（framevocab）是关键**：意图信号集中在问式虚词（什么/为什么/是谁/怎么回事/干嘛…），
  而这些词在向量层构建期被停用词过滤、不在 neural_kb 词表里——直接用神经词表池化查询，
  问句只剩实体向量、意图信息全丢（探针实测 `toks=['圆规']`）。因此 `build_intent_kb.py`
  构建期用 bge 额外编码约 300 个问式词/功能字/`<NUM>` 存入意图库，运行期查表优先级
  `framevocab → neural_kb 词表`，运行期不需要 torch。
- **模板均值池化**：六类意图（释义/用途/事实/因果/比较/计算）共 87 条模板，每条按中性实体池
  （圆规/幽门螺杆菌/质数/光合作用/长城/咖啡因/通货膨胀/黑洞/胰岛素/敦煌 × DNA/火山/…）
  展开成 1,478 条实例后逐模板均值，消掉实体语义、只留问式信号。
- **运行期**：`IntentKB.classify(q, vkb)` —— `_intent_fmm`（不过滤问式词、数字归并 `<NUM>`、
  词表 FMM）切词去重 → 查表均值归一 → 与各意图 exemplar 余弦近邻 → top-1 意图 + margin。
  阈值 `min_cos=0.50 / min_margin=0.05`（校准：正确项 margin 0.054–0.337，噪声项 0.011–0.014，
  分离清晰）；单次分类约 11 ms。`--neural` 时随 `enable_neural` 自动挂载，`--no-intent` 可关。
- **接线（正则优先，三处补位）**：
  1. `_VEC_DESC_RE` 的 desc 判定：高置信 definition/usage（margin≥0.10）视为描述式问句；
  2. `_VEC_WHY_RE/_VEC_CMP_RE` 误拦：口语化释义/用途问句被「为什么/比较」正则误拦时放行向量重排；
  3. `_builtin_pass` 两处：事实正则误判放行 + **残余安全放行**——「实体 + 纯问式残余」的问句
     （冰箱是用来做什么的）绕过内置短标题残余冲突护栏；残余经 `_intent_fmm` 后含任何真实
     词表内容词（如 量子石榴石谐振腔 里的 石榴/谐振）则保持拦截，防伪造专名。
  意图放行同时以 `skip_set`（问式词∪停用词）跳过问式词的向量覆盖率统计，并把单实词门
  `_vec_gate(relax=True)` 放宽为 1 个实词（单实体问句的天然近邻间隔统一放宽到 0.04）。
  命中附 `matched_by` 标注 `意图近邻(usage, cos=0.83/margin=0.13): 残余安全放行内置语料`。

### 调试过程要点

- 初版用 `_vec_tokenize` 池化 → 问式词全被停用词过滤、31 例仅 11 例可用 → 引入 framevocab 后全通。
- `build_intent_kb.py` 复用 `build_neural_kb._ensure_runtime` 会 execv 到错误脚本 → 独立实现指向自身。
- `normalize()` 同音折叠（工作→工做）会干扰残余切词 → 残余判定改用 `plain_norm`。
- 放行标注最初挂在事实门分支、残余分支无标注 → 修正到残余分支。

### 验收（`_eval/intent_verify.py`，36/36 PASS）

- 结构：meta/framevocab≥100/六类 exemplar/`<NUM>` 归并（I-01~06）。
- 分类：31 个问句 31/31 正确、正确项最小 margin≥0.05、约 11 ms/问、噪声全回退正则（I-11~15）。
- 接线：无 vector 时 hint=None、`_hint_allows_desc` 阈值、残余安全正负例、skip_set（I-20~24）。
- 端到端：6 个旧链路拒答的口语化用途问法（冰箱是用来做什么的/火箭是干什么用的/电梯是用来
  做什么的/洗衣机有什么用/望远镜是怎么工作的/空调是用来干嘛的）全部命中内置库并带意图放行
  标注（I-30/31）；「黑洞是什么」/calc/因果/伪造专名/弱证据比较/多步规划路由零变化（I-32~37）。
- 接口：CLI `--intent`（含无神经回退提示）、`/api/status` 暴露 `intent/intent_intents/stale`、
  多轮指代追问不回归（I-40~60）。

## 二、一键流水线与神经层增量

### 设计要点

- `build_neural_kb.py --incremental`：docs 表新增 `thash`（正文 md5）。增量只重编码正文变化的
  篇目与新词条——词向量语义不随语料变化，旧词向量与 df/idf 直接沿用；删除的篇目自动剔除。
  旧库缺 thash 列时自动退回全量建立基线。meta 记录 `incremental/inc_kept/inc_new/inc_dropped/inc_new_terms`。
- `pipeline.py`：`--feed/--feed-file`（幂等投喂）→ `build_semantic_kb.py --force` →
  `build_vector_kb.py` → `build_neural_kb.py --incremental`（`--neural-full` 强制全量）→
  意图库同步 → JSON 汇总（五库 terms/大小/mtime + stale 提示）。
- `/api/status` 新增 `stale{vector,neural}`：主库 mtime 比参考库新（投喂后未刷新）时为 true。
  `make_handler` 增 `db_path` 参数。

### 验收（`_eval/pipeline_verify.py`，25/25 PASS）

thash 基线由 `build_neural_kb.py --force` 建立（58029 篇 / 75.55 MB / 1474 s）：

- 基线结构：docs 含 thash 列、meta 含 incremental（P-01~03）。
- 幂等增量：无变化时退出码 0、篇目数不变、`inc_new=0`、未变篇目向量**逐字节一致**（P-10~13）。
- 投喂/删除回滚：投喂 1 条 → 增量 +1 篇（inc_new=1，耗时 19 s，全量为 25 min）且运行期
  `NeuralKB` 可读到新篇向量；删除后增量回落 58029（inc_dropped=1），篇目不在库中（P-20~29）。
- pipeline 汇总：空跑退出码 0、汇总含 dbs（五库）/stale 字段；**全量刷新端到端**
  （semantic+vector+neural 增量+intent 同步）退出码 0、步骤齐全、刷新后 `/api/status` 的
  stale 均为 False（P-30~40）。
- 调试要点：初版旧库以 title 为键，跨库同名标题（14,656 篇）互相覆盖导致误重编码
  （inc_new=4892）→ 改为 (lib, title) 键后幂等；验收脚本清理 SQL 按 term_facts.term_id /
  term_links.src_id,dst_id / terms_fts.rowid 处理；pipeline 汇总 JSON 后跟提示行，提取需截到
  最后一个 `}`。

## 三、回归

- 默认链路（意图层未挂载）零变化：selftest、vector_kb_verify 51/51、vector_rerank_verify 40/40、
  multiturn_verify 48/48、semantic_kb_verify 61/61、builtin_kb_verify 56/56、lexicon_fix_verify 35/35、
  qa_fix_verify 25/25、regression_suite 23/25·74/74·9/9·7/7·18/18（2 条 GUARD 为基线既有）、
  synthetic_chain_suite 18/18。
- `--neural` 链路（意图层自动挂载）：`p0p1p2_verify.py` 55/55 PASS。

## 已知边界

- 意图 exemplar 为模板+实体池均值池化，泛化到全新句式依赖问式词命中；混合意图问句
  （margin<0.05，如 为什么水烧开会冒白气 与 黑洞为什么连光都逃不掉 在 fact/causal 边缘）
  一律回退正则，宁可不补位也不错路由。
- 意图放行只放宽到「单实体 + 纯问式残余」的问句；残余含真实内容词仍拦截。
- 神经层增量要求先建立 thash 基线（一次全量）；换模型需 `--force` 重建。
- 意图库与参考库均不入 Git，重建命令见 README。
