# P0 + P1 + P2 最小验证报告（多步规划 / 神经向量 / LLM 生成桥接）

时间：2026-12-31
验收脚本：`python _eval/p0p1p2_verify.py` → **55/55 PASS**（A 段 21 项 + B 段 19 项 + C 段 15 项）
既有套件全部保持：vector 51/51、vector_rerank 40/40、multiturn 48/48、semantic 61/61、builtin 56/56、lexicon 35/35、QA 25/25、regression 23/25·74/74·9/9·7/7·18/18、synthetic 18/18、selftest；旧版（HEAD）vs 新版在 133 条回归/内置问句完整链路 **0 差异**（多步规划只在复合问句触发）。

## 一、P0 多步问答规划（`mini_brain.py`）

- `_plan_parts(raw)`：保守拆分复合问句，三类触发，其余一律不拆：
  1. `「A 和 B 分别是什么」` / `「X 的 A 和 B 分别是什么」` 并列列举；
  2. 按 `？/！/换行` 切多句；按 `。；;` 切句**仅当每段都以疑问词收尾**（防止把定义正文里的分号/句号误当新问句，实测完形基线上规划器误触发 0 次）；
  3. 逗号后接省略/追问（`X 是什么，有什么用途`），要求首段以疑问词收尾、后续段以追问句式开头。
- `_ask_plan(...)`：逐步执行子问句（维护局部主题，用 `_ctx_resolve` 解析「它」「为什么」「有什么用途」等省略），每一步都走原 `_ask_inner` 内核；任一步命中即 `ok`，部分失败在回复里显式写「未收录/未命中（不编造）」，全部失败保持拒答（不暴露候选标题）。
- 输出：`intent="plan"`、`plan{n, n_ok, steps[{n, query, resolved, relation, ok, title, score, intent, semantic, refused}]}`、`evidence.matched_by` 首条为 `多步分解: 原句 → 子问句 | …`，回复形如 `【多步问答 · 2 步】① … ② …`。
- 会话：`Session.add` 遇到 plan 时继承**最后一步成功的单实体词条**作为主题（如「火星是什么？它有什么特征」后追问「为什么」→ 火星为什么）。
- 实测：`幽门螺杆菌是什么？它为什么不会被胃酸杀死`→2 步全中（因果命中尿素酶）；`幽门螺杆菌有什么特征？有什么用途`→第二步解析为「幽门螺杆菌有什么用途」；`火星和地球分别是什么`→火星/地球；属性并列 `幽门螺杆菌的定义和危害分别是什么`→2 步同主题；计算复合 `100以内有多少个质数？100以内的质数有哪些`→两步 calc；部分命中/全拒答行为正确；单问句、含「和」的比较问、带编号专名、含逗号陈述句均不误拆。

## 二、P1 神经向量层（`build_neural_kb.py` + `vector_kb.sqlite3` 之上挂载）

- 模型：`BAAI/bge-small-zh-v1.5`（512 维，24M 参数），离线用 Z-Hive 运行时的 torch/transformers 编码，缓存到 `data/cache/hf`（已 gitignore）。
- 产物 `data/neural_kb.sqlite3`（**74.70 MB**，不入 Git）：
  - `docs(id, lib, title, vec int8×512, scale)`：58,029 篇「标题：定义前 200 字」，max_length=96；
  - `vocab(id, term, df, idf, vec int8×512, scale)`：73,329 个词条（与 `vector_kb.sqlite3` 同词表/同 idf），词条单独编码供运行期查询查表池化；
  - `meta`：model/dim/docs/vocab/quant=int8 每行 scale。
  - 构建耗时约 1476 s（CPU），脚本会自动切到 `MB_NEURAL_PY` 或本地 Z-Hive 运行时。
- 运行期（仍纯标准库，零第三方依赖）：
  - `NeuralKB` 只读封装（懒加载词向量表）；`VectorKB.enable_neural(path)` / `open_vector(neural=True)` 挂载；
  - `_vec_search` 检测到 `vkb.neural` 后走 `_vec_search_neural`：查询词查表得 512 维向量、idf 加权池化归一，对候选篇向量做 int8 点积得 cos；覆盖率仍由原倒排（精确命中/低频实词/词林 OOV 扩展）计算；综合分 `0.45·cos + 0.55·覆盖率`；候选按覆盖率权重截断至 400 再点积（单问平均 83 ms）；
  - 护栏 `_vec_gate(..., neural=True)` 按神经向量分布校准：`cos≥0.55`、`sc≥0.64`（PPMI 0.72）、与第二名间隔 `≥0.07`（PPMI 0.04），覆盖率下限与解释/比较/数字/精确命中不改写等规则全部沿用；
  - 默认不启用神经层（`open_vector()` 行为与 PPMI 完全一致），CLI `--neural`（可选 `--neural-db`）开启；`/api/status` 返回 `neural / neural_model`。
