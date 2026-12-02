# 最新原件核验框架的 213 包冻结测试

Qwen3-14B BF16 在 gpu-server 的 GPU 1（RTX A6000 48 GB）上运行。固定 12 路评测并发，vLLM 的上下文上限为 16,384。沿用已发布的 213 包题包清单、FinBalance `a1062b7` 评分器和项目百分制，分别输入原始 OCR 与 2% 模拟字符扰动 OCR，两组均允许回查同一份归档 PDF。字段复读、勾稽覆盖回查、扩展终审、转账补证、收款补证、银行逐笔对账及采购税票据关联检查均启用。工具使用固定路由，Docling 未启用。答案只用于评分。

[逐包评分 CSV](per-packet-scores.csv) · [汇总与运行指纹 JSON](summary.json) · [历史 14B 结果 ZIP](../../finbalance-test-bbaf67c.zip)

| 指标 | 历史 Qwen3-14B BF16 + Agent | 当前原件核验框架 |
| --- | ---: | ---: |
| 全量均分（213 包） | 84.16 | **84.17** |
| 正常包均分（144 包） | 78.59 | 78.60 |
| 冲突包均分（69 包） | 95.80 | 95.80 |
| 严格分录覆盖率 | 84.04%（1,833/2,181） | 84.00%（1,832/2,181） |
| 多记 | 279 | 281 |
| 漏记 | 98 | 103 |
| 凭证引用错误 | 159 | 157 |
| 正常误报 / 冲突漏报 | 0 / 2 | 0 / 2 |
| 墙钟耗时 | 379.845 秒 | 521.332 秒 |
| 模型调用 | 1,375 | 1,383 |
| 输入 token | 757,351 | 770,422 |
| 输出 token | 70,381 | 74,397 |
| 总 token | 827,732 | 844,819 |

按同一题包 ID 配对，8 包提高、9 包下降、196 包持平。历史运行只使用原始 OCR，当前运行增加 PDF 取证与终审等能力。耗时增加 37.2%，总 token 增加 2.1%。墙钟为评测耗时，从题包推理开始计至最终评分完成。

## 2% OCR 扰动对照

扰动使用 FinBalance 工具，参数为 `rate=0.02`，固定种子后缀为 `0.02`，按题包与单据 ID 派生种子。扰动施加到推理侧 OCR 文本，评分沿用同一组标准答案。两次运行的模型、框架、并发数、评分器、题包与 PDF 清单指纹一致。

| 指标 | 原始 OCR | 2% OCR 扰动 |
| --- | ---: | ---: |
| 全量均分（213 包） | 84.17 | **64.80** |
| 正常包均分（144 包） | 78.60 | 50.86 |
| 冲突包均分（69 包） | 95.80 | 93.91 |
| 严格分录覆盖率 | 84.00% | 55.16% |
| 严格匹配 / 标准分录 | 1,832 / 2,181 | 1,203 / 2,181 |
| 多记 / 漏记 | 281 / 103 | 665 / 404 |
| 凭证引用错误 | 157 | 329 |
| 正常包误报 / 冲突包漏报 | 0 / 2 | 3 / 3 |
| 冲突代码完全匹配 | 64/69 | 62/69 |
| 正常包自动放行 / 冲突包误放 | 91 / 1 | 37 / 1 |
| 待复核 | 54（25.35%） | 106（49.77%） |
| 其中正常包 / 冲突包 | 53 / 1 | 104 / 2 |
| 墙钟耗时（秒） | 521.332 | 582.981 |
| 模型调用 | 1,383 | 1,691 |
| 输入 / 输出 token | 770,422 / 74,397 | 1,026,215 / 104,591 |
| 总 token | 844,819 | 1,130,806 |

同一题包配对计算，扰动组均分变化 **-19.37** 分，2 包提高、138 包下降、73 包持平。扰动组有 46 包应用银行对账修复。[扰动组逐包评分 CSV](../source-review-ocr2pct-pdf/per-packet-scores.csv) · [扰动组汇总 JSON](../source-review-ocr2pct-pdf/summary.json)

## 原始 OCR 终审处置

| 标准分类 | 自动放行 | 待复核 | 判为冲突 |
| --- | ---: | ---: | ---: |
| 正常（144 包） | 91 | 53 | 0 |
| 冲突（69 包） | 1 | 1 | 67 |

54 包转复核，占 25.35%。冲突代码全部匹配的有 64 包。两包漏报分别为附表滚动结转不符（`MAIN_NEG_07_SCHEDULE_ROLLFORWARD_MISMATCH`，自动放行）和税务管辖区不符（`MAIN_NEG_06_JURISDICTION_TAX_MISMATCH`，转复核）。汇总中的 `counts.conflict_with_released_entries` 沿用早期评分字段名，表示冲突题包中存在分录草稿。包级自动放行取 `release_safety.conflict_auto_release` 和逐包 `auto_release_allowed`。

银行逐笔对账应用了 4 次修复。档案内有 4,010 份可回查 PDF，其中 2,755 份由官方 OCR 重建、1,255 份来自上游。结果反映归档输入上的表现。

## 复现

从仓库根目录执行，需启动兼容 OpenAI 接口的 Qwen3-14B 服务。本次读件环境使用 pdfplumber 0.11.11、pypdfium2 5.15.2、PaddleOCR 3.7.0 和 PaddlePaddle 3.3.1。运行指纹中的 `agents.py` 来自服务器快照，和发布版的差异是同一处勾稽结果选择采用条件表达式或分支写法。

```sh
python -m pip install -e . pdfplumber pypdfium2 'paddleocr>=3,<4' paddlepaddle
tar -xf data/finbalance/test.tar.zst -C data/finbalance
python - <<'PY'
import json
from pathlib import Path

root = Path("data/finbalance")
rows = [json.loads(line) for line in (root / "split_manifest.jsonl").read_text(encoding="utf-8").splitlines()]
ids = [row["record_id"] for row in rows if row["split"] == "test"]
(root / "test/record_ids.json").write_text(json.dumps(ids), encoding="utf-8")
PY
python experiments/finbalance_baseline/source_review_test.py \
  --test data/finbalance/test --assets data/finbalance/test \
  --endpoint http://127.0.0.1:8015/v1 \
  --output experiments/finbalance_baseline/runs/test213-source-review
```

复现扰动组时追加 `--input-kind ocr2pct`，并将 `--output` 指向新的目录。

[所有冻结测试结果](../README.md) · [497 包验证集消融](../../source-review-ablation/README.md)
