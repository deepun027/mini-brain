# MiniBrain 内置知识层落地报告（26 学科 / 118 概念支柱 / 百科语料 / 内置精确计算）

## 1. 目标
把 Z-Hive 的「开箱即有知识、能精确计算」补进 MiniBrain：
- 内置 26 个学科、118 个概念支柱（115 教材图谱 + 3 种子概念）；
- 内置百科/成语/诗词/典籍/教程语料；
- 不做任何投喂即可回答「100 以内有多少个质数」这类题；
- 保持零第三方依赖、主库 360 条数据不动、既有回归不退化。

## 2. 数据来源与实测规模（只读解包 Z-Hive 资产，不执行包内字节码）

| 内容 | 来源资产 | 入库条数 | 说明 |
|---|---|---:|---|
| 学科总览 | 教材图谱 `25eb41662da3fb95` (`v1.5-26disc-cosmos3d`) | 26 | L11–L44，11 个领域组 |
| 概念支柱 | 同上 115 条 + 种子 `5b6d73a837031f2d` 3 条 | 118 | 百科 corpus 中 1 条重名跳过，其余 115 全入 |
| 百科 | 同上 `encyc_rows` | 15,452 | 浅白词典式短释义，原 15,453 条（1 条重名） |
| 成语 | 同上 | 4,798 | — |
| 诗词 | 同上 | 319 | 关键词补「诗名, 作者」以命中「X 是谁写的」 |
| 典籍 | 同上 | 895 | 论语等短句；标题为前缀，定义全文 |
| 教程 | `13483d86d635d726` Web 52 + `aa1e9fe4325f41f8` Python 34 | 86 | 摘要 + 主题 + 示例 |
| **合计** | | **21,694** | 内置库 `data/builtin_kb.sqlite3` **10.88 MB**，FTS5 一致，构建 14.3 s |

说明：约 70 MB 的主体是 12 个 torch 小模型的 `state_dict`（query_focus_net / dialogue_frame / d5_planner / math_complete_router 等），
纯文本语料只有约 50 万字符。MiniBrain 坚持零第三方依赖，**不移植 torch 权重**；小模型承担的「意图分流 / 数学计算」由规则路由 + 内置精确计算求解器替代。

## 3. 架构改动（`mini_brain/mini_brain.py`）

1. **内置只读知识层**：`data/builtin_kb.sqlite3` 以 `mode=ro` 打开（`open_db_ro`），不写入、不建因果/提及图（`_BUILTIN_DOMAIN` 跳过 `relations_upsert`、`links_rebuild`、`resolve_entities`）。
2. **`ask(con, query, threshold=ACCEPT_SCORE, builtin=None)` 四级流水**：
   - ① `try_calc` 内置精确计算（空库也可答，不依赖语料/权重）；
   - ② 用户主库（检索 + compare + multihop + causal，含全部既有护栏）；
   - ③ 主库拒答后回退内置库（`allow_ops=False` 不做比较/因果/多跳，`full_scan=False` 无候选即止，候选上限 100）；
   - ④ 内置语料门控：百科/成语/诗词/典籍/教程只答释义类问法——事实追问（谁发明/哪一年/为什么/多少…）未明确问定义时拒答；短标题被包进更长未知专名（「量子」⊂「量子石榴石谐振腔」）时判冲突；拒答不泄露标题。
   - 命中 `evidence.layer="builtin"` 与 `main_refused_score` 供溯源。