- 实测（`--neural`）：
  - 词典库描述式问法 9/9：圆规 0.88（cos 0.82）、月球 0.87（0.78）、指南针 0.86（0.74）、冰块 0.85（0.67）、水银 0.87（0.77）、长颈鹿 0.83（0.59）、鱼 0.81（0.76）、语塞 0.87（0.76）、真核生物 0.88（0.83）；
  - 内置库：绿色植物进行光合作用的细胞器→叶绿体 0.795；主库+内置：人体血液中运输氧气的细胞→红血球 0.743（layer=builtin）；「有多少」事实追问门控不被绕过；
  - 负例仍拒绝接管：会变色的爬行动物（gate 不进→保留词法爬行动物）、最大的海洋动物、水凝固成的固体（复冰/冰块间隔 0.04<0.07 拒绝）、能导电的金属、太阳系最大的行星（木星/天王星打平拒绝）、用来写字的工具；未知事实「黑巧克力是谁发明的」仍拒答；
  - 词典库 100 条完形 Top-1：**PPMI 95 → 神经 96**（唯一差异：`蜕变` 由误答「原子核」纠正为「蜕变」）；冷加载首查 646 ms（含 73k 词向量表），后续 ~83 ms/问；
  - 已知边界：PPMI 原本错误的「陆地上最大的动物→犀牛」神经向量同样未纠正（检索得分 0.84 通过护栏）；「会变色的爬行动物」noise 分词/覆盖率不足，神经层无法直接命中变色龙。

## 三、P2 LLM 生成桥接（`llm_bridge.py`，纯标准库）

- 定位：MiniBrain 做检索/拒答/证据，LLM 只把证据组织成自然语言；不引入任何第三方依赖。
- 配置：`MB_LLM_BASE_URL`（OpenAI 兼容 base，如 `https://api.deepseek.com/v1`）、`MB_LLM_API_KEY`、`MB_LLM_MODEL`、`MB_LLM_TIMEOUT`；未配置/调用失败自动降级「抽取式」。
- 关键函数：
  - `TOOL_SCHEMA`：OpenAI function-calling 工具 `mini_brain_ask(query, session?)`；`run_tool` 执行并返回带 evidence 的原始结果；
  - `grounding_check(answer, evidence)`：答案中的数字（含小数/百分比）与引号内专名必须在证据中出现，否则判未通过；
  - `answer_with_llm(query, res)`：拒答直接返回且**不调用 LLM**；LLM 输出未通过 grounding 时回退抽取式并保留 `llm_rejected` 与 `grounding.unsupported_numbers/quotes`；通过则 `generator="llm"`；
  - 入口：`POST /api/ask_llm`（返回 generator/grounded/answer/…）、`GET /api/tool/schema`、CLI `--ask-llm`。
- 实测（本地 mock OpenAI 服务，不访问外网）：
  - 忠实回答 → `generator=llm, grounded=true`；
  - 幻觉回答（12345 道工序 / 张三丰 / 1899 年）→ 被拦截，`unsupported_numbers=['12345','1899']`、`unsupported_quotes=['张三丰']`，回退抽取式；
  - 拒答问句 → 不调用 LLM、不产生请求；
  - 不可达端点 → 2 s 超时后降级抽取式并注明原因；未配置 → 抽取式；HTTP 鉴权 401 正常；CLI `--ask-llm` 冒烟通过。
- 边界：grounding 是轻量校验（数字+引号专名），不是完整事实核验/蕴含判定；LLM 仍需外部配置才能启用；`api` 未做流式与重试。

## 四、文件与运行状态

- 新增：`build_neural_kb.py`、`llm_bridge.py`、`_eval/p0p1p2_verify.py`、本报告。
- 修改：`mini_brain.py`（`NeuralKB`/`_vec_search_neural`/`_vec_gate(neural=)`、`_plan_parts`/`_ask_plan`/`ask` 接入规划、`Session.add` plan 主题继承、`/api/ask_llm`、`/api/tool/schema`、`/api/status` neural 字段、CLI `--neural/--neural-db/--ask-llm`）。
- 数据：`data/neural_kb.sqlite3` 74.70 MB（不入 Git，重建 `python build_neural_kb.py --force`）。
- 服务：5392（主库+内置，`Z4ztkG`）、5398（词典库，`wCHR8z`）均已以 `--neural` 重启；5398「用来画圆的工具是什么」→ 圆规 0.878 vector/rerank cos 0.815；5392 多步「幽门螺杆菌是什么？它为什么不会被胃酸杀死」→ plan n_ok=2；`/api/ask_llm` 未配置 LLM → extractive/grounded。
