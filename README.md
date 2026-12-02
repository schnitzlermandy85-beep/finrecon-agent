# FinRecon Agent

FinRecon 是一个**多单据会计核验系统**。它从发票、付款通知和银行流水等资料中核对业务与凭证，生成带凭证引用的会计分录，再按分录重建期末资产负债表。系统识别到账务冲突时停止入账，证据不足时给出需要人工复核的单据和分录。

## 会计核验流程

**输入**是按题包组织的会计单据、单据元数据和账务上下文，包括会计期间、允许科目和期初余额。归档 PDF 可供回查。**输出**包括会计分录、凭证引用、期末资产负债表、冲突代码和复核任务。

1. **核对业务与单据**。建立证据索引，核对发票、付款分配和银行流水中的金额与归属。
2. **生成并核验分录**。结合语言模型和账务规则生成候选分录，检查凭证引用、遗漏、重复和可逐笔核对的银行交易。
3. **重建报表并终审**。按分录重算期末资产负债表，根据现有证据给出放行、待复核或冲突的处置结果。

[Agent 设计](docs/finrecon_agent_plan.md) · [原件核验与银行对账](https://github.com/schnitzlermandy85-beep/finrecon-agent/blob/35118ef4570eca78eecb9f47b8968f63fa235f9d/docs/finrecon_source_review.md)

## 数据资产与构建

项目以 FinBalance 合成会计业务为基准，合并上游 `main` 和 `coverage`，按 `record_id` 去重并做分层划分。正常包按行业、会计期间和难度分层，冲突包按冲突代码分层。项目整理了 **710 个题包和 13,506 份 PDF**，并为每份 PDF 记录来源。 [数据划分、文件校验与解压](data/finbalance/README.md)

| 划分 | 题包 | 正常 / 冲突 | 上游 PDF | 项目重建 PDF | PDF 合计 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 验证集 | 497 | 336 / 161 | 2,965 | 6,531 | 9,496 |
| 测试集 | 213 | 144 / 69 | 1,255 | 2,755 | 4,010 |
| 合计 | **710** | **480 / 230** | **4,220** | **9,286** | **13,506** |

- **单据与账务上下文**。题包包含客户发票、供应商账单、付款通知、银行流水、工资汇总和期初试算表等单据。每份单据保留编号、类型、日期、业务角色、文字和对应 PDF 路径，题包另含会计期间、允许科目和期初余额。
- **文档归档与来源标注**。保留已有的上游 PDF，对缺少 PDF 的单据使用上游渲染器从官方 OCR 重建。通过 `record_manifest.jsonl` 和 `asset_manifest.jsonl` 关联题包、单据和 PDF，标注 PDF 来自上游 `main`、上游 `coverage` 还是项目重建。两份数据归档提供 SHA‑256 校验值。
- **标准答案与实验数据**。归档保留上游标准分录、期末资产负债表和冲突标签。推理阶段只向模型提供任务可见字段，评分时再读取标准答案。项目另发布逐包评分和终审处置、模型耗时与 token 用量，以及验证集 14 组回放的逐包分数、分录增删和回归记录。 [实验数据总览](https://github.com/schnitzlermandy85-beep/finrecon-agent/blob/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/README.md) · [回放数据归档](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/source-review-ablation)

### 分录匹配数据

项目单独归档模型提交分录与标准分录的匹配结果。FinBalance 评分器将模型分录与标准分录一对一配对，结合借贷科目、金额和凭证引用集合标记匹配状态。归档提供逐笔诊断和逐包统计。

| 数据 | 内容 | 文件 |
| --- | --- | --- |
| 逐笔分录匹配诊断 | A 开发样例保留 13 笔标准分录与 17 笔模型分录，含双向匹配索引、分录内容、匹配状态和错误类型，可定位具体的完全匹配、凭证引用不符和多记分录 | [逐笔诊断 JSON](examples/finbalance_baseline/official_scores/A.json) |
| 213 包分录匹配统计 | 每包记录标准分录数、严格匹配数、多记、漏记和凭证引用不符。正常包合计 2,181 笔标准分录，支持比较基准输入和文本扰动条件下的分录核验结果 | [主评测 CSV](https://github.com/schnitzlermandy85-beep/finrecon-agent/blob/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/test213/source-review-original-pdf/per-packet-scores.csv) · [附加评测 CSV](https://github.com/schnitzlermandy85-beep/finrecon-agent/blob/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/test213/source-review-ocr2pct-pdf/per-packet-scores.csv) |

## 会计核验评测

六组配置使用同一批 **213 个 FinBalance 测试包**，其中正常包 144 个、冲突包 69 个。Qwen 直答与 Sol + Codex CLI 按原始答卷评分，FinRecon 按最终输出评分。综合分为项目百分制的题包等权均分。各组使用的工具、输入和上下文设置见实验档案。 [评测档案与评分规则](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/test213)

**Qwen3-14B BF16 加入 FinRecon 后，均分从 22.02 升至 84.17（+62.15 分），严格匹配从 589 笔增至 1,832 笔。** 全部 213 包的模型调用从 213 次增至 1,383 次，总 token 从 1,529,295 降至 844,819（−44.8%）。14B + FinRecon 在单张 RTX A6000、12 路并发下用时 8 分 41 秒。该组比 Sol + Codex CLI 高 17.36 分，归档总 token 少 82.0%。两种运行方式的 token 统计口径见成本表。 [14B 运行档案](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/test213/source-review-original-pdf) · [直答基线与用量](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/test213)

### 分录与报表

| 配置 | 全量均分 | 正常包均分 | 冲突包均分 | 严格分录匹配 / 2,181 | 报表匹配 / 144 | 解析失败 / 213 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Qwen3-14B BF16 直答 | 22.02 | 32.57 | 0.00 | 589（27.01%） | — | 20 |
| **Qwen3-14B BF16 + FinRecon** | **84.17** | 78.60 | 95.80 | **1,832（84.00%）** | 58 | 0 |
| Qwen2.5-7B 直答 | 7.10 | 10.50 | 0.00 | 125（5.73%） | 0 | 53 |
| Qwen2.5-7B + FinRecon | 72.15 | 60.82 | 95.80 | 1,672（76.66%） | 11 | 0 |
| GPT-6.2-sol + Codex CLI | 66.81 | 53.89 | 93.77 | 655（30.03%） | 77 | 0 |
| GPT-6.2-sol + FinRecon | 91.43 | 89.34 | 95.80 | 1,924（88.22%） | 100 | 0 |

严格匹配要求借贷科目、金额和完整凭证引用集合一致。分录覆盖率统一以正常包的 **2,181 笔标准分录**为分母，报表匹配统一以 **144 个正常包**为分母。解析失败包计 0 分，且不贡献匹配数。14B 直答归档未单列报表匹配数。 [14B 直答归档](https://github.com/schnitzlermandy85-beep/finrecon-agent/blob/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/finbalance-test-qwen3-14b-direct-bbaf67c.zip) · [匹配与报表评分规则](examples/finbalance_baseline/README.md)

### 分录错误与终审处置

| 配置 | 多记 / 漏记 / 凭证引用不符（笔） | 正常误报 / 冲突漏报（包） | 冲突代码全对 / 69 | 正常包放行（其中报表匹配） | 冲突误放 / 69 | 转复核 / 213 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Qwen3-14B BF16 直答 | 383 / 655 / 436 | 0 / 61 | 0 | — | — | — |
| **Qwen3-14B BF16 + FinRecon** | 281 / 103 / 157 | 0 / 2 | 64 | 91（53） | 1 | 54 |
| Qwen2.5-7B 直答 | 514 / 1,056 / 213 | 0 / 56 | 0 | — | — | — |
| Qwen2.5-7B + FinRecon | 1,153 / 149 / 147 | 0 / 2 | 64 | 27（8） | 0 | 119 |
| GPT-6.2-sol + Codex CLI | 52 / 945 / 531 | 36 / 1 | 57 | — | — | — |
| GPT-6.2-sol + FinRecon | 117 / 26 / 229 | 0 / 2 | 64 | 126（97） | 1 | 19 |

错项计数取可评分输出，解析失败单列。终审列适用于有放行机制的 FinRecon 配置。14B + FinRecon 的凭证引用不符从 436 笔降至 157 笔，仍有 54 包待复核。7B + FinRecon 减少了漏记，但多记仍较多，共 1,153 笔。 [逐包数据与终审口径](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/test213)

### 运行资源与成本

| 配置 | 运行环境 | 并发 | 模型调用 | 输入 token | 输出 token | 总 token | 平均 token / 包 | 整轮耗时 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Qwen3-14B BF16 直答 | RTX A6000 | 12 | 213 | 1,310,738 | 218,557 | 1,529,295 | 7,180 | 至少 26 分 54 秒 |
| **Qwen3-14B BF16 + FinRecon** | RTX A6000 | 12 | 1,383 | 770,422 | 74,397 | **844,819** | **3,966** | **8 分 41 秒** |
| Qwen2.5-7B 直答 | RTX 5060 | 1 | 213 | 1,318,832 | 231,809 | 1,550,641 | 7,280 | 1 小时 44 分 |
| Qwen2.5-7B + FinRecon | RTX 5060 | 1 | 1,493 | 856,878 | 180,481 | 1,037,359 | 4,870 | 52 分 21 秒 |
| GPT-6.2-sol + Codex CLI | Codex CLI | 4 | 213 | 4,496,733 | 184,424 | 4,681,157 | 21,977 | 23 分 52 秒 |
| GPT-6.2-sol + FinRecon | Codex CLI | 12 | 1,360 | 26,576,432 | 112,996 | 26,689,428 | 125,302 | 25 分 53 秒 + 15 秒回放 |

RTX 5060 上的两轮 7B 评测耗时包含各自的试跑或中断。14B 使用 RTX A6000，直答耗时仅保留续跑段，14B + FinRecon 的 84.17 分和资源数对应原件核验版，早期版本为 84.16 分。Sol + FinRecon 由 FinRecon 编排、Codex CLI 发起模型请求，基准组复用首次运行的草稿回放账务重建与终审。Codex CLI 的 token 包含会话上下文，Sol + FinRecon 的输入中有 24,097,280 个缓存 token。耗时受设备、并发和计时方式影响。成本表报告可核验的资源用量，实际账单未记录。 [7B 运行口径](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/test213/agent/qwen2.5-7b-source-review-bank) · [14B 运行口径](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/test213/source-review-original-pdf) · [Sol 回放与 token 口径](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/test213/agent/gpt-6.2-sol-source-review)

### 模块消融

- **213 包历史消融**覆盖 10 个条件。关闭逐笔举证与出账核验后，均分从 83.92 降至 73.46。关闭事件归属与制造去重后，多记从 288 笔增至 405 笔。 [历史消融档案](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/test213/ablation-review)
- **497 包验证集消融**在基准文本和 2% 扰动下各做七组固定答卷回放，另有 12 包专项重新生成。扰动回放中，银行逐笔对账和勾稽覆盖回查分别提高 3.85 分和 3.61 分。银行对账未新增模型 token，回查页数从 4,793 增至 11,327。扩展终审把冲突误放从 5 包降至 0 包，同时把正常包转复核从 73 包增至 243 包。 [模块消融与逐包记录](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/source-review-ablation)

### 附加评测：OCR 输入扰动

在同一批 213 个测试包的输入文本中施加 2% 字符扰动，沿用同一份 PDF 归档，观察单据文字受损后的分录表现。

| 配置 | 基准均分 → 扰动均分 | 严格分录数（基准 → 扰动） | 扰动组模型调用 | 扰动组总 token | 扰动组耗时 |
| --- | ---: | ---: | ---: | ---: | --- |
| 7B + FinRecon，固定答卷回放 | 72.01 → 70.04 | 1,671 → 1,608 | 0（新增） | 0（新增） | 160.43 秒（回放对照） |
| 14B + FinRecon，端到端 | 84.17 → 64.80 | 1,832 → 1,203 | 1,691 | 1,130,806 | 582.98 秒 |
| Sol + FinRecon，基准组回放、扰动组端到端 | 91.43 → 77.78 | 1,924 → 1,481 | 1,667 | 32,864,484 | 2,048.14 秒 |

7B 固定答卷回放的两列取启用银行对账与关联收据回查的结果。扰动条件下，加入这一步将均分从 66.87 提升到 70.04。 [7B 回放](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/test213/agent/qwen2.5-7b-source-review-bank) · [14B 扰动对照](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/test213/source-review-original-pdf) · [Sol 扰动对照](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/35118ef4570eca78eecb9f47b8968f63fa235f9d/experiments/finbalance_baseline/results/test213/agent/gpt-6.2-sol-source-review)

## 安装与复现

在仓库根目录使用 Python 3.11+ 和 Git 安装项目。安装会拉取固定版本的 FinBalance 评分器。

```sh
python -m pip install -e ".[dev]"
```

### 快速复算 A/B 开发样例

以下命令读取仓库里已有的答卷和标准答案，无需启动模型。解压需要支持 Zstandard 的 `tar`。预期输出为 A 包 **63.90**、B 包 **100.00**、均分 **81.95**。[逐笔分录匹配 JSON](examples/finbalance_baseline/official_scores/A.json) · [题面与评分规则](examples/finbalance_baseline/README.md)

```sh
tar -xf data/finbalance/validation.tar.zst -C data/finbalance validation/records.jsonl
python examples/finbalance_baseline/score.py data/finbalance/validation/records.jsonl
```

### 完整复现 14B 主评测

按 213 包实验说明准备兼容 OpenAI 接口的 Qwen3-14B 服务和 PDF、OCR 依赖，再运行评测脚本。归档包含逐包得分、分录匹配、耗时、token 和运行指纹。[数据归档校验与解压](data/finbalance/README.md) · [14B 完整运行命令](experiments/finbalance_baseline/results/test213/source-review-original-pdf/README.md#复现) · [全部实验与数据入口](experiments/finbalance_baseline/results/README.md)

```sh
python -m pytest -q tests/test_finrecon_checks.py tests/test_finrecon_split.py
```

## 仓库目录

| 目录 | 内容 |
| --- | --- |
| [src/finrecon/](src/finrecon/) | 分录生成、凭证核验、终审、银行对账和评测 |
| [experiments/finbalance_baseline/](experiments/finbalance_baseline/) | 评测、回放和消融实验 |
| [data/finbalance/](data/finbalance/) | 题包与 PDF 归档、划分和来源清单、校验值与数据许可 |
| [tests/](tests/) | 账务规则、数据划分和入账控制等测试 |

公开评测使用 FinBalance 发布的合成会计单据。分享本地运行产物前，检查日志和元数据中的姓名、账号和本机路径，并从分享包中排除 `.git/`、`.venv/`、`.tmp/` 和未经检查的运行日志。 [FinBalance 论文](https://aclanthology.org/2026.findings-emnlp.675/) · [数据许可](data/finbalance/DATA_LICENSE.md) · [代码许可](LICENSE)
