"""Build paper figures from the published FinBalance test scores."""
import csv
from collections import Counter
from hashlib import sha256
import io
import json
from pathlib import Path
from statistics import mean, median
import subprocess
import sys
from zipfile import ZipFile

import matplotlib as mpl
mpl.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

repo = Path(sys.argv[1])
out = Path(__file__).resolve().parent
commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
source = repo / "experiments/finbalance_baseline/results"
labels = ["Qwen2.5-7B direct", "Qwen2.5-7B + Agent", "Qwen3-14B direct",
          "Qwen3-14B + Agent", "GPT-6.2-sol + official Codex CLI"]
colors = ["#8bb0c9", "#175a87", "#dbab86", "#9c4827", "#2a7869"]

def jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

def read_jsonl(path):
    rows = jsonl(path)
    errors = [
        sum(not row["parse_ok"] for row in rows),
        sum(bool((row["metrics"] or {}).get("false_inconsistency_alarm")) for row in rows),
        sum(bool((row["metrics"] or {}).get("missed_inconsistency")) for row in rows),
    ]
    return [(row["record_id"], row["inconsistent"], row["points"]) for row in rows], errors

def read_archive(name):
    with ZipFile(source / name) as archive:
        summary = json.loads(archive.read("test-summary.json"))
        data = archive.read("per-packet-scores.csv")
    assert sha256(data).hexdigest() == summary["csv_sha256"]
    reader = csv.reader(io.StringIO(data.decode("utf-8-sig")))
    id_col, group_col, score_col = next(reader)[:3]
    assert (id_col, group_col, score_col) == ("样本ID", "样本类别", "最终得分")
    rows = []
    for key, group, score, *_ in reader:
        assert group in {"冲突包", "正常包"}
        rows.append((key, group == "冲突包", float(score)))
    assert [round(mean(score for _, flag, score in rows if group is None or flag == group), 2)
            for group in (None, False, True)] == [summary["groups"][g]["mean"] for g in ("all", "normal", "conflict")]
    metrics = summary["metrics"]
    errors = [metrics.get("parse_failures", metrics.get("raw_parse_errors")),
              metrics["false_inconsistency_alarm"], metrics["missed_inconsistency"]]
    return rows, errors

test = source / "test213"
runs = [
    read_jsonl(test / "direct/qwen2.5-7b/scores.jsonl"),
    read_jsonl(test / "agent/qwen2.5-7b-deposit-refunds/scores.jsonl"),
    read_archive("finbalance-test-qwen3-14b-direct-bbaf67c.zip"),
    read_archive("finbalance-test-bbaf67c.zip"),
    read_jsonl(test / "direct/gpt-6.2-sol-medium/scores.jsonl"),
]
roster = {
    row["record_id"] for row in jsonl(repo / "data/finbalance/split_manifest.jsonl")
    if row["split"] == "test"
}
truth = {key: flag for key, flag, _ in runs[0][0]}
assert len(roster) == 213 and roster == truth.keys()
assert Counter(truth.values()) == {False: 144, True: 69}
for rows, errors in runs:
    assert len(rows) == 213 and {key: flag for key, flag, _ in rows} == truth
    assert all(0 <= score <= 100 for _, _, score in rows)
    assert all(isinstance(count, int) for count in errors)

mpl.rcParams.update({
    "font.family": "DejaVu Sans", "font.size": 9, "pdf.fonttype": 42,
    "text.color": "#1c2940", "axes.labelcolor": "#1c2940",
    "xtick.color": "#39465a", "ytick.color": "#39465a",
    "axes.spines.top": False, "axes.spines.right": False,
    "axes.spines.left": False, "axes.spines.bottom": False,
    "grid.color": "#dbe0e7", "grid.linewidth": 0.6, "axes.axisbelow": True,
})

def frame(fig, title, subtitle, footer):
    fig.text(.04, .96, title, fontsize=16, fontweight="bold", va="top")
    fig.text(.04, .861, subtitle, color="#4c596a", va="top", fontsize=8.5)
    fig.text(.04, .048, footer, color="#4c596a", fontsize=7.25)

def save(fig, name):
    for ext, kwargs in (("pdf", {}), ("png", {"dpi": 400})):
        fig.savefig(out / f"{name}.{ext}", facecolor="white", **kwargs)
    plt.close(fig)

def strip(ax, limit, ticks, labels_=None):
    ax.set_xlim(0, limit)
    ax.set_xticks(ticks)
    ax.set_yticks(range(len(labels)), labels=labels_ or [""] * len(labels))
    ax.invert_yaxis()
    ax.tick_params(length=0)
    ax.xaxis.grid(True)

def bar_labels(ax, values, display, offset):
    ax.barh(range(len(labels)), values, height=.62, color=colors, zorder=3)
    for pos, (value, label) in enumerate(zip(values, display)):
        ax.text(value + offset, pos, label, va="center", fontsize=8.2)

groups = [("All packets", None, 213), ("Normal packets", False, 144),
          ("Conflict packets", True, 69)]
scores = [[mean(score for _, flag, score in rows if which is None or which == flag)
           for rows, _ in runs] for _, which, _ in groups]
fig, axes = plt.subplots(1, 3, figsize=(10, 4.0))
fig.subplots_adjust(left=.234, right=.986, bottom=.22, top=.73, wspace=.25)
frame(fig, "FinBalance held-out test scores",
      "Five published configurations evaluated on the same 213 packets.",
      "Scores use the project 0-100 rubric. Direct runs use raw replies. Agent runs use final submissions.")
