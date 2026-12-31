# MiniBrain · 单文件中文知识问答原型

零第三方依赖（纯 Python 标准库）的单文件中文知识问答原型。核心是一条**分层的"检索-校验-拒答"链路**：词法精确匹配 → 语义泛化（拼音/同义/近邻）→ 向量语义重排（PPMI-SVD / 可选神经句向量）→ 置信度拒答，配合结构化事实、多对象比较、因果解释、多跳推理、多步问答规划与可选 LLM 生成桥接。用最小实现对照重型多模块架构，验证"知识导入 / 拒答护栏 / 事实回复 / 可回归"这几条底线。

> **一句话定位**：MiniBrain 不是"小号大模型"，而是大模型的互补件——它牺牲开放生成与零样本泛化，换来确定性、可溯源、可回归、零幻觉护栏。当前架构下最合理的终态就是 P2 这个方向：MiniBrain 做可信知识底座（检索/拒答/证据/grounding），大模型做语言组织与开放推理，两者通过 function calling 拼起来，正好覆盖各自的短板。

```
问句 → 会话上下文改写(指代/省略/比较省略)
     → 多步规划拆分(保守触发) → 逐步进入单问链路
     → 词法召回(FTS5 bigram 倒排 + 归一/别名) + 精排打分
     → 语义层纠错(拼音/语料同义/共现近邻)
     → 向量层全量重排(PPMI-SVD，可选 --neural bge-small 句向量)
     → 内置知识层回退(26 学科 21,694 条，只读) + 内置精确计算
     → 置信度阈值拒答(0.42，不泄露候选、不编造)
     → (可选) LLM 只组织语言，grounding 校验数字与专名
```

## 目录

```
mini_brain/
  mini_brain.py          # 单文件原型：词条库、召回、打分、拒答、沙盒、HTTP 工作台
  build_builtin_kb.py    # 构建内置知识库 data/builtin_kb.sqlite3（需 Z-Hive 运行时）
  build_semantic_kb.py   # 构建语义泛化层 data/semantic_kb.sqlite3（纯标准库）
  build_vector_kb.py     # 构建向量语义层 data/vector_kb.sqlite3（构建期需 numpy/scipy）
  build_neural_kb.py     # 构建神经向量层 data/neural_kb.sqlite3（构建期需 torch/transformers）
  llm_bridge.py          # LLM 生成桥接：MiniBrain 做检索/拒答/证据，LLM 只组织语言（纯标准库）
  causal_seeds.json      # 人工校订的跨词条因果边（附原文证据句，重建不丢）
  feed_docs.py           # 把研习资料抽成结构化词条
  feed_math_master.py    # 解析 MATH-MASTER 公式 / 难题档案并入库
  feed_zhive_assets.py   # Z-Hive 精简版语料导入
  mini_brain_eval.md     # 首轮实测报告（命中率、耗时、失败案例）
  _eval/                 # 各层验收脚本 + 报告（见下表）
    regression_suite.py            # 固化拒答护栏/命中回归/因果/多跳/幂等断言
    synthetic_chain_suite.py       # 合成库链式推理专项覆盖（多跳/截断/环检测）
    qa_repro.py / qa_fix_verify.py # 内部 QA 25 条缺陷复现 / 修复验收
    lexicon_fix_verify.py          # 词典库（39,994 条）修复验收 35 项
    builtin_kb_verify.py           # 内置知识层验收 56 项
    semantic_kb_verify.py          # 语义泛化层验收 61 项
    vector_kb_verify.py            # 向量语义层验收 51 项
    vector_rerank_verify.py        # 向量全量重排/纠错验收 40 项
    multiturn_verify.py            # 多轮会话上下文验收 48 项
    p0p1p2_verify.py               # 多步规划 + 神经向量 + LLM 桥接验收 55 项
    web_feed_exp.py                # 联网搜索 → 结构化投喂 → 95 问前后对比
    各层配套 *_report.md / p0_facts_compare.md / p1_causal.md / p2_multihop.md 等
```

## 快速开始

