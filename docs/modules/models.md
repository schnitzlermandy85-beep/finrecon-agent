# 量化预测与校准

`ashare_agent.models` 提供一个可实际拟合、保存和调用的研究后端。
LightGBM 接收量价及显式指定的PIT披露基本面；融合 Logistic 接收基础模型的时间外预测 logit、
独立市场特征和调用方提供的图特征；最后使用单独时间段拟合 Platt 校准。
程序可执行不意味着模型已经具有金融预测效果。

## 数据和标签合同

输入为 pandas DataFrame，每条 bar 包含 `asset_id,date,open,high,low,close,volume,amount`。
`date` 是不带时区的交易日，量为股、金额为元。重复 bar、NaN 原始行情、非法 OHLC
都会拒绝输入。调用方负责 PIT 股票池、历史复权/总收益口径和数据来源版本；
本模块不会把今天后复权的行情自动转换为历史可见数据。

共同交易日历采用输入各股票日期的并集。要保证这些日期覆盖目标交易所交易日，
不能先删除停牌日再用剩余 bar 的条数计算预测期限。某股票缺少次日开盘或目标日
收盘时没有标签；零成交量端点也没有标签，不能假定该日可成交。

`make_labels(frame,horizon,threshold=0.0)` 使用：

```text
R_h(t) = close(t+h) / open(t+1) - 1
Y_h(t) = 1[R_h(t) > threshold]
label_end(t) = 第 t+h 个交易日
```

支持任意正整数周期，测试覆盖 1/5/20/60。此标签不含费用、滑点和成交概率；
实际交易绩效必须经过执行模块计算，不能把上涨概率直接当作期望净收益。

## 因果特征

`build_features(frame)` 按资产独立生成 1/5/20 日收益率、5/20 日收益波动率、
收盘相对 5/20 日均线及成交量相对均量。缺失 bar 在交易日网格上保留缺失，
不把更早数据当作昨天数据。特征截至分析日收盘，改变后续行情不影响过去特征。
市场趋势为输入股票池等权日收益的 5 日和，波动率为等权日收益的 20 日标准差；
它们是当前研究股票池的代理变量，不能宣称等同于完整市场指数。

图特征在原始 frame 中以额外列传入，由 `graph_columns` 指定。
调用方必须保证其来自对应日期的证据快照；本模块不能从数值列证明图证据的历史可见性。
图特征不进入基础 LightGBM，缺失图值不自动填零。

## 可运行的量价＋基本面基线

```python
from ashare_agent.models import attach_fundamentals, fundamental_feature_columns

financial_bars = attach_fundamentals(bars, raw_financial_documents)
fundamental_columns = fundamental_feature_columns()
result = fit_walk_forward(
    financial_bars,
    horizon=20,
    windows=windows,
    fundamental_columns=fundamental_columns,
)
```

`attach_fundamentals` 接受 RawDocument 或 Claim 序列。每个 bar 按北京时间
18:00 筛选已经可获取的来源；SYSTEM 模式额外检查原文接收时间或 Claim 生成时间。
先选该时点的原文版本，再抽取字段，选择已经结束的最新报告期及其当时可用更正。
不能把下一日、下一月披露的财报数值回填到过去，也不能把尚未结束的报告期当作
已披露历史财报。传入 Claim 时调用方负责原文与版本历史，尤其不能只传今天的更正值。

默认保持 `revenue`、`net_profit`、`net_profit_parent`、`main_business_revenue`
分别独立，禁止混称同一口径。金额采用 `sign(value)*log1p(abs(value)/1e8)`，
每个值同时带显式 missing mask。缺失特征值为 0、mask 为 1，已披露的实际零值
mask 为 0；此处理仅用于数值建模，不会赋予 Claim 置信度或升级事实等级。
字段代表“已披露的数值”，预测价值及披露可信度仍须独立验证。

