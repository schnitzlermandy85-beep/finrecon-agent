# FinBalance 会计凭证核验评估

项目使用 FinRecon 评估本地模型和工具能否根据 FinBalance 的会计单据生成正确分录、引用支持凭证、重建资产负债表，并在单据冲突时停止入账。

| 入口 | 内容 |
|---|---|
| [全量数据](data/finbalance/README.md) | 710 条独立样本，验证集 497 条、测试集 213 条，附来源、校验值与解压说明 |
| [评估口径与复跑](experiments/README.md) | 指标、已有结果、当前 CLI 支持的范围 |
| [评分样例](examples/finbalance_baseline/README.md) | A/B 题面、模型答卷、标准答案及评分规则 |
| [评估代码](src/finrecon) · [架构说明](docs/finrecon_agent_plan.md) | 批量评测、评分和 Agent 实现 |

## 当前进度

数据已划分并校验。验证集用于迭代模型和规则，测试集用于方案冻结后的最终评分。项目已有的 A/B 基线和 47 条开发集结果见[历史实验](experiments/README.md#已发布结果)。

当前 CLI 的 `eval --split` 使用 [47 条开发 / 63 条冻结测试清单](configs/finbalance_split.json)。接入 497/213 清单并运行全量评估仍待完成。

FinBalance 数据由上游按 CC BY 4.0 发布，见[数据许可](data/finbalance/DATA_LICENSE.md)和[原论文](https://aclanthology.org/2026.findings-emnlp.675/)。