```bash
cd mini_brain
python mini_brain.py --selftest                 # 内置自测：19/19 命中 + 10/10 拒答
python mini_brain.py --serve --port 5392        # 本地工作台 http://127.0.0.1:5392（默认库自动挂载内置知识库）
python mini_brain.py --chat                      # 命令行多轮会话：接着问「它有什么特征」「为什么」「和地球比哪个大」
python mini_brain.py --ask "100以内有多少个质数"  # 内置精确计算，不依赖投喂
python mini_brain.py --ask "幽门螺杆菌是什么？它为什么不会被胃酸杀死"   # 多步规划：两步作答
python mini_brain.py --ask "用来画圆的工具是什么" --db data/zh_lexicon.sqlite3  # 向量语义重排命中圆规
python mini_brain.py --neural --ask "用来画圆的工具是什么" --db data/zh_lexicon.sqlite3  # 神经向量命中圆规
python mini_brain.py --ask-llm "五谷丰登是什么意思"   # 配置 MB_LLM_BASE_URL 走 LLM，未配置抽取式降级
python mini_brain.py --feed "星弦引擎：一种虚构的柔性计算架构，代号 XC-7。"
python mini_brain.py --db data/your.sqlite3 --selftest   # 隔离库测试（不自动挂内置库）
python build_semantic_kb.py --force             # 重建语义层（首次联网下载 Unihan 并缓存）
python build_vector_kb.py                       # 重建向量层（约 26 s）
python build_neural_kb.py --force               # 重建神经向量层（约 25 min CPU）
```

服务端接口：`POST /api/ask`（可选 `session`）、`GET /api/session`、`POST /api/session/reset`、`POST /api/ask_llm`、`GET /api/tool/schema`、`GET /api/status`；均需 `X-Token`，仅绑定 127.0.0.1。

## 核心设计

### 检索主链路

1. **中文召回**：NFKC + casefold + 停用词 + 同音/同义归一后预切字符 bigram，写入 FTS5 unicode61 独立倒排表；bigram OR 召回候选，应用层精排。ASCII 缩写要求字母数字边界；中文短别名仅认精确/高占比；数字、序号、年份、核心专名冲突分别降权，防「真实专名 + 伪造后缀」误命中。
2. **拒答护栏**：低于阈值 0.42 直接拒答，不泄露候选、不编造定义；硬冲突封顶 0.30。
3. **事实回复与比较**：事实型问句从 `features` 抽取最相关事实句；`term_facts` 抽数值/单位/年份按属性归一；`compare` 支持多对象数值比较，缺属性直接拒答。
4. **因果解释与多跳**：`term_relations` 抽显式/隐含因果句（「使/让/加热后」等句式）；`term_links` 关系图 + `causal_seeds.json` 人工校订边；`try_multihop` 支持根本原因链（≤3 跳）、两实体因果路径、属性跨跳与弱提及链（明确标注非因果）。
5. **来源与版本**：来源域名分级加权，支持 `version / valid_from / confidence` 字段；重复投喂内容未变时严格幂等跳过 FTS 重写。

### 语义泛化层（`data/semantic_kb.sqlite3`，13.22 MB，只读）

纯标准库离线构建，四张表：`pinyin`（Unihan 44,355 字无声调拼音）、`title_py`（42,808 标题的精确拼音键）、`alias`（7,981 条语料同义边，支持两跳传递）、`related`（16,636 条 PMI 共现近邻）。在词法精排前做精确别名/拼音纠错（避免 4 万条词典库 OOV 全表扫描）；纠错/别名封顶 0.90，共现近邻封顶 0.75 并标注「语义近邻，非严格同义」；真词同音不误纠、带数字问句跳过近邻、内置事实追问门控不被绕过。

### 向量语义层（`data/vector_kb.sqlite3`，30.12 MB，只读）

`build_vector_kb.py` 离线构建（构建期 numpy/scipy，运行期零依赖）：三库 58,029 篇「标题+定义」按运行期一致的 FMM 切词；44,022 词做 PPMI-SVD k=96 → int8 词向量，29,307 个 df=1 低频实词只入倒排/覆盖率（如「画圆」→圆规）；句向量 = 标题 token×1.8 + 定义 token SIF 加权池化；同义扩展 `nbr` 来自同义词词林（仅 OOV 查询词取 top-3 降权）。运行期 `VectorKB` 懒加载 trie（0.37 s），综合分 `0.45·cos + 0.55·覆盖率`。