返回 DataFrame 的 `attrs['fundamental_contract']` 保存变换、截止约定和每行
选用的 Claim ID。额外基本面列必须使用 `fundamental_` 前缀；只进入 LightGBM，
不得重复作为 graph_columns 输入融合器。不传 fundamental_columns 时基础模型
仍仅使用量价特征，测试验证附加但未使用的基本面列不改变默认概率。
本模块不自动计算季度同比或混用年度/季度增速，只有明确数值口径才可扩展派生指标。

在数值特征及回测入口，复制输入后清空计算副本的attrs，避免Pandas把整份逐行溯源在每次切片时深拷贝。调用者原frame及其attrs保持原样；应在训练前将fundamental_contract另存JSON。demo已保存fundamental-provenance.json，溯源不会随计算副本清理而丢失。

## 四段时间拟合

```python
from ashare_agent.models import TemporalWindows, fit_walk_forward

result = fit_walk_forward(
    bars,
    horizon=20,
    windows=TemporalWindows(
        train_start="2020-01-01",
        fusion_start="2021-01-01",
        calibration_start="2022-01-01",
        test_start="2023-01-01",
        test_end="2024-01-01",
    ),
    graph_columns=("graph_support", "graph_opposition"),
)
prediction_frame = result.predictions
metadata = result.metadata
result.model.save("trusted_forecast.joblib")
```

区间均为左闭右开：

1. 初始训练段给第一折基础模型提供已成熟标签。
2. 融合段按日期拆成至少两折；每折重新拟合基础模型，训练日期和 `label_end`
   都必须早于该折预测起点。融合器只用这些 OOF 概率训练，并清理跨校准起点的标签。
3. 基础模型可在初训与融合段的成熟标签上重新拟合，此后冻结。
   独立校准段中的 `label_end` 必须早于测试起点；融合器也冻结，仅拟合最终 Platt。
4. 最终测试段完全不参与拟合。返回 `date,asset_id,p_quant,p_final,label,label_end,
   target_return,status,reason`。最新行标签未成熟时保留缺失，不丢弃可预测的最新行情。

基础模型原始输出仍为 `p_quant`，额外 `p_quant_calibrated` 使用同一个独立校准时间段
对基础模型 logit 单独拟合 Platt，不接收市场/图特征。这个校准器随模型保存/加载，
metadata 记录校准行数、成熟标签边界及对应测试指标。比较量价、量价＋基本面与图融合
时应使用各自独立校准后的概率，不把校准本身的改善算作图结构增益。

预测同时输出 `decision_basis`：使用 graph_columns 时为 `evidence_fusion`，
否则为 `quantitative`。本模块不能从图的数值列推断证据权限，故不自动填写
`evidence_tier`；调用方必须结合证据快照明确标注。融合预测缺少权限标记时，
交易模块应禁止建立新增风险敞口，不能默认升级为已采纳事实。

不指定窗口时使用 40%/20%/20%/20% 的日期分段，至少 100 个交易日。
这只是演示便利，不替代合理实验区间；较长预测期限可能使自动区间样本不足。
每个训练/校准阶段都要求足够样本和正反两类；不满足时明确抛出
`InsufficientSamplesError`，不会退化为 0.5。metadata 保存每折日期、行数、
最大训练标签结束日、特征清单、目标定义和四段边界，便于检查 purge。

## 推理、持久化和评价

`result.model.predict(bars_with_history)` 不读取标签，需要至少 21 个交易日历史。
模型未拟合时抛出 `ModelUnavailableError`；历史不足或图特征非有限时返回
`ABSTAIN`，概率留空。模型完成校准之前的日期也返回 `ABSTAIN`，防止用后来训练的
模型解释更早决策。空行情或非法原始数据仍是输入错误。

`CalibratedForecast.load(path,trusted=True)` 加载可信 joblib 文件。
joblib 可执行序列化代码，默认拒绝加载。精确回放还需调用方保存数据、配置和依赖版本。

`probability_metrics(labels,probabilities,bins=10)` 返回 Brier、log loss、AUC、
等宽分箱 ECE；只有一种标签时 AUC 为 `None`。最终测试指标仅对有标签且非
ABSTAIN 的行计算，须同时报告覆盖率。校准器拟合成功只表示完成了独立校准流程，
不保证在未来数据上仍校准良好。
