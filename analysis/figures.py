"""Figures for the thesis (PNG at 300 dpi and PDF).

Design rules used throughout: one axis per panel, a colour-blind-safe palette in a fixed
order (Okabe-Ito), a second cue next to colour (marker shape or position), thin marks,
light grid, and labels on the marks where there is room.
"""
from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

BLUE, ORANGE, GREEN, RED, PURPLE, SKY, YELLOW, GREY = "#0072B2", "#E69F00", "#009E73", "#D55E00", "#CC79A7", "#56B4E9", "#B8A200", "#555555"
CATEGORICAL = [BLUE, ORANGE, GREEN, RED, PURPLE, SKY, YELLOW, GREY, "#000000"]
MARKERS = ["o", "s", "D", "^", "v", "P", "X", "<", ">"]
PHASE_COLORS = {"Initialization": PURPLE, "Analysis": BLUE, "Translation to IR": SKY, "IR lowering": GREEN, "Code generation": ORANGE}
SCENARIOS = [("clean", "Clean build"), ("abi", "Incremental, ABI change"), ("nonabi", "Incremental, non-ABI change")]

plt.rcParams.update({
    "font.size": 9, "axes.titlesize": 9.5, "axes.labelsize": 9, "xtick.labelsize": 8.5, "ytick.labelsize": 8.5, "legend.fontsize": 8.5,
    "axes.spines.top": False, "axes.spines.right": False, "axes.grid": True, "grid.color": "#DDDDDD", "grid.linewidth": 0.6,
    "axes.axisbelow": True, "figure.dpi": 100, "savefig.bbox": "tight", "pdf.fonttype": 42, "font.family": "DejaVu Sans",
})


def _save(fig, out: Path, name: str) -> str:
    out.mkdir(parents=True, exist_ok=True)
    fig.savefig(out / f"{name}.png", dpi=300)
    fig.savefig(out / f"{name}.pdf")
    plt.close(fig)
    return f"{name}.png"