向量层已从单一回退升级为**全量重排/纠错**：统一护栏 `_vec_gate`（≥2 实词、覆盖率下限按词数分级、`cos≥0.55`、综合分≥0.72、间隔≥0.04；解释/比较/数字问句不进入）→ `_vec_rerank` 复核候选：词法无答案等价回退、描述式问句里「标题包含」的误命中按整句语义纠正（如「具有细胞核的生物是什么」`细胞核`→`真核生物`，附 `semantic.replaced`）；精确命中永不改写；回复标注「向量语义检索，非字面一致」。词典库 100 条完形 Top-1 从 88 提升到 95。

### 内置知识层（`data/builtin_kb.sqlite3`，10.88 MB，只读）

26 学科总览 + 118 概念支柱 + 百科 15,452 / 成语 4,798 / 诗词 319 / 典籍 895 / 教程 86，共 21,694 条。`ask()` 顺序为「内置精确计算 → 用户主库（含比较/因果/多跳）→ 内置库回退」；百科/成语/诗词/典籍/教程只答释义类问法，事实追问（谁发明/哪一年/为什么…）与「短标题嵌进未知专名」不硬答，命中带 `evidence.layer="builtin"`。

**内置精确计算 `try_calc`**：质数计数/列举/求和/判定（筛法+逐项试除验算）、质因数分解、gcd/lcm、阶乘、乘方、开方、受限 AST 四则运算；空库也可答，`intent="calc"`。

### 多轮会话上下文

`ask(..., session=Session)` 为多轮入口（`session=None` 完全旧行为）。`Session` 记录最近 12 轮与当前主题（比较聚合/计算/拒答不覆盖主题），`SessionStore` 进程内 LRU(256) 线程安全。`_ctx_resolve` 只做三类保守改写：指代（`它有什么特征`→`火星有什么特征`）、纯省略追问（`为什么`）、比较省略（`和地球比哪个大`）；轻量清洗不做同音归一。命中附 `context{kind,from,resolved,topic,turn}`。会话只存内存，不写库。

### P0 · 多步问答规划

`_plan_parts` 保守拆分复合问句：「A 和 B 分别是什么」「X 的 A 和 B 分别是什么」、按 ？！换行切多句（每段需疑问词）、按 。；; 切句（每段需疑问词收尾）、逗号后接省略追问。拆不准一律不拆，单问句行为零变化；`_ask_plan` 逐步调用原单问链路并维护局部主题解析「它/为什么」等省略；失败步骤显式标注「未收录/未命中（不编造）」，全失败保持拒答；返回 `intent="plan"` + `plan.steps`，回复为 `【多步问答 · N 步】` 分步答案。

### P1 · 神经向量层（`data/neural_kb.sqlite3`，74.70 MB，只读，默认关闭）

`build_neural_kb.py` 离线用 `BAAI/bge-small-zh-v1.5`（512 维）编码 58,029 篇 + 73,329 词条（与向量层同词表/idf），int8 每行 scale 量化；运行期 `NeuralKB` 只读懒加载，`--neural` 开启后 `_vec_search` 自动走句向量查表池化 + int8 点积 cos，覆盖率沿用原倒排；护栏阈值 `sc≥0.64 / 间隔≥0.07`（PPMI 为 0.72/0.04），其余护栏与门控全部沿用。实测词典库描述式问法 9/9、完形 100 条 PPMI 95→96；单问约 83 ms，冷启动首查约 0.65 s。默认不启用，PPMI 旧路径零变化。

### P2 · LLM 生成桥接（`llm_bridge.py`，纯标准库）

MiniBrain 做检索/拒答/证据，LLM 只组织语言。`TOOL_SCHEMA` 提供 OpenAI function-calling 工具 `mini_brain_ask(query, session?)`；拒答时不调用 LLM；未配置/调用失败自动抽取式降级；配置 `MB_LLM_BASE_URL / MB_LLM_API_KEY / MB_LLM_MODEL / MB_LLM_TIMEOUT` 后走 OpenAI 兼容 `/chat/completions`，输出经 `grounding_check`（答案中数字与引号内专名必须出现在证据中）校验，不通过则回退抽取式并保留 `llm_rejected / grounding.unsupported_*`。回复 `generator=llm|extractive|extractive(fallback)|none`。

