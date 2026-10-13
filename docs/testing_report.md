# V0.3 执行验收记录

验收日期：2026-10-11。环境：Windows、Python 3.12.10；核心与开发依赖的实际版本见[锁文件](../requirements.lock.txt)。结果对应当前交付代码，**107项测试通过，语句覆盖率88.19%（3040条中2681条被执行）**。覆盖率不代表所有数据和分支均已验证。

## 自动检查及安装

| 检查 | 实际结果 | 保存的证据 |
|---|---|---|
| pytest＋pytest-cov | 107 passed，18.32秒，零失败、零跳过 | [日志](verification/pytest.log)、[JUnit](verification/junit.xml)、[覆盖明细](verification/coverage.json) |
| Ruff格式 | 77个源码、测试、脚本及文档片段文件符合格式 | [格式日志](verification/format.log) |
| Ruff规则 | All checks passed | [规则日志](verification/ruff.log) |
| mypy strict | 37个业务源码文件无类型错误 | [类型日志](verification/mypy.log) |
| 依赖一致性 | No broken requirements found | [依赖日志](verification/dependencies.log) |
| Wheel构建 | 构建0.3.0安装包并实际安装 | [构建日志](verification/wheel-build.log)、[安装包](../dist/ashare_evidence_agent-0.3.0-py3-none-any.whl) |
| 安装后调用 | 清空PYTHONPATH，从安装包加载3个模型，验证预测/文件/审计 | [运行日志](verification/installed-wheel.log) |

最终完整测试在项目根目录执行，使用本次环境的临时目录兼容启动器：

```powershell
$env:OPENBLAS_NUM_THREADS='1'
$env:OMP_NUM_THREADS='1'
$env:MKL_NUM_THREADS='1'
python scripts/run_module.py pytest -q -p no:cacheprovider --basetemp ../../work/pytest-accepted --cov=ashare_agent --cov-report=term --cov-report=json:../../work/coverage-accepted.json --junitxml=../../work/junit-accepted.xml tests/
python scripts/run_module.py ruff check src tests
python scripts/run_module.py ruff format --check src tests
python scripts/run_module.py mypy --strict src
```

普通本地终端可直接使用 `python -m pytest` 等README命令。当前Codex受限Windows环境中，Python创建0700临时目录会出现WinError 5；本次将这类临时目录改用继承ACL的默认创建方式，并在同进程调用PEP517构建钩子，完成验证。这个运行环境适配没有进入金融业务源码。若在同环境重跑，先 `python -m venv --without-pip .venv`，再用该环境Python运行 `scripts/bootstrap_pip.py`、`scripts/run_module.py pip install -r requirements.lock.txt`、`scripts/run_module.py pip install --no-deps dist/ashare_evidence_agent-0.3.0-py3-none-any.whl`。Linux/macOS命令提供了等价路径，本轮未在这两个平台实际执行。

## 受测合同

| 范围 | 主要边界 |
|---|---|
| 归档/快照 | 先过滤时间再选版本；未来更正不可见；首次接收时间不覆盖；单位和内容哈希；SQLite禁止UPDATE/DELETE |
| 抽取/来源可信度 | 原文逐字跨度；字段/报告期/币种；未知保持null；同源去重；矛盾组不增信；双Beta极端值；标签与校准可用时间 |
| 检索/推断图 | 语料按PIT筛选；同资产/期限/期间；未来前提不可用；环路与缺失前提不留半节点；共享叶不随路径数增信；更正/规则变更路由与后继失效 |
| 判断器 | 本地实际训练和温度校准；标签时间、重复样本/OOV；choice/score/noul schema；Laya超时/非法输出拒判；模型可信加载 |
| 量化预测 | 后续行情不改变过去特征；交易日而非有效行计期限；PIT基本面更正；成熟标签purge；融合仅OOF；最终测试标签翻转不影响预测；独立双Platt；持久化复算 |
| 策略/执行 | T+1、整手、现金、成交量、佣金/税/滑点；风险退出不被看涨重置；次日开盘不能提前触发同开盘止损；卖出受阻不释放席位；candidate在跳空后仍遵守5%新增仓位上限 |
| 证据门禁/工作流 | 未核查evidence_fusion不能新增仓位；PUBLIC/SYSTEM都排除未来人工核查；预算超限回滚整篇文档；失败或未知不补0.5 |
| 审计/性能/集成 | 缺文件及错误schema失败；payload/版本冻结；哈希篡改检测；图前提及规则版本导出；大溯源不在每个数值切片深拷贝；三期限完整训练与交付回读 |

## 保存的完整演示

