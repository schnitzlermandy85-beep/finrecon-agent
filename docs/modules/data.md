# 数据归档、历史快照和数据适配器

本模块把原始记录的身份、内容版本和时间资格落实为程序约束。行情的执行价格统一为未复权人民币价格，成交量统一为股，成交额统一为元。本文所列测试使用注入的假客户端和 HTTP MockTransport；外部服务连通结果以 `docs/validation.md` 或运行报告为准。

## 数据流程

```mermaid
flowchart TD
    A[本地 JSONL / CSV] --> D[字段、哈希、时区、单位校验]
    B[AKShare: 行情 / 公告目录] --> C[来源适配与显式失败]
    E[BaoStock: 行情 / 财务指标] --> C
    F[Tushare HTTP: daily / income] --> C
    C --> D
    D --> G[RawStore: 数据集 + 来源 + 记录 + 版本]
    G --> H[过滤 available_at 小于等于 data_cutoff]
    H --> I{回放模式}
    I -->|system| J[再检查 ingested_at 小于等于 data_cutoff]
    I -->|public| K[保留公开信息历史研究资格]
    J --> L[每条来源记录选合格版本中的最高版本]
    K --> L
    L --> M[Snapshot: 原始资料 + 截止时间 + 决策时间 + 模式]
    D --> N[MarketBar: OHLCV + 可选交易状态 / 价格限制]
```

过滤版本资格必须在选择最新版本之前执行。例如财报更正 3 日才公开，1 日的快照仍须返回原版；今天才采集的旧公告可以用于 public 研究，但不会出现在更早的 system 实际回放中。`decision_at` 允许晚于 `data_cutoff`，不能令截止后收到的原始数据获得资格。

## 代码和公共接口

| 文件 | 功能 |
|---|---|
| `src/ashare_agent/data/store.py` | 构造原始文档、只追加归档、快照过滤、JSONL 导入导出 |
| `src/ashare_agent/data/bars.py` | 行情模型、证券代码标准化、日期/成交量校验、本地 CSV |
| `src/ashare_agent/data/providers.py` | 可选供应商适配、有限重试、来源失败分类 |
| `tests/test_data.py` | 未来不可见、更正边界、幂等、数据集隔离、单位及异常契约 |

`make_raw_document(...)` 根据 UTF-8 原文计算 SHA-256，并按来源、来源记录及版本生成稳定 ID。`RawDocument` 再核验哈希，拒绝无时区时间及 `available_at < published_at`。`asset_ids` 可以含多个证券。

```python
from datetime import UTC, datetime
from ashare_agent.data import RawStore, make_raw_document

time = datetime(2024, 1, 2, 10, tzinfo=UTC)
store = RawStore("sqlite+pysqlite:///archive.sqlite")
raw = make_raw_document(
    source_id="issuer",
    source_record_id="annual-2023",
    record_version=1,
    source_group_id="issuer:600000:annual-2023",
    asset_ids=("SH.600000",),
    event_type="financial_report",
    content="明确保存的原文",
    source_uri="https://example.org/report",
    published_at=time,
    available_at=time,
    ingested_at=time,
)
store.append(raw, dataset_version="local-v1")
snapshot = store.load_snapshot("SH.600000", time, "system", "local-v1")
store.export_jsonl("raw.jsonl", "local-v1")
```

`append/append_many` 返回实际保存的记录。重复下载相同来源版本不会覆盖首次采集时间；同版本内容、来源字段或时间资格发生变化则抛出 `VersionConflict`。更正须追加新的 `record_version`。`import_jsonl` 会先检查所有行，再在单个事务中追加，坏行或版本冲突不能留下部分导入结果。`export_jsonl` 导出指定数据集全部原始版本。

SQLite 有禁止 UPDATE/DELETE 的数据库触发器。PostgreSQL 使用同一 SQLAlchemy Core 表结构，部署时须使用仅有 SELECT/INSERT 权限的运行账号；目前未在 PostgreSQL 服务上验证触发器或性能，不能将 SQLite 验证称作数据库跨后端验收。默认内存库适合测试；复现运行须使用明确的文件路径或 PostgreSQL URL。

## 时间与历史版本约定

| 字段 | 含义 |
|---|---|
| `published_at` | 来源公布字段；日期级来源以当地零点表示日期标记，配合 `time_precision="date"`，不声称精确时刻 |
| `available_at` | 实验允许使用的保守时刻；日期级资料为公布日次日北京时间 00:00 |
| `ingested_at` | 该版本首次实际采集时间；真实适配器默认实际 UTC 当前时间 |
| `record_version` | 同一来源逻辑记录的版本顺序；本地导入由数据维护人提供 |
| `dataset_version` | 运行明确选择的数据集身份，不跨数据集合并 |
| `Snapshot.decision_at` | 分析形成时间，必须晚于或等于截止时间 |