### 安全

AST 白名单沙盒（禁 Import/Attribute/While/递归，步数熔断）；服务仅绑定 127.0.0.1 并校验 `X-Token`；所有参考库（内置/语义/向量/神经）只读打开。

## 回归结果

| 项目 | 结果 |
|---|---|
| 内置自测 | 命中 19/19，未知拒答 10/10，FTS/事实/比较/因果/多跳 OK |
| 联网投喂 95 问 | 新增概念 36/36，变体 20/20，旧知识 18/18 零退化 |
| 固化回归集 | 拒答 23/25（剩 2 条基线既有），命中 74/74，因果 9/9，主库多跳 7/7，合成库链式推理 18/18，幂等 OK |
| 内部 QA 缺陷 | 25/25 已修复，`qa_fix_verify.py` 25/25 PASS；回归与两批联网评测不退化 |
| 词典库（5398） | 39994 词条/FTS 一致、facts 177；`lexicon_fix_verify.py` 35/35 PASS |
| 内置知识层 | 21,694 条 / 10.88 MB；`builtin_kb_verify.py` 56/56 PASS |
| 语义泛化层 | `semantic_kb_verify.py` 61/61 PASS；主库语义命中平均 50ms/问、词典库语义纠错平均 1.1ms/问 |
| 向量语义层 | `vector_kb_verify.py` 51/51 PASS；冷加载 0.37 s，单次检索 4–20 ms |
| 向量全量重排/纠错 | `vector_rerank_verify.py` 40/40 PASS；描述句纠错 6/6；词典库完形 Top-1 88→95；133 条完整链路旧版 vs 新版 0 差异 |
| 多轮会话上下文 | `multiturn_verify.py` 48/48 PASS；`session=None` 单轮逐字段不变 |
| P0+P1+P2 最小验证 | `p0p1p2_verify.py` 55/55 PASS（规划 21 / 神经向量 19 / LLM 桥接 15）；`--neural` 词典库描述式 9/9、完形 95→96、单问约 83 ms；P0 多步规划与不误拆负例全过；P2 mock LLM 忠实回答通过 grounding、幻觉被拦截、拒答不调用 LLM |

## 说明与已知边界

- 所谓"训练"实为**知识导入**：写入结构化词条与倒排索引，不更新模型权重。
- **数据文件不入 Git**：`data/*.sqlite3`（内置/语义/向量/神经/主库/词典库）、`data/cache/` 均在 `.gitignore`，请按对应 `build_*.py` / `feed_*.py` 自行构建。构建期依赖见各脚本头部注释（`build_vector_kb.py`、`build_neural_kb.py` 会自动切到 `MB_VEC_PY` / `MB_NEURAL_PY` 指定解释器或本地 Z-Hive 运行时），运行期一律只用标准库。
- 投喂新词条后需重跑对应构建脚本刷新语义/向量/神经参考库。
- 词典域（中文维基词典 / HiveLexicon，如 5398 词典库）只做字词检索：保留 facts 抽取，**不建因果边与提及图、不做 compare/因果/多跳**；单字查询用 SQL `LIKE` 预筛 + 精确复核。
- 多轮会话只存进程内存（重启即清空），主题只追踪最近一个词条实体；`compare` 仍只在主库域生效。
- P0 多步规划只做保守触发；部分命中时未命中子步显式提示、不编造。P2 grounding 是轻量校验（数字 + 引号专名），不是完整事实核验/蕴含判定。
- 已知边界：「陆地上最大的动物」PPMI 与神经向量层均未纠对（答犀牛）；「会变色的爬行动物」候选打平被拒、未命中变色龙；跨实体数值比较暂不覆盖内置百科实体。
- 内置库由本地 Z-Hive 资产只读抽取生成，运行时不需要 Z-Hive/torch；torch 小模型权重不移植（意图分流/计算由规则路由 + `try_calc` 替代）。
