#!/usr/bin/env python3
"""Analysis for RQ1-RQ4. Reads data/tidy, writes tables, figures and summary.md to data/results.

  python analysis/analyze.py --tidy data/tidy --out data/results

Terms: "ratio" is always new / old (K2 / K1, or KSP / kapt). Below 1 means the new tool is
faster. "Reduction" is (1 - ratio) in percent; "speed increase" is (1/ratio - 1) in percent,
the form the vendors use.
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stats as st  # noqa: E402

SCENARIO_LABEL = {"clean": "Clean build", "abi": "Incremental, ABI change", "nonabi": "Incremental, non-ABI change",
                  "uptodate": "Up-to-date build", "clean_cold": "Clean build, cold daemons"}
COMPARISON_LABEL = {"k1k2": "K2 against K1", "kaptksp": "KSP against kapt", "release": "Kotlin 2.0.0 against 1.9.24"}
PHASES = [("init_ms", "Initialization"), ("analysis_ms", "Analysis"), ("ir_translation_ms", "Translation to IR"),
          ("ir_lowering_ms", "IR lowering"), ("backend_ms", "Code generation")]
MIN_N = 3
MIN_MS = 50.0  # measures with a smaller old median are not compared (ratios of near-zero times mean nothing)


# ---- loading ---------------------------------------------------------------------------

def load(tidy: Path):
    builds = pd.read_csv(tidy / "builds.csv")
    for c in ("report_matched", "lv_ok"):
        if c in builds:
            builds[c] = builds[c].astype(str).str.lower().isin(["true", "1"])
    tasks = pd.read_csv(tidy / "tasks.csv") if (tidy / "tasks.csv").exists() else pd.DataFrame()
    comps = pd.read_csv(tidy / "comparisons.csv")
    blocks = pd.read_csv(tidy / "blocks.csv")
    modules = pd.read_csv(tidy / "modules.csv") if (tidy / "modules.csv").exists() else pd.DataFrame()
    qa = pd.read_csv(tidy / "qa.csv") if (tidy / "qa.csv").exists() else pd.DataFrame()
    projects = pd.read_csv(tidy / "projects.csv") if (tidy / "projects.csv").exists() else pd.DataFrame()
    return builds, tasks, comps, blocks, modules, qa, projects


def primary_machine(builds: pd.DataFrame) -> str:
    machines = list(builds["machine"].unique())
    if "server" in machines:
        return "server"
    return builds.groupby("machine").size().idxmax()


# ---- pairwise comparison ----------------------------------------------------------------

def compare(old: pd.DataFrame, new: pd.DataFrame, col: str, n_boot: int, seed: int):
    """Ratio new/old of one measure with interval, test and effect size; None when not comparable."""
    if col != "total_ms":
        old = old[old["report_matched"]]
        new = new[new["report_matched"]]
    x, y = old[col].dropna(), new[col].dropna()
    if len(x) < MIN_N or len(y) < MIN_N or np.median(x) < MIN_MS:
        return None
    ratio = st.ratio_of_medians(x.to_numpy(), y.to_numpy())
    lo, hi = st.bootstrap_ratio_ci(x.to_numpy(), y.to_numpy(), old.loc[x.index, "block_id"].to_numpy(), new.loc[y.index, "block_id"].to_numpy(), n_boot, seed)
    return {
        "n_old": len(x), "n_new": len(y),
        "median_old_s": np.median(x) / 1000, "median_new_s": np.median(y) / 1000,
        "ratio": ratio, "ci_lo": lo, "ci_hi": hi,
        "reduction_pct": st.reduction_pct(ratio), "speedup_pct": st.speedup_pct(ratio),
        "p": st.mann_whitney_p(x.to_numpy(), y.to_numpy()), "a12": st.a12(x.to_numpy(), y.to_numpy()),
    }


def comparison_table(measured: pd.DataFrame, comps: pd.DataFrame, comparison: str, measures: list, n_boot: int) -> pd.DataFrame:
    rows = []
    seed = 0
    for _, c in comps[comps["comparison"] == comparison].iterrows():
        proj = measured[measured["project"] == c["project"]]
        for (machine, scenario), g in proj.groupby(["machine", "scenario"], sort=True):
            old, new = g[g["wc"] == c["old_wc"]], g[g["wc"] == c["new_wc"]]
            for col, label in measures:
                seed += 1
                r = compare(old, new, col, n_boot, seed)
                if r is None:
                    continue
                rows.append({"comparison": comparison, "machine": machine, "project": c["project"], "scenario": scenario,
                             "measure": label, "sessions": int(min(old["session"].nunique(), new["session"].nunique())), **r})
    df = pd.DataFrame(rows)
    if len(df):
        df["p_adj"] = st.benjamini_hochberg(df["p"].to_numpy())
        df["significant"] = df["p_adj"] < 0.05
        order = {s: i for i, s in enumerate(SCENARIO_LABEL)}
        df["_o"] = df["scenario"].map(order)
        df = df.sort_values(["machine", "measure", "_o", "project"]).drop(columns="_o").reset_index(drop=True)
    return df


# ---- RQ3: phases, Amdahl, modules --------------------------------------------------------

def phase_table(measured: pd.DataFrame, comps: pd.DataFrame, machine: str, scenario: str = "clean") -> pd.DataFrame:
    rows = []
    m = measured[(measured["machine"] == machine) & (measured["scenario"] == scenario) & measured["report_matched"]]
    for _, c in comps[comps["comparison"].isin(["k1k2", "release"])].iterrows():
        old = m[(m["project"] == c["project"]) & (m["wc"] == c["old_wc"])]
        new = m[(m["project"] == c["project"]) & (m["wc"] == c["new_wc"])]
        if len(old) < MIN_N or len(new) < MIN_N:
            continue
        med_old = {col: float(old[col].median()) for col, _ in PHASES}
        med_new = {col: float(new[col].median()) for col, _ in PHASES}
        total_old, total_new = sum(med_old.values()), sum(med_new.values())
        gain = total_old - total_new
        for col, label in PHASES:
            d = med_old[col] - med_new[col]
            rows.append({"comparison": c["comparison"], "project": c["project"], "scenario": scenario, "phase": label,
                         "old_s": med_old[col] / 1000, "new_s": med_new[col] / 1000,
                         "ratio": med_new[col] / med_old[col] if med_old[col] > 0 else np.nan,
                         "share_of_old_compile_pct": 100 * med_old[col] / total_old if total_old else np.nan,
                         "saved_s": d / 1000, "share_of_gain_pct": 100 * d / gain if gain > 0 else np.nan})
    return pd.DataFrame(rows)


def amdahl_table(measured: pd.DataFrame, comps: pd.DataFrame, machine: str) -> pd.DataFrame:
    """Observed change in build time against the change predicted from the share of the changed part.

    Task times in the build report add up over parallel tasks (cumulative time), so the
    prediction is checked against cumulative task time and shown next to wall-clock time.
    """
    rows = []
    m = measured[(measured["machine"] == machine) & measured["report_matched"]]
    for _, c in comps.iterrows():
        part = "processing_ms" if c["comparison"] == "kaptksp" else "kotlin_compile_ms"
        for scenario in ("clean", "abi", "nonabi"):
            old = m[(m["project"] == c["project"]) & (m["wc"] == c["old_wc"]) & (m["scenario"] == scenario)]
            new = m[(m["project"] == c["project"]) & (m["wc"] == c["new_wc"]) & (m["scenario"] == scenario)]
            if len(old) < MIN_N or len(new) < MIN_N or old[part].median() < MIN_MS:
                continue
            f = float((old[part] / old["all_tasks_ms"]).median())
            r_part = float(new[part].median() / old[part].median())
            rows.append({"comparison": c["comparison"], "project": c["project"], "scenario": scenario,
                         "changed_part": "annotation processing" if part == "processing_ms" else "Kotlin compilation",
                         "share_of_task_time_pct": 100 * f, "part_ratio": r_part,
                         "predicted_ratio": 1 - f * (1 - r_part),
                         "observed_ratio_task_time": float(new["all_tasks_ms"].median() / old["all_tasks_ms"].median()),
                         "observed_ratio_wall_clock": float(new["total_ms"].median() / old["total_ms"].median())})
    return pd.DataFrame(rows)


def module_tables(tasks: pd.DataFrame, comps: pd.DataFrame, modules: pd.DataFrame, machine: str):
    """Per-module compile times (long, for the mixed model) and per-module ratios."""
    if tasks.empty:
        return pd.DataFrame(), pd.DataFrame()
    t = tasks[(tasks["machine"] == machine) & (tasks["scenario"] == "clean") & (tasks["kind"] == "kotlin_compile")]
    cols = ["total_ms"] + [c for c, _ in PHASES]
    per_build = t.groupby(["project", "wc", "module", "build_id"], as_index=False)[cols].sum()
    long_rows, ratio_rows = [], []
    for _, c in comps[comps["comparison"] == "k1k2"].iterrows():
        p = per_build[per_build["project"] == c["project"]]
        old, new = p[p["wc"] == c["old_wc"]], p[p["wc"] == c["new_wc"]]
        mods = modules[(modules["project"] == c["project"])] if len(modules) else pd.DataFrame()
        if len(mods) and (mods["wc"] == c["new_wc"]).any():
            mods = mods[mods["wc"] == c["new_wc"]]
        mods = mods.drop_duplicates("module") if len(mods) else mods
        proc_mods = set(tasks[(tasks["project"] == c["project"]) & tasks["kind"].isin(["ksp", "kapt", "kapt_stubs"]) & (tasks["did_work"] == 1)]["module"])
        for module in sorted(set(old["module"]) & set(new["module"])):
            o, n = old[old["module"] == module], new[new["module"] == module]
            if len(o) < MIN_N or len(n) < MIN_N or o["total_ms"].median() < MIN_MS:
                continue
            info = mods[mods["module"] == module].iloc[0].to_dict() if len(mods) and (mods["module"] == module).any() else {}
            base = {"project": c["project"], "module": module, "kotlin_lines": info.get("kotlin_lines", np.nan), "kotlin_files": info.get("kotlin_files", np.nan),
                    "java_files": info.get("java_files", np.nan), "compose_share": info.get("compose_share", np.nan),
                    "has_processing": int(module in proc_mods)}
            row = {**base, "builds_old": len(o), "builds_new": len(n), "old_s": o["total_ms"].median() / 1000, "new_s": n["total_ms"].median() / 1000,
                   "ratio": n["total_ms"].median() / o["total_ms"].median()}
            for col, label in PHASES:
                mo, mn = o[col].median(), n[col].median()
                row[f"ratio_{col[:-3]}"] = mn / mo if mo > 0 else np.nan
            early_old = o["init_ms"].median() + o["analysis_ms"].median()
            early_new = n["init_ms"].median() + n["analysis_ms"].median()
            total_gain = sum(o[col].median() - n[col].median() for col, _ in PHASES)
            row["early_phase_share_of_gain_pct"] = 100 * (early_old - early_new) / total_gain if total_gain > 0 else np.nan
            ratio_rows.append(row)
            for variant, df in (("old", o), ("new", n)):
                for _, b in df.iterrows():
                    long_rows.append({**base, "variant": variant, "build_id": b["build_id"], "total_ms": b["total_ms"],
                                      **{col: b[col] for col, _ in PHASES}})
    return pd.DataFrame(long_rows), pd.DataFrame(ratio_rows)


def module_model(ratios: pd.DataFrame) -> pd.DataFrame:
    """log(K2/K1 compile-time ratio) of a module against module characteristics.

    A negative coefficient means: the larger the characteristic, the larger the gain from K2.
    With statsmodels and enough projects a random intercept per project is fitted; otherwise
    ordinary least squares with a fixed effect per project.
    """
    d = ratios.dropna(subset=["ratio", "kotlin_lines"]).copy()
    d = d[(d["kotlin_lines"] > 0) & (d["ratio"] > 0)]
    if len(d) < 8:
        return pd.DataFrame([{"term": "(not fitted)", "note": f"only {len(d)} modules with size information; at least 8 are needed"}])
    d["log_ratio"] = np.log(d["ratio"])
    d["log10_kotlin_lines"] = np.log10(d["kotlin_lines"])
    d["compose_share"] = d["compose_share"].fillna(0.0)
    terms = ["log10_kotlin_lines"]
    for extra in ("compose_share", "has_processing"):
        if d[extra].nunique() > 1:
            terms.append(extra)
    n_proj = d["project"].nunique()
    rows = []
    method = ""
    try:
        import statsmodels.formula.api as smf

        if n_proj >= 4:
            fit = smf.mixedlm("log_ratio ~ " + " + ".join(terms), d, groups=d["project"]).fit(reml=True)
            method = f"linear mixed model, random intercept per project ({n_proj} projects, {len(d)} modules)"
        else:
            fixed = " + C(project)" if n_proj > 1 else ""
            fit = smf.ols("log_ratio ~ " + " + ".join(terms) + fixed, d).fit()
            method = f"least squares with a fixed effect per project ({n_proj} projects, {len(d)} modules)"
        ci = fit.conf_int()
        for term in ["Intercept"] + terms:
            rows.append({"term": term, "estimate": fit.params[term], "std_error": fit.bse[term], "ci_lo": ci.loc[term, 0], "ci_hi": ci.loc[term, 1],
                         "p": fit.pvalues[term], "method": method})
    except Exception as e:  # statsmodels missing or the fit failed: plain least squares on centred data
        X = np.column_stack([np.ones(len(d))] + [d[t].to_numpy(float) for t in terms] + [(d["project"] == p).to_numpy(float) for p in sorted(d["project"].unique())[1:]])
        y = d["log_ratio"].to_numpy(float)
        beta, *_ = np.linalg.lstsq(X, y, rcond=None)
        resid = y - X @ beta
        dof = max(len(y) - X.shape[1], 1)
        cov = np.linalg.pinv(X.T @ X) * (resid @ resid) / dof
        se = np.sqrt(np.diag(cov))
        method = f"least squares with a fixed effect per project, computed without statsmodels ({type(e).__name__})"
        for i, term in enumerate(["Intercept"] + terms):
            rows.append({"term": term, "estimate": beta[i], "std_error": se[i], "ci_lo": beta[i] - 1.96 * se[i], "ci_hi": beta[i] + 1.96 * se[i], "p": np.nan, "method": method})
    return pd.DataFrame(rows)


# ---- RQ4 -----------------------------------------------------------------------------------

def variation_table(measured: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for (machine, project, wc, scenario), g in measured.groupby(["machine", "project", "wc", "scenario"], sort=True):
        x = g["total_ms"].to_numpy(float)
        if len(x) < MIN_N:
            continue
        block_cv = [st.cv(b["total_ms"]) for _, b in g.groupby("block_id") if len(b) > 2]
        sess_med = g.groupby("session")["total_ms"].median()
        rows.append({"machine": machine, "project": project, "cfg": wc, "scenario": scenario, "builds": len(x), "sessions": g["session"].nunique(),
                     "median_s": np.median(x) / 1000, "cv_pct": 100 * st.cv(x),
                     "cv_within_block_pct": 100 * float(np.nanmean(block_cv)) if block_cv else np.nan,
                     "iqr_s": st.iqr(x) / 1000, "iqr_pct_of_median": 100 * st.iqr(x) / np.median(x),
                     "session_spread_pct": 100 * (sess_med.max() - sess_med.min()) / sess_med.median() if len(sess_med) > 1 else np.nan})
    return pd.DataFrame(rows)


def machine_table(all_ratios: pd.DataFrame) -> pd.DataFrame:
    """Effect of each comparison on every machine, and whether direction and size agree."""
    rows = []
    d = all_ratios[all_ratios["measure"] == "Total build time"]
    for (comparison, project, scenario), g in d.groupby(["comparison", "project", "scenario"], sort=True):
        if g["machine"].nunique() < 2:
            continue
        row = {"comparison": comparison, "project": project, "scenario": scenario, "machines": g["machine"].nunique()}
        for _, r in g.iterrows():
            row[f"ratio_{r['machine']}"] = r["ratio"]
            row[f"ci_{r['machine']}"] = f"{r['ci_lo']:.3f} to {r['ci_hi']:.3f}"
        below = (g["ci_hi"] < 1).all()
        above = (g["ci_lo"] > 1).all()
        mixed = ((g["ratio"] < 1).any() and (g["ratio"] > 1).any())
        row["direction"] = "faster on all machines" if below else ("slower on all machines" if above else ("differs between machines" if mixed else "same sign, not clear on every machine"))
        gap = 0
        recs = g.to_dict("records")
        for i in range(len(recs)):
            for j in range(i + 1, len(recs)):
                if recs[i]["ci_hi"] < recs[j]["ci_lo"] or recs[j]["ci_hi"] < recs[i]["ci_lo"]:
                    gap += 1
        row["machine_pairs_with_separate_intervals"] = gap
        row["spread_of_ratio_pct"] = 100 * (g["ratio"].max() / g["ratio"].min() - 1)
        row["mean_interval_halfwidth_pct"] = 100 * float(((g["ci_hi"] - g["ci_lo"]) / 2 / g["ratio"]).mean())
        rows.append(row)
    return pd.DataFrame(rows)


def cold_warm_table(all_ratios: pd.DataFrame) -> pd.DataFrame:
    d = all_ratios[(all_ratios["measure"] == "Total build time") & all_ratios["scenario"].isin(["clean", "clean_cold"])]
    rows = []
    for (comparison, machine, project), g in d.groupby(["comparison", "machine", "project"], sort=True):
        w, c = g[g["scenario"] == "clean"], g[g["scenario"] == "clean_cold"]
        if len(w) == 0 or len(c) == 0:
            continue
        w, c = w.iloc[0], c.iloc[0]
        rows.append({"comparison": comparison, "machine": machine, "project": project,
                     "ratio_warm": w["ratio"], "ci_warm": f"{w['ci_lo']:.3f} to {w['ci_hi']:.3f}",
                     "ratio_cold": c["ratio"], "ci_cold": f"{c['ci_lo']:.3f} to {c['ci_hi']:.3f}",
                     "median_old_warm_s": w["median_old_s"], "median_old_cold_s": c["median_old_s"],
                     "intervals_overlap": not (w["ci_hi"] < c["ci_lo"] or c["ci_hi"] < w["ci_lo"])})
    return pd.DataFrame(rows)


def warmup_curve(builds: pd.DataFrame) -> pd.DataFrame:
    """Build time by position in the block, relative to the block's measured median."""
    b = builds[builds["scenario"] != "clean_cold"].copy()
    med = b[b["phase"] == "MEASURE"].groupby(["machine", "session", "block_id"])["total_ms"].median().rename("block_median")
    b = b.join(med, on=["machine", "session", "block_id"])
    b = b.dropna(subset=["block_median"])
    b["relative"] = b["total_ms"] / b["block_median"]
    warm_n = int(b[b["phase"] == "WARM_UP"]["iteration"].max()) if (b["phase"] == "WARM_UP").any() else 0
    b["position"] = np.where(b["phase"] == "WARM_UP", b["iteration"], b["iteration"] + warm_n)
    out = b.groupby(["scenario", "phase", "position"], as_index=False)["relative"].agg(median="median", q25=lambda s: s.quantile(0.25), q75=lambda s: s.quantile(0.75), n="size")
    return out


