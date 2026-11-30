# FinRecon Agent

基于 FinBalance 的会计分录与凭证核验 Agent。系统从题包 OCR 建立证据索引，先核对金额与付款分配，再结合规则和模型生成分录。通过凭证归属、漏记与重复入账审核后，账务引擎按分录重建期末资产负债表。

## 冻结测试集结果

五种配置均使用相同的 213 个测试包，其中正常包 144、冲突包 69。直答按原始回复评分，Agent 按最终输出评分。表中分数为项目百分制均分。

| 配置 | 全量 | 正常包 | 冲突包 |
| --- | ---: | ---: | ---: |
| Qwen2.5-7B 直答 | 7.10 | 10.50 | 0.00 |
| Qwen2.5-7B + Agent | 71.49 | 59.84 | 95.80 |
| Qwen3-14B BF16 直答 | 22.02 | 32.57 | 0.00 |
| Qwen3-14B BF16 + Agent | 84.16 | 78.59 | 95.80 |
| GPT-6.2-sol + 官方 Codex CLI 工具（直答） | 66.81 | 53.89 | 93.77 |

[逐包评分与运行配置](experiments/finbalance_baseline/results/test213/README.md) · [论文图表](docs/figures/README.md) · [评分规则与 A/B 开发样例](examples/finbalance_baseline/README.md)

## Agent 流程

```mermaid
flowchart LR
    A["题包 OCR"] --> B["证据索引与金额勾稽"]
    B -->|确认冲突| C["报告冲突并停止入账"]
    B -->|继续处理| D["逐单据生成候选分录"]
    D --> E["核验凭证与审计漏记、重复"]
    E --> F["执行入账控制并重建报表"]
```

[src/finrecon](src/finrecon) 包含模型客户端、证据与分录规则、审计和评测。[Agent 设计与开发记录](docs/finrecon_agent_plan.md)

## 运行 213 包评测

在仓库根目录使用 Python 3.11+、Git 和已运行的 Ollama。安装时会拉取评测使用的 FinBalance 固定版本。系统的 tar 需要支持 Zstandard 压缩。[数据与解压说明](data/finbalance/README.md)

```sh
python -m pip install -e ".[dev]"
ollama pull qwen2.5:7b
tar -xf data/finbalance/test.tar.zst -C data/finbalance test/records.jsonl
finrecon eval --dataset-split test --conditions indexed_decompose_deposit_refunds --model qwen2.5:7b --num-ctx 8192 --out experiments/finbalance_baseline/runs/test213-qwen25
```

加上 `--resume` 并使用同一输出目录和设置可继续未完成的评测。输出包含 `report.md`、`results.json`、答卷和检查点。`--dataset-split test` 会按公开清单校验完整的 213 包。`--dataset-split validation` 使用公开的 497 包验证集。`--split test` 对应历史实验中的 63 包。

```sh
python -m pytest
```

[旧 A 股研究原型归档](https://github.com/schnitzlermandy85-beep/ashare-evidence-agent/tree/archive/ashare-v0.3)
