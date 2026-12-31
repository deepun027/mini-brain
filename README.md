# MiniBrain · 最小可行知识问答原型

零第三方依赖的单文件中文知识问答原型：SQLite FTS5 预切 bigram 倒排召回 + 结构化词条 + 置信度阈值拒答 + AST 白名单沙盒 + 本地 token 鉴权。用最小实现对照重型多模块架构，验证"知识导入 / 拒答护栏 / 事实回复 / 可回归"这几条底线。

## 目录

```
mini_brain/
  mini_brain.py          # 单文件原型：词条库、召回、打分、拒答、沙盒、HTTP 工作台
  build_builtin_kb.py    # 从本地 Z-Hive 资产构建内置知识库 data/builtin_kb.sqlite3（需 Z-Hive 运行时）
  build_semantic_kb.py   # 构建语义泛化层 data/semantic_kb.sqlite3（拼音表/标题拼音键/语料同义/共现近邻，纯标准库）
  build_vector_kb.py     # 构建向量语义层 data/vector_kb.sqlite3（PPMI-SVD 词向量 + 标题/定义句向量，构建期需 numpy/scipy）
  build_neural_kb.py     # 构建神经向量层 data/neural_kb.sqlite3（bge-small-zh-v1.5 句向量，构建期需 torch/transformers）
  llm_bridge.py          # P2 生成层桥接：MiniBrain 当检索/拒答/证据校验，LLM 只组织语言，纯标准库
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
   vector_kb_verify.py    # 向量语义层验收（51 项：结构/量化/切词一致/命中/拒答护栏/内置门控/HTTP/冷加载）
   vector_kb_report.md    # 向量语义层落地报告
   vector_rerank_verify.py # 向量全量重排/纠错验收（40 项：护栏/描述句纠错/负例/完形提升/集成/HTTP）
   vector_rerank_report.md # 向量全量重排/纠错落地报告
   multiturn_verify.py    # 多轮会话上下文验收（48 项：主题/解析/程序化多轮/HTTP/CLI）
   multiturn_report.md    # 多轮会话上下文落地报告
   p0p1p2_verify.py       # P0 多步规划 + P1 神经向量 + P2 LLM 桥接验收（55 项）
   p0p1p2_report.md       # P0+P1+P2 最小验证报告
```

## 快速开始