# ---- output ----------------------------------------------------------------------------------

def fmt(x, digits=3):
    if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))):
        return ""
    if isinstance(x, (bool, np.bool_)):
        return "yes" if x else "no"
    if isinstance(x, (int, np.integer)):
        return str(int(x))
    if isinstance(x, (float, np.floating)):
        return f"{x:.{digits}f}"
    return str(x)


def md(df: pd.DataFrame, cols: list, digits=None) -> str:
    digits = digits or {}
    head = [c[1] if isinstance(c, tuple) else c for c in cols]
    keys = [c[0] if isinstance(c, tuple) else c for c in cols]
    lines = ["| " + " | ".join(head) + " |", "| " + " | ".join("---" for _ in head) + " |"]
    for _, r in df.iterrows():
        lines.append("| " + " | ".join(fmt(r[k], digits.get(k, 3)) for k in keys) + " |")
    return "\n".join(lines)


def save(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index=False, float_format="%.6g")


def ratio_summary_md(df: pd.DataFrame, machine: str, measure: str) -> str:
    d = df[(df["machine"] == machine) & (df["measure"] == measure)].copy()
    if d.empty:
        return "_No data._"
    d["scenario"] = d["scenario"].map(SCENARIO_LABEL)
    d["interval"] = d.apply(lambda r: f"{r['ci_lo']:.3f} to {r['ci_hi']:.3f}", axis=1)
    d["p_adj"] = d["p_adj"].map(lambda v: "" if pd.isna(v) else ("<0.001" if v < 0.001 else f"{v:.3f}"))
    return md(d, [("project", "Project"), ("scenario", "Scenario"), ("median_old_s", "Old (s)"), ("median_new_s", "New (s)"), ("ratio", "Ratio new/old"),
                  ("interval", "95% interval"), ("reduction_pct", "Reduction %"), ("speedup_pct", "Speed increase %"), ("a12", "P(new faster)"), ("p_adj", "Adjusted p")],
              {"median_old_s": 1, "median_new_s": 1, "reduction_pct": 1, "speedup_pct": 1, "a12": 2, "p_adj": 4})


