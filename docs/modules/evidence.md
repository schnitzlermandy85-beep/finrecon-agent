# 证据模块：原文、陈述、可信度与时间边界

本模块处理 `RawDocument → Claim`、明确表态来源的质量估计、去重概率融合、独立校准与历史检索。原文、事实性陈述、真假核查标签和预测目标分别存储；本模块不会把经营推断写成事实，也不会自动宣布新闻中的数字已被证实。

## 方法与调用流程

```mermaid
flowchart TD
    RAW[不可变 RawDocument<br/>原文哈希/版本/来源/时间] --> EX[中文规则/供应商 JSON 白名单<br/>金额/同比/订单/财报]
    EX --> SPAN[逐字符 quote + span 验证]
    SPAN --> CLAIM[Claim<br/>抽取概率与真假概率分离]
    RAW --> PIT[先按 data_cutoff/PUBLIC 或 SYSTEM 过滤]
    PIT --> INDEX[仅用可见语料构建 BM25 + 字符 TF-IDF]
    INDEX --> RET[混合排序 + 同源组去重]
    RET --> STANCE[可比数值陈述<br/>support / oppose / unknown]
    LABEL[人工/权威证据核查<br/>明确表态 + resolved_at] --> RATE[来源双 Beta<br/>TPR a / FPR b]
    RATE --> ODDS[origin group 去重<br/>先验 + 似然比 log-odds]
    STANCE --> ODDS
    ODDS --> UNCAL[未校准陈述后验]
    HOLDOUT[独立保留的历史预测<br/>标签已在截止前解决] --> PLATT[Platt logit 校准器]
    UNCAL --> PLATT
    PLATT --> CAL[标记 calibrated 的后验]
```

## 文件和职责

| 文件 | 功能 | 关键输出 |
|---|---|---|
| `extraction.py` | 中文规则及财务 JSON 白名单抽取、逐字符来源验证 | `tuple[Claim, ...]` |
| `reliability.py` | 条件来源质量、来源组去重、真假后验、校准 | `SourceRates`、`Posterior`、`PlattCalibrator` |
| `retrieval.py` | PIT 过滤、BM25、字符 TF-IDF、可比陈述立场 | `tuple[RetrievalHit, ...]` |
| `temporal.py` | 可见性、核查标签时间、适用性与新鲜度分支 | `TemporalWeight`、`VerificationStatus` |

## 受控抽取契约

```python
from ashare_agent.evidence import extract_claims, validate_claim_span

claims = extract_claims(document, generated_at=decision_at, asset_id="600001")
for claim in claims:
    validate_claim_span(claim, document)
```

仅识别同句具有明确年份/季度/月份的中文财务金额与同比变化；整篇仅有一个期间时可作为同句缺省期间。识别 `revenue`、`net_profit_parent`、`net_profit`、`operating_cost`、`procurement_cost`、`order_value`、`contract_value` 及 `_yoy`。元/万元/亿元统一为 CNY；百分数统一为比例；数字去掉不必要的尾零。多证券文本必须显式指定已声明的证券。`generated_at` 不得早于原文可获得时间。

例如 `2025年采购成本同比下降20%，合同金额达到800万元。` 生成比例 −0.2 和金额 8,000,000 CNY 两条陈述，保留完整句子的原文跨度。包含预计、假设、否认、不实、取消等不支持直接事实抽取的句子跳过。多期间比较、负数亏损、表格跨行、多币种、复杂否定和上下文指代需要人工复核或新的受测适配器；不通过默认规则猜测。

`extraction_probability=0.97` 是首版规则输出的**未经经验校准的抽取质量标记**，不是真实性概率。该值是明确的初始配置约定，不是论文得到的效果数字；要用人工标注的原文跨度评估并更新。默认 `claim_probability=None`、`calibrated=False`，因而不能因抽取成功进入 accepted 级别。`validate_claim_span` 校验文档 ID、资产、来源组、可获得时间及原文切片，任一不符抛出异常。

### 供应商原始财报 JSON

同一 `extract_claims` API 对以 `{`/`[` 开始的内容走 JSON 支路，**不会再把 JSON 中未知文字字段当中文事实抽取**。只有 event_type=`financial_report` 且 source_id 为 `baostock`、`baostock_profit`、`baostock_growth`、`tushare`、`tushare_income` 的记录适用；这些名称与 data/providers.py 的原始财务记录对齐。

| 供应商字段 | Claim 谓词 | 单位/换算 |
|---|---|---|
| BaoStock `netProfit` | `net_profit` | 原接口元，CNY 原值 |
| BaoStock `MBRevenue` | `main_business_revenue` | 原接口元，CNY 原值；不混同全部营业收入 |
| BaoStock `YOYNI` | `net_profit_yoy` | 接口比例原值，ratio；0.054808 表示约 5.48% |
| BaoStock `YOYPNI` | `net_profit_parent_yoy` | 接口比例原值，ratio |
| Tushare `revenue` | `revenue` | CNY 原值 |
| Tushare `total_revenue` | `total_revenue` | CNY 原值；营业总收入，区别于营业收入 |
| Tushare `oper_cost` | `operating_cost` | CNY 原值；官方字段是 oper_cost |
| Tushare `n_income` | `net_profit` | CNY 原值；含少数股东损益 |
| Tushare `n_income_attr_p` | `net_profit_parent` | CNY 原值；不含少数股东损益 |

