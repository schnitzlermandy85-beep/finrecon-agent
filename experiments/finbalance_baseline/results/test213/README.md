# FinBalance 冻结测试集基线

使用仓库的 `data/finbalance/test.tar.zst` 共 213 个题包，含 144 个正常包与 69 个冲突包。所有基线用 FinBalance 官方评分器 `a1062b7` 及项目百分制 v1.0，题包等权。测试时以 `Packet` 代替原题包 ID，模型接收任务要求和题包 OCR，标准答案仅在评分阶段使用。[数据说明](../../../../data/finbalance/README.md) · [评分规范](../../../../examples/finbalance_baseline/README.md)

| 分组 | 模型与运行方式 | 全量（213） | 正常（144） | 冲突（69） | 逐包评分 |
| --- | --- | ---: | ---: | ---: | --- |
| 模型直答 | GPT `gpt-6.2-sol`，`medium` | **66.81** | 53.89 | 93.77 | [JSONL](direct/gpt-6.2-sol-medium/scores.jsonl) |
| 模型直答 | Qwen `qwen2.5:7b` | **7.10** | 10.50 | 0.00 | [JSONL](direct/qwen2.5-7b/scores.jsonl) |
| 模型直答 | Qwen3-14B，BF16 | **22.02** | 32.57 | 0.00 | [CSV 与运行设置（ZIP）](../finbalance-test-qwen3-14b-direct-bbaf67c.zip) |
| Agent 辅助 | Qwen `qwen2.5:7b`，`indexed_decompose_deposit_refunds` | **71.49** | 59.84 | 95.80 | [JSONL](agent/qwen2.5-7b-deposit-refunds/scores.jsonl) |
| Agent 辅助 | Qwen3-14B，BF16，`indexed_decompose_deposit_refunds` | **84.16** | 78.59 | 95.80 | [CSV 与运行设置（ZIP）](../finbalance-test-bbaf67c.zip) |

## 运行口径

- GPT 通过已登录的 Codex CLI 逐包独立直接作答，评分取首份通过工具使用检查的原始答卷。213 份答卷均通过解析。正常包误报 36 个，冲突包漏报 1 个，另有 11 个冲突包代码不匹配。
- Qwen 直答使用本机 Ollama 的 `qwen2.5:7b`（ID `f82ea83ee029`），与 GPT 直答使用相同题面。每包调用一次，温度 0，上下文 20,480，生成上限 4,096。按原始答卷评分，53 包解析失败，15 包达到生成上限。冲突包中 13 包解析失败，其余 56 包均漏报。逐包文件另含输入与生成 token 数及停止原因。
- Qwen + Agent 用项目提交 `bbaf67c`，本机 Ollama 模型 `qwen2.5:7b`（ID `f82ea83ee029`），上下文 8,192，温度 0。按 Agent 最终输出评分，包含确定性核对、审计及账务引擎处理。正常包误报 0 个，冲突包漏报 2 个，另有 3 个冲突包代码不匹配。
- 两组 Qwen3-14B 结果使用同一冻结测试集、BF16 和 RTX A6000。直答按原始回复评分，Agent 按最终输出评分。各自的上下文配置和逐包成绩见归档。
- 各 `scores.jsonl` 每行对应一包，包含 `record_id`、标准冲突标记 `inconsistent`、百分制 `points`、解析状态 `parse_ok` 及逐项 `metrics`。可按 `record_id` 进行配对统计。

[论文图表](../../../../docs/figures/README.md) · [A/B 公开开发样例](../../../../examples/finbalance_baseline/README.md)