```bash
cd mini_brain
python mini_brain.py --selftest                 # 内置自测：19/19 命中 + 10/10 拒答
python mini_brain.py --serve --port 5392        # 本地工作台 http://127.0.0.1:5392（默认库自动挂载内置知识库）
python mini_brain.py --chat                      # 命令行多轮会话：接着问「它有什么特征」「为什么」「和地球比哪个大」
python mini_brain.py --ask "100以内有多少个质数"  # 内置精确计算，不依赖投喂
python mini_brain.py --ask "贝叶斯公式是什么"
python mini_brain.py --feed "星弦引擎：一种虚构的柔性计算架构，代号 XC-7。"
python mini_brain.py --db data/your.sqlite3 --selftest   # 隔离库测试（不自动挂内置库）
python mini_brain.py --db data/your.sqlite3 --builtin data/builtin_kb.sqlite3 --ask "五谷丰登是什么意思"
python build_semantic_kb.py --force             # 重建语义层（首次联网下载 Unicode Unihan 读音表并缓存）
python build_vector_kb.py                       # 重建向量层（约 26 s；无 numpy/scipy 时自动切 Z-Hive 运行时或 MB_VEC_PY）
python build_neural_kb.py --force               # 重建神经向量层（约 25 min CPU；需 torch/transformers，自动切 Z-Hive 运行时或 MB_NEURAL_PY）
python mini_brain.py --neural --ask "用来画圆的工具是什么" --db data/zh_lexicon.sqlite3  # 神经向量命中圆规
python mini_brain.py --ask "幽门螺杆菌是什么？它为什么不会被胃酸杀死"   # P0 多步规划：两步作答
python mini_brain.py --ask-llm "五谷丰登是什么意思"   # P2：配置 MB_LLM_BASE_URL 走 LLM，未配置抽取式降级
python mini_brain.py --ask "用来画圆的工具是什么" --db data/zh_lexicon.sqlite3  # 向量语义重排命中圆规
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
13. **向量语义层（只读参考库 `data/vector_kb.sqlite3`，30.12 MB）**：`build_vector_kb.py` 离线构建（构建期用 numpy/scipy，运行期零依赖）——三库 58,029 篇「标题+定义」按与运行期一致的 FMM 切词（单字词条不进 trie、虚词字分隔、保留最高/最大等程度词）；词表 73,329（44,022 词做文档共现 PPMI-SVD k=96 → int8 向量；29,307 个 df=1 低频实词只入 idf/倒排/覆盖率，如「画圆」→圆规）；句向量 = 标题 token×1.8 + 定义 token SIF 加权池化后 int8 量化；同义扩展 `nbr` 来自同义词词林（0.72+，仅对 OOV 查询词取 top-3 降权 0.7）。运行期 `VectorKB` 懒加载建 trie（冷加载 0.37 s），`_vec_search` 打分 `0.45·cos + 0.55·覆盖率`。向量层已从单一回退升级为**全量重排/纠错**：统一护栏 `_vec_gate`（至少 2 个实词、覆盖率下限 ≤2 词 0.85 / 3 词 0.75 / ≥4 词 0.55、`cos≥0.55`、综合分≥0.72、与第二名间隔≥0.04；解释/比较/数字问句不进入）；`_vec_rerank` 在词法/语义之后复核候选——词法无答案时等价回退（`mode=fallback`），词法仅正文间接命中时按旧规则接管，**描述式问句里「标题包含」的误命中**（如「具有细胞核的生物是什么」误答 `细胞核`）由向量按整句语义纠正为 `真核生物`（`mode=rerank`，附 `semantic.replaced`），直接命中仅在向量置信度 ≥ 词法分 +0.10（内置 +0.08）时改写；精确命中（标题/别名）永不改写。置信度 `0.42+0.5·综合分` 封顶 0.88；回复首行标注「向量语义检索，非字面一致」，`semantic.type="vector"`；内置语料事实追问门控不被向量结果绕过。`_try_vector` 保留兼容接口，`ask(..., vector=None)` 旧链路不变，CLI `--vector/--no-vector`，`/api/status` 增 `vector/vector_model`。实测词典库描述式问法命中 月球/圆规/指南针/冰块/水银/长颈鹿/鱼，描述句纠错命中 语塞/真核生物/劣根性/泰山其颓/工尺/暗疾，内置库命中 红血球/叶绿体，弱证据问句（会变色的爬行动物、能导电的金属、太阳系最大的行星、最大的海洋动物等）全部不接管；词典库 100 条完形 Top-1 从 88 提升到 95。
14. **多轮会话上下文**：`ask(..., session=Session)` 为多轮入口（`session=None` 完全旧行为）。`Session` 记录最近 12 轮与当前主题（仅词条类成功答案更新；比较聚合标题/计算题/拒答不覆盖），`SessionStore` 进程内 LRU（256）线程安全。`_ctx_resolve` 只做三类保守改写：指代（`它有什么特征`→`火星有什么特征`）、纯省略追问（`为什么`→`火星为什么`、`有什么特征`/`是什么意思`/`有什么作用`）、比较省略（`和地球比哪个大`→`火星和地球哪个大`）；轻量清洗不做同音归一，带新实体的新问句不改写。命中时结果附 `context{kind,from,resolved,topic,turn}`、`evidence.matched_by` 首条为 `会话上下文(kind): 原句 → 改写句`、回复首行标注多轮上下文。HTTP `POST /api/ask` 接受可选 `session` 字段并返回 `session/turn`；新增 `GET /api/session?session=ID` 查历史、`POST /api/session/reset` 清会话；`/api/status` 增 `sessions`；页面增加会话 ID 控件；CLI 新增 `--chat` 交互多轮。会话只存内存，不写库。
15. **P0 多步问答规划**：`ask()` 在会话改写后调用 `_plan_parts` 保守拆分复合问句（「A 和 B 分别是什么」/「X 的 A 和 B 分别是什么」；按 ？！换行切多句；按 。；; 切句仅当每段都以疑问词收尾；逗号后接省略追问且首段以疑问词收尾），其余单问句、含「和」比较问、带编号专名、定义正文里的分号一律不拆；`_ask_plan` 逐步调用原 `_ask_inner`，维护局部主题解析「它/为什么/有什么用途」等省略，任一步命中即 `ok`、失败步骤显式标注「未收录/未命中（不编造）」、全失败保持拒答；返回 `intent="plan"` + `plan.steps`，回复为 `【多步问答 · N 步】` 分步答案，`Session` 继承最后一步成功词条作为主题。
16. **P1 神经向量层（只读参考库 `data/neural_kb.sqlite3`，74.70 MB）**：`build_neural_kb.py` 离线用 `BAAI/bge-small-zh-v1.5`（512 维）编码三库 58,029 篇「标题：定义前 200 字」与 73,329 个词条（与 `vector_kb` 同词表/同 idf），int8 每行 scale 量化存 `docs/vocab` 表；运行期 `NeuralKB` 只读懒加载（`VectorKB.enable_neural` / `open_vector(neural=True)` / CLI `--neural`），`_vec_search` 自动走 `_vec_search_neural`：查询词查表池化 → 512 维 int8 点积得 cos，覆盖率沿用原倒排，综合分 `0.45·cos+0.55·覆盖率`，候选按覆盖率权重截断 400 再点积；护栏 `_vec_gate(neural=True)` 阈值 `sc≥0.64 / 间隔≥0.07`（PPMI 为 0.72/0.04），其余护栏、精确命中不改写、内置事实追问门控全部沿用；默认不启用（PPMI 旧路径不变），`/api/status` 增 `neural/neural_model`。实测词典库描述式问法 9/9（圆规/月球/指南针/冰块/水银/长颈鹿/鱼/语塞/真核生物）、内置库叶绿体、主库+内置红血球 layer=builtin；弱证据问句仍拒接管；完形 100 条 PPMI 95→神经 96；单问约 83 ms，冷加载首查约 0.65 s。
17. **P2 LLM 生成桥接（`llm_bridge.py`，纯标准库）**：MiniBrain 做检索/拒答/证据，LLM 只组织语言；`TOOL_SCHEMA` 提供 OpenAI function-calling 工具 `mini_brain_ask(query, session?)`，`run_tool` 返回带 evidence 的原始结果；`answer_with_llm` 在拒答时不调用 LLM，未配置/调用失败自动抽取式降级；配置 `MB_LLM_BASE_URL/MB_LLM_API_KEY/MB_LLM_MODEL` 后走 OpenAI 兼容 `/chat/completions`，输出经 `grounding_check`（答案中数字与引号内专名必须出现在证据中）校验，不通过则回退抽取式并保留 `llm_rejected/grounding.unsupported_*`；回复 `generator=llm|extractive|extractive(fallback)|none`。入口：`POST /api/ask_llm`、`GET /api/tool/schema`、CLI `--ask-llm`。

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
| 向量语义层（2026-12-31） | `vector_kb.sqlite3` 30.12 MB（58,029 篇 / 词表 73,329 含 29,307 低频实词 / 维度 96 / 倒排 410,110 / 同义扩展 386,516；构建约 26 s，冷加载 0.37 s，单次检索约 4–20 ms）；`vector_kb_verify.py` 51/51 PASS；离线完形集 Top-1 59/60（同义异名平局按规则拒答）；词典库命中 月球/圆规/指南针/冰块/水银/长颈鹿/鱼，主库+内置命中 红血球/叶绿体（layer=builtin）；既有回归（语义 61/61、内置 56/56、词典 35/35、QA 25/25、固化回归 23/25·74/74·9/9·7/7·18/18、合成 18/18）全部保持，`vector=None` 旧链路零变化 |
| 向量全量重排/纠错（2026-12-31） | `vector_rerank_verify.py` 40/40 PASS；描述句纠错 6/6（语塞/真核生物/劣根性/泰山其颓/工尺/暗疾）、弱命中纠错 2/2（水银/鱼）；词典库完形 100 条 Top-1 88→95；负例/精确命中/解释比较数字问句不被改写；主库+内置 红血球 保持 layer=builtin 且「有多少」门控不被绕过；旧版 vs 新版在 133 条回归/内置问句完整链路 0 差异；既有套件（向量 51/51、语义 61/61、内置 56/56、词典 35/35、QA 25/25、固化 23/25·74/74·9/9·7/7·18/18、合成 18/18）全部保持 |
| 多轮会话上下文（2026-12-31） | `multiturn_verify.py` 48/48 PASS（主题规则/解析/程序化多轮/HTTP/CLI）；验证 指代追问（它为什么…→因果）、省略「为什么」、比较省略（和胰岛素比哪个大→compare 且不污染主题）、内置主题（火星/五谷丰登）、拒答不覆盖主题、重置；`session=None` 单轮逐字段不变 |
| P0+P1+P2 最小验证（2026-12-31） | `p0p1p2_verify.py` 55/55 PASS（A 多步规划 21 / B 神经向量 19 / C LLM 桥接 15）；`neural_kb.sqlite3` 74.70 MB（bge-small-zh-v1.5，512 维 int8，58,029 篇 / 73,329 词；构建 1476 s）；`--neural` 下词典库描述式问法 9/9（圆规/月球/指南针/冰块/水银/长颈鹿/鱼/语塞/真核生物）、内置库叶绿体 0.795、主库+内置红血球 0.743（layer=builtin）、完形 100 条 PPMI 95→神经 96、单问约 83 ms、冷启动首查 0.65 s；P0 多步规划（释义+因果追问、属性并列、复合并列、计算复合、部分命中、全拒答、会话主题继承）与不误拆负例全过；P2 本地 mock LLM：忠实回答通过 grounding、幻觉数字/专名被拦截回退抽取式、拒答不调用 LLM、不可达降级、HTTP 鉴权；旧版 vs 新版 133 条回归/内置问句完整链路 0 差异；既有套件（向量 51/51、重排 40/40、多轮 48/48、语义 61/61、内置 56/56、词典 35/35、QA 25/25、固化 23/25·74/74·9/9·7/7·18/18、合成 18/18、selftest）全部保持 |

## 说明

- 所谓"训练"实为**知识导入**：写入结构化词条与倒排索引，不更新模型权重。
- 因果解释依赖显式/隐含因果句式与人工校订边；多跳链路受真实语料覆盖限制，链式算法由 `_eval/synthetic_chain_suite.py` 合成库专项覆盖。
- 词典域（中文维基词典 / HiveLexicon，如 5398 词典库）只做字词检索：保留 facts 抽取，**不建因果边与提及图、不做 compare/因果/多跳**；单字查询用 SQL `LIKE` 预筛 + 精确复核。
- 内置库由本地 Z-Hive 资产只读抽取生成，运行时不需要 Z-Hive/torch；torch 小模型权重不移植（意图分流/计算由规则路由 + `try_calc` 替代）。
- 定制独立库默认隔离、不自动挂内置库；需要时显式加 `--builtin data/builtin_kb.sqlite3`，`--no-builtin` 可关闭回退。
- 向量语义层同样不入 Git（`data/vector_kb.sqlite3`），重建见 `build_vector_kb.py`：构建期需要 numpy/scipy（脚本会自动切到 `MB_VEC_PY` 指定的解释器或本地 Z-Hive 运行时 `runtime/python.exe`），运行期仍只用标准库；同义词词林缓存 `data/cache/cilin.txt`（696 KB，GB18030）与 Unihan 同在已 gitignore 的 `data/cache/`；PPMI-SVD 是统计分布语义（不是神经网络），向量为 int8 量化，问法措辞偏离语料定义时由覆盖率/间隔门槛拒绝而非硬凑；投喂新词条后需重跑构建脚本刷新向量库。
- 语义泛化层同样不入 Git（`data/semantic_kb.sqlite3`），重建见 `build_semantic_kb.py`：拼音来自 Unicode Unihan（首次构建联网下载到 `data/cache/Unihan.zip`，已 gitignore），同义边与共现近邻来自本地三库语料，均为规则/统计离线抽取，不含神经网络权重；拼音表取 Unihan 主读音（多音字只保留主读音），共现近邻是统计关联而非严格同义。
- 运行时数据库与投喂语料不入库，请按 `feed_*.py` 脚本自行构建；内置库不入 Git，重建见 `build_builtin_kb.py`（需本地 Z-Hive 运行时与不入库的 `_zpak_read.py`）。
- 多轮会话上下文只存进程内存（服务重启即清空，无跨进程共享），主题只追踪最近一个词条实体；`compare` 仍只在主库域生效（内置百科实体比较暂不接管）；`--chat` 仅本地调试；会话接口不写业务库。向量重排复用现有 `vector_kb.sqlite3`，本次未改动其结构、无需重建。
- 神经向量层同样不入 Git（`data/neural_kb.sqlite3`，74.70 MB），重建见 `build_neural_kb.py`：构建期需 torch/transformers（脚本自动切 `MB_NEURAL_PY` 或本地 Z-Hive 运行时），首次会从 HF 镜像下载 `BAAI/bge-small-zh-v1.5` 到已 gitignore 的 `data/cache/hf`；运行期只用标准库查表点积。默认不启用（`open_vector()` / 老 CLI 走 PPMI 旧路径，零变化），需 `--neural` / `open_vector(neural=True)` 开启；神经向量由 bge-small 句向量逐词查表池化近似整句语义（不是运行期神经网络），词级 OOV 走原词林扩展；PPMI 原本错误的「陆地上最大的动物→犀牛」神经向量同样未纠对（已知边界）。
- P0 多步规划只做保守触发（拆不准就不拆，单问句行为零变化）；部分命中时未命中子步不编造、显式提示；`plan` 不写入数据库。P2 LLM 桥接默认不联网、不配置即抽取式；grounding 是轻量校验（数字 + 引号专名），不是完整事实核验/蕴含判定；LLM 的改写质量取决于所配模型，配置项：`MB_LLM_BASE_URL / MB_LLM_API_KEY / MB_LLM_MODEL / MB_LLM_TIMEOUT`。
