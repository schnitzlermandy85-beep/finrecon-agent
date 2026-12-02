# FinBalance 213 包冻结测试结果

使用仓库的 `data/finbalance/test.tar.zst` 共 213 个题包，含 144 个正常包与 69 个冲突包。所有基线用 FinBalance 官方评分器 `a1062b7` 及项目百分制 v1.0，题包等权。测试时以 `Packet` 代替原题包 ID，模型接收任务要求及题包证据，原件核验配置可回查 PDF，标准答案仅在评分阶段使用。[数据说明](../../../../data/finbalance/README.md) · [评分规范](../../../../examples/finbalance_baseline/README.md)

## Qwen3-14B BF16 原件核验

Qwen3-14B BF16 两次使用同一版框架和同一批可回查 PDF，分别输入原始和扰动 OCR 文本。[完整指标、终审处置与复现](source-review-original-pdf/README.md) · [实验数据总览](../README.md)

| 输入条件 | 全量（213） | 正常（144） | 冲突（69） | 严格覆盖率 | 逐包及汇总 |
| --- | ---: | ---: | ---: | ---: | --- |
| 原始 OCR | **84.17** | 78.60 | 95.80 | 84.00% | [CSV](source-review-original-pdf/per-packet-scores.csv) · [JSON](source-review-original-pdf/summary.json) |
| 2% OCR 扰动 | **64.80** | 50.86 | 93.91 | 55.16% | [CSV](source-review-ocr2pct-pdf/per-packet-scores.csv) · [JSON](source-review-ocr2pct-pdf/summary.json) |

## GPT-6.2-sol 原件核验

| 输入条件 | 全量（213） | 正常（144） | 冲突（69） | 严格覆盖率 | 逐包及汇总 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| 原始 OCR | **91.43** | 89.34 | 95.80 | 88.22% | [CSV](agent/gpt-6.2-sol-source-review/original/per-packet-scores.csv) · [JSON](agent/gpt-6.2-sol-source-review/original/summary.json) |
| 2% OCR 扰动 | **77.78** | 70.75 | 92.46 | 67.90% | [CSV](agent/gpt-6.2-sol-source-review/ocr2pct/per-packet-scores.csv) · [JSON](agent/gpt-6.2-sol-source-review/ocr2pct/summary.json) |

原始组复用 GPT 草稿完成确定性回放。扰动组使用完整账务依赖端到端运行。[配对对照、耗时与用量](agent/gpt-6.2-sol-source-review/README.md)

## 本地 Qwen2.5-7B 原件核验

使用框架 `ca6c0a1`，输入原始 OCR 和可回查 PDF。

| 全量（213） | 正常（144） | 冲突（69） | 数据 |
| ---: | ---: | ---: | --- |
| **72.15** | 60.82 | 95.80 | [逐包 JSONL](agent/qwen2.5-7b-source-review-bank/scores.jsonl) · [运行配置与固定答卷回放](agent/qwen2.5-7b-source-review-bank/README.md) |

## 历史基线

| 分组 | 模型与运行方式 | 全量（213） | 正常（144） | 冲突（69） | 逐包评分 |
| --- | --- | ---: | ---: | ---: | --- |
| 模型直答 | GPT-6.2-sol + 官方 Codex CLI 工具（`medium`） | **66.81** | 53.89 | 93.77 | [JSONL](direct/gpt-6.2-sol-medium/scores.jsonl) |
| 模型直答 | Qwen `qwen2.5:7b` | **7.10** | 10.50 | 0.00 | [JSONL](direct/qwen2.5-7b/scores.jsonl) |
| 模型直答 | Qwen3-14B，BF16 | **22.02** | 32.57 | 0.00 | [CSV 与运行设置（ZIP）](../finbalance-test-qwen3-14b-direct-bbaf67c.zip) |
| Agent 辅助 | Qwen3-14B，BF16，`indexed_decompose_deposit_refunds` | **84.16** | 78.59 | 95.80 | [CSV 与运行设置（ZIP）](../finbalance-test-bbaf67c.zip) |