def ratio_forest(df: pd.DataFrame, machine: str, measures: list, xlabel: str, out: Path, name: str):
    """Ratio with interval per project; one panel per scenario; one marker per measure."""
    d = df[(df["machine"] == machine) & df["measure"].isin([m for m, _c, _k in measures])]
    scen = [(s, lab) for s, lab in SCENARIOS if (d["scenario"] == s).any()]
    if d.empty or not scen:
        return None
    projects = sorted(d["project"].unique(), reverse=True)
    ypos = {p: i for i, p in enumerate(projects)}
    fig, axes = plt.subplots(1, len(scen), figsize=(2.6 * len(scen) + 1.4, 0.42 * len(projects) + 1.5), sharey=True, squeeze=False)
    off = np.linspace(0.14, -0.14, len(measures)) if len(measures) > 1 else [0.0]
    for ax, (s, lab) in zip(axes[0], scen):
        ax.axvline(1.0, color="#333333", lw=0.8, zorder=1)
        for (measure, color, marker), dy in zip(measures, off):
            g = d[(d["scenario"] == s) & (d["measure"] == measure)]
            y = np.array([ypos[p] + dy for p in g["project"]])
            ax.errorbar(g["ratio"], y, xerr=[g["ratio"] - g["ci_lo"], g["ci_hi"] - g["ratio"]], fmt=marker, color=color, ms=4.5, lw=1.1, capsize=0, label=measure, zorder=3)
        ax.set_title(lab)
        ax.set_xlabel(xlabel)
        ax.grid(axis="y", visible=False)
        lo, hi = d["ci_lo"].min(), d["ci_hi"].max()
        ax.set_xlim(min(0.95, lo - 0.05), max(1.05, hi + 0.05))
    axes[0][0].set_yticks(range(len(projects)))
    axes[0][0].set_yticklabels(projects)
    handles, labels = axes[0][0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", ncol=len(measures), frameon=False, bbox_to_anchor=(0.5, 1.0))
    fig.tight_layout(rect=(0, 0, 1, 1 - 0.34 / fig.get_figheight()))
    return _save(fig, out, name)


def phase_bars(phases: pd.DataFrame, out: Path, name: str):
    """Compile time by phase, K1 and K2 side by side, as a share of the K1 compile time."""
    d = phases[phases["comparison"] == "k1k2"]
    if d.empty:
        return None
    projects = sorted(d["project"].unique())
    fig, ax = plt.subplots(figsize=(6.4, 0.62 * len(projects) + 1.3))
    h = 0.34
    for i, p in enumerate(projects):
        g = d[d["project"] == p]
        total_old = g["old_s"].sum()
        for j, (col, lab) in enumerate((("old_s", "K1"), ("new_s", "K2"))):
            y = len(projects) - 1 - i + (h / 2 + 0.02 if j == 0 else -h / 2 - 0.02)
            left = 0.0
            for phase, color in PHASE_COLORS.items():
                v = g[g["phase"] == phase][col]
                w = 100 * float(v.iloc[0]) / total_old if len(v) and total_old > 0 else 0.0
                ax.barh(y, w, height=h, left=left, color=color, edgecolor="white", linewidth=1.0, label=phase if (i == 0 and j == 0) else None, zorder=3)
                left += w
            ax.text(left + 1.2, y, f"{lab}  {g[col].sum():.1f} s", va="center", ha="left", fontsize=8, color="#222222")
    ax.set_yticks(range(len(projects)))
    ax.set_yticklabels(list(reversed(projects)))
    ax.set_xlabel("Share of the K1 compile time (%)")
    ax.set_xlim(0, 128)
    ax.set_xticks([0, 25, 50, 75, 100])
    ax.grid(axis="y", visible=False)
    handles, labels = ax.get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", ncol=5, frameon=False, bbox_to_anchor=(0.5, 1.0), columnspacing=1.0, handlelength=1.2)
    fig.tight_layout(rect=(0, 0, 1, 1 - 0.34 / fig.get_figheight()))
    return _save(fig, out, name)


def amdahl_scatter(amdahl: pd.DataFrame, out: Path, name: str):
    d = amdahl[amdahl["scenario"] == "clean"]
    if d.empty:
        return None
    fig, ax = plt.subplots(figsize=(4.2, 4.0))
    lo = min(d["predicted_ratio"].min(), d["observed_ratio_task_time"].min(), d["observed_ratio_wall_clock"].min()) - 0.04
    hi = max(1.02, d["predicted_ratio"].max(), d["observed_ratio_wall_clock"].max()) + 0.02
    ax.plot([lo, hi], [lo, hi], color="#333333", lw=0.8, zorder=1)
    for (comp, lab, color, marker) in (("k1k2", "K2 against K1", BLUE, "o"), ("kaptksp", "KSP against kapt", ORANGE, "s")):
        g = d[d["comparison"] == comp]
        if g.empty:
            continue
        ax.scatter(g["predicted_ratio"], g["observed_ratio_wall_clock"], s=26, color=color, marker=marker, label=lab, zorder=3, edgecolor="white", linewidth=0.6)
        for _, r in g.iterrows():
            # labels of the two comparisons go to opposite sides so that neighbouring points stay readable
            ax.annotate(r["project"], (r["predicted_ratio"], r["observed_ratio_wall_clock"]), xytext=(5, 4) if comp == "k1k2" else (5, -10),
                        textcoords="offset points", fontsize=7, color="#333333")
    ax.set_xlim(lo, hi)
    ax.set_ylim(lo, hi)
    ax.set_xlabel("Predicted ratio of build time (from the part's share)")
    ax.set_ylabel("Observed ratio of wall-clock build time")
    ax.legend(frameon=False, loc="upper left")
    return _save(fig, out, name)


def module_scatter(mods: pd.DataFrame, out: Path, name: str):
    d = mods.dropna(subset=["kotlin_lines", "ratio"])
    d = d[d["kotlin_lines"] > 0]
    if d.empty:
        return None
    fig, ax = plt.subplots(figsize=(5.6, 3.6))
    ax.axhline(1.0, color="#333333", lw=0.8, zorder=1)
    for i, (p, g) in enumerate(d.groupby("project")):
        ax.scatter(g["kotlin_lines"], g["ratio"], s=22, color=CATEGORICAL[i % len(CATEGORICAL)], marker=MARKERS[i % len(MARKERS)], label=p, zorder=3, edgecolor="white", linewidth=0.5)
    ax.set_xscale("log")
    ax.set_xlabel("Kotlin lines in the module (log scale)")
    ax.set_ylabel("Compile-time ratio K2 / K1")
    ax.legend(frameon=False, ncol=2, fontsize=7.5, loc="upper right")
    return _save(fig, out, name)


def machine_plot(all_ratios: pd.DataFrame, out: Path, name: str):
    d = all_ratios[(all_ratios["measure"] == "Total build time") & (all_ratios["scenario"] == "clean") & all_ratios["comparison"].isin(["k1k2", "kaptksp"])]
    keep = d.groupby(["comparison", "project"])["machine"].transform("nunique") > 1
    d = d[keep]
    if d.empty:
        return None
    d = d.assign(row=d["project"] + "  " + d["comparison"].map({"k1k2": "K2/K1", "kaptksp": "KSP/kapt"}))
    rows = sorted(d["row"].unique(), reverse=True)
    ypos = {r: i for i, r in enumerate(rows)}
    machines = sorted(d["machine"].unique(), key=lambda m: {"server": 0, "laptop": 1, "ci": 2}.get(m, 9))
    off = np.linspace(0.2, -0.2, len(machines))
    fig, ax = plt.subplots(figsize=(5.4, 0.5 * len(rows) + 1.3))
    ax.axvline(1.0, color="#333333", lw=0.8, zorder=1)
    for i, (m, dy) in enumerate(zip(machines, off)):
        g = d[d["machine"] == m]
        y = np.array([ypos[r] + dy for r in g["row"]])
        ax.errorbar(g["ratio"], y, xerr=[g["ratio"] - g["ci_lo"], g["ci_hi"] - g["ratio"]], fmt=MARKERS[i], color=CATEGORICAL[i], ms=4.5, lw=1.1, label=m, zorder=3)
    ax.set_yticks(range(len(rows)))
    ax.set_yticklabels(rows)
    ax.set_xlabel("Ratio of total build time, clean builds (below 1 = new tool faster)")
    ax.grid(axis="y", visible=False)
    handles, labels = ax.get_legend_handles_labels()
    fig.legend(handles, labels, frameon=False, ncol=len(machines), loc="upper center", bbox_to_anchor=(0.5, 1.0))
    fig.tight_layout(rect=(0, 0, 1, 1 - 0.34 / fig.get_figheight()))
    return _save(fig, out, name)


def variation_plot(variation: pd.DataFrame, machine: str, out: Path, name: str):
    d = variation[(variation["machine"] == machine) & variation["scenario"].isin([s for s, _ in SCENARIOS])]
    if d.empty:
        return None
    g = d.groupby(["project", "scenario"], as_index=False)["cv_within_block_pct"].median()
    projects = sorted(g["project"].unique(), reverse=True)
    ypos = {p: i for i, p in enumerate(projects)}
    fig, ax = plt.subplots(figsize=(5.0, 0.42 * len(projects) + 1.3))
    for i, (s, lab) in enumerate(SCENARIOS):
        x = g[g["scenario"] == s]
        ax.scatter(x["cv_within_block_pct"], [ypos[p] for p in x["project"]], s=28, color=CATEGORICAL[i], marker=MARKERS[i], label=lab, zorder=3, edgecolor="white", linewidth=0.5)
    ax.set_yticks(range(len(projects)))
    ax.set_yticklabels(projects)
    ax.set_xlabel("Coefficient of variation within a block (%)")
    ax.set_xlim(left=0)
    handles, labels = ax.get_legend_handles_labels()
    fig.legend(handles, labels, frameon=False, loc="upper center", ncol=3, bbox_to_anchor=(0.5, 1.0), columnspacing=0.8, handletextpad=0.2)
    fig.tight_layout(rect=(0, 0, 1, 1 - 0.34 / fig.get_figheight()))
    return _save(fig, out, name)


def warmup_plot(curve: pd.DataFrame, out: Path, name: str):
    d = curve[curve["scenario"].isin([s for s, _ in SCENARIOS])]
    if d.empty:
        return None
    fig, ax = plt.subplots(figsize=(5.4, 3.2))
    warm = d[d["phase"] == "WARM_UP"]["position"].max() if (d["phase"] == "WARM_UP").any() else 0
    for i, (s, lab) in enumerate(SCENARIOS):
        g = d[d["scenario"] == s].sort_values("position")
        if g.empty:
            continue
        ax.fill_between(g["position"], g["q25"], g["q75"], color=CATEGORICAL[i], alpha=0.15, linewidth=0)
        ax.plot(g["position"], g["median"], color=CATEGORICAL[i], lw=1.6, marker=MARKERS[i], ms=3.5, label=lab)
    ax.axhline(1.0, color="#333333", lw=0.8)
    if warm:
        ax.axvline(warm + 0.5, color="#333333", lw=0.8, ls=(0, (4, 3)))
        ax.text(warm + 0.35, ax.get_ylim()[1], "warm-up ", ha="right", va="top", fontsize=8, color="#333333")
        ax.text(warm + 0.65, ax.get_ylim()[1], " measured", ha="left", va="top", fontsize=8, color="#333333")
    ax.set_xlabel("Build number within a block")
    ax.set_ylabel("Build time relative to the block's measured median")
    ax.legend(frameon=False, loc="upper right", bbox_to_anchor=(1.0, 0.9))
    return _save(fig, out, name)


def make_all(out: Path, primary: str, k1k2, kaptksp, phases, amdahl, mod_ratios, all_ratios, variation, curve) -> list:
    made = []

    def add(x):
        if x:
            made.append(x)

    if len(k1k2):
        add(ratio_forest(k1k2, primary, [("Kotlin compilation time", BLUE, "o"), ("Total build time", ORANGE, "s")], "Ratio K2 / K1", out, "fig_rq1_k2_against_k1"))
    if len(kaptksp):
        add(ratio_forest(kaptksp, primary, [("Annotation-processing time", BLUE, "o"), ("Total build time", ORANGE, "s")], "Ratio KSP / kapt", out, "fig_rq2_ksp_against_kapt"))
    if len(phases):
        add(phase_bars(phases, out, "fig_rq3_compiler_phases"))
    if len(amdahl):
        add(amdahl_scatter(amdahl, out, "fig_rq3_predicted_against_observed"))
    if len(mod_ratios):
        add(module_scatter(mod_ratios, out, "fig_rq3_modules"))
    if len(all_ratios):
        add(machine_plot(all_ratios, out, "fig_rq4_machines"))
    if len(variation):
        add(variation_plot(variation, primary, out, "fig_rq4_variation"))
    if len(curve):
        add(warmup_plot(curve, out, "fig_warmup_curve"))
    return made
