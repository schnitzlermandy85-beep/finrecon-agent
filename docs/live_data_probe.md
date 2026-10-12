# 真实数据源小样本验证记录

2026-10-11 北京时间 11:28 至 11:29，执行了真实只读请求。BaoStock 行情和财务资料成功；东方财富公开 HTTP 路径连接失败。这里的数据来自外部服务实际响应，不是 MockTransport 或生成样本。

完整记录位于 [`examples/live_probe.json`](../examples/live_probe.json)，其中 `probes` 保存行情及 HTTP 结果，`financial_probe` 保存财务结果和原始 JSON 内容，`financial_extraction_probe` 保存真实响应的后续解析结果。供应商版本 `baostock=0.9.4`，HTTP 客户端 `httpx=0.28.1`，Python `3.12.10`。

| 真实调用 | 参数与限制 | 结果 |
|---|---|---|
| `BaoStockProvider.market_bars` | `SH.600000`，2024-01-02 至 2024-01-10；未复权 `adjustflag="3"`；1 次尝试，子进程硬截止 12 秒 | 成功 7 行，耗时 1.906 秒 |
| `BaoStockProvider.profit_documents` | `SH.600000`，2023 年第 3 季度；1 次尝试，子进程硬截止 12 秒 | 成功 1 条，耗时 2.547 秒 |
| 东方财富公开日线 HTTP | `https://push2his.eastmoney.com/api/qt/stock/kline/get`；`secid=1.600000,klt=101,fqt=0,beg=20240102,end=20240110`；1 次尝试，请求超时 8 秒 | `ConnectError`、Windows 10061，3.344 秒失败，无 HTTP 响应或行情数据 |

东方财富这次失败发生在当前环境的 HTTP 连接路径，不能据此判断其服务对所有用户不可用，也不能算 AKShare 本地适配器已经联网验收。未修改环境代理，未进行无限重试。Tushare 未使用 Token 实际调用；AKShare 公告目录、公告全文、历史股票池和 PostgreSQL 均不在这次联网验证范围内。

## 行情响应与单位核验

| 交易日 | 开盘 | 最高 | 最低 | 收盘 | 成交量（股） | 成交额（元） |
|---|---:|---:|---:|---:|---:|---:|
| 2024-01-02 | 6.63 | 6.65 | 6.60 | 6.60 | 22,066,700 | 146,066,303.72 |
| 2024-01-03 | 6.59 | 6.65 | 6.59 | 6.64 | 18,203,654 | 120,639,706.01 |
| 2024-01-04 | 6.64 | 6.67 | 6.55 | 6.62 | 28,885,978 | 190,580,609.99 |
| 2024-01-05 | 6.60 | 6.76 | 6.59 | 6.68 | 44,421,387 | 296,976,885.79 |
| 2024-01-08 | 6.68 | 6.71 | 6.56 | 6.59 | 37,520,337 | 247,977,824.98 |
| 2024-01-09 | 6.60 | 6.64 | 6.54 | 6.61 | 30,741,897 | 202,647,645.73 |
| 2024-01-10 | 6.61 | 6.63 | 6.57 | 6.57 | 22,240,946 | 146,695,926.30 |

BaoStock 返回成交量本来就是股，因此未乘 100；成交额本来是人民币元。7 条结果经过实际 `MarketBar` 解析、OHLC 顺序和查询区间检查，按交易日排序，无重复。未提供的涨跌停价格保留 `null`。

行情 `ingested_at=2026-10-11T03:28:12.288228Z` 为本次真实采集时间，`available_at=null`，没有捏造其 2024 年精确上线时间。这能证明本次历史行情接口和标准化链路可用，不能证明系统 2024 年实际采集过这些资料。

## 财务响应与历史时点边界

来源记录 `source_id="baostock_profit"`、`source_record_id="SH.600000:2023-09-30:quarterly"`。真实原始字段为：

```json
{
  "MBRevenue": "",
  "code": "sh.600000",
  "epsTTM": "1.318301",
  "gpMargin": "",
  "liqaShare": "29352176396.00",
  "netProfit": "28592000000.000000",
  "npMargin": "0.215277",
  "pubDate": "2023-10-28",
  "roeAvg": "0.039596",
  "statDate": "2023-09-30",
  "totalShare": "29352176396.00"
}
```

营收、毛利率空值仍为空，没有转成 0，也没有推断出毛利改善。原始数字字符串及供应商口径完整保留。

实际归档的这条财务 JSON 进一步通过 `extract_claims` 和 `validate_claim_span`：抽出 1 条 `net_profit=28592000000 CNY`，报告期 `2023-09-30`，保留精确原文键值引用；空的营收字段跳过。该陈述仍为 `claim_probability=null, calibrated=false, verification_status="unresolved"`，没有因接口成功就自动获得“已核实事实”身份。这项检查使用已采集的真实响应回放，无额外联网请求。

`pubDate` 为日期级字段：`published_at=2023-10-27T16:00:00Z` 仅表示北京时间 2023-10-28 日期零点，`time_precision="date"`；本项目保守设 `available_at=2023-10-28T16:00:00Z`，即北京时间次日 00:00。真实采集时间是 `2026-10-11T03:29:09.502922Z`。因此本次归档可用于公开时点研究，不能在 2023 年的 system 实际回放中提前使用；版本序号 `20231028` 也不证明供应商具有完整修订历史。

## 可复现调用

在项目环境安装数据可选依赖后，用以下脚本小规模复验；新的运行须记录自己的实际时间和结果，不能复制本报告作为新的执行凭证。

```python
import json
from datetime import UTC, date, datetime
from ashare_agent.data import BaoStockProvider, SourceFailure

provider = BaoStockProvider(attempts=1, timeout=12)
actual_ingestion = datetime.now(UTC)
try:
    bars = provider.market_bars(
        "SH.600000",
        date(2024, 1, 2),
        date(2024, 1, 10),
        ingested_at=actual_ingestion,
    )
    print(json.dumps([bar.model_dump(mode="json") for bar in bars]))
    raw = provider.profit_documents("SH.600000", 2023, 3)
    print(json.dumps([doc.model_dump(mode="json") for doc in raw]))
except SourceFailure as failure:
    print(
        {
            "source": failure.source,
            "kind": failure.kind,
            "attempts": failure.attempts,
            "message": str(failure),
        }
    )
```

这是单证券、短时间区间的实际接口冒烟验证。数据层离线测试另行覆盖未来不可见、更正时点、幂等与单位转换；它们与本次真实响应验收分别报告。财务准确率、新闻核查、历史股票池完整性及策略收益仍需要额外数据和冻结实验。
