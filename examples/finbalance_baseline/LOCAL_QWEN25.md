# 本地小模型直接作答基线 v1.0（qwen2.5:7b）

本文件记录课程项目要求的"同一本地小模型的直接作答记录及逐项得分"。
题面、百分制与官方评分器与[网页基线](README.md)完全一致，只替换作答模型。

## 实验条件

| 项目 | 取值 |
|---|---|
| 模型 | `qwen2.5:7b`（Qwen2.5-7B-Instruct，Q4_K_M，4.68 GB） |
| 模型摘要 | `f82ea83ee02990e4c342bb94a6d28f1f7cfaa135dc658da1caad9e5bc9416f40` |
| 运行环境 | Ollama 本地 HTTP，llamacpp runner，GPU RTX 5060 Laptop 8 GB |
| 上下文 / 生成上限 | `num_ctx=20480` / `num_predict=4096` |
| 采样 | `temperature=0`，`stream=false`，单轮 |
| 题面 | `questions/A.txt`、`questions/B.txt`，原样提交，无 system prompt、不强制 JSON |
| 评分 | 上游 `finbalance` @ `a1062b7` 官方评分器 + 本项目[百分制](README.md) |

推理实测（两次均 `done_reason=stop`，无上下文溢出）：

| 包 | 题面字符 | prompt tokens | 输出 tokens | 耗时 |
|---|---:|---:|---:|---:|
| A | 18,171 | 4,703 | 743 | 21.2 s |
| B | 25,307 | 6,946 | 798 | 15.9 s |

## 结果

| 包 | 原始输出 | 格式修复后 | 网页版 ChatGPT |
|---|---:|---:|---:|
| A（制造业，12 单据） | 0.00（JSON 解析失败） | **8.42** | 63.90 |
| B（回款冲突，21 单据） | 0.00（JSON 解析失败） | **0.00**（冲突漏报） | 100.00 |
| 两包等权平均 | 0.00 | **4.21** | **81.95** |

两列本地分数的区别只有一件事：模型把算式写进了 JSON 数值位（如 `"amount": 37330.21 - 10981.21`），
官方解析器按"解析失败"整包判 0。修复器只做**算术求值**，不改科目、不改凭证、不改结构，
属于测试框架侧的格式容错，不改变"模型原始输出不可直接解析"这一事实，因此两列并列报告。

## 逐项拆解

**A 包（期望 13 笔分录，可调和）**

| 指标 | 数值 |
|---|---:|
| 提交分录 | 6 |
| 严格匹配（借贷+金额+凭证集合） | 0 |
| 借贷金额正确但凭证不符 | 2 |
| 漏记 | 11 |
| 多记 / 多余分录 | 4 |
| 使用科目表外账户 | 1（`Overhead Expense`） |
| 期末报表匹配 | 否 |
| 冲突判断 | 正确（该包本无冲突） |

**B 包（期望空分录 + `payment_allocation_mismatch`）**

| 指标 | 数值 |
|---|---:|
| 冲突标志 | **错误：判为无冲突（漏报）** |
| 冲突代码 | 无 |
| 分录 | 应为空，实际提交 11 笔 |
| 期末报表 | 不匹配 |

## 失败模式

1. **把算式当数值写进 JSON。** A 包 6 处、B 包 2 处，例如
   `"Work In Process": 16522.52 + 7020.40 - 27164.44`。这使原始输出根本不是合法 JSON。
2. **分录数量与借贷方向错误。** A 包只写 6 笔（期望 13 笔），且把 D002 采购记成
   "借 应付账款 / 贷 现金 10,981.21"，方向与业务实质相反；13 笔标准业务一笔都没严格匹配上。
3. **使用科目表外账户。** `Overhead Expense`、`Service Revenue`、`Rent Expense`、
   `Travel Expense`、`Unearned Revenue`、`Lease Liability`、`Owner's Equity` 均不在题面允许清单内。
4. **完全不做金额勾稽，冲突漏报。** B 包的付款通知与银行到账相差 621.97，网页版 GPT 定位到
   D016 与 D021 并停止入账；本地 7B 没有做任何加总校验，直接把 11 笔业务入账，导致该包 0 分。

第 4 条正是本项目要解决的问题：**缺的不是语言能力，是检索与核验工具。**

## 与网页基线的差距来源

| 失败类型 | 网页版 ChatGPT（A/B） | 本地 qwen2.5:7b（A/B） |
|---|---|---|
| 标准业务是否找全 | A：13/13 找到，但多记 4 笔 | A：6/13，漏 11 笔 |
| 凭证集合严格匹配 | A：3 笔 | A：0 笔 |
| 冲突识别 | B：正确定位 621.97 差额 | B：漏报 |
| 输出格式 | 可解析 | 不可解析（算式混入） |

## 复现

```powershell
# 1) 依赖与上游（本项目根目录）
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple pydantic requests

git clone https://github.com/Devansh1105/finbalance.git ..\finbalance
git -C ..\finbalance checkout a1062b7b392eaf53311308c2f63cf748b68bb8cf

# 2) 本地模型作答
.\.venv\Scripts\python.exe examples\finbalance_baseline\run_local_ollama.py `
    --model qwen2.5:7b --out examples\finbalance_baseline\answers_local_qwen25

# 3) 评分（原始口径）
$env:PYTHONPATH = '..\finbalance'
.\.venv\Scripts\python.exe -m finrecon.cli score `
    --answers ..\experiments\finbalance_baseline\v1_direct_qwen25\answers
```

产物（已按职责归位到 `experiments/`）：

```
experiments/finbalance_baseline/
├── v1_direct_qwen25/
│   ├── answers/                # 模型原始回答（A.json/B.json）+ _run_meta.json
│   └── results/diagnosis.json  # 逐项指标、修复记录、两种口径得分
└── v1_tools_qwen25/            # 旧版脚本跑的 document_search/full_tool_agent 对照
```

## 结论与下一步

直接作答不可用：**4.21 / 100**，且两个失败点分别是"不做勾稽"和"引用证据不足"。

后续已在 `src/finrecon/` 重做为正式 agent 框架，结果见
[finrecon 架构与实验契约](../../docs/finrecon_agent_plan.md)：

| 条件 | A | B | 均值 |
|---|---:|---:|---:|
| direct（同题面，无工具） | 6.15 | 0.00 | 3.08 |
| self_check（确定性自查一轮） | 0.00 | 0.00 | 0.00 |
| tool_agent（勾稽 + 原生工具） | 13.90 | **100.00** | 56.95 |
| decompose（逐单据抽取 + 规则 + 引擎） | **100.00** | **100.00** | **100.00** |

decompose 的 A 包模型原始输出为 80 分，另 20 分由账务引擎按分录重建报表得到；详见架构文档。
