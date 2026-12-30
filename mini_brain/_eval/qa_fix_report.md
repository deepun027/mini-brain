# MiniBrain 内部 QA 缺陷修复与回归报告

- 对应缺陷报告：`_eval/qa_internal_test.md`（Q-01 ~ Q-25，P0 1 / P1 11 / P2 13）
- 修复验收脚本：`_eval/qa_fix_verify.py`（F-01 ~ F-25，断言修复后的期望行为）
- 原始复现脚本：`_eval/qa_repro.py`（修复后复跑结果为「复现 0 / 未复现 25」）
- 主库备份：`_eval/backup_main_before_qa_fix.sqlite3`

## 1. 修复结果总览

| 项目 | 修复前 | 修复后 |
|---|---|---|
| 内部 QA 缺陷复现 | 25/25 可复现（P0 1、P1 11、P2 13） | 0/25 可复现 |
| 修复验收 `qa_fix_verify.py` | — | **25/25 PASS** |
| 内置自测 `--selftest` | 19/19 命中 + 10/10 拒答 | 19/19 + 10/10（FTS/事实/比较/因果/多跳/沙盒全过） |
| 固化回归 `regression_suite.py` | 拒答 23/25，命中 74/74，因果 9/9，主库多跳 7/7，合成 18/18，幂等 OK | **完全一致**（23/25、74/74、9/9、7/7、18/18、幂等 OK） |
| 合成库链式推理 `synthetic_chain_suite.py` | 18/18 | 18/18 |
| 第一批联网 95 问 | 新增 36/36，变体 20/20，旧知识 18/18，正确拒答 10/12，歧义 4/9 | **逐题对比 0 差异**（同左） |
| 第二批 35 条试跑 | 概念 35/35，变体 34/35，事实 35/35，护栏非错别字 31/31，旧知识 40/40 | **完全一致**（同左） |
| 主库规模 | 360 词条 / 122 facts / 47 relations / 111 links / DB 1,335,296 B | 360 词条 / 121 facts / 36 relations / 111 links / DB 1,335,296 B |
| 主库一致性 | 0 悬挂行 | 0 悬挂行 |

说明：
- facts 122→121：气凝胶「80%至99.8%」由两条端点事实合并为一条区间事实（`value_num=NULL`，`value_text=80%-99.8%`）；澄江化石地「80%属于新种」在 NFKC 后恢复抽取；净 -1。
- relations 47→36：重建时按 Q-20 过滤公式符号/套话/非叙述域边（主库脏边 5→0），并修正多因果分句/NFKC 归一后的重复与截断；9 条因果回归用例与 7 条多跳用例全部仍命中。
- 5398 词典库服务未触碰；5392 主库服务已重启加载新代码（任务 `Uj8BC9`），HTTP 端到端验证通过。

## 2. 逐条修复明细

### P0
| 编号 | 缺陷 | 修复 | 验收 |
|---|---|---|---|
| Q-01 | 反馈自动入库覆盖同名词条只 `DELETE terms`，残留 facts/relations/links/fts 悬挂行 | `/api/feedback` 改为保留原 id 原地 `UPDATE`，同事务重建 FTS/facts/relations 并 `links_rebuild`；新增 `_delete_term_rows` 统一清理派生行 | F-01：id 1→1、悬挂行 0、覆盖后 2 跳/1 跳因果链仍可答（「甲病根本原因」命中丙素） |

### P1
| 编号 | 修复 | 验收 |
|---|---|---|
| Q-02 | `parse_feed` 逐条校验 JSON 字段：非对象/缺标题定义跳过并记 warning；`aliases` 元素标量转换；`confidence` 非数值回落 1.0 并 warning | 两条非法字段均入库成功，无异常 |
| Q-03 | HTTP `_body` 非法 JSON/非 dict 抛 `ValueError`，`_do_POST` 统一返回 400 `{ok:false,error}` | body `[1,2]`、`"str"`、`{bad` 均 HTTP 400 |
| Q-04 | `_kw_match` 要求短关键词 `k in qn` 且 `len(qn)>=len(k)`；单字问句对虚词/非中文直接拒答；单字兜底不再匹配标题前缀复合词（「水」不命中「水熊虫」）；`score_term` 同步兜底 | 合成库「的」拒答 0.0；`_kw_match('迹','的')=False`；主库 的/水是什么/a/e/7 全部拒答 |
| Q-05 | 纯数字/单字虚词问句入口拒答；正文重叠证据改用 `_text_bigrams`（剔除含数字 bigram） | `2025` 0.0、`水2024年是什么` 0.19、`九章四号2023年...` 0.17 均拒答 |
| Q-06 | 数值正则支持千分位 `12,000`（及小数）；去逗号后解析 | 12,000→12000、3,500 吨→3,500,000 kg；甲城 vs 丁城胜者丁城 |
| Q-07 | 数值正则支持 `[-−+]` 负号并计入数值；NFKC 产生的 `°C` 还原为 `℃` | -30℃/-55℃ 保留负号；冷湖 vs 暖湖「冷湖低 20 ℃」 |
| Q-08 | `_fmt_diff` 补 efficiency/transmittance 为「个百分点」；新增百分比区间识别（`80%至99.8%`、`30%-50%`）存单条 `value_num=NULL` 区间事实，端点不拆成确定值；缺确定值时比较拒答 | 效率差 25 个百分点；透光率区间不参与比较并拒答；`_fmt_diff` 返回百分点 |
| Q-09 | `try_compare` 取消 `ents[:2]` 截断，≥3 实体全部比较取极值；不足/缺失属性拒答；拒答不回显标题 | 三城 1200/3500/9000 → winner 丙城，items=3 |
| Q-10 | 显式因果抽取增加否定前导检测 `_NEG_BEFORE_CUE`（不会/不能/无法/并未/并不…，且不误伤「丙素不足」），否定触发词跳过 | 「丙素不会导致甲病」relations=[]，根本原因拒答 |
| Q-11 | `_pick_fact` 年份分支先按问句与「年份所在分句」bigram 选事件（首次发现/量产…），并列或无线索才 min/max | 首次发现：乙器 2001 晚 3 年；量产：乙器 2015 早 5 年 |
| Q-12 | AST 审计限制 `Pow` 指数必须为 ≤100 常量；序列乘法乘数必须为 ≤10000 常量；整数字面量 ≤1,000,000 | `'a'*1e8`、`[0]*1e7`、`'a'*(10**8)` 均拦；正常 `for range(1,11)` 返回 55 |

