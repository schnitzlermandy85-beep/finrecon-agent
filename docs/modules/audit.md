# 决策审计与运行回放

`AuditLedger` 在执行环节同步追加JSONL事件，每条含sequence、run_id、phase、data_cutoff、generated_at、versions、payload、previous_hash、hash。原文有SHA256；陈述保留原文ID及精确字符位置；模型元数据记录训练/融合/校准/测试边界与拟合行。

`hash = SHA256(canonical_json(event_without_hash))`。UTF8、字段排序、固定JSON分隔符和拒绝NaN保证编码明确。`verify_ledger` 验证顺序、前一hash与当前内容。它能够发现链内未经相应重算的修改，但没有数字签名或外部锚点，不能承诺抵抗有权重写整条链的操作者。当前写入器用于单进程实验；并发部署须增加事务和唯一序号。

审计展示公开的陈述、假设、程序计算和工具结果，不声称还原模型未暴露的内部思维。人工读 report.md、evidence-证券.md，再用raw.jsonl的ID和span定位原文；机器读analysis.json/predictions.csv/orders.json/audit.jsonl。不同信号和风险动作各自保留理由。

demo存有数据hash、随机种子、代码版本、模型joblib及训练元数据；requirements.lock.txt固定测试依赖。模型文件属于可执行反序列化格式，只加载本人生成或受信任来源的文件。CLI的--model代表用户主动指定可信文件；Python load 必须trusted=True。

复现包含两种动作：重新跑确定性数据处理和训练实验；读取已经保存的外部模型输入输出回放。Laya或第三方服务重复调用未承诺逐字或逐位相同，须保存实际响应和模型修订。verify-audit只检查已保存的事件，不重新请求供应商。

测试见 `test_workflow_audit.py`：改变一条payload必须触发hash验证失败；未来核查与未来校准不得提高历史事实等级。

验证器要求文件实际存在且每行符合完整对象schema，检查时区、时间顺序和字段类型。写入前冻结嵌套payload与版本；调用方修改原对象不改变已保存事件。新增ledger可以从不存在路径开始，显式验证不存在路径则失败。CLI analyze同步保存抽取与图事件，随后附真实执行时钟和产物哈希；train/backtest也保存输入与输出哈希。历史分析的data_cutoff/decision_at是明确指定的模拟时点，analysis_artifacts的executed_at才是本次实际运行时刻。

图特征事件附完整proof_graph，按陈述、假设、推断和带规则版本的前提引用分别保存。demo另有proof-graph-证券.json，report逐条展开条件机制。`python scripts/verify_run.py examples/demo`可核对模型持久化重算的预测、所有manifest文件哈希及审计链；重算概率容差为1e-14，未承诺跨库版本按位相同。
