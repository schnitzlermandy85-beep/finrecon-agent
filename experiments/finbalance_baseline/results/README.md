# FinRecon 实验索引

主评测使用同一批 FinBalance 测试包，共 **213 包**，其中正常包 144 个、冲突包 69 个。各组沿用固定版本的官方评分器和项目百分制。主评测、模块消融与输入扰动各有独立的结果入口。[数据划分](../../../data/finbalance/README.md) · [评分规范](../../../examples/finbalance_baseline/README.md) · [论文图表与版本](../../../docs/figures/README.md)

## 213 包会计核验主评测

| 配置 | 全量 / 正常 / 冲突均分 | 严格分录匹配 / 2,181 | 总 token | 逐包结果与配置 |
| --- | ---: | ---: | ---: | --- |
| Qwen3-14B BF16 直答 | 22.02 / 32.57 / 0.00 | 589 | 1,529,295 | [逐包 CSV、汇总与运行配置 ZIP](finbalance-test-qwen3-14b-direct-bbaf67c.zip) |
| **Qwen3-14B BF16 + FinRecon** | **84.17 / 78.60 / 95.80** | **1,832** | **844,819** | [逐包 CSV](test213/source-review-original-pdf/per-packet-scores.csv) · [配置与复现](test213/source-review-original-pdf/README.md) |
| Qwen2.5-7B 直答 | 7.10 / 10.50 / 0.00 | 125 | 1,550,641 | [逐包 JSONL](test213/direct/qwen2.5-7b/scores.jsonl) · [运行口径](test213/README.md#运行口径) |
| Qwen2.5-7B + FinRecon | 72.15 / 60.82 / 95.80 | 1,672 | 1,037,359 | [逐包 JSONL](test213/agent/qwen2.5-7b-source-review-bank/scores.jsonl) · [配置与回放](test213/agent/qwen2.5-7b-source-review-bank/README.md) |
| GPT-6.2-sol + Codex CLI | 66.81 / 53.89 / 93.77 | 655 | 4,681,157 | [逐包 JSONL](test213/direct/gpt-6.2-sol-medium/scores.jsonl) · [运行口径](test213/README.md#运行口径) |
| GPT-6.2-sol + FinRecon | 91.43 / 89.34 / 95.80 | 1,924 | 26,689,428 | [逐包 CSV](test213/agent/gpt-6.2-sol-source-review/original/per-packet-scores.csv) · [配置与回放口径](test213/agent/gpt-6.2-sol-source-review/README.md) |

分录匹配以 144 个正常包的 2,181 笔标准分录为分母，各组按题包编号对齐。严格匹配要求借贷科目、金额和完整凭证引用一致。解析失败包计 0 分且不贡献匹配数。14B 直答仅记录续跑段耗时，Sol + FinRecon 的主评测保留模型草稿并确定性回放账务流程。成本与放行结果见[项目主表](../../../README.md#会计核验评测)。

## 模块消融与专项回归

| 实验 | 设计 | 数据 |
| --- | --- | --- |
| 497 包验证集消融 | 基准文本和 2% 扰动各七组固定答卷回放，另含 12 包 GPU 专项复跑和采购税关联回归 | [说明](source-review-ablation/README.md) · [指标 CSV](source-review-ablation/comparison.csv) · [配对效应 CSV](source-review-ablation/paired-effects.csv) · [汇总 JSON](source-review-ablation/summary.json) · [逐包归档 ZIP](source-review-ablation/run-data.zip) |
| 213 包历史消融 | 十个条件，覆盖逐笔举证、出账核验、事件归属、制造去重和转复核 | [说明与图表](test213/ablation-review/README.md) · [逐包归档 ZIP](test213/ablation-review/run-data.zip) |

## 附加评测：OCR 输入扰动

在同一批题包上对推理侧单据文本施加 2% 字符扰动，继续使用同一份 PDF 归档。表中两列是各运行口径下的包级均分。

| 配置与口径 | 基准文本 | 2% 扰动 | 逐包对照 |
| --- | ---: | ---: | --- |
| 14B + FinRecon，端到端 | 84.17 | 64.80 | [基准 CSV](test213/source-review-original-pdf/per-packet-scores.csv) · [扰动 CSV](test213/source-review-ocr2pct-pdf/per-packet-scores.csv) |
| 7B + FinRecon，固定答卷回放并启用银行对账 | 72.01 | 70.04 | [基准 JSONL](test213/agent/qwen2.5-7b-source-review-bank/replay-original.jsonl) · [扰动 JSONL](test213/agent/qwen2.5-7b-source-review-bank/replay-ocr2pct.jsonl) · [回放汇总](test213/agent/qwen2.5-7b-source-review-bank/replay-summary.json) |
| Sol + FinRecon，基准组回放、扰动组端到端 | 91.43 | 77.78 | [基准 CSV](test213/agent/gpt-6.2-sol-source-review/original/per-packet-scores.csv) · [扰动 CSV](test213/agent/gpt-6.2-sol-source-review/ocr2pct/per-packet-scores.csv) |

## 历史版本

14B + Agent 的早期退款核验框架在 213 包上取得 **84.16** 分，对应历史图 1。当前首页的 **84.17** 来自原件核验版。[早期逐包 ZIP](finbalance-test-bbaf67c.zip) · [两个版本的对照](test213/source-review-original-pdf/README.md) · [历史图表](../../../docs/figures/README.md#历史图表)
