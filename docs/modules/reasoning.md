# 推断模块：共享证据网络与局部重算

本模块把事实性陈述、机制假设和推断结论分成三个记录类型，并以带版本规则的有向无环图连接。图提供可审计特征与受影响节点，最终收益概率由独立预测模型估计。支持某条推断的资料多，不意味着股票上涨概率更高。

## 架构和职责

```mermaid
flowchart LR
    C1[Claim：已披露收入] --> S1[Step：毛盈余代理规则 v1]
    C2[Claim：已披露营业成本] --> S1
    A1[Assumption：会计口径/传导条件] --> S1
    S1 --> N1[InferredNode：盈利空间假设]
    C3[Claim：合同/订单金额] --> S2[Step：订单转收入规则 v1]
    A2[Assumption：履约/交付/产能条件] --> S2
    S2 --> N2[InferredNode：订单转收入假设]
    N1 --> S3[Step：预期变化影响收益 v1]
    A3[Assumption：未充分计价/估值/折现率] --> S3
    S3 --> N3[InferredNode：收益预期假设]
    N2 --> F[按资产/窗口/期间收集唯一叶证据]
    N3 --> F
    F --> X[8 维图特征<br/>共享原点去重，不按链数加权]
    NEW[新证据/更正] --> ROUTE[资产+事件+主题路由]
    ROUTE --> INVALID[种子及全部后代标记失效]
    CONFIG[规则版本/来源评分版本变化] --> INVALID
    INVALID --> RECHECK[重跑受影响规则<br/>显式确认后恢复使用]
```

`graph.py` 实现存储、DAG 验证、PIT 特征、依赖遍历与失效；`templates.py` 提供受控经济机制模板。示意图展示模型关系，实际记录中 `Step` 是带输入 ID 的推理操作，`InferredNode` 是它的输出。原始文档由 evidence/storage 保存，本图只引用 Claim ID。

## 记录契约

| 记录 | 字段要点 | 限制 |
|---|---|---|
| `Claim` | 原文/跨度/谓词/值/期间/来源/真假状态 | 只允许披露事实或归因陈述，不能放推断 |
| `Assumption` | id、asset、description、subject、event_types、approved、confidence、available_at | 因果/口径/外推条件；默认未人工批准 |
| `InferredNode` | id、asset、horizon、period、hypothesis、subject、event_types、available_at | 标识包含证券、窗口、目标期间和假设文本 |
| `Step` | id、conclusion_id、premises、rule_id/version、mechanism、stance、source_quality_version、available_at | 必须有明确前提和版本化机制 |

三个推断 dataclass 都冻结；重复引用同一 premises ID 自动去重。`InferredNode.create(...)` 用稳定哈希创建身份。不能复用已有 ID 改证券、窗口或内容，也不能把某个 Claim 的 ID 重用为推断。

添加 Step 前，图检查所有前提存在、资产一致、推断之间的预测窗口与期间一致、Step 不早于前提、结论不早于 Step。报告期 Claim 可以作为未来窗口的条件资料，但同一图特征查询中不同预测期间必须明确选一个。直接自环、多步循环都被拒绝；失败的添加不会留下半个结论节点。首版不自动跨证券传播供应链冲击。

## 最小复现调用

```python
from ashare_agent.reasoning import (
    ReasoningGraph,
    financial_margin_rule,
    install_rule,
    return_expectation_rule,
)

graph = ReasoningGraph()
graph.add_claim(revenue)
graph.add_claim(operating_cost)
margin = financial_margin_rule(
    revenue,
    operating_cost,
    horizon=20,
    forecast_period="2026-10-11",
    available_at=decision_at,
    pass_through_approved=False,
)
install_rule(graph, margin)
returns = return_expectation_rule(margin.conclusion, available_at=decision_at)
install_rule(graph, returns)
features = graph.features(
    asset_id=revenue.asset_id,
    horizon=20,
    period="2026-10-11",
    as_of=data_cutoff,
    decision_at=decision_at,
)
```

`financial_margin_rule` 的金额代理为营业收入 − 营业成本，只能称毛盈余代理；它不是净利润，因为尚未扣期间费用、融资成本、税费等。输入必须同资产、同报告期、CNY、正收入和非负成本。该金额是基于输入陈述的条件性算术结果，不能绕过事实核查作为已验证真实盈利。

`order_conversion_rule` 明确“订单尚不等于确认收入”，要求显式履约、取消、交付、收入确认期间和产能条件。`return_expectation_rule` 进一步要求经营变化未充分计价、估值/折现率/基准与执行时点匹配。后两个模板不返回虚构的预期收益或概率。

初始模板没有自动检验这些经济条件的能力，`approved=True` 是人工确认状态，需要审计依据。未批准的条件保留在图中并增加 unresolved_assumptions；它们不能伪装成已核实 Claim。图中支持/反对表示证据与假设的关系，不直接代表 bullish/bearish。

## 图特征：去重、范围与缺失

`features(asset_id=..., horizon=..., as_of=..., period=..., half_life_days=90, mode=..., decision_at=...)` 默认按 PUBLIC 资料重分析；SYSTEM 额外要求陈述在 decision_at 前生成。原始资料仍必须在 data_cutoff 前可获得，推断步骤可以在截止后的 decision_at 前完成。含未来前提的整步不参与聚合，禁止只取其中可见部分产生貌似完整的推断。