财务适配器以公告日期 `YYYYMMDD` 作为已知发布版本的序号，而非宣称供应商给出了完整修订编号。同一天同逻辑记录的不同内容不会自动猜测修订顺序；归档会拒绝覆盖，需人工确认新版本及可用时间。数据库的 PIT 过滤不能弥补供应商缺失的旧修订。缺公布日期直接失败，禁止用报告期或假定 45/90 天推算。

行情 `available_at` 默认留空：历史日线接口没有提供严格的原始上线时刻。`ingested_at` 保存当前下载时间；若开展严格 system 行情回放，必须使用自己真实归档的时间或合规供应商的可用时间。不得将今天下载的日线标成系统当年已采集。

## 供应商及单位

| 适配器方法 | 调用 | 标准化和限制 |
|---|---|---|
| `AKShareProvider.market_bars` | `stock_zh_a_hist(..., period="daily", adjust="", timeout=...)` | 成交量手 × 100 → 股；成交额已为元。没有涨跌停价格、历史 ST 和完整股票池；零成交量保守阻止执行，不能证明其具体停牌原因 |
| `AKShareProvider.notices` | `stock_notice_report(symbol="全部", date="YYYYMMDD")` | 保存标题、公告日期、URL 等原始目录字段，`event_type="announcement_metadata"`；不含公告全文，不作为全文抽取证据 |
| `BaoStockProvider.market_bars` | `query_history_k_data_plus(..., frequency="d", adjustflag="3")` | 成交量本来为股；保存 `tradestatus/isST/preclose`；缺失交易日不插值 |
| `BaoStockProvider.profit_documents` | `query_profit_data(code, year, quarter)` | 原样保存指标与 `pubDate/statDate`；财报发布日期与统计期分开；不擅自改变来源指标比例单位 |
| `TushareProvider.market_bars` | HTTP `daily` | 量手 × 100，额千元 × 1000；未复权；停牌期间通常无日线，不创建虚构 bar |
| `TushareProvider.income_documents` | HTTP `income` | 使用 `f_ann_date`，缺失时使用来源明确提供的 `ann_date`；保存报表类型及 `total_revenue/revenue/oper_cost/n_income` 原始金额，供白名单 JSON 抽取；空值不转 0，不能保证历史修订完整 |

证券代码标准形状为 `SH.600000/SZ.000001`。数据层接受沪深代码，投资股票池还须由独立股票池层按历史上市、板块及风险警示状态筛选；获取今日股票清单不等于历史股票池。

AKShare/BaoStock 通过 lazy import 加载，可选依赖未安装抛出 `SourceFailure(kind="missing_dependency")`。Tushare 只从构造参数或 `TUSHARE_TOKEN` 读取密钥；错误消息不复制供应商正文或 Token。

网络错误最多重试 5 次，默认 2 次，短暂指数退避；格式错误和明确供应商错误不会被转换成正常结果。Tushare/AKShare 行情设置请求超时；真实 BaoStock SDK 在独立子进程执行，每次默认 20 秒硬截止并终止阻塞进程。注入的离线测试客户端在主进程执行，实际网络使用默认构造即可。AKShare 公告目录接口没有超时参数，部署调度器仍须对整个采集任务设置总时限。原始库 API 没有自动文件下载、网页解析或外部指令执行。

## CSV 与验收

CSV 必须提供 `asset_id,date,open,high,low,close,volume,amount`，`volume` 已是股、`amount` 已是元；可加 `suspended,limit_up,limit_down,previous_close,is_st,available_at,ingested_at`。缺失的可选价格/时间保留为空，不填交易规则推算值。

校验拒绝非有限数、负量、非整数股数、反向 OHLC、复权执行价、重复证券交易日及无时区时间。时间字符串示例 `2024-01-02T18:00:00+08:00`。它不推断缺失日期是停牌还是数据缺口，这一点必须在股票池和完整性验收中处理。

运行 `pytest tests/test_data.py -q`。核心验收包括旧快照不见未来或未来更正、system 不见晚采集版本、重复下载不改 first seen、数据集隔离、JSONL 原样往返、数据库禁止更新删除、日期级公告保守可用、供应商成交单位转换和来源失败保持显式。金融 PIT、历史股票池和公告全文的完整性仍须使用真实供应商样本单独验收。
