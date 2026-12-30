# 词典库（data/zh_lexicon.sqlite3 / 5398 服务）同步修复报告

日期：2026-12-31
范围：`mini_brain.py`、`data/zh_lexicon.sqlite3`（39,994 条中文维基词典）、5398 服务；同时重启 5392 主库服务加载新代码。主库数据未改动（360 / 121 / 36 / 111 / feedback 2）。

## 一、为什么要修 5398

1. **仍是修复前的旧代码**：5398 进程启动于 22:27（QA 修复之前），Q-03（HTTP 非对象 body）、Q-04（单字/短 ASCII 误答）、Q-13（拒答泄露标题）等在 5398 上均未生效。
2. **旧 schema**：词典库只有 `terms` / `terms_fts` / `feedback`，缺 `term_facts`、`term_relations`、`term_links` 三张表。用新代码直接重启，`init_db` 会触发旧库自动补齐，而原 `links_rebuild` 是**全库两两比对**：39,994 × 39,994 ≈ 16 亿次 `_mention_ok`，启动会长时间卡死。
3. **两次实际试算**：
   - 若照常对词典库建提及图：在改用哈希索引后实测仍生成 **135,739 条 mention 边**（「一种」被 1,810 个词条提及、「中国」1,373 次），DB 从 21.3 MB 膨胀到 46.1 MB，且每次 feed 要重建 7.8 秒；而词典库的实体级推理已被关闭，这些边**完全没人用**。
   - 若照常对词典域抽因果：39,994 条释义可抽出 **1,618 条因果边**，几乎全是成语/词语句式噪声（`一刀切` 时「处理事情→不论实际情况如何」、`一哄而散` 后「…→各自散开」、`一国三公` 使「事权不统一→人无所适从」）。
   结论：词典域只做字词检索，facts 保留，因果边与关系图整域跳过。

## 二、代码改动（mini_brain.py）

| 改动 | 说明 |
|---|---|
| `links_rebuild` 候选召回重写 | 由「每词条 × 全部词条名」两两比对改为「名称→词条」哈希表 + 正文长度 2..max_name_len 子串枚举，命中后再用 `_mention_ok` 精确复核（ASCII 边界语义不变）。主库重跑结果与旧实现**逐行完全一致**（111 条，`src/dst/rel/evidence/confidence/source` 六列排序后相等）。 |
| 词典域跳过因果边 | `_IMPLICIT_SKIP_DOMAIN`、`_EXPLICIT_SKIP_DOMAIN` 增加 `词典\|HiveLexicon`；新增 `_DICT_DOMAIN` 常量统一判定。 |
| 词典域跳过关系图 | `links_rebuild` 过滤词典域词条（既不建 mention 也不建 causes/caused_by），避免 25 MB 噪声与每次 feed 7.8 秒重建。 |
| 词典域关闭实体级推理 | `resolve_entities` 过滤词典域行；若整库都是词典域（SQL 存在性探测）直接 `return []`，`compare` / `try_causal` / `try_multihop` 全部不触发，词典库问「为什么」「有什么关系」不再被误导向因果/提及链。 |
| 单字兜底 SQL 预筛 | 单字查询原实现每库遍历全表、逐条对 title/keywords/aliases 做 3 次 `plain_norm`（4 万词条约 725 ms）。改为按「原字 + 同音/同义可能片段」构造 `LIKE ... ESCAPE` 预筛，再走原条件精确复核。等价性实测：词典库 66 个字符、主库 31 个字符，新旧候选集合**0 差异**；`黼` 725 ms → 16 ms，`水` → 42 ms。 |

## 三、词典库重建结果

- 备份：`_eval/backup_lexicon_before_fix.sqlite3`（21,348,352 B，已 gitignore）。
- 升级后检查：