def hypothesis_lines(k1k2, kaptksp, phases, amdahl, machines, primary) -> list:
    """Plain statements of what the data show for H1-H4. Descriptive; the thesis interprets them."""
    out = []
    kc = k1k2[(k1k2["machine"] == primary) & (k1k2["measure"] == "Kotlin compilation time") & (k1k2["scenario"] == "clean")] if len(k1k2) else pd.DataFrame()
    tt = k1k2[(k1k2["machine"] == primary) & (k1k2["measure"] == "Total build time") & (k1k2["scenario"] == "clean")] if len(k1k2) else pd.DataFrame()
    if len(kc):
        faster = int((kc["ci_hi"] < 1).sum())
        slower = int((kc["ci_lo"] > 1).sum())
        line = f"**H1.** In clean builds on the {primary}, K2 shortened Kotlin compilation time in {faster} of {len(kc)} projects (interval below 1)"
        line += f", lengthened it in {slower}" if slower else ""
        line += f"; the ratios range from {kc['ratio'].min():.2f} to {kc['ratio'].max():.2f}."
        j = kc.merge(tt, on="project", suffixes=("_kc", "_tt"))
        if len(j):
            smaller = int((j["reduction_pct_tt"].abs() < j["reduction_pct_kc"].abs()).sum())
            line += f" The relative change in total build time was smaller than in compilation time in {smaller} of {len(j)} projects."
        out.append(line)
    pr = kaptksp[(kaptksp["machine"] == primary) & (kaptksp["measure"] == "Annotation-processing time") & (kaptksp["scenario"] == "clean")] if len(kaptksp) else pd.DataFrame()
    if len(pr):
        faster = int((pr["ci_hi"] < 1).sum())
        out.append(f"**H2.** In clean builds on the {primary}, KSP shortened annotation-processing time in {faster} of {len(pr)} projects; "
                   f"the ratios range from {pr['ratio'].min():.2f} to {pr['ratio'].max():.2f}. "
                   "The Amdahl table shows whether the change in total build time grows with kapt's share of the build.")
    if len(phases):
        ph = phases[phases["comparison"] == "k1k2"]
        early = ph[ph["phase"].isin(["Initialization", "Analysis"])].groupby("project")["share_of_gain_pct"].sum()
        early = early.dropna()
        if len(early):
            n = int((early > 50).sum())
            out.append(f"**H3.** Initialization and analysis together account for more than half of the saved compile time in {n} of {len(early)} projects "
                       f"(range {early.min():.0f}% to {early.max():.0f}%). The module model shows how the gain relates to module characteristics.")
    if len(machines):
        m = machines[machines["scenario"] == "clean"]
        if len(m):
            same = int(m["direction"].isin(["faster on all machines", "slower on all machines"]).sum())
            sep = int((m["machine_pairs_with_separate_intervals"] > 0).sum())
            out.append(f"**H4.** For clean builds, the direction of the effect is the same and clear on all machines in {same} of {len(m)} project comparisons. "
                       f"In {sep} of {len(m)}, at least two machines have intervals that do not overlap, so the size differs by more than the run-to-run uncertainty.")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tidy", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--bootstrap", type=int, default=5000)
    ap.add_argument("--no-figures", action="store_true")
    args = ap.parse_args()
    tidy, out = Path(args.tidy), Path(args.out)
    tables = out / "tables"
    builds, tasks, comps, blocks, modules, qa, projects = load(tidy)
    measured = builds[builds["phase"] == "MEASURE"].copy()
    if measured.empty:
        print("No measured builds in builds.csv. Run ./lab collect after ./lab run.")
        return 1
    primary = primary_machine(measured)

    k1k2 = comparison_table(measured, comps, "k1k2", [("total_ms", "Total build time"), ("kotlin_compile_ms", "Kotlin compilation time")], args.bootstrap)
    kaptksp = comparison_table(measured, comps, "kaptksp", [("total_ms", "Total build time"), ("processing_ms", "Annotation-processing time"),
                                                             ("kotlin_compile_ms", "Kotlin compilation time"), ("java_compile_ms", "Java compilation time")], args.bootstrap)
    release = comparison_table(measured, comps, "release", [("total_ms", "Total build time"), ("kotlin_compile_ms", "Kotlin compilation time")], args.bootstrap)
    all_ratios = pd.concat([d for d in (k1k2, kaptksp, release) if len(d)], ignore_index=True) if (len(k1k2) or len(kaptksp) or len(release)) else pd.DataFrame()
    phases = phase_table(measured, comps, primary)
    amdahl = amdahl_table(measured, comps, primary)
    mod_long, mod_ratios = module_tables(tasks, comps, modules, primary)
    model = module_model(mod_ratios) if len(mod_ratios) else pd.DataFrame()
    variation = variation_table(measured)
    machines = machine_table(all_ratios) if len(all_ratios) else pd.DataFrame()
    cold = cold_warm_table(all_ratios) if len(all_ratios) else pd.DataFrame()
    curve = warmup_curve(builds)
    overview = measured.groupby(["machine", "project", "wc", "scenario"], as_index=False).agg(builds=("total_ms", "size"), sessions=("session", "nunique"),
                                                                                         with_report=("report_matched", "sum"), compiler_ok=("lv_ok", lambda s: bool(s.fillna(True).all())))

    save(k1k2, tables / "rq1_k1_k2.csv")
    save(kaptksp, tables / "rq2_kapt_ksp.csv")
    save(release, tables / "rq1_two_release_design.csv")
    save(phases, tables / "rq3_phases.csv")
    save(amdahl, tables / "rq3_amdahl.csv")
    save(mod_ratios, tables / "rq3_modules.csv")
    save(mod_long, tables / "rq3_module_times_long.csv")
    save(model, tables / "rq3_module_model.csv")
    save(variation, tables / "rq4_variation.csv")
    save(machines, tables / "rq4_machines.csv")
    save(cold, tables / "rq4_cold_warm.csv")
    save(curve, tables / "warmup_curve.csv")
    save(overview, tables / "overview_builds.csv")

    figures = []
    if not args.no_figures:
        try:
            import figures as fg

            figures = fg.make_all(out / "figures", primary, k1k2, kaptksp, phases, amdahl, mod_ratios, all_ratios, variation, curve)
        except Exception as e:  # a figure must never block the tables
            print(f"Figures were not produced: {type(e).__name__}: {e}")

    # ---- summary ----
    L = []
    L += ["# Results summary", "", f"Primary machine: **{primary}**. Machines with data: {', '.join(sorted(measured['machine'].unique()))}. "
          f"Measured builds: {len(measured)} in {measured['block_id'].nunique()} blocks.", "",
          "Ratio = new / old (K2 / K1, KSP / kapt); below 1 means the new tool is faster. Intervals are 95% bootstrap intervals of the ratio of medians. "
          "Adjusted p-values use the Benjamini-Hochberg correction over all tests of the table. \"P(new faster)\" is the Vargha-Delaney effect size.", ""]
    n_err = int((qa["severity"] == "error").sum()) if len(qa) else 0
    bad_lv = int((~measured["lv_ok"].fillna(True)).sum()) if "lv_ok" in measured else 0
    by_issue = ""
    if len(qa):
        counts = qa.groupby(["severity", "issue"]).size().sort_values(ascending=False)
        by_issue = " " + "; ".join(f"{issue} ({sev}): {n}" for (sev, issue), n in counts.items()) + "."
    L += ["## Data quality", "", f"- Quality problems recorded: {n_err} error(s), {len(qa) - n_err} note(s) (`data/tidy/qa.csv`).{by_issue}",
          f"- Builds without a matching Kotlin build report: {int((~measured['report_matched']).sum())} of {len(measured)}.",
          f"- Builds whose compile tasks ran with the wrong language version: {bad_lv}.", ""]
    L += ["## What the data say about the hypotheses", ""] + [f"- {h}" for h in hypothesis_lines(k1k2, kaptksp, phases, amdahl, machines, primary)] + [""]
    L += ["## RQ1: K2 against K1", "", "### Kotlin compilation time", "", ratio_summary_md(k1k2, primary, "Kotlin compilation time") if len(k1k2) else "_No data._", "",
          "### Total build time", "", ratio_summary_md(k1k2, primary, "Total build time") if len(k1k2) else "_No data._", ""]
    if len(release):
        L += ["### Two-release design on AnkiDroid (Kotlin 1.9.24 against 2.0.0)", "", ratio_summary_md(release, primary, "Kotlin compilation time"), "",
              ratio_summary_md(release, primary, "Total build time"), ""]
    L += ["## RQ2: KSP against kapt", "", "### Annotation-processing time", "", ratio_summary_md(kaptksp, primary, "Annotation-processing time") if len(kaptksp) else "_No data._", "",
          "### Total build time", "", ratio_summary_md(kaptksp, primary, "Total build time") if len(kaptksp) else "_No data._", ""]
    L += ["## RQ3: where the gains come from", "", "### Compiler phases, clean builds, K2 against K1", ""]
    if len(phases):
        L += [md(phases[phases["comparison"] == "k1k2"], [("project", "Project"), ("phase", "Phase"), ("old_s", "K1 (s)"), ("new_s", "K2 (s)"), ("ratio", "Ratio"),
                                                        ("share_of_old_compile_pct", "Share of K1 compile time %"), ("share_of_gain_pct", "Share of the gain %")],
                 {"old_s": 2, "new_s": 2, "ratio": 2, "share_of_old_compile_pct": 1, "share_of_gain_pct": 1}), "",
              "Phase times are summed over all compile tasks of a build, then the median over builds is taken.", ""]
    L += ["### Observed change against the change predicted from the part's share (Amdahl)", ""]
    if len(amdahl):
        a = amdahl.copy()
        a["scenario"] = a["scenario"].map(SCENARIO_LABEL)
        a["comparison"] = a["comparison"].map(COMPARISON_LABEL)
        L += [md(a, [("comparison", "Comparison"), ("project", "Project"), ("scenario", "Scenario"), ("share_of_task_time_pct", "Share of task time %"), ("part_ratio", "Ratio of the part"),
                     ("predicted_ratio", "Predicted ratio"), ("observed_ratio_task_time", "Observed, task time"), ("observed_ratio_wall_clock", "Observed, wall clock")],
                 {"share_of_task_time_pct": 1}), "",
              "Task time adds up over tasks that run in parallel; wall-clock time is what a developer waits for.", ""]
    L += ["### Module characteristics", ""]
    if len(model) and "estimate" in model:
        L += [md(model, [("term", "Term"), ("estimate", "Estimate"), ("std_error", "Std. error"), ("ci_lo", "95% low"), ("ci_hi", "95% high"), ("p", "p")], {"p": 4}), "",
              f"Outcome: log of the K2/K1 compile-time ratio of a module (clean builds). Method: {model['method'].iloc[0]}. "
              "A negative estimate means a larger gain from K2 as the characteristic grows. `analysis/rq3_mixed_models.R` fits the full model of the proposal with lme4.", ""]
    elif len(model):
        L += [str(model.iloc[0].get("note", "")), ""]
    L += ["## RQ4: how predictable the gains are", "", "### Effect on each machine (total build time)", ""]
    if len(machines):
        mcols = [("comparison", "Comparison"), ("project", "Project"), ("scenario", "Scenario")] + [(c, c.replace("ratio_", "Ratio ")) for c in machines.columns if c.startswith("ratio_")] + \
                [("direction", "Direction"), ("machine_pairs_with_separate_intervals", "Machine pairs with separate intervals"), ("spread_of_ratio_pct", "Spread %"), ("mean_interval_halfwidth_pct", "Mean half-width %")]
        mm = machines.copy()
        mm["scenario"] = mm["scenario"].map(SCENARIO_LABEL)
        mm["comparison"] = mm["comparison"].map(COMPARISON_LABEL)
        L += [md(mm, mcols, {"spread_of_ratio_pct": 1, "mean_interval_halfwidth_pct": 1}), ""]
    else:
        L += ["_Data from one machine only so far._", ""]
    L += ["### Cold against warm daemons (clean builds)", ""]
    if len(cold):
        cc = cold.copy()
        cc["comparison"] = cc["comparison"].map(COMPARISON_LABEL)
        L += [md(cc, [("comparison", "Comparison"), ("machine", "Machine"), ("project", "Project"), ("ratio_warm", "Ratio, warm"), ("ci_warm", "Interval"),
                      ("ratio_cold", "Ratio, cold"), ("ci_cold", "Interval"), ("intervals_overlap", "Intervals overlap")]), ""]
    L += ["### Run-to-run variation on the primary machine (clean builds)", ""]
    v = variation[(variation["machine"] == primary) & (variation["scenario"] == "clean")] if len(variation) else variation
    if len(v):
        L += [md(v, [("project", "Project"), ("cfg", "Cfg"), ("builds", "Builds"), ("median_s", "Median (s)"), ("cv_pct", "CV %"), ("cv_within_block_pct", "CV within block %"),
                     ("iqr_pct_of_median", "IQR % of median"), ("session_spread_pct", "Spread of session medians %")],
                 {"median_s": 1, "cv_pct": 1, "cv_within_block_pct": 1, "iqr_pct_of_median": 1, "session_spread_pct": 1}), ""]
    L += ["## Files", "", "- Tables: `tables/*.csv` (all machines and scenarios; the tables above show the primary machine)."]
    if figures:
        L += ["- Figures (PNG and PDF): " + ", ".join(f"`figures/{f}`" for f in figures) + "."]
    L += [""]
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.md").write_text("\n".join(L), encoding="utf-8")
    print(f"Results written to {out}  (summary.md, {len(list(tables.glob('*.csv')))} tables, {len(figures)} figures)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
