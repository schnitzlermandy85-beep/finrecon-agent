# 工作流与历史重分析

入口为 `workflow.analyze_snapshot`，CLI为 `analyze`。输入归档、证券、数据截止 `data_cutoff`、决策完成 `decision_at`、周期、实验模式及人工核查记录；输出快照、陈述、图特征、状态与对应 Markdown 报告。

```mermaid
flowchart TD
  A[显式截止与决策时刻] --> B[load_snapshot 时间与版本筛选]
  B --> C[受控规则抽取与原文位置核验]
  C --> D[检查人工核查和校准版本时刻]
  D --> E[保存陈述与用途等级]
  E --> F[收入成本与订单机制模板]
  F --> G[DAG及前提有效性检查]
  G --> H[固定8维图特征]
  H --> I[JSON审计及人工报告]
  C --> J[预算耗尽 ABSTAIN]
  B --> K[数据错误 明确失败]
```

每日18:00是数据截止，分析可在18:15完成。SYSTEM 原始数据须同时满足 available_at、ingested_at≤截止；派生分析可在 decision_at 前完成。PUBLIC 可以今天重新处理当时已公开的资料，但必须保持历史校准截止和标签可用性。`analyze` 是对选中历史原始快照的重新分析，不是声称系统历史上实际运行；实际旧结果从保存的 audit.jsonl 回放。

`Budget` 默认最大30步骤、60秒、1000图节点。步骤之间用单调时钟检查；网络调用另有硬超时，不能用这个软预算假装取消一个已经阻塞的调用。预算耗尽返回 ABSTAIN。外部服务失败抛出有类型错误，CLI非零退出，绝不以0.5作为正常预测。

新证据通过 `ReasoningGraph.route_new_evidence` 按主体、主题和事件找到旧假设，再计算后继。规则或来源质量变化通过 `route_configuration_change`；`invalidate` 后特征排除旧结论，只有重算并 `acknowledge_recomputed` 才恢复。跨时间记录须保存独立快照。

人工核查 JSONL 的字段见 ClaimAssessment：claim_id、probability、calibrated、status、generated_at、calibration_fit_cutoff、resolved_at、major_conflict、applicable、actor、reason、version。核查在未来才确定或校准器在未来才拟合的内容不能用于过去决策。文本中的指令只是输入数据，受控抽取器不执行它。

PUBLIC和SYSTEM均拒绝晚于decision_at生成的人工核查，防止后来人工判断追溯污染。图节点预算包括陈述、假设和推断；若一篇文档使预算超限，回滚该文档整组新增内容并返回ABSTAIN。CLI analyze输出audit.jsonl、analysis.json、report.md及原始JSONL；末尾审计事件标明实际执行时间和文件哈希。

功能测试见 `test_workflow_audit.py` 和 `test_review_regressions.py`。此版本使用自定义明确状态机，LangGraph 是可替换的后续部署方案，并未作为当前依赖运行。
