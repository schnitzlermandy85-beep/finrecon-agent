# A 股时点证据与可审计推断系统

本项目把金融原始资料、可核查陈述和模型推断分开保存，在历史时点约束下生成共享证据图，用 LightGBM、时间外融合和独立概率校准预测 5/20/60 个交易日的收益方向，再交给独立风险与成交模块。它是本地研究系统，当前不连接实盘账户。

默认实现为 **SQLAlchemy＋SQLite、规则抽取、BM25＋字符 TF-IDF、受控 DAG、自定义有预算工作流、LightGBM＋Logistic 融合＋Platt、自定义 Decimal 回测**。Qlib、LangGraph、PostgreSQL 服务和预训练语义 Embedding 是参考或可选路线，没有在本次默认运行中启用。Jev 的类型化接口作为设计参照；本地判断器不是 Jev 权重复现。

完整设计见 [V0.3 技术方案](docs/design_v0_3.md)，方法来源和许可边界见 [参考资料](docs/references.md)。合成实验用于证明程序链路可执行，不能证明真实市场收益。

## 方法与各模块输入输出

```mermaid
flowchart TD
    A[公告/财报原文 JSONL + 未复权 OHLCV] --> B[Data: 哈希与单位校验/只追加归档]
    B --> C{PIT关卡: 先过滤时间/版本资格}
    C --> D[Evidence: 中文规则或财报JSON白名单/逐字跨度验证]
    D --> E[Claim: 概率未知为null/状态与用途分开]
    E --> F[双Beta来源质量+同源去重+log-odds后验]
    F --> G{核查标签resolved_at及独立校准关卡}
    G --> H[校准概率/用途等级/时效权重]
    E --> I[Reasoning: 条件模板+共享叶DAG/8维图特征]
    H --> I
    A --> J[Models: 因果量价+PIT披露基本面/LightGBM]
    I --> K[OOF Logistic融合: 基础概率logit+市场+图]
    J --> K
    K --> L[独立时间段Platt校准: P5/P20/P60]
    L --> M[Risk: 概率阈值+仓位/回撤/止损]
    M --> N[Execution: 次交易日开盘/Decimal账务/受阻订单]
    D --> O[Audit: 步骤JSONL/哈希链/原文ID及跨度]
    I --> O
    N --> O
```

置信度后验与校准提供可运行的库 API；`analyze` 默认生成未知真值的陈述，使用 `--assessments` 接入有时间和版本依据的核查结果，不自动产生人工真值标签。图特征是解释资料和条件依赖的统计量，不是上涨概率。

| 模块 | 具体方法 | 输入 → 输出 | 防未来信息进入的关卡 |
|---|---|---|---|
| data | SQLAlchemy 只追加版本归档；供应商单位转换 | RawDocument/MarketBar → Snapshot/CSV | PUBLIC 检查 available_at；SYSTEM 再检查 ingested_at；先资格过滤再选版本 |
| evidence | 中文规则、JSON 白名单、跨度验证；BM25＋字符 TF-IDF；双 Beta、来源组后验、Platt | 原文/已解决核查标签 → Claim/检索结果/陈述后验 | 原文、语料统计、评分样本、校准器均按截止筛选 |
| judge | 字符 TF-IDF 2—4 gram＋Logistic＋温度缩放；可选 Laya HTTP | Question＋文字 → typed DecisionResult | 人工标签按 observed_at/resolved_at 分段；不可用则 ABSTAIN |
| reasoning | 同资产/期间/期限的受控机制模板、DAG、唯一来源叶聚合 | Claim＋Assumption＋Step → 8 维特征/失效节点 | 未来前提使整步不可用；SYSTEM 检查生成时间；复制链不重复增信 |
| models | 因果滚动特征、PIT 财务披露特征；LightGBM、时间外 Logistic、独立 Platt | OHLCV/基本面/图特征 → 概率、成熟标签和模型 | label_end 必须早于各拟合阶段的预测边界；最终测试不参与拟合 |
| workflow | 自定义显式状态与步数/时间/图规模预算 | 快照请求＋核查记录 → 分析报告/状态 | data_cutoff 与 decision_at 分离；预算不足拒判 |
| risk/execution | 版本化规则、阈值滞回、敞口复核、Decimal、保守日频撮合 | 概率＋实际账户 → 目标仓位/订单/成交 | 仅用前晚信号；受阻卖出不会释放实际持仓额度 |
| backtest/audit | 逐日账户回放、含成本评价、规范 JSON 哈希链 | 预测/行情/版本 → 账务、指标、可检查记录 | 当日收盘信号不能用当日开盘成交；审计记录同时保存截止时间 |

