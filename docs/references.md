# 查证资料、采用的方法与边界

查证日期：2026-10-11。以下为原作者代码、官方接口或论文页面，作为方法和接口依据；开源模型在其他任务的评价不等于本项目在 A 股有效。部署依赖版本以项目锁定文件及运行 manifest 为准。

## 类型化判断与概率校准

| 来源 | 本项目采用的内容 | 实证和排除理由 |
|---|---|---|
| [TypeSafe 官方介绍](https://docs.typesafe.ai/introduction)及[原语契约](https://docs.typesafe.ai/primitives) | `choice/score/noul` 原子问题和结构化接口，业务代码决定最终动作 | Jev 为闭源托管模型；本地监督分类器没有 Jev 权重，不称 Jev 复现 |
| [TypeSafe confidence](https://docs.typesafe.ai/confidence) | 区分判断概率和分布集中度；Choice、Score 的官方统计量已有公开公式 | 分布集中不证明事实真实，也不等于上涨概率 |
| [Laya 作者仓库](https://github.com/NandhaKishorM/laya) | Apache-2.0，本地非自回归 typed decision，独立可选适配器和微调路线 | 仓库对 Jev 部分比较来自第三方发布汇总，任务和采样不完全配对，不能称全面更优 |
| [Laya 多语模型卡](https://huggingface.co/convaiinnovations/laya-multilingual) | 中文候选后端、option marker 分类头、目标领域独立校准 | 默认权重未校准；零样本 typed workflow 效果有限，不能直接将分数当事实真值 |
| [Laya 独立复现论文](https://arxiv.org/abs/2609.33843) | 独立校准集、可靠性曲线、选择性拒判及领域迁移检验 | 论文复现专家权重，同时发现保序校准过拟合、领域外迁移不足；标签主要来自合成教师 |
| [Laya 训练损失对照与三种子更新](https://github.com/NandhaKishorM/laya/issues/741) | 先实现可复现监督损失和校准，保留后续 RL 对照 | 三种子平均准确率接近，不能声称 CE 或 RLCD 在所有领域天然更优 |
| [SalesRLAgent 前身论文](https://arxiv.org/abs/2503.23303) | 明确非生成概率模型的先行工作来源 | 销售对话和合成数据，不能将其准确率或转化率迁移为 A 股预测效果 |
| [OpenJev-RLCD 论文](https://arxiv.org/abs/2609.38850)及[作者代码](https://github.com/ZimmyGao/openjev-rlcd) | 未来研究可参考先校准、再强化推理的对照设计 | MIT 代码，推理生成、较大 GPU 需求；未在本项目训练，不声称已经复现该论文结果 |
| [Jev48](https://github.com/edgelabs-ai/jev48) | 学习公开固定样本、运行凭证和方法排除记录 | 六套公开评价多数非配对且只有部分任务胜出，不作为普遍更优证据 |
| [Jev-anything](https://github.com/BlastZZZZ/jev-anything) | 作为专用 scoring head 与监督分布训练的研究参考 | 公共权重下载未提供，训练需 GPU，首版不将其作为默认运行后端 |
| [Guo et al., ICML 2017](https://proceedings.mlr.press/v70/guo17a.html) | 温度缩放，在独立校准集最小化 NLL | 论文不保证任何新领域经校准后必然合格，本项目必须实际报告校准指标 |
| [scikit-learn 校准官方文档](https://scikit-learn.org/stable/modules/calibration.html) | Platt、温度、可靠性分桶及训练/校准隔离 | Brier 与 Log Loss 同时反映校准和区分能力，不能仅凭 Brier 降低断言校准改善 |

同名商业站点 `jevmodel.net` 自称独立运营，不能引用为 TypeSafe 官方模型、论文或 API。仓库发布的 ECE、时延和准确率均为特定硬件、数据和任务的结果，本项目报告只能填写自己实际运行的对应指标。

## 金融数据、PIT 与代码许可

| 来源 | 接口/方法 | 本项目采用和限制 |
|---|---|---|
| [AKShare 官方股票接口](https://akshare.akfamily.xyz/data/stock/stock.html)及[MIT 代码许可](https://github.com/akfamily/akshare/blob/main/LICENSE) | `stock_zh_a_hist`、`stock_notice_report` | 不复制第三方源代码，按实际接口做适配；未复权执行价和股/元单位；公告目录不冒充全文。前复权历史会随后续权益事件变化 |
| [BaoStock 官方包](https://pypi.org/project/baostock/)及[公开 API 文档](https://github.com/zxygithub/baostock/blob/master/docs/pythonAPI.md) | 日线 `adjustflag="3"`，`pubDate/statDate` 财务字段 | Python 包元数据为 BSD；保留实际采集时间，公布日期不保证修订历史齐备；官方旧 Wiki 地址访问异常，以包与明确字段为边界 |
| [Tushare 日线官方文档](https://tushare.pro/document/1?doc_id=27) | `daily`：未复权、量为手、额为千元、停牌无日线 | 直接 HTTP 请求，密钥环境变量注入，不把缺失停牌行自动插成正常行情 |
| [Tushare 财务官方文档](https://tushare.pro/document/2?doc_id=33)及[BSD-3-Clause 代码许可](https://github.com/waditu/tushare/blob/master/LICENSE) | `income`、`ann_date/f_ann_date/report_type`，含调整前报表类型 | 日期资格可研究，报告期不可当发布时间；接口积分与用户服务权限独立于客户端代码许可 |
| [Qlib 官方 PIT 设计](https://qlib.readthedocs.io/en/stable/advanced/PIT.html) | 不同公布版本按历史时点取值 | 参考存储和资格模型，防止最新财务版本回填历史 |
| [Qlib PIT 采集器](https://github.com/microsoft/qlib/blob/main/scripts/data_collector/pit/README.md)及[MIT 许可](https://github.com/microsoft/qlib/blob/main/LICENSE) | BaoStock 采集与文件格式转换 | 其 README 明示数据可能不完美；缺公布日的 45/90 日补全不用于本项目严格 PIT 模式 |
| [Qlib 策略组件](https://qlib.readthedocs.io/en/latest/component/strategy.html) | 预测输出、组合策略和执行分层 | 预测概率不能直接当收益率，策略与账务须独立验证 |

开源代码许可不自动授予原始新闻、公告或行情的再分发授权。运行实例保存来源、调用参数、下载时间和校验哈希；附带的离线验收样本为本项目生成的测试资料，不冒充真实市场样本。

## 推断网络、评价与复现

- [Graph of Thoughts 原作者论文](https://arxiv.org/abs/2308.09687)及[代码](https://github.com/spcl/graph-of-thoughts)：参考共享节点、分支和合并；本项目用受控规则图和明确证据身份，不把此论文当 A 股收益证据。
- [The Probability of Backtest Overfitting](https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf)：记录尝试配置、冻结最终测试、披露回测选择风险。单个测试结果不能证明未来收益。
- [LightGBM 原论文](https://proceedings.neurips.cc/paper/2017/hash/6449f44a102fde848669bdd9eb6b76fa-Abstract.html)：量价预测层候选梯度提升方法；采用的是实际训练模型及时间划分，不借用论文性能数字。
- [scikit-learn TimeSeriesSplit](https://scikit-learn.org/stable/modules/generated/sklearn.model_selection.TimeSeriesSplit.html)：参考时间切分；本项目还必须按标签结束时间清除尚未成熟的训练标签，单纯设置行数 gap 不能取代多股票交易日标签检查。

模型、校准器、规则、数据集及交易成本的效果以测试和冻结实验为证据。未下载权重、未取得凭证、未连接 PostgreSQL 或尚无完整历史股票池的功能，分别列明其验证状态，不以模拟客户端成功替代外部系统验证。
