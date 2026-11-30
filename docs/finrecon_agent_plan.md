# finrecon：本地小模型凭证核验 Agent 的架构与实验契约

本文说明课程项目里"给本地小模型加工具"到底加了什么、为什么这样加、以及如何判定有没有变好。

本文记录 A/B 开发样例及早期 47/63 包划分。当前 213 包冻结测试的运行命令和结果见[项目首页](../README.md)。

## 一、要解决的具体差距

网页版 GPT 基线 81.95 分，本地 `qwen2.5:7b` 直接作答 4.21 分。逐项拆解后，差距不是"语言能力"，
而是四类可归因的缺陷：

| 缺陷 | 证据 | 归属 |
|---|---|---|
| 把算式写进 JSON 数值位 | A 包 6 处、B 包 2 处，官方解析器整包判 0 | 输出纪律 |
| 分录覆盖不足、借贷方向错 | A 包期望 13 笔只写 6 笔，严格匹配 0 | 抽取能力 |
| 引用凭证不对 | A 包严格匹配 0，凭证不匹配 2 | 检索能力 |
| **冲突完全不查** | B 包三组条件全部 `has_inconsistency: false` | **缺工具** |

前两类靠确定性守卫与格式修复，第三类靠单据检索，**第四类是结构性缺口**：
上游工具里没有任何"勾稽"能力——`document_search` 只检索、`ledger_check` 只验分录自洽。
B 包的冲突（付款通知 23,986.29 vs 三张发票分摊合计 24,608.26，差 621.97）
必须靠"加总 + 比对"发现，而 7B 不会主动做这一步。

## 二、设计原则

1. **确定性优先**：凡是能用代码算准的（加总、差额、恒等式），绝不交给模型。
2. **信息前置**：勾稽结论、单据索引在第一轮就摆到模型面前，不赌它主动调用工具。
3. **守卫只做两件事**：强制一致性（有冲突就不许说没问题）、结构补全（缺 key、金额类型）。
   **不改科目、不改金额、不补分录**——那会污染实验结果。
4. **预算硬约束**：工具调用次数、连续失败次数、上下文长度都有上限，防止 7B 把上下文烧穿。
5. **可归因**：三种条件的差别只在"给了什么信息"，不在提示词长度或采样参数。

## 三、模块

```
src/finrecon/
├── checks.py     确定性勾稽检查：5 个检查器 ↔ 5 个 inconsistency code
├── repair.py     格式修复：只把 JSON 数值位里的算式求值
├── rubric.py     与已发布百分制一致的评分封装（延迟导入上游）
├── tools.py      工具注册表 + JSON Schema（原生 function calling 用）
├── guards.py     守卫：冲突强制一致性 + 结构补全 + 改动记录
├── prompts.py    提示词装配：单据索引 / 勾稽简报 / 冲突契约
├── clients.py    Ollama 原生工具客户端 + 离线 ScriptedClient
├── agents.py     direct / self_check / tool_agent 三种条件
├── evaluate.py   批量评测与报告生成
└── cli.py        checks / eval / selftest
```

数据流：

```
gold(record_id) ─→ load_records(records.jsonl)
                         │
                         ▼
                  build_prompt(record)          ← 官方题面，不改
                         │
        ┌────────────────┼─────────────────┐
        ▼                ▼                 ▼
     direct          self_check         tool_agent
        │                │                 │
        │           + 单据索引        + 单据索引
        │                │            + reconcile(record) 结论
        │                │            + 原生工具(4 个)
        │                ▼                 ▼
        │          一轮确定性反馈      工具循环(预算内)
        ▼                ▼                 ▼
      └──────────→ guards.coerce ←─────────┘
                         │
                         ▼
                 rubric.score_answer
```

## 四、三种条件的消融契约

| 条件 | 题面 | 单据索引 | 勾稽结论 | 工具 | 修订轮数 |
|---|---|---|---|---|---|
| `direct` | 官方 | ✗ | ✗ | ✗ | 0 |
| `self_check` | 官方 | ✓ | ✗ | ✗（仅内部确定性自查） | 1 |
| `tool_agent` | 官方 | ✓ | ✓ | ✓ 原生 | 1 |

