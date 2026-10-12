# 日频回测与成交模拟

入口 `run_backtest(bars,predictions,initial_cash=100000,strategy=...,rules=...)`。输出 equity DataFrame、订单对象、风险诊断和指标。所有行为是本地模拟。

```mermaid
flowchart LR
  A[t日收盘前已知行情及资格] --> B[t日18时模型预测]
  B --> C[以t日收盘信息生成目标及订单]
  C --> D[t加1日开盘执行原订单]
  D --> E[停牌 涨跌停 交收 现金 成交量约束]
  E --> F[卖出实际成交后重新检查买入额度]
  F --> G[Decimal账务及未成交订单状态]
  G --> H[t加1日收盘估值与风险高点]
  H --> A
```

bars 必须有 date、asset_id、open、close、volume、eligible、suspended。资产必须共享显式市场交易日历，停牌保持估值但 volume=0、suspended=true；不把下一次有行情的日期误当下一交易日。eligible 必须来自已核对的历史证券状态，今天名单不能回填过去。采集CLI输出历史资格未验证，不能直接当完整可投资股票池。

当天开盘只用于既有订单的成交、账务与新增买入限额检查，不允许据此提前产生同开盘成交的止损信号。执行价代理为 open×(1±slippage)，受到明确limit_up/limit_down边界限制。开盘已触及买入涨停或卖出跌停则保守拒绝。容量使用上一已知交易日成交量×participation_rate；不得利用执行当日完整成交量决定开盘成交数量。该日频代理不证明开盘实际存在该数量的成交机会。

默认参与率1%，佣金0.03%、最低5元、卖出税0.05%、滑点0.1%。默认仅模拟沪深主板普通股票，需要调用方补足历史适用限价；新上市无涨跌幅限制、特殊价格规则、退市和权益事件需要明确的历史数据后才能进入真实市场实验。当前不把未提供的这些数据假装已处理。

未完成订单保留filled_quantity/remaining/status。下一轮由新目标重新授权并将旧剩余请求标记为superseded；账户只有实际成交才改变。卖出先于买入，卖出阻塞不会释放真实额度。末日按收盘市值估值，不虚构免费清仓。

指标：total_return、annualized_return、sharpe_zero_rf、max_drawdown、turnover、transaction_cost、fill_ratio。默认无风险收益为0、252日年化；turnover是累计买卖金额/平均权益，非单日均值。尚未成熟的未来预测可以用于模拟当时决策，但不得用于概率评分。所有模型共享撮合、费用、资本与股票池，才有可比性。

预测 `decision_basis=evidence_fusion` 缺少 `evidence_tier` 时默认 hypothetical，记录诊断并禁止新增敞口。quantitative 路径可以使用量价或已披露字段；它不宣称披露为已核实真值。candidate 买单在开盘价变化后再次检查5%实际仓位上限。CLI 输出 diagnostics.json；analyze、train、backtest 的运行目录均附审计链及产物哈希。

用 `--bars` 和 `--predictions` 的 backtest CLI 复现；风险微调通过 Python的typed config。测试主要是实现与边界验证，合成收益不能证明市场盈利。
