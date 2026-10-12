# 结构化判断后端

`ashare_agent.judge` 统一 `choice`、`score`、`noul` 三种判断。
判断模型用于文本分类及任务路由，不拥有事实裁决或交易权限。
返回的分类概率不能直接替代 Evidence Engine 的陈述可信度。

## 统一类型

`Question(id,type,instructions,criteria)`：choice 的 criteria 是至少两个
`标签:说明`；score 是至少两个由低到高的说明元组；noul 可提供
`false/true` 两种说明。score 的内部类别为字符串 `"0","1",...`。

`DecisionResult` 保存问题 ID、类型、完整 distribution、backend、backend_version、
校准状态、abstain 及原因。choice 是概率最大的标签；score 是等级期望值；
noul 是 `P(true)`，同时保留 `false/true` 的完整分布。非法概率、缺少类别、
和不为 1、输出值与分布冲突都会拒绝。ABSTAIN 没有 actionable choice/score/noul，
低置信度时仍可保存完整分布；后端不可用时分布为空，不虚构均匀概率。

## 可训练 CPU 基线

```python
from ashare_agent.judge import LocalTextJudge, Question

question = Question(
    id="event_direction",
    type="choice",
    instructions="判断披露变化方向",
    criteria={"up": "增加", "down": "减少"},
)
judge = LocalTextJudge().fit(
    examples,
    question,
    calibration_start=aware_calibration_start,
    cutoff=aware_training_cutoff,
    minimum_per_class=2,
)
result = judge.predict("公告原文", question)
```

每条 `TrainingExample` 包含 `id,text,label,observed_at,resolved_at`；时间必须带时区。
训练仅使用观察时间与确认时间都早于校准起点的记录；校准仅使用后来观察、
在 cutoff 前已经确认的记录。未确认、未来确认的标签被排除并计数。
各阶段必须覆盖问题的每个类别且达到最低数量，不随机划分，不把同一文字
同时放入训练与校准段。只接受拟合时使用的同一问题 schema。

后端是字符 TF-IDF 2—4 gram + Logistic Regression。独立时间校准段采用
有界优化拟合 temperature，二分类使用 `[0,log_odds]` 的 softmax 表示。
metadata 记录训练/校准样本 ID、排除数量、最大标签确认时间、cutoff 和校准 NLL。
未知词、空文字、未拟合模型和问题 schema 不匹配均 ABSTAIN。

`save` 与 `load(path,trusted=True)` 支持可信 joblib 持久化。
这不是 Jev 原模型，也不使用预训练金融权重；合成样本只能演示 API，不能证明
金融分类效果。经过独立校准拟合也不能保证未来校准良好，仍须前向评价。

## 可选真实 Laya HTTP 适配器

```python
from ashare_agent.judge import LayaHttpJudge

judge = LayaHttpJudge("http://127.0.0.1:8000", timeout_seconds=15)
result = judge.predict("公告原文", question)
```

适配器使用官方 `POST /v1/systemone` 协议，传入 state、questions、
`model="multilingual"` 和 `max_len=8192`，从 `answers[question.id]` 读取结果。
该协议与 Python `Router.predict` 的结构化问题接口对应，参见
[Laya 官方仓库](https://github.com/NandhaKishorM/laya)及
[官方 HTTP 实现](https://github.com/NandhaKishorM/laya/blob/main/laya/serve.py)。

客户端不安装 Torch 或下载权重；需用户另行提供实际运行的 Laya 服务。
configured backend_version 为 0.4.2，不表示远端版本或权重已由本项目验证。
本项目测试只使用 MockTransport 验证请求/响应合同；未实测真实权重。
网络错误、超时、服务不可用及非法响应都返回明确 ABSTAIN，不切换为伪造分类。

Laya 的 choice/score `confidence` 是另一种分布集中程度统计，不能当作
选中标签的概率；本适配器保留完整 probabilities。外部结果的校准状态固定为
`unverified`，需要用本任务的独立标签验证后才能作为可靠概率使用。
