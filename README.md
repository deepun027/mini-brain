# MiniBrain · 最小可行知识问答原型

零第三方依赖的单文件中文知识问答原型：SQLite FTS5 预切 bigram 倒排召回 + 结构化词条 + 置信度阈值拒答 + AST 白名单沙盒 + 本地 token 鉴权。用最小实现对照重型多模块架构，验证"知识导入 / 拒答护栏 / 事实回复 / 可回归"这几条底线。

## 目录

```
mini_brain/
  mini_brain.py          # 单文件原型：词条库、召回、打分、拒答、沙盒、HTTP 工作台
  feed_docs.py           # 把研习资料抽成结构化词条
  feed_math_master.py    # 解析 MATH-MASTER 公式 / 难题档案并入库
  mini_brain_eval.md     # 首轮实测报告（命中率、耗时、失败案例）
  _eval/
    web_feed_exp.py      # 联网搜索 → 结构化投喂 → 95 问前后对比
    regression_suite.py  # 固化拒答护栏 / 命中回归 / FTS 幂等断言
    web_feed_eval.md     # 联网投喂实测报告（修复前）
    web_feed_eval_v2.md  # 四条改进落地后的复测报告
```

## 快速开始

```bash
cd mini_brain
python mini_brain.py --selftest                 # 内置自测：19/19 命中 + 7/7 拒答
python mini_brain.py --serve --port 5392        # 本地工作台 http://127.0.0.1:5392
python mini_brain.py --ask "贝叶斯公式是什么"
python mini_brain.py --feed "星弦引擎：一种虚构的柔性计算架构，代号 XC-7。"
python mini_brain.py --db data/your.sqlite3 --selftest   # 隔离库测试
```

## 核心设计

1. **中文召回**：NFKC + casefold + 停用词 + 同音/同义归一后预切字符 bigram，写入 FTS5 unicode61 独立倒排表；查询用 bigram OR 召回候选，再在应用层精排。
2. **边界与冲突判定**：ASCII 缩写要求字母数字边界；中文短别名仅认精确/高占比；问句数字、中文序号、年份、核心专名冲突分别降权，防止「真实专名 + 伪造后缀」误命中。
3. **拒答护栏**：低于阈值 0.42 直接拒答，不泄露候选、不编造定义。
4. **事实回复**：事实型问句从 `features` 抽取最相关事实句；`feed(atomic=True)` 可按「一事实一条目」拆原子词条。
5. **来源与版本**：来源域名分级加权（机构官网 > 权威媒体 > 百科科普 > 用户导入），支持 `version` / `valid_from` / `confidence` 字段。
6. **严格幂等**：重复投喂内容未变时跳过 FTS 重写，变更重放后自动 `optimize` 合并倒排段。
7. **安全**：AST 白名单沙盒（禁 Import/Attribute/While/递归，步数熔断）；服务仅绑定 127.0.0.1 并校验 `X-Token`。

## 回归结果（2026-12-30）

| 项目 | 结果 |
|---|---|
| 内置自测 | 命中 19/19，未知拒答 7/7 |
| 联网投喂 95 问 | 新增概念 36/36，变体 20/20，旧知识 18/18 零退化 |
| 拒答护栏 | 10/12 → 10/12（与基线持平，新增误命中 0） |
| 固化回归集 | 拒答 21/23（剩 2 条基线既有），命中 74/74，幂等 OK |

## 说明

- 所谓"训练"实为**知识导入**：写入结构化词条与倒排索引，不更新模型权重。
- 当前不支持多跳推理、多对象比较与因果解释；事实回复依赖已结构化入库的 `features`。
- 运行时数据库与投喂语料不入库，请按 `feed_*.py` 脚本自行构建。
