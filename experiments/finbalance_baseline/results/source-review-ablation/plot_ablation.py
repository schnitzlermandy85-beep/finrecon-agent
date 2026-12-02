"""Plot the validation-set ablation report using Matplotlib."""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

HERE = Path(__file__).resolve().parent
LABELS = {
    "bank_reconciliation": "Bank reconciliation",
    "coverage_reread": "Coverage-triggered retrieval",
    "transfer_supplement": "Transfer supplementation",
    "field_reread": "Field-level reread",
    "receipt_identity": "Receipt identity",
    "extended_terminal": "Extended final review",
}
TEAL = "#0d746a"
SLATE = "#8a9aa9"
INK = "#182b3c"

plt.rcParams.update({
    "font.family": "DejaVu Sans",
    "font.size": 10.5,
    "axes.labelcolor": INK,
    "text.color": INK,
    "xtick.color": INK,
    "ytick.color": INK,
    "svg.fonttype": "path",
    "svg.hashsalt": "finrecon-source-review-ablation",
})


def module_ablation(report):
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.5), sharey=True)
    for ax, key, title, limit, color in zip(
        axes, ("original", "ocr2pct"), ("Original OCR", "2% OCR perturbation"), (0.69, 5.8), (SLATE, TEAL),
    ):
        for i, module in enumerate(LABELS):
            effect = report[key]["paired_effects"][module]
            gain = effect["score_gain"]
            low, high = effect["paired_95pct_ci"]
            ax.hlines(i, low, high, color=color, linewidth=1.9, zorder=2)
            ax.scatter(gain, i, color=color, s=31, zorder=3)
            ax.text(max(gain, high) + limit * 0.026, i, f"{gain:+.2f}", va="center", fontsize=9)
        ax.set_xlim(-limit * 0.045, limit)
        ax.set_title(title, loc="left", fontweight="bold", pad=12)
        ax.set_xlabel("Paired score gain (points)", labelpad=8)
        ax.axvline(0, color="#c1ccd5", linewidth=1)
        ax.grid(axis="x", color="#e8edf1", linewidth=0.8)
        ax.set_axisbelow(True)
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color("#c1ccd5")
        ax.tick_params(axis="y", length=0)
    axes[0].set_yticks(list(range(len(LABELS))), list(LABELS.values()))
    axes[0].invert_yaxis()
    fig.suptitle("Source review ablations", x=0.22, ha="left", fontsize=17, fontweight="bold")
    fig.text(0.22, 0.025, "497 paired validation packets per input. Lines show 95% bootstrap intervals.\n"
             "Extended final review is compared with bank reconciliation disabled in both arms.", fontsize=9)
    fig.subplots_adjust(left=0.22, right=0.975, top=0.81, bottom=0.25, wspace=0.29)
    return fig


def review_and_cost(report):
    fig, axes = plt.subplots(1, 3, figsize=(10.9, 4.0))
    a = report["ocr2pct"]["arms"]
    comparisons = [
        ("Conflict packets released", "conflict_auto_release", "no_extended_terminal", "no_bank_reconciliation",
         "Extended final review"),
        ("Normal packets sent to review", "normal_review", "no_extended_terminal", "no_bank_reconciliation",
         "Extended final review"),
        ("Original pages read", "pages", "no_bank_reconciliation", "full", "Bank reconciliation"),
    ]
    for ax, (title, metric, omit, include, stage) in zip(axes, comparisons):
        values = [a[omit][metric], a[include][metric]]
        bars = ax.bar(("Disabled", "Enabled"), values, width=0.52, color=(SLATE, TEAL), zorder=2)
        ax.set_ylim(0, max(values) * 1.25)
        ax.bar_label(bars, labels=[f"{n:,}" for n in values], padding=4, fontsize=10, fontweight="bold")
        ax.set_title(title, fontsize=10.2, fontweight="bold", pad=10)
        ax.set_xlabel(stage, labelpad=7, fontsize=9.6)
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color("#c1ccd5")
        ax.set_yticks([])
        ax.tick_params(axis="x", length=0, pad=6)
    fig.suptitle("Review protection and original-document cost", x=0.04, ha="left",
                 fontsize=16, fontweight="bold")
    fig.text(0.04, 0.03, "497 fixed validation drafts with 2% OCR perturbation.\n"
             "Bank reconciliation is disabled for both extended final review comparisons.", fontsize=9)
    fig.subplots_adjust(left=0.04, right=0.98, top=0.78, bottom=0.26, wspace=0.4)
    return fig


def main():
    report = json.loads((HERE / "summary.json").read_text(encoding="utf-8"))
    for name, figure in [
        ("module-ablation", module_ablation(report)),
        ("review-and-cost", review_and_cost(report)),
    ]:
        figure.savefig(HERE / f"{name}.svg", metadata={"Date": None})
        plt.close(figure)


if __name__ == "__main__":
    main()