查询先选择证券、窗口、目标期间一致的结论，再递归收集叶证据。支持边保留符号，反对边翻转符号。同一 Claim/方向只算一次；同一来源原点/方向采用最大 `p × freshness`，防止多事实、转载和复制链重复加权。两条不同链引用同一个文档，不因链数增加强度。

只有 `calibrated=True`、有 `claim_probability`、抽取概率 ≥0.95、当前适用且未在截止前被 refuted/withdrawn 的 Claim 能贡献数值强度。低置信度仍可用于模型的条件性特征，输出决策须另外受 UseTier/风险规则约束。未校准陈述记录为 unknown，未报道不会被加入反对。

| vector 索引 | 字段 | 定义/单位 |
|---|---|---|
| 0 | support_strength | 唯一来源组支持强度之和；非概率，可 >1 |
| 1 | oppose_strength | 唯一来源组反对强度之和；非概率，可 >1 |
| 2 | independent_evidence | 具备可用校准强度的唯一来源组数量，含冲突组 |
| 3 | conflict_ratio | 同来源组同时出现在正负方向的组数/可用来源组数；无资料为 0 |
| 4 | coverage | 活跃可见叶 Claim 中有合格校准概率的比例；空集合为 0 |
| 5 | unknown_claims | 有叶节点但缺校准概率/抽取未过门槛的 Claim 数 |
| 6 | unresolved_assumptions | 目标子图中唯一未批准假设数量 |
| 7 | invalidated_nodes | 当前查询目标集合中失效结论数量 |

同一个来源组同时贡献支持与反对时，两方向强度均不计入，冲突单列。新鲜度按 UTC 实际天数 `2^(−age/half_life)`，不下调陈述的真假概率。特征版本为 `unique-source-leaves-v1`；未来若更换聚合或缺失值规则，必须变更版本并重新训练/校准下游模型。首版取最大值是保守去重约定，需要在消融中比较其他来源聚合策略。

不可把上述向量第 0 项称为“上涨概率”。独立证据数、冲突和未批准条件是分析质量特征；实际方向还需要经济内容、量价数据、市场状态与冻结的标签定义。

## 局部更新和失效操作

```python
routed = graph.route_new_evidence(
    asset_id="600001",
    event_type="cost",
    subject="profitability",
)
graph.invalidate(tuple(routed))

changed = graph.route_configuration_change(rule_id="gross-surplus-proxy")
graph.invalidate(tuple(changed))

# 状态转换保留原文、金额、来源等不可变字段。
affected = graph.update_claim(withdrawn_claim)
# 在实际执行相关规则验证后，才确认重算完成。
graph.acknowledge_recomputed(tuple(id_ for id_ in affected if id_ in graph.nodes))
```

`affected(changed_ids)` 返回 changed ∪ 所有后代，并拒绝未知 ID。单纯 descendants 不能发现新资料针对哪个旧假设，故 `route_new_evidence` 先按 asset/event_type/subject 匹配已有假设与结论，再扩展后代。未知 subject 时保守匹配该资产该事件；提供 subject 时要求受控主题完全一致；event_types 可用 `*` 显式通配。此函数只报告需要更新的节点，调用者需 invalidate。

`route_configuration_change` 支持 rule_id、source_quality_version、source_group_id 依赖。规则版本变动应传其 rule_id，使所有使用该规则的结论及其后代失效；来源质量变化可按评分版本或来源组失效。没有匹配时返回空集合。`update_claim` 只允许概率、校准标记、核查状态/解决时间、适用性、冲突状态变化；试图改原文、证券或金额会拒绝，并自动将依赖结论标记失效。

失效结论不参与特征，直到调用方重新运行机制核查并 `acknowledge_recomputed`。确认函数只是解除标记，**不能替代重算**；禁止收到新资料立即确认而未处理其内容。财报更正、订单取消、假设失效都需保存修订/人工裁决轨迹。

本图表示当前快照。旧时点回放须读上游历史快照，不能拿今天发生的撤回、更新概率或审批状态重分析当时未知的状态。`verification_as_of` 只挡住未来核查标签，无法从一个当前记录恢复全部状态历史。

`export_snapshot()` 输出JSON兼容的完整显式证明图，分别保存claims、assumptions、inferences、steps、invalidated_ids，保留前提ID、经济机制与规则版本。workflow报告展开每条推断与未批准假设；CLI analysis.json和audit事件附proof_graph，demo另存proof-graph-证券.json。这个记录展示程序的公开推断结构，不代表不可见的模型内部思维。

## 测试和人工检查

`tests/test_reasoning.py` 覆盖共享叶和复制链不增信、缺失前提、环路拒绝且不留半节点、预测范围隔离、事件和配置更新路由、撤回影响全部后代、失效特征排除、未知/未来数据不增信、截止后合法分析、同源正反冲突、经济模板边界。

人工检查顺序：先核对原始 Claim 及其会计期间，再核对机制/假设的审批证据，检查图是否遗漏反例或更正路由，确认特征版本与下游训练一致，最后核对概率校准和交易动作。可调整事件主题、假设条件、规则版本、半衰期和来源聚合，但每项调整都需在实验中固定配置并保留失败样本。
