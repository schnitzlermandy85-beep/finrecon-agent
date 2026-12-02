# FinRecon Agent

基于 FinBalance 的会计分录与凭证核验 Agent。系统从题包 OCR 建立证据索引，先核对金额与付款分配，再结合规则和模型生成分录。通过凭证归属、漏记与重复入账审核后，账务引擎按分录重建期末资产负债表。

## 冻结测试集结果

Qwen3-14B BF16 搭配原件核验框架，在同一 213 个冻结测试包上取得 **84.17** 分，正常包 **78.60**，冲突包 **95.80**。输入为原始 OCR 和可回查 PDF。终审有 54 包待复核，自动放行 92 包，其中有 1 个冲突包。[最新版逐包评分、耗时与 token](experiments/finbalance_baseline/results/test213/source-review-original-pdf/README.md)

在同一 213 包上施加 **2% OCR 字符扰动**后，最新版得分 **64.80**，严格分录覆盖率 **55.16%**。两组均可回查同一份归档 PDF。[OCR 扰动对照与逐包数据](experiments/finbalance_baseline/results/test213/source-review-original-pdf/README.md#2-ocr-扰动对照)

GPT-6.2-sol 搭配同版原件核验框架，在原始 OCR 上得 **91.43** 分，在 2% OCR 扰动下得 **77.78** 分。[逐包成绩、回放口径与 14B 对照](experiments/finbalance_baseline/results/test213/agent/gpt-6.2-sol-source-review/README.md)

本地 Qwen2.5-7B 搭配 `ca6c0a1` 原件核验框架，在同一测试集上取得 **72.15** 分。新版耗时 52 分 21 秒，共消耗 1,037,359 token。[7B 逐包评分、用量与固定答卷回放](experiments/finbalance_baseline/results/test213/agent/qwen2.5-7b-source-review-bank/README.md)

其余基线均使用相同的 213 个测试包，其中正常包 144、冲突包 69。直答按原始回复评分，Agent 按最终输出评分。表中分数为项目百分制均分。

| 配置 | 全量 | 正常包 | 冲突包 |
| --- | ---: | ---: | ---: |
| Qwen2.5-7B 直答 | 7.10 | 10.50 | 0.00 |
| Qwen3-14B BF16 直答 | 22.02 | 32.57 | 0.00 |
| Qwen3-14B BF16 + Agent | 84.16 | 78.59 | 95.80 |
| GPT-6.2-sol + 官方 Codex CLI  | 66.81 | 53.89 | 93.77 |

[实验数据总览](experiments/finbalance_baseline/results/README.md) · [逐包评分与运行配置](experiments/finbalance_baseline/results/test213/README.md) · [论文图表](docs/figures/README.md) · [评分规则与 A/B 开发样例](examples/finbalance_baseline/README.md)

## 原件核验与补证更新

新增 PDF 字段回查、证据等级终审、跨行转账补证和银行流水逐笔对账。终审给出待复核的单据与分录，银行对账修复同时核对原件和账簿，修改后的草稿继续待复核。

在 497 个带 2% OCR 字符扰动的验证包上，使用固定 Qwen3-14B 答卷和原始 PDF，银行补证将均分从 59.50 提至 63.55，严格分录覆盖率从 44.96% 提至 52.16%。这轮验证与上面的冻结测试集结果分别记录。[更新说明、指标和运行方式](docs/finrecon_source_review.md)

## 最新模块消融

在 497 个验证包上分别对原始 OCR 与 2% 字符扰动做七组配对回放，并在 GPU 1 上重生成 12 个专项样例。扰动下，银行逐笔对账与勾稽覆盖回查分别提高 3.85 和 3.61 分。扩展终审把冲突误放从 5 包降到 0 包。[实验说明、数据与图表](experiments/finbalance_baseline/results/source-review-ablation/README.md)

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

## 复现旧版 213 包评测

在仓库根目录使用 Python 3.11+、Git 和已运行的 Ollama。安装时会拉取评测使用的 FinBalance 固定版本。系统的 tar 需要支持 Zstandard 压缩。[数据与解压说明](data/finbalance/README.md)

```sh
python -m pip install -e ".[dev]"
ollama pull qwen2.5:7b
tar -xf data/finbalance/test.tar.zst -C data/finbalance test/records.jsonl
finrecon eval --dataset-split test --conditions indexed_decompose_deposit_refunds --model qwen2.5:7b --num-ctx 8192 --out experiments/finbalance_baseline/runs/test213-qwen25
```

新版配置见 [Qwen2.5-7B 原件核验与银行对账](experiments/finbalance_baseline/results/test213/agent/qwen2.5-7b-source-review-bank/README.md)。

加上 `--resume` 并使用同一输出目录和设置可继续未完成的评测。输出包含 `report.md`、`results.json`、答卷和检查点。`--dataset-split test` 会按公开清单校验完整的 213 包。`--dataset-split validation` 使用公开的 497 包验证集。`--split test` 对应历史实验中的 63 包。

```sh
python -m pytest
```

[旧 A 股研究原型归档](https://github.com/schnitzlermandy85-beep/finrecon-agent/tree/archive/ashare-v0.3)
