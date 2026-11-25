# FinRecon · 会计分录凭证核验 Agent

FinRecon 用本地小模型处理 FinBalance 会计题包。模型从原始单据抽取分录和凭证引用，程序执行金额勾稽、规则校验和资产负债表重建。任务是补齐有证据的分录，并在单据冲突时停止入账。

## 从这里开始

| 想做什么 | 入口 |
|---|---|
| 下载全量数据 | [FinBalance 数据与解压说明](data/finbalance/README.md) |
| 查看已经跑过的实验 | [实验记录和复跑命令](experiments/README.md) |
| 查看示例题面、答卷和评分 | [A/B 基线材料](examples/finbalance_baseline/README.md) |
| 理解 Agent 如何工作 | [架构与实验契约](docs/finrecon_agent_plan.md) · [实现](src/finrecon) |
| 查看原有 A 股研究项目 | [A 股 V0.3 使用说明](ASHARE_V0_3.md) · [实现](src/ashare_agent) |

## 实验进度

| 评测范围 | 结果 |
|---|---|
| A/B 两个开发题包 | 网页版 ChatGPT 81.95，`qwen2.5:7b` 当前框架直接作答 3.08，原生工具 56.95，分解流程 100.00 |
| 冻结方案的 47 条开发集 | 分解流程均值 32.88，正常包 41.89，冲突包 23.48 |

A/B 的 100 分包含确定性规则、冲突守卫和账务引擎的贡献。当前优先补齐冲突检查器，再用冻结测试集评估。详细的评分口径和失败案例见[架构文档的实测部分](docs/finrecon_agent_plan.md#十实测结果)。

## 两套划分

| 划分 | 样本数 | 用途 |
|---|---|---|
| [项目已有冻结方案](configs/finbalance_split.json) | 开发 47 / 测试 63 | 复跑既有实验，供当前 CLI 的 `eval --split dev/test` 使用 |
| [全量 70/30 方案](data/finbalance/README.md) | 验证 497 / 测试 213 | 全量数据归档，保留原开发与测试案例的归属 |

FinBalance 数据由上游按 CC BY 4.0 发布，见[数据许可](data/finbalance/DATA_LICENSE.md)和[原论文](https://aclanthology.org/2026.findings-emnlp.675/)。[仓库文档索引](docs/README.md) · [示例目录索引](examples/README.md)