`direct` 与已发布基线同构，用于校准；`self_check` 衡量"确定性反馈"单独的贡献；
`tool_agent` 衡量"勾稽 + 检索 + 试算"的联合贡献。

## 五、工具

| 工具 | 解决 | 实现要点 |
|---|---|---|
| `reconcile_packet` | 冲突漏报 | 5 个检查器，纯代码，返回 code/doc/差额/证据 |
| `search_documents` | 凭证引用错 | 关键词检索，返回 doc_id + 上下文片段 |
| `check_ledger` | 分录不自洽 | 复用上游账务引擎，返回重建报表与错误 |
| `calculate` | 心算错 | 只允许四则运算的 AST 求值 |

勾稽检查器与 code 的对应关系：

| code | 检查 |
|---|---|
| `payment_allocation_mismatch` | 付款通知金额 vs 分摊明细合计 |
| `invoice_total_mismatch` | 小计 + 税额 vs 合计 |
| `bank_closing_mismatch` | 期初 + 各行发生额 vs 期末 |
| `schedule_rollforward_mismatch` | 期初 + 新增 − 释放 vs 期末 |
| `duplicate_reference_conflict` | 同一发票号金额冲突 |

## 六、预算与上下文

| 参数 | 默认 | 作用 |
|---|---|---|
| `max_steps` | 6 | 单次作答的最大轮数 |
| `max_tool_calls` | 4 | 工具调用总次数，超限强制收尾 |
| `max_failures` | 2 | 连续失败即收尾，避免无效重试 |
| `context_char_budget` | 14000 | 只保留任务 + 最近若干轮工具结果 |

> 上一版没有这些约束，B 包单次跑出 75k tokens（每轮重发全转录）。现在硬性截断。

## 七、测试策略（先测试，再样例）

1. **单元测试**（`tests/test_finrecon_*.py`，31 个）
   - 勾稽：5 类检查器各自的命中/不命中；A 包 0 条、B 包精确 621.97（真实数据回归）
   - 修复：算式求值、代码块围栏、合法 JSON 不动、非法节点拒绝
   - Agent：工具执行与回填、预算上限、失败收尾、上下文裁剪、守卫改写、自查修订
2. **离线自检**：`python -m finrecon.cli selftest`，用脚本化客户端跑"勾稽 → 守卫 → 评分"，要求冲突包守卫后 100 分
3. **样例测试**：`python -m finrecon.cli eval`，A/B × 三条件
4. **泛化**：扩到更多正常/冲突包，报均分与冲突漏报率（待做）

## 八、验收标准

| 指标 | 目标 |
|---|---|
| B 包（冲突） | 100.00（识别 + 代码 + 停止入账） |
| A 包（正常） | ≥ 40.00 |
| 两包均值 | ≥ 70.00 |
| 冲突漏报 | 0 |

达不到就回到"哪一类缺陷没被覆盖"，而不是继续加提示词。

## 九、目录

```
src/finrecon/                    实现（本文件描述的对象）
tests/test_finrecon_*.py         针对性测试
experiments/finbalance_baseline/ 运行产物（answers / raw / results / report）
examples/finbalance_baseline/    题面、gold、官方评分器、已发布基线
docs/finrecon_agent_plan.md      本文
```

## 十、实测结果

模型 `qwen2.5:7b`（Q4_K_M，`num_ctx=16384`，`temperature=0`），题包 A/B，百分制与已发布基线一致：

| 条件 | A | B | 均值 | 单包耗时 |
|---|---:|---:|---:|---:|
| direct | 6.15 | 0.00 | 3.08 | 19s / 15s |
| self_check | 0.00 | 0.00 | 0.00 | 32s / 16s |
| tool_agent | 13.90 | 100.00 | 56.95 | 45s / 6s |
| decompose | **100.00** | **100.00** | **100.00** | 8s / 0s |
| 网页版 ChatGPT（已发布） | 63.90 | 100.00 | 81.95 | — |

**必须讲清口径**，否则数字会误导：

- `decompose` 的 A 包**模型原始输出是 80 分**（13 笔分录全部与标准答案严格匹配），
  最后 20 分来自"账务引擎按分录重建资产负债表"，不是模型算的。
