"""finrecon：把 FinBalance 凭证核验做成可测试的小模型 Agent。

与 ``ashare_agent`` 历史原型无关，是课程项目（本地小模型会计凭证核验）的正式实现：

- ``checks``    确定性勾稽检查（付款分摊、发票合计、银行流水、摊销表、重复号）
- ``repair``    小模型输出的格式修复（只做算术求值，不改语义）
- ``rubric``    与 published 百分制一致的分项评分
- ``tools``     暴露给模型的工具（检索 / 勾稽 / 试算 / 计算器）
- ``agents``    直接作答、自查、工具辅助三种条件
- ``evaluate``  批量跑条件、逐项打分、生成报告
"""

from __future__ import annotations

__all__ = ["__version__"]
__version__ = "0.1.0"