for i, (ax, values, (title, _, size)) in enumerate(zip(axes, scores, groups)):
    ax.set_title(f"{title}  (n = {size})", loc="left", fontsize=9.5, pad=10)
    strip(ax, 120, [0, 25, 50, 75, 100], labels if i == 0 else None)
    bar_labels(ax, values, [f"{value:.2f}" for value in values], 2.3)
    ax.set_xlabel("Mean score / 100", labelpad=6)
save(fig, "01-test-scores")

score_by_run = [{key: score for key, _, score in rows} for rows, _ in runs]
fig, axes = plt.subplots(1, 2, figsize=(9.0, 4.3), sharey=True)
fig.subplots_adjust(left=.10, right=.975, bottom=.22, top=.73, wspace=.15)
frame(fig, "Paired score changes with the Agent",
      "Each difference is the Agent score minus the direct score on the same test packet.",
      "A step at zero represents ties. The curves report differences between published configurations.")
delta_summary = {}
for ax, (title, which, n) in zip(axes, groups[1:]):
    ax.axvline(0, color="#66758b", linewidth=.9, linestyle=":", zorder=1)
    for i, label, line in [(0, "Qwen2.5-7B", "-"), (2, "Qwen3-14B", "--")]:
        differences = [round(score_by_run[i+1][key] - score_by_run[i][key], 2)
                       for key, status in truth.items() if status == which]
        x = np.sort(differences)
        xx = np.r_[-105, x, 105]
        yy = np.r_[0, 100 * np.arange(1, n + 1) / n, 100]
        ax.step(xx, yy, where="post", color=colors[i+1], linestyle=line, linewidth=2, label=label)
        delta_summary[(label, title)] = (mean(differences), median(differences),
                                         sum(d > 0 for d in differences), differences.count(0))
    ax.set_title(f"{title}  (n = {n})", loc="left", fontsize=10, pad=10)
    ax.set(xlim=(-105, 105), ylim=(-2, 102), xticks=[-100, -50, 0, 50, 100],
           yticks=[0, 25, 50, 75, 100], xlabel="Paired score difference (points)")
    ax.grid(True)
    ax.tick_params(length=0)
axes[0].set_ylabel("Cumulative share of packets (%)")
axes[1].legend(loc="upper left", frameon=False, fontsize=8)
save(fig, "02-paired-score-gains")

panels = [("Parse failures", 213), ("False conflict alarms", 144), ("Missed conflicts", 69)]
fig, axes = plt.subplots(1, 3, figsize=(10, 4.0))
fig.subplots_adjust(left=.234, right=.986, bottom=.22, top=.73, wspace=.25)
frame(fig, "Where the published runs fail",
      "Parse failures cover all packets. False alarms use normal packets. Misses use conflict packets.",
      "Unparseable replies lack conflict diagnostics. A miss is counted only where reported by the scorer.")
for i, (ax, (title, denominator)) in enumerate(zip(axes, panels)):
    counts = [errors[i] for _, errors in runs]
    values = [100 * count / denominator for count in counts]
    ax.set_title(title, loc="left", fontsize=9.5, pad=10)
    strip(ax, 127, [0, 25, 50, 75, 100], labels if i == 0 else None)
    bar_labels(ax, values, [f"{count}/{denominator}" for count in counts], 2.1)
    ax.set_xlabel("Share of group (%)", labelpad=6)
save(fig, "03-error-breakdown")

link = f"https://github.com/schnitzlermandy85-beep/ashare-evidence-agent/tree/{commit}/experiments/finbalance_baseline/results"
legend = "# FinBalance 论文图表\n\n"
legend += f"数据取自 GitHub 提交 [{commit[:7]}]({link})。按题包 ID 核对五组结果与冻结测试集清单，均覆盖相同的 213 包，其中正常包 144、冲突包 69。图中文字为英文。\n\n"
legend += "## 图 1　冻结测试集成绩\n\n五种公开配置在全量、正常包和冲突包上的等权均分。直答按模型原始输出评分，Agent 按最终输出评分。\n\n"
legend += "| 配置 | 全量 | 正常 | 冲突 |\n| --- | ---: | ---: | ---: |\n"
for label, values in zip(labels, zip(*scores)):
    legend += f"| {label} | {values[0]:.2f} | {values[1]:.2f} | {values[2]:.2f} |\n"
legend += "\n## 图 2　Agent 与直答的逐包分差\n\n按相同模型和题包 ID 配对。横轴为 Agent 得分减直答得分，纵轴为分差不超过该值的题包比例。\n\n"
legend += "| 模型 | 题包 | 平均分差 | 中位分差 | 提升包 | 持平包 |\n| --- | --- | ---: | ---: | ---: | ---: |\n"
for (label, group), (avg, mid, wins, ties) in delta_summary.items():
    legend += f"| {label} | {group} | {avg:+.2f} | {mid:+.2f} | {wins} | {ties} |\n"
legend += "\n## 图 3　解析失败与冲突误判\n\n三栏分别报告答卷解析失败、正常包冲突误报、冲突包漏报。解析失败另计，该类答卷缺少冲突判断指标，零分也可能有其他原因。\n\n"
legend += "Qwen3-14B 的记录来自两个已发布 BF16 归档。两种模型的直答和 Agent 运行设置各见原始记录。图 2 展示整套配置的配对差异。\n\n"
legend += "复现命令为 `python plot_finbalance.py <仓库检出目录>`，需安装 Matplotlib 和 NumPy。\n"
(out / "captions.md").write_text(legend, encoding="utf-8")