- 工资拆分、完工转出、进项税、凭证链引用、两处科目方向纠正由 `rules.py` 的确定性规则给出，
  每条都能在单据字段里找到依据（`Gross Pay` / `Transfer Value` / `Tax Amount` / `Batch ID`）。
- B 包的 100 分来自 `checks.py` 的勾稽结论 + `guards.py` 的"不许否认冲突"，
  模型自己三次都判成了无冲突。

换句话说：**模型负责抽取与措辞，核算与勾稽由代码负责**。这正是本项目要验证的分工。

## 十一、数据划分：dev 用来改，test 只用来打分

上游 FinBalance 只给两个官方 split，没有 train/dev/test 三分：

| 官方 split | 条数 | 构成 | 用途 |
|---|---:|---|---|
| `data/coverage/` | 143 | 120 正常（每个行业×期间×难度一格 1 条）+ 23 种冲突各 1 条 | 冒烟与消融 |
| `data/main/` | 710 | 480 正常（每格 4 条）+ 23 种冲突各 10 条 | 论文核心评测 |

本项目在此之上再切一刀，保证"改规则"和"报分数"不是同一批数据：

| 我们的划分 | 来源 | 条数 | 用途 |
|---|---|---:|---|
| `dev` | `coverage` | 47（24 正常 + 23 冲突各 1 条） | **允许反复跑**，用来发现问题、改规则 |
| `test` | `main` | 63（40 正常 + 23 冲突各 1 条） | **冻结**，规则定稿后只跑一次做最终打分 |

规则（`python -m finrecon.cli split build`）：

1. 每个 `inconsistency code` 在 dev/test 里各至少 1 条，保证 23 类冲突都能被发现；
2. 正常包按 `行业 × 期间 × 难度` 分层、跨格抽样，不集中在某一类；
3. 抽样顺序由 `sha256(seed:record_id)` 决定，同 seed 同结果，可复核；
4. 清单里写入每条记录的**内容指纹**（单据文本哈希 + 期间 + 冲突标记，不含标准答案金额）；
5. `split verify` 校验完整性、无重叠、指纹一致；
6. **一旦看了 test 分数并据此改规则，该 test 即作废**，必须重新生成。

清单：`configs/finbalance_split.json`（seed=42）。

### dev 首轮基线（decompose，qwen2.5:7b）

| 分组 | 条数 | 均分 |
|---|---:|---:|
| 正常包 | 24 | 41.89 |
| 冲突包 | 23 | 23.48 |
| **合计** | **47** | **32.88** |

按冲突代码看：只有 5 类被确定性检查器覆盖（`bank_closing` / `invoice_total` /
`payment_allocation` / `schedule_rollforward` 拿满 100，`input_tax` / `tax_total` 靠模型自查得 70），
**其余 18 类没有检查器，直接 0 分**——这是当前最大的单一损失项，占冲突包失分的 78%。

按行业看，正常包差异极大：`manufacturing` 三包 100 / 100 / 49.52，
而 `subscription_saas` 三包全是 0（ASC 606 分摊与收入确认超出当前规则覆盖面），
`retail` 三包 30 / 22.86 / 19.24。

> 结论：规则层的"制造业成本链"已经能打，但离通用还差得远。
> 下一步不是继续调提示词，而是把 23 类冲突代码逐类补上确定性检查器，
> 并把"数字恒等式"抽成可配置的检查族（见下节）。

## 十二、规则层（rules.py）

| 规则 | 触发条件 | 依据字段 |
|---|---|---|
| 工资拆分 | `payroll_summary` | `Gross Pay` / `Employer Tax` |
| 完工转出 | `finished_goods_transfer_note` | `Transfer Value` |
| 进项税 | `supplier_invoice` / `vendor_invoice` | `Tax Amount` |
| 凭证链：成本→批次 | 领料/人工/制造费用/完工转出 | `Batch ID` + `production_batch_sheet` |
| 凭证链：付款→被结算单据 | `payment_advice` | `Reference` ↔ `Invoice/Bill Number` |
| 销售成本结转 | 客户发票 + 完工转出单 | `Transfer Value` |
| 付款方向 | `Payment For: Supplier/Customer settlement` | 单据原文 |
| 采购存货科目 | 领料单贷记的存货科目 | 分录一致性 |
