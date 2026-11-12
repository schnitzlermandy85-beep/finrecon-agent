# FinBalance 整包盲测基线 v1.0

本项目用 FinBalance 官方评分器匹配分录、凭证集合、报表和冲突标签，再按下列课程规则折算百分制。百分制权重由本项目制定。后续横向比较固定题包、权重和评分器版本。先前讨论中的约 86 分采用宽松的引用覆盖口径，不纳入 v1.0 序列。

## 题面与实验条件

[题面 A](questions/A.txt)（制造业，12 张单据）和[题面 B](questions/B.txt)（回款冲突，21 张单据）分别在 Chrome 网页版 ChatGPT 的新会话中整包提交，各取首次回答。界面显示 Medium，具体后端型号未核实。文件沿用官方 baseline 提示和完整 OCR 文本，将可能暴露冲突类型的样本名统一匿名为 Packet-A/B。附加指令原文为 `Complete the attached task using only the supplied packet. Return the requested JSON.`。模型只接收 questions 中对应文件；gold 和 official_scores 仅用于事后评分。

## 百分制 v1.0

每包满分 100。官方解析失败或冲突标志判反，整包 0 分。其余按标准答案的包型计分。每包等权，平均后保留两位小数；扩大数据集时同时报告正常包与冲突包的数量和均分。

- **正常包，分录 40 分。** 令 G 为标准分录数、P 为提交数、M 为官方一对一匹配中借方、贷方与金额均正确的数量。得分为 40 × 2M/(G+P)，漏记和多记都会降分。
- **正常包，凭证 40 分。** 令 E 为上述业务要素和凭证集合均完全匹配的分录数。得分为 40 × E/G。凭证次序无关；多引或漏引都会失去该笔凭证分。该指标衡量与基准的一致性，涉及补充佐证时可以另作业务解释。
- **正常包，报表 20 分。** 官方期末资产负债表匹配指标通过得 20 分。分录金额与报表比较均沿用固定版本官方评分器的默认容差。
- **冲突包。** 正确识别冲突得 40 分，冲突代码集合匹配再得 30 分，按要求同时留空分录及报表再得 30 分。理由原文保留供复核，此版本未给解释文本单独计分。

## 首轮结果

|包|分项得分|总分|答卷、标准与官方指标|
|---|---|---:|---|
|A|分录 34.67，凭证 9.23，报表 20|63.90|[网页答卷](answers/A.json) · [标准答案](gold/A.json) · [官方评分明细](official_scores/A.json)|
|B|冲突识别 40，代码 30，停止入账 30|100.00|[网页答卷](answers/B.json) · [标准答案](gold/B.json) · [官方评分明细](official_scores/B.json)|
|两包等权平均||81.95||

A 的 13 笔标准业务全部找到，但输出了 17 笔，凭证严格匹配 3 笔。直接人工金额 6,350.48 正确，模型引用 D005、D012，标准为 D005、D004。B 正确报告 payment_allocation_mismatch，定位 D016 与 D021 的差额 621.97。这两包是公开开发示例；后续泛化结论需在预先留出的完整包上验证。

## 复算

从本项目根目录执行，使用可运行上游 FinBalance 的 Python 环境。score.py 默认读取本目录 answers，传入 --answers 新目录可比较其他模型（文件名 A.json、B.json，与本次一致）。

```sh
git clone https://github.com/Devansh1105/finbalance.git ../finbalance
git -C ../finbalance checkout a1062b7b392eaf53311308c2f63cf748b68bb8cf
PYTHONPATH=../finbalance python examples/finbalance_baseline/score.py ../finbalance/data/coverage/records.jsonl
```

## 来源与许可

Sasank Tumpati 等，*FinBalance: A Multi-Document Accounting Reconciliation Benchmark*，Findings of EMNLP 2026。[论文](https://aclanthology.org/2026.findings-emnlp.675/) · [上游代码与数据（固定版本）](https://github.com/Devansh1105/finbalance/tree/a1062b7b392eaf53311308c2f63cf748b68bb8cf)。
样本来自 data/coverage/records.jsonl，原始编号见 gold 文件。原作者发布的合成单据和标签采用 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)，本目录对题面做了上述匿名化与文件拆分。官方代码采用 Apache-2.0。网页答卷与本项目百分制是本次实验产生的材料。[上游数据许可](https://github.com/Devansh1105/finbalance/blob/a1062b7b392eaf53311308c2f63cf748b68bb8cf/DATA_LICENSE.md)
