# 原件核验、终审与银行补证

## 本次更新

- **原件回查。** 对发票总额、税额和银行余额记录勾稽状态与原文字段。读取 PDF 文字层，关键字段取不到时可使用 PaddleOCR 局部重识别或整页回查，保留页码、坐标和识别置信度。银行流水逐行复算连续余额。独立列的银行表格可选用 Docling，提取结果须通过完整余额复算。
- **终审。** 从单据侧检查适用勾稽项和业务覆盖，复核金额、科目、凭证归属和重复分录，再与来源明确的控制余额比对。终审输出证据等级、复核任务和 `auto_release_allowed`。调用方可以据此区分待复核草稿与可放行结果。
- **跨行转账补证。** 对终审扣留的转账回查原件，要求转账通知与两侧银行流水在参考号、方向、币种和金额上相互印证。修复候选通过整包原件勾稽和账务重算后重新进入终审。
- **银行逐笔对账。** 用日期、参考号、方向、金额和业务来源匹配银行流水与分录，支持工资、收付款、贷款、收银、设备采购和押金等业务。只有来源能独立证明、银行差额改善且整包原件核验通过时，才修改草稿。修复后的草稿继续待复核。重分类收据缺少版式字段时，可以用唯一且有业务单据引用的收据号确认原件身份。

## 验证结果

以下是同一批 497 个验证包的固定答卷回放。使用 Qwen3-14B 答卷、2% 模拟 OCR 字符扰动和可回查的原始 PDF。银行补证阶段新增 0 tokens。

| 指标 | 原件回查与终审 | 加入银行补证 |
| --- | ---: | ---: |
| 均分 | 59.50 | 63.55 |
| 严格分录覆盖率 | 44.96% | 52.16% |
| 多记（评分器口径） | 1,380 | 1,404 |
| 漏记 | 1,605 | 1,382 |
| 凭证引用错误 | 697 | 632 |
| 冲突代码完全正确 | 137 | 143 |
| 正常包误报 | 1 | 0 |
| 冲突包误放 | 0 | 0 |
| 回查页数 | 4,786 | 11,327 |

逐笔比较确认正确新增 383 笔、正确删除 136 笔，误增与误删均为 0。重点的 116 个银行余额差异包均分从 43.11 升到 48.71，58 包更新草稿，20 包消除余额差额。复跑中没有新增自动放行。另用 GPU 1 重新生成少量答卷，定位并纠正了收据从 855.54 被识别为 55.54 的误报。银行分录的量化收益来自固定答卷回放。本地 Qwen2.5-7B 已另行在 213 个冻结测试包上完成端到端评测及固定答卷回放。[7B 测试集结果](../experiments/finbalance_baseline/results/test213/agent/qwen2.5-7b-source-review-bank/README.md)

## 在验证集运行

在已安装本仓库的 Python 3.11+ 环境中安装 PDF 和 OCR 依赖。使用 OpenAI 兼容模型服务，对外提供模型名 `Qwen3-14B`。启用 Docling 时另装 `docling` 并准备其模型文件。

```sh
python -m pip install pdfplumber pypdfium2 'paddleocr>=3,<4' paddlepaddle
tar -xf data/finbalance/validation.tar.zst -C data/finbalance
python -c "import json; from pathlib import Path; p=Path('data/finbalance/validation'); ids=[json.loads(s)['record_id'] for s in (p/'record_manifest.jsonl').read_text(encoding='utf-8').splitlines()]; (p/'record_ids.json').write_text(json.dumps(ids),encoding='utf-8')"
python -m finrecon.source_review_eval \
  --phase bank --validation data/finbalance/validation \
  --assets data/finbalance/validation --endpoint http://127.0.0.1:8000/v1 \
  --output experiments/finbalance_baseline/runs/source-review-bank --limit 8
```

- 默认的 `--phase current` 运行原件核验和终审。有原件时启用已验证的跨行转账补证。
- `--phase tools` 比较现版、字段回查、字段回查加终审工具。可加 `--structured-tables` 验证 Docling。
- `--phase bank` 对照全部终审工具与银行补证，要求传入原件目录。省略 `--limit` 时使用完整 497 包验证集。历史的 `finrecon eval --dataset-split test` 入口仍可复现实验归档。

输出包含 `summary.json`、逐包评分、工具轨迹和答卷。[验证集来源与划分](../data/finbalance/README.md)