3. **内置精确计算 `try_calc`**：质数计数/列举/求和/最大/最小/第 n 个/判定（埃氏筛 + 试除逐项验算）、质因数分解（回乘验算）、最大公约数/最小公倍数（整除/互质验算）、阶乘、乘方/平方/立方、平方根（平方回验）、受限 AST 四则运算；只接管带数字且形态明确的算式，避免误伤「甲城 2024 年人口」等检索问句。
4. **CLI / 服务**：`--builtin PATH` 显式指定，`--no-builtin` 禁用；默认库启动时自动加载 `data/builtin_kb.sqlite3`，自定义 `--db` 隔离库不自动加载；`/api/status` 增加 `builtin` / `builtin_terms`；Web 工作台副标题与示例问题更新。
5. **归一化**：`STOP_PHRASES` 增补「什么是 / 什么叫」，修复「什么是 X」尾字残留导致单字/短词漏召回。
6. **排序稳定性**：同分时标题精确匹配优先（消除多词条并列 1.0 时的顺序不确定）。

## 4. 验收结果

| 项目 | 结果 |
|---|---|
| 新增 `_eval/builtin_kb_verify.py` | **56/56 PASS**（规模/结构/FTS/只读 11 项、空库+内置命中 9、拒答门控 11、主库优先与护栏 3、内置计算 21、非计算不误触发、平均耗时 <120 ms） |
| 内置回退耗时 | 空库+内置平均 **5.7 ms/问**；默认主库+内置实测 26–123 ms（主库未收录时） |
| 内置计算耗时 | 0.1–8.4 ms/问（100 以内质数计数 25，逐项试除验算通过） |
| 内置库 | 21,694 条、10.88 MB、FTS 21,694 行、facts 249、relations 0、links 0、SQLite 完整性 ok |
| 主库 | 360 条、facts 121、relations 36、links 111、feedback 2 均未改动 |
| 既有回归 | 自测 19/19 + 10/10 + FTS/事实/比较/因果/多跳/内置计算 OK；`qa_fix_verify` 25/25；`qa_repro` 0/25；`lexicon_fix_verify` 35/35；`regression_suite` 拒答 23/25（2 条基线既有）、命中 74/74、因果 9/9、主库多跳 7/7、合成链式 18/18、幂等 OK；`synthetic_chain_suite` 18/18 |
| HTTP（5392 新任务 `xpqBst`） | `/api/status` → `builtin=true, builtin_terms=21694`；`100以内有多少个质数` 4.1 ms → 25；`理想气体状态方程是什么` → 内置学科·大学化学；`五谷丰登是什么意思` → 内置成语；`登鹳雀楼是谁写的` → 内置诗词（王之涣）；`HTML 基础与文档结构讲什么` → 内置教程；`黑巧克力是谁发明的` → 拒答无泄漏；错误 token 401 |
| HTTP（5398 新任务 `QyHoUF`） | 新代码重启，`builtin=false`（自定义 `--db` 不自动挂内置），`一` 仍命中，词典 39,994 条未动 |

## 5. 已知限制
- 内置百科是短词条词典型语料：问句里出现常用词可能命中泛化词条（如孤立问「什么是熵」命中「香农信息熵与不确定性度量」支柱而非热力学熵，同名歧义）。
- 内置库是本地由 Z-Hive 资产生成的 SQLite（10.88 MB），按既有策略**不入 Git**；重建需本地 Z-Hive 运行时（numpy + torch）与不入库的 `_zpak_read.py`：`runtime/python.exe build_builtin_kb.py --force`。
- torch 小模型权重不移植；其意图分类/向量召回能力不在本次范围，语义召回仍受词法方案约束。
- 内置库不参与 compare / 因果 / 多跳（学科支柱的隐含因果句不抽边），内置计算也不做方程求解、微积分等更复杂数学。
- 语料中 1 条与已有标题重名被跳过（15,453 → 15,452）。

## 6. 复现命令
```bash
cd mini_brain
python _eval/builtin_kb_verify.py                     # 56 项内置验收
python mini_brain.py --serve --port 5392              # 默认主库 + 自动挂内置库
python mini_brain.py --db data/your.sqlite3 --builtin data/builtin_kb.sqlite3 --ask "100以内有多少个质数"
"D:/Desktop/Z-Hive_v1.1_子脑开箱即用版/runtime/python.exe" build_builtin_kb.py --force   # 重建内置库
```