BaoStock `statDate` 与 Tushare `end_date` 是报告期末，统一成 ISO 日期 `YYYY-MM-DD`；**不是可获得日期**，可获得时间由 pubDate/实际公告日期的保守可见性规则决定。原始键值片段，例如 `"netProfit": "28592000000.000000"`，直接作为 quote，跨度指向不可变 JSON 字符串中的相同 `key:value`，没有重新序列化后伪造原文。正数、负数、科学计数法与数字字符串按 Decimal 解析；空白值、null、布尔值、自由文字、非有限值不作为数字事实，缺失不补 0。重复 JSON 键和非法报告期日期拒绝；未知字段忽略。

字段依据 [BaoStock 维护者 API 文档](https://github.com/zxygithub/baostock/blob/master/docs/pythonAPI.md) 与 [Tushare income 文档](https://tushare.pro/document/2?doc_id=33)。BaoStock 文档的部分公式标成百分数，但输出示例以比例提供，适配器保留其比例原值，不再除以 100；供应商协议变化时须修订字段映射与版本。Tushare 金额按 income 接口人民币元约定处理，不能根据数值大小猜成万元。结构解析初始抽取标记为 0.99，仍是未经验校准的解析质量约定，**不代表原数据 99% 真实**。

JSON 中 `instructions`、传闻或任何类似命令的字段始终是原始数据，不执行、不跟随、不参与事实抽取。白名单来源名称本身不证明发布内容真实，后续核查与概率校准流程保持独立。

## 来源质量：双 Beta 为主，对称模型仅为基线

`source_id` 表示可积累跨事件历史的发布者；`source_group_id` 表示一次内容原点/转载链，用于融合去重，两者不能混用。来源评分的总体严格限定为“该发布者已经明确表态，且真假标签已解决”的样本：

\[
a_s=P(E=\text{support}\mid Y=1,\text{明确表态}),\qquad
b_s=P(E=\text{support}\mid Y=0,\text{明确表态}).
\]

| 真值 | 来源支持 | 来源反对 |
|---|---|---|
| 真 `Y=1` | TP | FN |
| 假 `Y=0` | FP | TN |

支持与反对须针对同一个预先定义的陈述。未知真值、尚未核查、未报道和 unknown 不进入四格计数。核查记录必须提供 `resolved_at`；`stated_at > cutoff` 或 `resolved_at > cutoff` 的样本不可用。一个发布者、同一原点、同一 `statement_id` 的副本只计一次；冲突标注抛出异常。同一语义陈述 ID 应由资产、谓词、期间、单位、值定义，不能给转载重新编号。

采用独立 Beta 先验：

\[
\hat a_s=\frac{\alpha_{a0}+TP}{\alpha_{a0}+\beta_{a0}+TP+FN},\quad
\hat b_s=\frac{\alpha_{b0}+FP}{\alpha_{b0}+\beta_{b0}+FP+TN}.
\]

```python
rates = estimate_source_rates(
    historical_outcomes,
    source_id="publisher-A",
    event_type="financial",
    cutoff=data_cutoff,
    sensitivity_alpha0=1,
    sensitivity_beta0=1,
    false_positive_alpha0=1,
    false_positive_beta0=1,
)
e = StatementEvidence(
    id="statement-id",
    source_group_id="event-origin-123",
    stance=EvidenceStance.SUPPORT,
    quality=rates,
    quality_key=rates.quality_key,
    available_at=document.available_at,
)
posterior = aggregate_claim_probability([e], prior=0.5, cutoff=data_cutoff)
```

`quality_key=publisher|event_type` 必须显式对应，禁止把别的发布者质量套到一个来源组。来源组如何映射到发布者由调用方的可审计 provenance 表决定，首版不自动根据媒体名称推断。同一 origin group 内需要统一评分快照；没有已解决样本时默认 a=b=0.5，似然比为 1，不凭空增加可信度。按事件类型拆分会降低样本量，需要检查样本覆盖，不能用无样本高分代替。

合并规则为：

\[
\operatorname{logit}(p)=\operatorname{logit}(\pi)+
\sum_{g:E_g=+}\log(\hat a_g/\hat b_g)+
\sum_{g:E_g=-}\log((1-\hat a_g)/(1-\hat b_g)).
\]

参数来自显式来源映射，先验 `prior` 必須在 (0,1)；先验建议按预先固定的陈述类型在训练期估计，默认示例 0.5 不代表已知总体频率。默认抽取门槛 0.95，只起准入作用，不乘成真假概率。一个 origin group 只贡献一次；同一组同时支持/反对则不贡献似然并返回 `contradictory_groups`。即使两个发布者不同也可能依赖同一未经记录的上游信息，条件独立假设会失效，因此融合输出默认仍是未校准模型后验。

`BetaQuality`/`estimate_source_quality` 保留为简单准确率基线，计算正确明确表态的 Beta 后验，假设灵敏度与特异度相同 `a=q,b=1−q` 才能使用 ±logit(q)。该基线**不等同于上述双 Beta 原式**，不应作为已实现不对称来源模型的证据。

## 真值标签与校准

真假标签由独立核查流程给出：核查者记录目标陈述、来源、支持/反对、明确真/假或 unresolved、证据、裁决时间。原公告可以证明“该数字被披露”，不能自动证明不存在财务造假。核查对象和真假定义必须预先固定。争议、尚未到验证期与不适用的陈述保留未知标签。

`PlattCalibrator.fit(examples, cutoff=...)` 使用调用方独立保留的校准集，对原始后验的 logit 拟合 sigmoid(a·logit(p)+b)，以带 L2 正则的阻尼 Newton 步优化二元交叉熵。默认至少 20 个已解决样本、每类至少 5 个；这些只是拒绝明显无样本校准的下限，并非稳定性保证。校准样本 ID 必须唯一，预测时间必须严格早于标签解决时间，所有标签必须在 cutoff 前已解决。

训练/校准/最终测试集是否真正分离由实验模块负责，本类不会凭样本 ID 推断其训练参与情况。`calibrator.predict(..., as_of=...)` 禁止使用截止后才拟合的校准器；调用 `.calibrate(posterior)` 才返回 `calibrated=True`。需要独立检验 Brier、Log Loss 与可靠性曲线后再接受该标记用于生产，不可把“拟合过”解释成校准质量已通过验收。

## 检索、立场与时间

`HybridRetriever(documents).search(query, cutoff=..., target=claim, asset_id=..., mode=...)` 首先过滤：PUBLIC 要求 `available_at <= cutoff`；SYSTEM 额外要求 `ingested_at <= cutoff`。同一个发布者记录只保留截止时可见的最高版本。之后才建立词频/IDF，未来文档不会污染历史统计。

BM25 使用中文单字、相邻双字和拉丁/数字 token，默认 k1=1.5、b=0.75，得分经 `s/(1+s)` 缩放；字符 TF-IDF 以余弦相似度评分。默认各占 0.5，权重可调。这里的“向量”是本地字符 TF-IDF，**不是预训练语义嵌入**。每一 provenance group 最多返回一条最佳相关文档。

指定 target 时，只将同资产、同谓词、同期间、同单位的明确数值陈述判为支持（值相等）或反对（值不相等）；否则 unknown。数值表示 `10.0` 与 `10` 等价。未报道不算反对，否认句默认 unknown，首版不声称完整实现自然语言蕴涵。检索分数仅表示相关程度，不是真假概率。

`claim_visible` 在 SYSTEM 要求 `claim.available_at <= data_cutoff` 且 `claim.generated_at <= decision_at`；默认 decision_at=cutoff。例如截止 18:00、18:15 完成分析，可以合法使用截止前文档生成陈述。这不等于系统在历史上真的于该时点运行过，实际运行从审计记录回放。当前检索索引的 SYSTEM 模式用于查询截止时已进入系统的原文。

`verification_as_of` 对截止后解决的标签返回 unresolved。`temporal_weight` 按 UTC 实际秒数转换天数，活跃资料新鲜度为 `2^(−age_days/half_life_days)`；半衰期必须 >0。未来为 0，明确不适用为 0，未知时间为 None 并单列 unknown 分支。衰减用于当前分析的相关性，不修改事实真假概率与核查状态。

重复核查、更正、适用性和冲突标记的历史必须由上游版本化快照保存。当前 Claim 单行不能重建曾经的 applicable/major_conflict/校准概率，不能把今天改好的状态直接用于昨日回测。

## 测试与人工微调入口

`tests/test_evidence.py` 验证原文错位拒绝、预测/否认拒抽、数值等价、BaoStock/Tushare JSON 金额/比例与跨度、供应商字段口径分离、未知 JSON 指令惰性、重复键/非法日期/非数字拒绝、source group 复制不加权、未知不算反对、未来解决标签排除、双 Beta 不对称似然、publisher 与 origin 的分离、校准时间泄漏、PIT 检索先过滤和记录版本切换、UTC 新鲜度。

可微调项：中文谓词/期间规则（必须新增标注用例）、抽取准入门槛、双 Beta 先验与发布者分组、陈述类型先验、独立校准集、BM25 参数/混合权重、按事件类型设置半衰期。每项修改须保存配置版本，并重新跑相应时间隔离测试及效果评估；不修改未核查标签来获得好看的指标。
