# 领域对象与数据契约

入口为 `src/ashare_agent/domain.py`。Pydantic 禁止未知字段，核心记录不可变；所有时刻带时区并统一转 UTC，页面和研究约定使用 Asia/Shanghai。证券编码按数据适配器统一为 SH.600000 或 SZ.000001。

`RawDocument` 保存来源记录ID、版本、同源组、原文与 SHA256，不允许模型改写。`Claim` 是可核查披露或带主体归属的陈述，保存主体、谓词、值、单位、期间及字符位置。`Inference` 在 reasoning 独立保存，不能写入 Claim。由确定公式得到的量价与基本面特征位于 models，不把模型输出写回事实。

`available_at` 是数据渠道可用时间，`ingested_at` 是实际首次采集时间，`generated_at` 是分析产生时间；事件期末不等于公布时间。只知道公布日期时，`date_available` 保守取次日北京时间00:00。真实供应商提供的日线没有证实可用时刻时，保留 null。

验证状态和使用层级分别管理：unresolved / verified / refuted / withdrawn 与 accepted / candidate / hypothetical / excluded。`claim_probability=null` 是未知。高层级须校准、抽取可靠性≥0.95、概率≥0.95且无重大冲突；候选为0.60≤p<0.95，高概率但存在冲突也只能候选。反驳、撤回和不适用排除有效正向使用。所有概率拒绝NaN/Inf及越界。

人工调整通过新的 `ClaimAssessment` 记录操作者、理由、版本、核查时刻与校准拟合截止；不能覆盖原文。不要用 Pydantic `model_copy(update=...)` 代替边界校验：它不重新验证字段。本项目入口重新调用 `Claim.model_validate`。

测试：`test_data.py` 检查来源版本，`test_evidence.py` 检查原文与状态，`test_workflow_audit.py` 检查未来人工核查不能进入历史。