| 项目 | 结果 |
|---|---|
| 表 | `terms` / `terms_fts` / `term_facts` / `term_relations` / `term_links` / `feedback` 六表齐全 |
| 词条 | 39,994（与升级前一致，无丢失） |
| FTS | 39,994 行、rowid 无缺失/多余、`integrity-check` 通过、已 `optimize` |
| `term_facts` | 177 条（year 143 / percent 7 / length 6 / area 5 / depth 4 / height 4 / mass 4 / temperature 3 / power 1），如 `七七事变→1937年`、`乔戈里峰→高度8611米` |
| `term_relations` | **0**（词典域策略跳过） |
| `term_links` | **0**（词典域策略跳过） |
| `feedback` | 0 |
| 悬挂行 | 0 |
| 体积 | `VACUUM` 后 16,781,312 B（21.3 MB → 16.8 MB） |
| 启动 | `init_db` 1.1 s（升级前若跑旧 `links_rebuild` 会卡死；中间版本建 13.5 万边需 10.0 s） |

## 四、服务重启

- 5398 词典库：旧任务 `fAa7Nb` 已停止，新任务 **`ODZfYv`**（`--db data/zh_lexicon.sqlite3 --serve --port 5398`）。
- 5392 主库：旧任务 `Uj8BC9` 已停止，新任务 **`UVzHmr`**（加载新代码，主库数据未动）；HTTP 验证 `胃溃疡的根本原因是什么`（multihop 0.855）、`水熊虫为什么环境好转能重新复苏`（causal 0.95）、`的`/`水是什么` 拒答、非对象 body 400 均正常。

## 五、验收结果

**新增 `_eval/lexicon_fix_verify.py`：35/35 PASS**
- 数据侧 L-01~L-24：六表齐全、39994 词条、FTS 一致性、facts 保留 / relations 与 links 为 0、无悬挂行、词典域显式因果被跳过、facts 仍可抽、`resolve_entities` 返回空、单字 `黼`/`一` 可查、`西红柿→番茄`、`水是什么→水`、`的/a/7/2025/空白` 拒答且不泄露、未知词拒答、`中暑为什么` 走 fact 不走 causal、`甲和乙有什么关系` 拒答、`番茄和胰岛素有什么因果关系` 拒答、feed 增量且幂等且不产生关系表行。
- 服务侧 H-01~H-06：5398 在线（terms 39994）、HTTP `黼`/`番茄`、虚词拒答不泄露、非对象 JSON 400、非法 JSON 400、错误 token 401。

**主库回归（全部与修复前一致）**
- 内置自测：命中 19/19、拒答 10/10，FTS/事实/比较/因果/多跳 OK。
- `synthetic_chain_suite.py`：18/18。
- `qa_fix_verify.py`：25/25 PASS；`qa_repro.py`：复现 0/25。
- `regression_suite.py`：拒答 23/25（仍是原有 2 条基线）、命中 74/74、因果 9/9、主库多跳 7/7、合成链式 18/18、幂等 OK。
- 第一批 95 问逐题 0 差异（36/36、20/20、18/18、10/12、歧义 4/9）；第二批 35 条：概念 35/35、变体 34/35、事实 35/35、护栏非错别字 31/31、泄漏 0、旧知识前后 21/23 不变。
- 主库数据核对：360 词条 / 121 facts / 36 relations / 111 links（caused_by 5、causes 8、mention 98）/ feedback 2，与修复前一致。

## 六、已知限制

- 词典库是全词表库，长问句里只要包含某个常用词就会命中该词条（如 `不存在的一个概念xyz` → `一个`，0.5）；这是词表覆盖带来的固有现象，不属于护栏缺陷（`zzxq不存在` 这类无命中词仍正常拒答）。
- 词典库不做 compare / 因果 / 多跳，也不建关系图；这些是知识型语料的能力，词典库只保留 facts 抽取（用于「哪一年/多少」类事实补充）。
- 单字查询依赖 `HOMO_MAP` / `ALIAS_MAP` 推导预筛片段；若以后新增非常规归一规则（如多字拆字），需同步确认预筛片段覆盖。