### P2
| 编号 | 修复 | 验收 |
|---|---|---|
| Q-13 | `try_causal` / `try_multihop` / `try_compare` 所有拒答文案去掉内部标题插值 | 哈希分桶/5 份重复 reason 不再出现 `_hash_bucket`/`validate_payload` |
| Q-14 | `feed` 更新 SQL 补写 `domain` | 仅改 domain：updated 1→0 收敛，domain=域B |
| Q-15 | `--clear` 同步清空 terms_fts/term_facts/term_relations/term_links/feedback | 六表计数全 0 |
| Q-16 | `feed(atomic=True)` 重投时删除不再生成的旧「主标题·事实N」子条目及全部派生行，返回 `removed` | 缩短后仅剩 原子条/原子条·事实1，removed=1，悬挂 0 |
| Q-17 | `_residue_conflict` 区分「标题+年份+实质问法」与伪年份后缀：仅当后接 `_YEAR_FOLLOW_RE`（人口/数据/信息/多少/几…）放行，其余仍硬冲突；问句数字与词条一致时 +0.15 事实证据 | 甲城2024年人口多少 0.72 命中、甲城2024年的数据命中；星弦引擎2030/二号仍拒答；第二批 B 组恢复 4/4 |
| Q-18 | `try_causal` 在词条仅有一条因果边时不再因长问句焦点稀释拒答 | 短/长「戊药为什么…血压下降」均命中 causal |
| Q-19 | 显式因果抽取支持单句多独立因果分句（按逗号/分号切分且各自触发词前后有实质内容），互不吞并；抽为 `_extract_explicit_from_sentence` 复用 | 「丙素不足导致甲病发作，丁素不足导致乙病发作」抽 2 条准确边 |
| Q-20 | 显式因果与隐含路径统一过滤：`_EXPLICIT_SKIP_DOMAIN`（公式/知识库/推理规则/实测案例/难题档案/运行元数据/研习资料/角色设定/自我信念；保留反馈补充允许显式）、`_MATH_SYM`、`_BOILER`；隐含仍保留反馈补充过滤；入口 NFKC | 公式句抽取=[]；主库重建后脏边 0 |
| Q-21 | `extract_facts` / `_causal_sentences` 入口 NFKC（`℃` 还原）；逗号后数字不再被 lookbehind 误挡 | `效率９５％` 与 `效率95%` 均得 efficiency=95.0 |
| Q-22 | 泛「更大/更小」回退仅限 `SIZE_ATTRS`（area/depth/height/length/mass），否则拒答，不偷换 year/percent/temperature | 丁炉 vs 乙酶「哪个更大」拒答 compare，reason 明示仅支持尺寸类 |
| Q-23 | `_body` 非法 JSON 返回 400 `{ok:false,error:"invalid json"}` | `/api/sandbox` 非法 JSON 400，合法 JSON 200 prints=[2] |
| Q-24 | `parse_feed(text, warnings)` 行模式输出超长标题/空定义/无法解析/跳过条目的 warning | 61 字标题与空定义均 added=0 且 warnings 非空 |
| Q-25 | `facts_backfill/facts_rebuild`、`relations_backfill/relations_rebuild` 改为返回实际写入条数（与 docstring 一致） | 无可抽词条返回 0/0；有事实/因果返回 1/1 |

## 3. 回归验证命令与结果

```bash
cd mini_brain
python _eval/qa_fix_verify.py                 # 25/25 PASS
python _eval/qa_repro.py                      # 复现 0 / 未复现 25
python mini_brain.py --selftest               # 19/19 命中 + 10/10 拒答 + 全链路断言
python _eval/synthetic_chain_suite.py         # 合成库链式推理 18/18
python _eval/regression_suite.py              # 拒答 23/25，命中 74/74，因果 9/9，多跳 7/7，合成 18/18，幂等 OK
python _eval/web_feed_exp.py                  # 36/36、20/20、18/18、正确拒答 10/12、歧义 4/9（与修复前逐题 0 差异）
python _eval/webfeed2_trial.py                # 概念 35/35、变体 34/35、事实 35/35、护栏 31/31、旧知识 40/40
```

主库 5392 HTTP 端到端（重启后）：`的`/`水是什么`/`2025` 拒答；`水熊虫为什么环境好转能重新复苏` causal 0.95；`胃溃疡的根本原因是什么` multihop root_cause 0.855；`哈希分桶为什么` 拒答且 reason 不回显标题；非对象 body 返回 HTTP 400；5398 词典库服务正常。

## 4. 保持不变的已知基线

- 拒答回归仍剩 2 条既有基线失败：`天眼三号量子石榴是什么`（0.475→量子石榴石谐振腔）、`嫦娥十九号月球矿石压缩机是什么`（0.488→月亮），与修复前一致。
- 第二批试跑错别字组 E 0/6 按容错口径命中（与既有设计一致，非我方回归）。
- 区间事实不参与数值比较（`value_num=NULL`），`_common_attrs`/`_pick_fact` 自动跳过；需要比较时请提供确定值。