## 系统架构

```mermaid
flowchart LR
    CLI[CLI/可信本地文件] --> DATA[数据适配器+RawStore SQLite]
    DATA --> WF[自定义 bounded Workflow]
    WF --> EV[抽取/检索/可信度库]
    WF --> GR[受控推断图]
    LOCAL[独立调用的本地TF-IDF判断器] -.人工标签核查后可接入评估记录.-> EV
    LAYA[独立调用的可选Laya HTTP服务] -.未加载权重/需独立校准.-> EV
    DATA --> ML[LightGBM+OOF融合+Platt]
    GR --> ML
    ML --> RISK[独立Strategy]
    RISK --> EX[Decimal ExecutionEngine]
    EX --> BT[本地BacktestResult]
    WF --> AUDIT[JSONL哈希链/报告]
    BT --> AUDIT
```

## 数据流与两种回放

```mermaid
flowchart TD
    SOURCE[真实渠道响应或离线原文] --> RAW[保存原文/版本/hash/首次采集时间]
    RAW --> TIME{available_at ≤ data_cutoff?}
    TIME -->|否| OUT[当前快照不可见]
    TIME -->|是| MODE{PUBLIC还是SYSTEM?}
    MODE -->|SYSTEM| ING{ingested_at ≤ data_cutoff?}
    ING -->|否| OUT
    ING -->|是| VER[选择合格版本中的最新版本]
    MODE -->|PUBLIC| VER
    VER --> SNAP[历史Snapshot]
    SNAP --> EXTRACT[原文跨度/核查标签时间检查]
    EXTRACT --> GRAPH[生成时间≤decision_at的分析与图]
    GRAPH --> REPORT[机器JSON+人工报告]
```

日期级公告保守设为**公布日次日北京时间 00:00**可用。今天下载的历史资料可以支持有依据的 PUBLIC 信息研究，不能据此声称本系统当年已经接收过。日期、报告期与实际公布时刻不能混用。

## 训练时序

```mermaid
flowchart LR
    A[初始训练段] --> P1{标签结束早于OOF折起点}
    P1 --> B[融合段: 按日期至少两折生成基础模型OOF概率]
    B --> P2{融合标签结束早于校准起点}
    P2 --> C[Logistic融合拟合/重拟合并冻结基础模型]
    C --> D[独立校准段: 冻结基础与融合]
    D --> P3{校准标签结束早于测试起点}
    P3 --> E[仅拟合Platt校准器]
    E --> F[冻结最终测试: 只预测与评价]
```

研究标签为 `Y_h(t)=1[close(t+h)/open(t+1)-1 > 0]`，费用为零的原始收益方向标签；真实成交限制、费用和滑点在回测单独计算。三个期限不是互斥类别。股票缺失次日开盘、目标日收盘或端点无成交量时标签未知；不会缩短期限来补出标签。

## 安装和完整复现

在项目根目录执行。Python 包声明支持 3.11 以上，本轮复现使用 Python 3.12。先安装锁定依赖，再安装本项目而不重新解析依赖。默认演示无需网络和 Laya 权重；首次安装需要获取依赖。

Windows PowerShell：

```powershell
py -3.12 -m venv .venv
$env:OPENBLAS_NUM_THREADS='1'
$env:OMP_NUM_THREADS='1'
$env:MKL_NUM_THREADS='1'
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff format --check .
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m mypy --strict src/
.\.venv\Scripts\python.exe -m ashare_agent demo --output runs/demo --seed 42 --sessions 780
.\.venv\Scripts\python.exe -m ashare_agent judge-demo --output runs/judge-demo
.\.venv\Scripts\python.exe -m ashare_agent ingest --input runs/demo/raw.jsonl --database sqlite+pysqlite:///runs/replay.db --dataset synthetic-v2
.\.venv\Scripts\python.exe -m ashare_agent analyze --database sqlite+pysqlite:///runs/replay.db --asset SH.600001 --cutoff 2026-08-24T18:00:00+08:00 --decision-at 2026-08-24T18:15:00+08:00 --mode public --dataset synthetic-v2 --output runs/analysis
.\.venv\Scripts\python.exe -m ashare_agent train --bars runs/demo/bars.csv --horizon 20 --windows configs/windows.example.json --output runs/train
.\.venv\Scripts\python.exe -m ashare_agent backtest --bars runs/demo/bars.csv --predictions runs/train/predictions.csv --output runs/backtest
.\.venv\Scripts\python.exe -m ashare_agent judge --question runs/judge-demo/question.json --text '公告披露归母净利润同比增长，公司业绩改善。' --model runs/judge-demo/judge.joblib
.\.venv\Scripts\python.exe -m ashare_agent verify-audit --input runs/demo/audit.jsonl
```

