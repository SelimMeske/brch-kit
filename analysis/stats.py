"""Statistics used by the analysis: ratio of medians with a bootstrap interval,
nonparametric test and effect size, false-discovery-rate correction."""
from __future__ import annotations

import numpy as np
from scipy import stats as sps


def ratio_of_medians(old: np.ndarray, new: np.ndarray) -> float:
    return float(np.median(new) / np.median(old))


def bootstrap_ratio_ci(old, new, strata_old=None, strata_new=None, n_boot: int = 5000, seed: int = 1, level: float = 0.95):
    """Percentile bootstrap interval for median(new) / median(old).

    Builds are resampled inside their block (the stratum), so the interval respects the
    blocked design: every resample keeps the same number of builds from every block.
    """
    old = np.asarray(old, dtype=float)
    new = np.asarray(new, dtype=float)
    rng = np.random.default_rng(seed)

    def groups(x, strata):
        if strata is None:
            return [np.arange(len(x))]
        strata = np.asarray(strata)
        return [np.flatnonzero(strata == s) for s in np.unique(strata)]

    g_old, g_new = groups(old, strata_old), groups(new, strata_new)

    def resample(x, gs):
        idx = np.concatenate([rng.choice(g, size=(n_boot, len(g)), replace=True) for g in gs], axis=1)
        return np.median(x[idx], axis=1)

    ratios = resample(new, g_new) / resample(old, g_old)
    lo, hi = np.quantile(ratios, [(1 - level) / 2, 1 - (1 - level) / 2])
    return float(lo), float(hi)


def a12(old, new) -> float:
    """Vargha-Delaney A: probability that a build of `new` is faster than a build of `old`
    (ties count half). 0.5 means no difference, 1.0 means new is always faster."""
    old = np.asarray(old, dtype=float)
    new = np.asarray(new, dtype=float)
    if len(old) == 0 or len(new) == 0:
        return float("nan")
    ranks = sps.rankdata(np.concatenate([old, new]))
    r_old = ranks[: len(old)].sum()
    return float((r_old / len(old) - (len(old) + 1) / 2) / len(new))


def mann_whitney_p(old, new) -> float:
    old = np.asarray(old, dtype=float)
    new = np.asarray(new, dtype=float)
    if len(old) < 2 or len(new) < 2 or (np.ptp(old) == 0 and np.ptp(new) == 0 and old[0] == new[0]):
        return float("nan")
    return float(sps.mannwhitneyu(old, new, alternative="two-sided").pvalue)


def benjamini_hochberg(pvals) -> np.ndarray:
    """Adjusted p-values (false discovery rate). NaN stays NaN and is not counted."""
    p = np.asarray(pvals, dtype=float)
    out = np.full(p.shape, np.nan)
    ok = ~np.isnan(p)
    m = int(ok.sum())
    if m == 0:
        return out
    order = np.argsort(p[ok])
    ranked = p[ok][order] * m / np.arange(1, m + 1)
    ranked = np.minimum.accumulate(ranked[::-1])[::-1]
    adj = np.empty(m)
    adj[order] = np.minimum(ranked, 1.0)
    out[ok] = adj
    return out


def cv(x) -> float:
    x = np.asarray(x, dtype=float)
    return float(np.std(x, ddof=1) / np.mean(x)) if len(x) > 1 and np.mean(x) > 0 else float("nan")


def iqr(x) -> float:
    x = np.asarray(x, dtype=float)
    q1, q3 = np.quantile(x, [0.25, 0.75])
    return float(q3 - q1)


def reduction_pct(ratio: float) -> float:
    """Time reduction in percent: 49 means the build takes 49% less time."""
    return (1.0 - ratio) * 100.0


def speedup_pct(ratio: float) -> float:
    """Speed increase in percent, the form vendors use: 94 means 94% faster (ratio 0.515)."""
    return (1.0 / ratio - 1.0) * 100.0 if ratio > 0 else float("nan")
