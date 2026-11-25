# FinBalance 验证集与测试集

数据来自 Sasank Tumpati 等人的 [FinBalance](https://aclanthology.org/2026.findings-emnlp.675/)。源文件取自上游 [固定版本 a1062b7](https://github.com/Devansh1105/finbalance/tree/a1062b7b392eaf53311308c2f63cf748b68bb8cf)，两套 JSONL 的 Git 对象哈希与上游当前发布文件一致。数据以 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 分发，见 [DATA_LICENSE.md](DATA_LICENSE.md)。

| 划分 | 样本 | 正常样本 | 冲突样本 |
| --- | ---: | ---: | ---: |
| 验证集 | 497（70%） | 336 | 161 |
| 测试集 | 213（30%） | 144 | 69 |

上游 `coverage` 的 143 个案例全部包含在 `main` 的 710 个案例中。按 `record_id` 保留一份，在 [split_manifest.jsonl](split_manifest.jsonl) 中标注覆盖集来源。正常样本按行业、会计期间和难度分层，冲突样本按冲突代码分层。先保留 [项目既有划分](../../configs/finbalance_split.json) 的 47 个开发案例、63 个冻结测试案例及 A、B 两个基线案例。A、B 与既有开发集取并集，共 48 个案例进入验证集。然后根据各层离 70% 验证比例的差额分配剩余名额，使用固定前缀 `finbalance-split-v1/42/` 的 FNV-1a 哈希排序。

## 解压

在本目录运行以下命令，需要 `tar` 和 `zstd`。

```sh
shasum -a 256 -c SHA256SUMS
zstd -dc validation.tar.zst | tar -xf -
zstd -dc test.tar.zst | tar -xf -
```

每个目录含 `records.jsonl`、`record_manifest.jsonl`、`asset_manifest.jsonl` 和 `assets/`。`records.jsonl` 保留官方 OCR 和答案，PDF 路径相对于该划分目录。测试时只向模型提供任务可见的输入，评分程序再读取 `expected_*` 和 `inconsistency_reasons`。

两个压缩包共有 13,506 份 PDF。4,220 份来自上游已有文件，其余 9,286 份使用上游渲染器从官方 OCR 重建。每份 PDF 的来源见各目录的 `asset_manifest.jsonl`。
