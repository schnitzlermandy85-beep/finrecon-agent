# 人工信号成交验收

行情和概率均人工构造，只验收程序行为，不代表模型效果。8个模拟时段、5个资产；初始现金10万元，采用默认风险阈值和交易费率。

第一天给前4个资产0.90概率，下一交易日开盘买入。随后对第1个资产给0.10退出信号，第5个资产给0.90进入信号；退出当日显式跌停价为10元，卖出受阻。已有4个真实持仓未减少，系统拒绝第5个资产开仓。之后退出真实成交，才恢复可用持仓席位。订单、未成交原因、费用、每日现金/权益和审计均保存。

在项目根目录重跑到新目录：

```bash
python -m ashare_agent backtest --bars examples/execution_fixture/bars.csv --predictions examples/execution_fixture/predictions.csv --output runs/execution-check
python -m ashare_agent verify-audit --input runs/execution-check/audit.jsonl
```

已保存结果在[result](result/)；实际交易费用43.7133元、累计成交比例约0.730769，价格不变时仍因费用和滑点亏损。此处Decimal保留小数精度，未模拟券商分币舍入。T+1与同日禁止出售另有单元测试覆盖。
