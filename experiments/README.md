# FinBalance 评估与复跑

## 全量数据评估

[验证集 497 条、测试集 213 条](../data/finbalance/README.md)已完成样本去重、拆分与附件校验。模型评估分两步进行。

1. 在验证集比较直接作答、自查、原生工具调用和逐单据分解四种条件。按题包记录分录匹配、凭证严格匹配、资产负债表正确性、冲突识别和停止入账。
2. 固定模型、规则、提示词与评分口径，在测试集运行最终评估。分别报告正常包和冲突包的得分，以及冲突误报与漏报。

全量评估目前待接入 CLI。下面的结果来自此前的 A/B 和 47 条开发集实验。

## 已发布结果

| 记录 | 入口 |
|---|---|
| 网页版 ChatGPT 的 A/B 基线和课程评分口径 | [网页版基线](../examples/finbalance_baseline/README.md) |
| 早期本地直接作答及工具尝试 | [直接作答说明](../examples/finbalance_baseline/LOCAL_QWEN25.md) · [直接作答产物](finbalance_baseline/v1_direct_qwen25) · [工具尝试产物](finbalance_baseline/v1_tools_qwen25) |
| 当前四条件 A/B 对照和 47 条开发集结果 | [四条件对照](../docs/finrecon_agent_plan.md#十实测结果) · [开发集结果](../docs/finrecon_agent_plan.md#dev-首轮基线decomposeqwen257b) |

## 复跑冻结方案

在仓库根目录执行。需要 Python 3.11+。上游固定版本与已发布的 [A/B 复算说明](../examples/finbalance_baseline/README.md#复算)一致。将上游放在同级的 `../finbalance`，供 `eval --split` 读取 `coverage` 与 `main`。

```sh
git clone https://github.com/Devansh1105/finbalance.git ../finbalance
git -C ../finbalance checkout a1062b7b392eaf53311308c2f63cf748b68bb8cf
python -m pip install -e ../finbalance
export PYTHONPATH=src
python -m finrecon.cli selftest
python -m finrecon.cli split verify
```

离线自检完成后，可用已运行的 Ollama 和已下载的 `qwen2.5:7b` 复跑 A/B 以及开发集。

```sh
python -m finrecon.cli eval --model qwen2.5:7b --num-ctx 16384 --out runs/finrecon/ab
python -m finrecon.cli eval --split dev --conditions decompose --model qwen2.5:7b --num-ctx 16384 --out runs/finrecon/dev
```

本地运行的答卷、原始输出、评分和报告保存在指定的 `runs/` 目录。冻结测试集在规则定稿后运行。当前 CLI 的 `--split` 读取 [47/63 冻结清单](../configs/finbalance_split.json)。[497/213 全量划分](../data/finbalance/README.md)可独立下载，当前 CLI 尚无全量批跑入口。