[演示报告](../examples/demo/report.md)与[机器结果](../examples/demo/summary.json)来自780个模拟工作日、6个模拟资产、4680条行情，种子42。资料是synthetic-v2，报告期为已完成季度，重复披露以新版本保存。初始训练/融合/独立校准/测试边界固定；每个周期返回846条最终测试预测，末尾标签未成熟仍可预测，但不用于评价。

| 期限 | 成熟评分样本 | 基础量价＋披露基本面校准后Brier | 加市场/指定图后校准Brier |
|---|---:|---:|---:|
| 5日 | 816 | 0.249631 | 0.249644 |
| 20日 | 726 | 0.247937 | 0.271087 |
| 60日 | 486 | 0.244584 | 0.245428 |

仅20日接8维图，其他期限为基本面量化与市场融合。独立20日纯量价校准基线Brier=0.247725。20日图融合在这个样本上更差，**没有证据证明图或判断模型提高真实金融概率预测**。未依据测试成绩改阈值、重选种子或隐藏失败比较。数据和标签均为合成，不能由此评价市场收益。

模型从joblib重新加载后，三个期限共2538条预测与保存值按绝对容差1e-14一致；36个manifest文件哈希全部一致，85条审计事件验证通过。[独立复算日志](verification/artifacts.log)。原文、财务逐行溯源、6份完整proof图、未批准条件、模型、订单和权益曲线均已交付。

默认买入阈值0.60下，本样本纯量价和基本面量化策略都没有开仓；未校准事实的20日图模型标记hypothetical，也没有新增仓位。因此三组模拟组合收益与费用均为零，**这组演示不能单独证明成交模块已被实际触发**。

为覆盖成交链路，另执行[人工信号验收](../examples/execution_fixture/README.md)：8时段、5资产、手工0.90/0.10概率，包含实际买卖、跌停阻止退出及第5仓位受阻。费用43.7133元，成交比例0.730769，期末收益-0.1577133%，审计1事件通过。概率是验收输入，不是训练模型的投资效果。相关同日交收和账务边界另有测试。

120条合成中文标签的[判断器演示](../examples/judge_demo/judge-training.json)完成真实监督训练、独立温度拟合和可信模型回读；其简单文句和教师标签不代表真实中文金融数据校准。Laya仅HTTP协议测试，没有加载作者权重或执行RLCD。

## CLI与真实渠道

实际执行并保存了JSONL ingest→按截止analyze→train→backtest→verify-audit：[分析目录](../examples/analysis/)、[训练目录](../examples/cli_train/)、[回测目录](../examples/cli_backtest/)。分析审计15事件通过；训练和回测记录实际运行时刻及输入输出哈希。普通量价CLI与显式基本面/图库API的范围分别记录，未把量价CLI称为基本面实证。

| 真实渠道 | 实际结果 | 可以得出的结论 |
|---|---|---|
| BaoStock行情 | SH.600000，2024-01-02至01-10，7条成功 | 渠道连通与字段单位转换已核对；无历史精确上线时间证明 |
| BaoStock财务 | 2023Q3，1条真实JSON，抽出净利润28,592,000,000元 | 真实资料→单位/报告期/原文跨度链路成功，真值概率仍为null |
| 东方财富HTTP | ConnectError/WinError10061 | 当前环境请求失败，未补假数据，未称采集成功 |
| Tushare/AKShare完整接口 | 离线契约测试；无用户Token/完整实时数据验收 | 不称全部外部服务已验证 |

详细原始记录、实际采集时刻、可用时间约定和错误见[渠道探测](live_data_probe.md)。真实历史股票池、权益事件、全量公告正文和中文金融核查标签尚未提供完整实证样本；没有给出真实市场收益或“优于Jev”的未经实验结论。

## 本轮修复及验收范围

独立审查和联调修复了尚未成熟标签进入评分、同开盘未来风险决策、受阻退出释放额度、多个图期间混用、candidate跳空后实际敞口、未来人工判断追溯、缺失审计当成功，以及Pandas逐切片重复复制全量溯源。每项有相应回归。曾失败的测试与慢运行已经定位并修复，以上汇报的是最后完整通过的运行。

当前交付是可运行、可复算的本地研究版本。自动检查覆盖代码合同，公开接口小样本覆盖渠道连通；真实性、长期金融效果、外部模型权重、全部历史证券规则和生产部署不在这107项测试所证明的范围。下一步实验须使用真实历史版本与人工核查数据，冻结阈值/对照后再评估。

## 2026-10-12 文档展示修复

README及相关模块文档的10张流程图改为直接展示PNG，同时保留规范化Mermaid和SVG。原始与新源图均通过Mermaid解析；图片核对中文字、节点与边、画布边界、PNG解码和SVG XML，README四图另经视觉检查。[验证明细](diagrams/render-validation.json)。本次只修改文档及图表资产，业务源码与已通过的107项测试所对应实现保持一致。
