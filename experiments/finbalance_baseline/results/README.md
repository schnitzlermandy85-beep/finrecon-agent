# FinBalance 实验数据

[数据划分与来源](../../../data/finbalance/README.md) · [评分规范](../../../examples/finbalance_baseline/README.md) · [全部图表](../../../docs/figures/README.md)

## 213 包冻结测试

### 当前框架与 OCR 扰动

Qwen3-14B BF16 与 GPT-6.2-sol 使用同一版 Agent、相同的 213 个题包和可回查 PDF。2% 扰动施加在推理侧 OCR 文本，评分使用同一套答案。两组均包括 144 个正常包和 69 个冲突包。

| 模型与输入条件 | 均分 | 严格分录覆盖率 | 冲突误放 | 转复核 | 耗时（秒） | 总 tokens | 数据 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 14B · 原始 OCR | 84.17 | 84.00% | 1 | 54 | 521.332 | 844,819 | [逐包 CSV](test213/source-review-original-pdf/per-packet-scores.csv) · [汇总 JSON](test213/source-review-original-pdf/summary.json) |
| GPT · 原始 OCR | 91.43 | 88.22% | 1 | 19 | 1553.275 + 15.067 | 26,689,428 | [逐包 CSV](test213/agent/gpt-6.2-sol-source-review/original/per-packet-scores.csv) · [汇总 JSON](test213/agent/gpt-6.2-sol-source-review/original/summary.json) |
| 14B · 2% OCR 扰动 | 64.80 | 55.16% | 1 | 106 | 582.981 | 1,130,806 | [逐包 CSV](test213/source-review-ocr2pct-pdf/per-packet-scores.csv) · [汇总 JSON](test213/source-review-ocr2pct-pdf/summary.json) |
| GPT · 2% OCR 扰动 | 77.78 | 67.90% | 0 | 80 | 2048.142 | 32,864,484 | [逐包 CSV](test213/agent/gpt-6.2-sol-source-review/ocr2pct/per-packet-scores.csv) · [汇总 JSON](test213/agent/gpt-6.2-sol-source-review/ocr2pct/summary.json) |

四份 CSV 均有 213 条评分记录，可按 `record_id` 对齐。严格覆盖率以标准分录数为分母，要求科目、金额和完整凭证引用同时匹配。冲突误放按终审允许自动放行统计。GPT 原始组分别记录首次运行与确定性回放的耗时。总 tokens 取输入与输出之和，GPT 的输入含 Codex CLI 上下文。[14B 指标与复现](test213/source-review-original-pdf/README.md) · [GPT 运行口径与 14B 配对对照](test213/agent/gpt-6.2-sol-source-review/README.md)

### 本地 Qwen2.5-7B 与原件核验

框架 `ca6c0a1` 在原始 OCR 上取得 **72.15** 分，耗时 **52 分 21 秒**，共消耗 **1,037,359 token**。另提供两种 OCR 条件下的固定答卷对照。[逐包评分、用量和回放](test213/agent/qwen2.5-7b-source-review-bank/README.md)

### 历史基线与消融

| 实验 | 数据与说明 |
| --- | --- |
| 7B、14B 和 GPT 历史基线 | [成绩、逐包数据与运行成本](test213/README.md#历史基线) |
| Qwen3-14B BF16 直答 | [逐包数据 ZIP](finbalance-test-qwen3-14b-direct-bbaf67c.zip) |
| Qwen3-14B BF16 + Agent，历史退款框架 | [逐包数据 ZIP](finbalance-test-bbaf67c.zip) |
| 历史模块消融与证据不足转复核 | [实验数据与图表](test213/ablation-review/README.md) |

## 497 包开发验证

当前模块消融使用 497 包固定答卷，在原始 OCR 和 2% OCR 扰动下各做七组对照。另有 12 包 GPU 专项复跑和采购税关联回归。[完整报告](source-review-ablation/README.md)

| 内容 | 数据 |
| --- | --- |
| 模块指标与配对分差 | [指标 CSV](source-review-ablation/comparison.csv) · [配对 CSV](source-review-ablation/paired-effects.csv) · [汇总 JSON](source-review-ablation/summary.json) |
| 逐包评分和增删记录 | [运行数据 ZIP](source-review-ablation/run-data.zip) |
| 12 包 GPU 专项复跑 | [得分、耗时与 token CSV](source-review-ablation/gpu1-pilot.csv) |
| 模块与终审图表 | [模块消融](source-review-ablation/module-ablation.svg) · [终审与回查成本](source-review-ablation/review-and-cost.svg) |