Linux/macOS shell（已安装 Python 3.12）：

```bash
python3.12 -m venv .venv
source .venv/bin/activate
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
python -m pip install -r requirements.lock.txt
python -m pip install --no-deps -e .
python -m pytest -q
python -m ruff format --check .
python -m ruff check .
python -m mypy --strict src/
python -m ashare_agent demo --output runs/demo --seed 42 --sessions 780
python -m ashare_agent judge-demo --output runs/judge-demo
python -m ashare_agent ingest --input runs/demo/raw.jsonl --database sqlite+pysqlite:///runs/replay.db --dataset synthetic-v2
python -m ashare_agent analyze --database sqlite+pysqlite:///runs/replay.db --asset SH.600001 --cutoff 2026-08-24T18:00:00+08:00 --decision-at 2026-08-24T18:15:00+08:00 --mode public --dataset synthetic-v2 --output runs/analysis
python -m ashare_agent train --bars runs/demo/bars.csv --horizon 20 --windows configs/windows.example.json --output runs/train
python -m ashare_agent backtest --bars runs/demo/bars.csv --predictions runs/train/predictions.csv --output runs/backtest
python -m ashare_agent judge --question runs/judge-demo/question.json --text '公告披露归母净利润同比增长，公司业绩改善。' --model runs/judge-demo/judge.joblib
python -m ashare_agent verify-audit --input runs/demo/audit.jsonl
```

`demo` 必须使用空输出目录，以保留旧审计记录；再次运行请更换目录。数据集为 `synthetic-v2`，生成 **780 个模拟交易时段、6 个模拟资产、4,680 条行情**，日历只按工作日生成，不能当作真实交易所日历。每40个时段披露前一个已结束季度的模拟财务，同资产同季度以来源记录身份和新版本表达更正，不能把未结束季度当历史事实。

三个期限的 LightGBM 均接入 PIT 营业收入、营业成本、归母净利润及缺失掩码；仅20日融合再接8维图。额外20日纯量价基线与量价加基本面基线分别回测，两者使用同独立校准段拟合的 `p_quant_calibrated`，避免把未校准基础概率与校准后融合概率直接比较。财务特征表达已披露值，不自动假定其经济真值。20日图模型标记 `decision_basis=evidence_fusion`；模拟陈述未作真假校准，`evidence_tier=hypothetical` 禁止其新增仓位，拒判或禁入不影响独立量价策略的验证。

输出包含 `bars.csv`、`prepared-features.csv`、`fundamental-provenance.json`、`windows.json`、`raw.jsonl`、SQLite归档、三个期限的模型/预测、纯量价模型/预测、三组账务与订单、`summary.json`、审计链、`manifest.json`和报告。模型、CSV与原始资料哈希写入审计，manifest保存输出文件哈希。判断器演示使用120条合成标签，与中文金融真实校准区分。

每个证券另存 `proof-graph-证券.json`，包括原始陈述、条件假设、推断节点、前提引用、规则版本和失效ID；人工报告逐条展开条件机制。CLI analyze、train、backtest均附audit.jsonl，记录实际执行时刻与输入输出文件哈希。上述线程设置限制数值库的并行开销，有助于不同CPU环境复现，不改变模型参数。

已保存演示见 [examples/demo/report.md](examples/demo/report.md)。默认阈值下该合成实验的量化基线未开仓，图模型又因未核查证据禁入；这不验证实际成交。另附 [人工信号成交验收](examples/execution_fixture/README.md)，用明确标注的构造概率检查成交、跌停受阻、真实持仓额度、现金、费用与审计，可通过backtest CLI重跑。

单独 `train` 命令目前使用量价基线及市场融合；它不自动归档财报或计算图特征。PIT 基本面已在库中实现，显式调用 `attach_fundamentals(...)` 后，以 `fundamental_columns=fundamental_feature_columns()` 传入 `fit_walk_forward`；运行方法和缺失掩码详见 [预测模块](docs/modules/models.md)。单独 `backtest` 应使用单个期限的预测；合并三个期限的 `predictions.csv` 含重复证券日期，不符合回测输入契约。真实证据驱动预测必须显式传正确 `evidence_tier`；独立量价策略不依赖文本事实，无需人为给它附加事实门禁。合成演示不替代真实中文财务核查与交易准入验收。

其他 CLI 示例：