## 运行口径

- GPT-6.2-sol 通过已登录的官方 Codex CLI 逐包独立直答，评分取首份通过工具使用检查的原始答卷。213 份答卷均通过解析。正常包误报 36 个，冲突包漏报 1 个，另有 11 个冲突包代码不匹配。
- Qwen 直答使用本机 Ollama 的 `qwen2.5:7b`（ID `f82ea83ee029`），与 GPT 直答使用相同题面。每包调用一次，温度 0，上下文 20,480，生成上限 4,096。按原始答卷评分，53 包解析失败，15 包达到生成上限。冲突包中 13 包解析失败，其余 56 包均漏报。逐包文件另含输入与生成 token 数及停止原因。
- 新版 Qwen + Agent 使用本机 Ollama 模型 `qwen2.5:7b` 和 8,192 上下文，开启 PDF 文本层回查、终审和银行对账。69 个冲突包均未自动放行。[逐包评分与工具回放](agent/qwen2.5-7b-source-review-bank/README.md)
- 两组 Qwen3-14B 结果使用同一冻结测试集、BF16 和 RTX A6000。直答按原始回复评分，Agent 按最终输出评分。各自的上下文配置和逐包成绩见归档。
- 各 `scores.jsonl` 每行对应一包，包含 `record_id`、标准冲突标记 `inconsistent`、百分制 `points`、解析状态 `parse_ok` 及逐项 `metrics`。可按 `record_id` 进行配对统计。

[论文图表](../../../../docs/figures/README.md) · [A/B 公开开发样例](../../../../examples/finbalance_baseline/README.md)

## 基线耗时与 Token 用量

最终耗时按首次创建运行检查点到最终结果写入的墙钟时间计算，包含中断、等待、续跑以及因上下文设置调整而重启的试跑。Token 与模型调用数取纳入最终评分的 213 条记录。

| 配置 | 最终墙钟耗时 | 并发 | 模型调用 | 输入 Token | 输出 Token | 总 Token |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| GPT-6.2-sol + 官方 Codex CLI 工具（直答） | 23 分 52 秒 | 4 | 213 | 4,496,733 | 184,424 | 4,681,157 |
| Qwen2.5-7B 直答 | 1 小时 44 分 00 秒 | 1 | 213 | 1,318,832 | 231,809 | 1,550,641 |
| Qwen2.5-7B + 原件核验与银行对账 | 52 分 21 秒 | 1 | 1,493 | 856,878 | 180,481 | 1,037,359 |
| Qwen3-14B BF16 直答 | 至少 26 分 54 秒（仅续跑段有记录） | 12 | 213 | 1,310,738 | 218,557 | 1,529,295 |
| Qwen3-14B BF16 + Agent | 6 分 20 秒（归档墙钟） | 12 | 1,375 | 757,351 | 70,381 | 827,732 |

- 本机 Qwen2.5-7B 直答从 16,384 上下文的首次试跑开始计时。Qwen2.5-7B 原件核验从本次首次启动计时。
- Qwen3-14B 直答续跑前已完成 12 包，归档缺少首次启动的时间戳。归档记录续跑段墙钟为 1,613.552 秒，完整耗时未知。[Qwen3-14B 直答归档](../finbalance-test-qwen3-14b-direct-bbaf67c.zip)
- GPT 历史直答的输入 Token 统计包含 Codex CLI 提供的上下文。该运行的账单金额、缓存命中及推理 Token 未单独记录。墙钟时间受设备、并发和中断影响。

## 后续模块消融

当前模块消融使用 497 个开发验证包，覆盖原始 OCR 与 2% 字符扰动，另含 12 包 GPU 复跑。[最新消融与图表](../source-review-ablation/README.md)

早期 213 包的 10 组模块消融与证据不足转复核实验见[历史消融档案](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/ca6c0a1abe07c9f82043bbbd2551b3e78ec6c677/experiments/finbalance_baseline/results/test213/ablation-review)。
