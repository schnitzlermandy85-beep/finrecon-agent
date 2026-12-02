# FinRecon 论文图表

## 当前主评测的数据入口

当前主评测覆盖六组配置。14B + FinRecon 原件核验版为 **84.17 分**、严格匹配 **1,832/2,181** 笔分录、总 token **844,819**。对应结果可按 `record_id` 与 14B 直答对齐。[当前主表](../../README.md#会计核验评测) · [实验索引](../../experiments/finbalance_baseline/results/README.md#213-包会计核验主评测) · [14B 逐包 CSV](../../experiments/finbalance_baseline/results/test213/source-review-original-pdf/per-packet-scores.csv)

## 历史图表

以下三个 PDF 和绘图脚本对应发布的五组历史结果。14B + Agent 使用 `bbaf67c` 归档的 **84.16** 分，7B + Agent 使用 `ca6c0a1`。这些图均基于同一批 213 个题包，图中文字为英文。

### 图 1　冻结测试集成绩

[矢量 PDF](01-test-scores.pdf)

五种公开配置在全量、正常包和冲突包上的等权均分。直答按模型原始输出评分，Agent 按最终输出评分。

| 配置 | 全量 | 正常 | 冲突 |
| --- | ---: | ---: | ---: |
| Qwen2.5-7B direct | 7.10 | 10.50 | 0.00 |
| Qwen2.5-7B + Agent | 72.15 | 60.82 | 95.80 |
| Qwen3-14B direct | 22.02 | 32.57 | 0.00 |
| Qwen3-14B + Agent | 84.16 | 78.59 | 95.80 |
| GPT-6.2-sol + 官方 Codex CLI 工具（直答） | 66.81 | 53.89 | 93.77 |

### 图 2　Agent 与直答的逐包分差

[矢量 PDF](02-paired-score-gains.pdf)

按相同模型和题包 ID 配对。横轴为 Agent 得分减直答得分，纵轴为分差不超过该值的题包比例。

| 模型 | 题包 | 平均分差 | 中位分差 | 提升包 | 持平包 |
| --- | --- | ---: | ---: | ---: | ---: |
| Qwen2.5-7B | Normal packets | +50.32 | +51.41 | 143 | 0 |
| Qwen3-14B | Normal packets | +46.02 | +42.17 | 144 | 0 |
| Qwen2.5-7B | Conflict packets | +95.80 | +100.00 | 67 | 2 |
| Qwen3-14B | Conflict packets | +95.80 | +100.00 | 67 | 2 |

### 图 3　解析失败与冲突误判

[矢量 PDF](03-error-breakdown.pdf)

三栏分别报告答卷解析失败、正常包冲突误报、冲突包漏报。解析失败另计，该类答卷缺少冲突判断指标，零分也可能有其他原因。

复现命令为 `python plot_finbalance.py <仓库检出目录>`，需安装 Matplotlib 和 NumPy。

## 最新消融图表

新一轮消融使用 497 个验证包，在原始 OCR 和 2% 字符扰动下分别做配对回放。模块图展示均分变化和配对 95% 区间，终审图展示冲突放行、正常包转复核和复读页数。

- [模块消融图](../../experiments/finbalance_baseline/results/source-review-ablation/module-ablation.svg)
- [终审风险与原件回查成本](../../experiments/finbalance_baseline/results/source-review-ablation/review-and-cost.svg)
- [逐包数据与实验口径](../../experiments/finbalance_baseline/results/source-review-ablation/README.md)