```bash
python -m ashare_agent train-judge --question runs/judge-demo/question.json --labels runs/judge-demo/labels.jsonl --calibration-start 2024-03-31T00:00:00+00:00 --cutoff 2024-04-30T00:00:00+00:00 --output runs/judge-retrained
python -m ashare_agent fetch-market --provider baostock --asset SH.600000 --start 2024-01-02 --end 2024-01-10 --output runs/live-market
python -m ashare_agent judge --question runs/judge-demo/question.json --text '公告披露归母净利润同比增长。' --laya-url http://127.0.0.1:8000
```

后两条需要实际可访问的外部数据服务或自行部署的 Laya 服务。CLI 失败返回非零退出码和明确原因；不会以伪造行情或 0.5 概率替代。

## 数据来源选择与已验证边界

| 来源 | 当前用途 | 本轮证据与限制 |
|---|---|---|
| BaoStock | 未复权行情、财务原始 JSON | 真实请求成功：7 行行情、1 条财务；财务抽出 1 条净利润陈述，真值仍未知；没有完整历史修订与股票池证明 |
| AKShare/东方财富 | 可选行情、公告目录 | 适配器离线契约受测；东方财富公开 HTTP 在当前环境连接失败；公告目录不是全文，不能称全文采集成功 |
| Tushare HTTP | 可选 daily/income | Token 与服务权限由用户提供；未用真实 Token 验收；保留公告日与报告期差异 |
| 本地 JSONL/CSV | 版本化、可复现输入 | 演示附带的是生成资料；真实研究须补历史上市/ST/板块状态、停牌与权益事件及来源版本 |

详细请求、时间、单位、错误及原始响应见 [真实数据探测记录](docs/live_data_probe.md) 和 [机器记录](examples/live_probe.json)。历史行情接口没有精确上线时间时 `available_at` 留空；财务日期的保守边界只是实验资格约定。数据层过滤正确不代表供应商历史版本齐全。

选择 Laya 作为可选参考，是因为其作者提供开放代码、类型化非自回归决策和多语候选后端，较易检查接口、微调及校准路线。默认 CPU 分类器用于不下载大模型也能完整运行的基线。**本轮没有加载 Laya 权重、没有运行 RLCD、没有完成中文金融领域的独立校准**；HTTP 适配测试只证明协议处理。Laya、Jev、OpenJev 和其他开源项目的比较与排除理由见 [参考资料](docs/references.md)。

## 目录和文档索引

```text
ashare-evidence-agent/
├── README.md
├── pyproject.toml
├── requirements.lock.txt
├── configs/                   # 冻结研究参数与四段时间窗口
├── src/ashare_agent/
│   ├── domain.py              # 不可变对象、核查状态与用途等级
│   ├── cli.py / demo.py       # 可执行入口与合成集成实验
│   ├── data/                  # 归档、快照、行情及供应商适配
│   ├── evidence/              # 抽取、来源质量、检索、时效
│   ├── judge/                 # typed 本地判断器及可选 Laya HTTP
│   ├── reasoning/             # 共享 DAG 与经济机制模板
│   ├── models/                # 因果特征、PIT基本面、预测与校准
│   ├── workflow/              # 有预算流程与分析报告
│   ├── risk/                  # 策略约束、历史交易规则与成交
│   ├── backtest/              # 次日执行、账户与指标
│   └── audit/                 # 同步 JSONL 哈希链
├── tests/                     # 时间泄漏、去重、图、模型及账务契约
├── docs/
│   ├── design_v0_3.md
│   ├── math_economics.md
│   ├── references.md / live_data_probe.md / testing_report.md
│   └── modules/               # 逐模块方法、接口与验收
└── examples/                  # 已保存离线演示及真实探测凭证
```

- [领域对象与状态合同](docs/modules/domain.md)
- [数据归档与供应商](docs/modules/data.md)
- [抽取、来源质量、检索与置信度](docs/modules/evidence.md)
- [类型化判断与 Laya 接口](docs/modules/judge.md)
- [共享证据推断图及局部更新](docs/modules/reasoning.md)
- [量化、PIT 基本面、OOF 与校准](docs/modules/models.md)
- [工作流状态与预算](docs/modules/workflow.md)
- [风险、规则及成交约束](docs/modules/risk.md)
- [回测和评价](docs/modules/backtest.md)
- [审计与人工复核](docs/modules/audit.md)
- [数学与经济推断检查](docs/math_economics.md)
- [执行验收记录](docs/testing_report.md)

研究参数是首版可复现默认值，不是已经优化的金融配置。真实市场实验应先冻结股票池、数据口径、训练窗口、试验矩阵和成本，再报告概率覆盖率、校准、风险收益与失败样本；具体实施和未验证功能见 V0.3 的阶段边界。
