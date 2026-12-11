"""Gate logic: compare candidate vs baseline under the registry -> PROMOTE/BLOCK.

Pure functions so the tests can verify every branch. Rules:
  - NaN / non-finite / non-numeric score                 -> BLOCK, always (IE-07)
  - monitor_only                                         -> report only
  - llm_judge row whose judge is not calibrated          -> INSUFFICIENT_EVIDENCE
                                                            or JUDGE_INVALID
  - critical row judged without per-item results         -> INSUFFICIENT_EVIDENCE
  - hard metric breaching its threshold                  -> BLOCK
  - hard metric not SHOWN to be non-inferior to baseline -> BLOCK (2.0.0)
  - soft metric breach / regression / insufficiency      -> WARN (human review)

Non-inferiority rule (2.0.0, EVAL-NC-001)
-----------------------------------------
Before 2.0.0 a hard row PASSed unless `delta < -band`, band = max(registry
noise_band, measured band). A noisier eval got a WIDER band and passed MORE
easily, item-sampling uncertainty was ignored, and "not shown to have
regressed" was read as "safe". 2.0.0 separates the two jobs that band did:

  margin  delta = ni_margin if the row sets it, else noise_band. The largest
          drop the team tolerates, fixed in the reviewed (and sealable)
          registry. Measured noise never widens it.
  uncert. SE = sqrt(var_run + var_item):
            var_run  = sigma^2 * (1 + c/n), sigma = band_2sigma / 2 from the
                       baseline's n runs of this metric (the candidate is one
                       run, the baseline centre averages n runs). c = 1 for
                       the mean centre, pi/2 for the median centre of
                       `band_method: mad` (the median is the less efficient
                       centre). The MAD is NOT used as the scale: at small n
                       it often collapses to 0.
            var_item = Agresti-Caffo variance of a difference of proportions,
                       only on rows with `item_uncertainty: binomial`; needs
                       `<metric>__n` (items scored) in candidate AND baseline,
                       and they must match. Assumes independent items: the
                       row must declare `independent_items: true` (reviewed).
                       Unpaired (anticonservative for anti-coupled failures).
  quantile  Student t at n-1 degrees of freedom (one-sided 95%): sigma is
          estimated from n runs. Fewer than 2 baseline runs (or no count)
          -> INSUFFICIENT_EVIDENCE on every row.
  gain    candidate - baseline (higher_better) or baseline - candidate.
  L       gain - q * SE.

  gain < -delta                        -> REGRESSION            (BLOCK/WARN)
  L    < -delta                        -> INSUFFICIENT_EVIDENCE (BLOCK/WARN)
  otherwise                            -> PASS (non-inferior)

Comparisons at the margin use a relative tolerance of 1e-9, so a drop exactly
equal to the margin is tolerated deterministically (the 1.x behaviour depended
on float rounding: 0.85 - 0.90 BLOCKed, 0.90 - 0.95 PASSed).

Rows that set ni_margin explicitly with no baseline are INSUFFICIENT_EVIDENCE;
rows without it keep 1.x threshold-only gating on the first (baseline-less)
run. For a paired, item-level analysis (exact paired binary bounds, cluster
bootstrap, critical-failure and judge-validity checks) see paired.py; the gate
runs it IN ADDITION to this rule when given --items, never instead of it.

Fail-closed rationale (IE-07, FM-02/FM-05): NaN compares False against every
threshold, so before this rule a NaN score sailed through both the breach and
the regression checks and PASSed silently. A score that isn't a finite number
is not a measurement; it blocks regardless of the metric's blocking tier —
same policy as a metric missing from the candidate run.
"""
from __future__ import annotations

import math
import numbers
from dataclasses import dataclass

NI_ALPHA = 0.05
NI_Z = 1.6448536269514722          # one-sided 95% normal quantile
ITEM_UNCERTAINTY_METHODS = frozenset({"binomial"})
# Machine-readable verdict codes (NI-W07). `status` stays PASS/WARN/BLOCK.
CODES = frozenset({"OK", "MONITOR_ONLY", "THRESHOLD_BREACH", "REGRESSION",
                   "INSUFFICIENT_EVIDENCE", "INVALID_MEASUREMENT",
                   "INVALID_BASELINE", "MISSING_METRIC", "CRITICAL_FAILURE",
                   "JUDGE_INVALID", "DEFERRED_TO_ITEMS"})
REL_TOL = 1e-9
_REL_TOL = REL_TOL  # backwards-compatible alias

# One-sided 95% Student t quantiles, df 1..30.
_T95 = (6.313752, 2.919986, 2.353363, 2.131847, 2.015048, 1.943180, 1.894579,
        1.859548, 1.833113, 1.812461, 1.795885, 1.782288, 1.770933, 1.761310,
        1.753050, 1.745884, 1.739607, 1.734064, 1.729133, 1.724718, 1.720743,
        1.717144, 1.713872, 1.710882, 1.708141, 1.705618, 1.703288, 1.701131,
        1.699127, 1.697261)


def t95(df: int) -> float:
    """One-sided 95% Student t quantile. Table to df 30, then the
    Cornish-Fisher expansion (error < 1e-4 there, shrinking with df)."""
    if df < 1:
        raise ValueError("df must be >= 1")
    if df <= 30:
        # A fractional df rounds DOWN: a larger, conservative quantile.
        return _T95[int(math.floor(df)) - 1]
    z = NI_Z
    return (z + (z ** 3 + z) / (4 * df)
            + (5 * z ** 5 + 16 * z ** 3 + 3 * z) / (96 * df ** 2))


@dataclass
class Verdict:
    metric: str
    blocking: str
    candidate: float
    baseline_mean: float | None
    threshold: float
    band: float           # measured run-noise band (2-sigma)
    status: str           # PASS | WARN | BLOCK
    reason: str
    code: str = ""        # one of CODES
    margin: float | None = None       # tolerated drop (ni_margin or noise_band)
    lower_bound: float | None = None  # one-sided 95% lower bound on the gain


def tier_status(blocking: str) -> str:
    return "BLOCK" if blocking == "hard" else "WARN"


_tier_status = tier_status


def is_num(x) -> bool:
    return isinstance(x, numbers.Real) and not isinstance(x, bool)


_is_num = is_num


def whole(x) -> int | None:
    """A whole number >= 1, or None. Rejects bool, str, NaN, 2.5, 0."""
    try:
        if not is_num(x) or not math.isfinite(x) or not float(x).is_integer() or x < 1:
            return None
    except OverflowError:
        return None
    return int(x)


_whole = whole


def ac_variance(p_cand: float, n_cand: int, p_base: float, n_base: int) -> float:
    """Agresti-Caffo variance of p_cand - p_base: add one success and one
    failure to each arm. Positive for every p in [0, 1]."""
    pc = (p_cand * n_cand + 1.0) / (n_cand + 2.0)
    pb = (p_base * n_base + 1.0) / (n_base + 2.0)
    return pc * (1 - pc) / (n_cand + 2.0) + pb * (1 - pb) / (n_base + 2.0)


def margin_of(spec: dict) -> tuple[float | None, str | None]:
    raw = spec["ni_margin"] if "ni_margin" in spec else spec.get("noise_band", 0.0)
    key = "ni_margin" if "ni_margin" in spec else "noise_band"
    if not is_num(raw) or not math.isfinite(raw) or raw < 0:
        return None, f"{key}={raw!r} is not a finite number >= 0"
    return float(raw), None


_margin = margin_of


def needs_judge_check(spec: dict) -> bool:
    return (spec.get("method") == "llm_judge"
            and spec.get("blocking", "soft") != "monitor_only")


def judge_metric(spec: dict, candidate: float, base: dict | None, *,
                 n_runs=None, item_n=None, base_item_n=None,
                 paired_items: bool = False) -> Verdict:
    """`n_runs`: baseline runs behind `base` (None = unknown). `item_n` /
    `base_item_n`: items scored, for `item_uncertainty: binomial` rows.
    `paired_items`: per-item results are judged separately (paired.py), so a
    critical row is judged there."""
    name = spec["name"]
    direction = spec["direction"]
    threshold = float(spec["threshold"])
    blocking = spec.get("blocking", "soft")
    band = 0.0

    def V(status, reason, code, base_mean=None, margin=None, lb=None):
        return Verdict(name, blocking, candidate, base_mean, threshold, band,
                       status, reason, code, margin, lb)

    if not math.isfinite(candidate):
        # IE-07: NaN/inf is an invalid measurement, never a passing one.
        # Blocks even monitor_only rows — the instrument itself is broken.
        return V("BLOCK", f"non-finite score ({candidate}) — invalid measurement, "
                 "fail closed", "INVALID_MEASUREMENT")
    if blocking == "monitor_only":
        return V("PASS", "monitor_only", "MONITOR_ONLY")

    margin, bad_margin = margin_of(spec)
    if bad_margin:
        # A registry that bypassed lint must not turn the comparison off.
        return V("BLOCK", f"invalid registry row ({bad_margin}) — fail closed",
                 "INVALID_MEASUREMENT")

    bad = _invalid_baseline_entry(base) if base is not None else None
    if bad:
        return V(tier_status(blocking),
                 f"invalid baseline ({bad}) — regenerate it, fail closed",
                 "INVALID_BASELINE")
    base_mean = None
    centre_factor = 1.0
    if base is not None:
        if "band_2sigma" not in base:
            # EVAL-NC-001 round 3 (M2): a missing band is unknown noise, not
            # zero noise. Treating it as 0 judged the row on its point estimate.
            return V(tier_status(blocking), "invalid baseline (no band_2sigma: run "
                     "noise unknown) — regenerate it with /eval-baseline, fail "
                     "closed", "INVALID_BASELINE")
        band = float(base["band_2sigma"])
        if spec.get("band_method") == "mad" and "median" not in base:
            return V(tier_status(blocking), "invalid baseline (band_method: mad "
                     "but no median) — regenerate it, fail closed",
                     "INVALID_BASELINE")
        if spec.get("band_method") == "mad":
            # F-E2 robust centre. The scale stays sigma: a MAD scale collapses
            # to 0 on discrete pass rates (EVAL-NC-001 review M2).
            base_mean = float(base["median"])
            centre_factor = math.pi / 2
        else:
            base_mean = float(base["mean"])
        n_runs = base.get("n", n_runs)  # per-metric run count when recorded

    higher = direction == "higher_better"
    if candidate < threshold if higher else candidate > threshold:
        return V(tier_status(blocking),
                 f"threshold breach: {candidate:.4f} vs {threshold} ({direction})",
                 "THRESHOLD_BREACH", base_mean, margin)

    if spec.get("critical") is True and not paired_items:
        return V(tier_status(blocking),
                 "INSUFFICIENT_EVIDENCE: critical row needs per-item results "
                 "(--items) to check for new critical failures and bound the "
                 "rate — an aggregate rate cannot show either",
                 "INSUFFICIENT_EVIDENCE", base_mean, margin)

    if base_mean is None:
        if "ni_margin" in spec:
            return V(tier_status(blocking),
                     "INSUFFICIENT_EVIDENCE: ni_margin is set but there is no "
                     "baseline to show non-inferiority against — fail closed",
                     "INSUFFICIENT_EVIDENCE", None, margin)
        return V("PASS", "ok", "OK", None, margin)

    var_item = 0.0
    binomial = spec.get("item_uncertainty") == "binomial"
    if binomial and paired_items and "max_cluster_size" in spec:
        # Clustered row with per-item results: the paired cluster-aware check
        # measures item sampling; the unclustered binomial variance must not.
        binomial = False
    elif binomial and spec.get("independent_items") is not True:
        # Agresti-Caffo assumes independent items; clustered losses (several
        # questions per document) ran 7.5-22.7% false PASS (round-5 review).
        return V(tier_status(blocking),
                 "INSUFFICIENT_EVIDENCE: item_uncertainty: binomial assumes "
                 "independent items — declare independent_items: true (reviewed) "
                 "or use --items with max_cluster_size",
                 "INSUFFICIENT_EVIDENCE", base_mean, margin)
    if binomial:
        if item_n is None:
            return V(tier_status(blocking),
                     f"INSUFFICIENT_EVIDENCE: {name}__n (items scored) missing — "
                     "item_uncertainty: binomial needs it, fail closed",
                     "INSUFFICIENT_EVIDENCE", base_mean, margin)
        if base_item_n is None:
            return V(tier_status(blocking),
                     f"baseline has no {name}__n — it cannot show it scored the "
                     "same items; regenerate it from runs that emit the count, "
                     "fail closed", "INVALID_BASELINE", base_mean, margin)
        if not 0.0 <= candidate <= 1.0 or not 0.0 <= base_mean <= 1.0:
            return V("BLOCK", f"binomial item_uncertainty needs rates in [0, 1]; "
                     f"got candidate {candidate}, baseline {base_mean} — fail closed",
                     "INVALID_MEASUREMENT", base_mean, margin)
        x = candidate * item_n
        if abs(x - round(x)) > max(1e-9, item_n * 1e-12):
            return V("BLOCK", f"{name}={candidate} is not k/{item_n} for any whole k "
                     "— not a single-run pass rate over that many items, fail closed",
                     "INVALID_MEASUREMENT", base_mean, margin)
        if base_item_n != item_n:
            return V(tier_status(blocking),
                     f"candidate scored {item_n} items but the baseline scored "
                     f"{base_item_n} — not the same item set, regenerate the "
                     "baseline, fail closed", "INVALID_BASELINE", base_mean, margin)
        var_item = ac_variance(candidate, item_n, base_mean, base_item_n)

    runs = whole(n_runs)
    if runs is None or runs < 2:
        # Item variance does not replace run noise: with an unknown or single
        # run count the measured band was dropped and binomial rows PASSed
        # 14-42% of true regressions (round-4 statistical review F1).
        return V(tier_status(blocking),
                 f"INSUFFICIENT_EVIDENCE: baseline has {n_runs!r} run(s) of this "
                 "metric; run-to-run noise cannot be estimated from fewer than 2 "
                 "— rebuild it with /eval-baseline (>= 2 runs, 10 recommended)",
                 "INSUFFICIENT_EVIDENCE", base_mean, margin)
    sigma = band / 2.0
    var_run = sigma ** 2 * (1.0 + centre_factor / runs)
    var = var_run + var_item
    # Student t at n_runs-1 df whenever run noise is measured (conservative).
    # Welch-Satterthwaite with a plug-in df ran 5.8-7.9% at 2-3 runs (round-4
    # statistical review F2). Item variance alone is known: normal quantile.
    q = t95(runs - 1) if var_run > 0.0 else NI_Z
    se = math.sqrt(var)
    gain = (candidate - base_mean) if higher else (base_mean - candidate)
    lb = gain - q * se
    tol = REL_TOL * max(1.0, abs(candidate), abs(base_mean))
    if gain < -margin - tol:
        return V(tier_status(blocking),
                 f"regression beyond margin: {candidate:.4f} vs baseline "
                 f"{base_mean:.4f}, change {gain:+.4f} < -{margin:.4f}",
                 "REGRESSION", base_mean, margin, lb)
    if lb < -margin - tol:
        return V(tier_status(blocking),
                 f"INSUFFICIENT_EVIDENCE: change {gain:+.4f}, one-sided 95% lower "
                 f"bound {lb:+.4f} < -{margin:.4f} (se {se:.4f}, q {q:.3f}); cannot "
                 f"rule out a drop larger than the margin", "INSUFFICIENT_EVIDENCE",
                 base_mean, margin, lb)
    if var_item == 0.0 and spec.get("deterministic") is not True:
        # EVAL-NC-001 rounds 3-4 (statistics B1): run-to-run noise never
        # measures which items happened to be sampled. With identical or
        # near-identical runs, judging on run noise alone passed 22-53% of
        # true regressions at the margin. Item-level evidence must decide,
        # unless a reviewed registry row asserts the items ARE the population.
        if paired_items:
            return V("PASS", f"run-noise bound {lb:+.4f} >= -{margin:.4f}; item "
                     "sampling is judged by the paired item check",
                     "DEFERRED_TO_ITEMS", base_mean, margin, lb)
        return V(tier_status(blocking),
                 "INSUFFICIENT_EVIDENCE: run noise is within the margin but item "
                 "sampling is not measured — pass --items, set item_uncertainty: "
                 f"binomial with {name}__n, or (reviewed) deterministic: true",
                 "INSUFFICIENT_EVIDENCE", base_mean, margin, lb)
    note = (" (deterministic: true — item sampling not counted)"
            if var_item == 0.0 else "")
    return V("PASS", f"non-inferior: lower bound {lb:+.4f} >= -{margin:.4f}{note}",
             "OK", base_mean, margin, lb)


def decision_code(verdicts) -> str:
    """PROMOTE, BLOCK, or INSUFFICIENT_EVIDENCE when every blocking verdict is
    an insufficiency (no shown regression, but nothing shown safe either).
    INSUFFICIENT_EVIDENCE is a BLOCK for exit codes: release is not automatic."""
    blocks = [v for v in verdicts if v.status == "BLOCK"]
    if not blocks:
        return "PROMOTE"
    if all(v.code == "INSUFFICIENT_EVIDENCE" for v in blocks):
        return "INSUFFICIENT_EVIDENCE"
    return "BLOCK"


def _invalid_baseline_entry(base) -> str | None:
    """Why a baseline entry can't be trusted, or None. A NaN mean compares
    False against everything and an infinite band swallows any regression,
    so either would quietly turn the regression check off."""
    if not isinstance(base, dict):
        return f"entry is {type(base).__name__}, not an object"
    for key in ("mean", "band_2sigma", "median", "band_mad"):
        if key not in base:
            if key == "mean":
                return "no mean"
            continue
        v = base[key]
        if not is_num(v) or not math.isfinite(v):
            return f"{key}={v!r} is not a finite number"
        if key.startswith("band") and v < 0:
            return f"{key}={v!r} is negative"
    if "n" in base and whole(base["n"]) is None:
        return f"n={base['n']!r} is not a whole number >= 1"
    return None


def decide(registry: list[dict], candidate_scores: dict, baseline: dict | None, *,
           judge_calibration: dict | None = None, paired_items: bool = False):
    """(PROMOTE|BLOCK, [Verdict]). `judge_calibration`: {metric: [{id, human,
    judge}]} for llm_judge rows (see paired.py). `paired_items`: the caller
    also runs paired.decide_paired on per-item results."""
    verdicts = []
    base_metrics = None
    n_runs = None
    if baseline is not None:
        bm = baseline.get("metrics") if isinstance(baseline, dict) else None
        if not isinstance(bm, dict):
            # A baseline that exists but has no metrics object can't be judged
            # against; ignoring it would silently drop regression detection.
            return "BLOCK", [Verdict(s["name"], s.get("blocking", "soft"),
                                     float("nan"), None, float(s["threshold"]),
                                     0.0, "BLOCK",
                                     "malformed baseline (no metrics object) — "
                                     "regenerate it, fail closed", "INVALID_BASELINE")
                             for s in registry]
        base_metrics = bm
        n_runs = baseline.get("n_runs")
    for spec in registry:
        name = spec["name"]
        tier = spec.get("blocking", "soft")
        thr = float(spec["threshold"])
        if (base_metrics is not None and name not in base_metrics
                and tier != "monitor_only"):
            verdicts.append(Verdict(name, tier, float("nan"), None, thr, 0.0,
                                    "BLOCK" if tier == "hard" else "WARN",
                                    "metric missing from baseline — regenerate "
                                    "the baseline, fail closed", "INVALID_BASELINE"))
            continue
        if name not in candidate_scores:
            verdicts.append(Verdict(name, tier, float("nan"), None, thr, 0.0, "BLOCK",
                                    "metric missing from candidate run",
                                    "MISSING_METRIC"))
            continue
        base = base_metrics.get(name) if base_metrics is not None else None
        if (base_metrics is not None and name in base_metrics
                and not isinstance(base, dict) and tier != "monitor_only"):
            # A `null` entry used to read as "no baseline" and switch the row to
            # threshold-only gating (round-4 review BLOCKER-1).
            verdicts.append(Verdict(name, tier, float("nan"), None, thr, 0.0,
                                    "BLOCK" if tier == "hard" else "WARN",
                                    f"invalid baseline (entry is {type(base).__name__}, "
                                    "not an object) — regenerate it, fail closed",
                                    "INVALID_BASELINE"))
            continue
        raw_value = candidate_scores[name]
        bad_num = isinstance(raw_value, bool) or not isinstance(raw_value, numbers.Real)
        if not bad_num:
            try:
                value = float(raw_value)
            except OverflowError:
                bad_num = True
        if bad_num:
            # IE-07: a non-numeric score (str "0.99", null, bool, list, an int
            # too large for a float…) is not a measurement — fail closed.
            verdicts.append(Verdict(name, tier, float("nan"), None, thr, 0.0, "BLOCK",
                                    f"non-numeric score ({raw_value!r:.60}) — fail closed",
                                    "INVALID_MEASUREMENT"))
            continue
        if needs_judge_check(spec) and math.isfinite(value):
            import paired  # local: paired imports this module
            jv = paired.judge_validity_verdict(spec, judge_calibration or {}, value)
            if jv is not None:
                verdicts.append(jv)
                continue
        item_n = base_item_n = None
        if spec.get("item_uncertainty") == "binomial" and tier != "monitor_only":
            key = f"{name}__n"
            if key in candidate_scores:
                item_n = whole(candidate_scores[key])
                if item_n is None:
                    verdicts.append(Verdict(
                        name, tier, value, None, thr, 0.0, "BLOCK",
                        f"{key}={candidate_scores[key]!r:.60} is not a whole number "
                        ">= 1 — fail closed", "INVALID_MEASUREMENT"))
                    continue
            if base_metrics is not None and key in base_metrics:
                entry = base_metrics[key]
                base_item_n = whole(entry.get("mean")) if isinstance(entry, dict) else None
                bad_spread = isinstance(entry, dict) and entry.get("sigma", 0) not in (0, 0.0)
                if base_item_n is None or bad_spread:
                    verdicts.append(Verdict(
                        name, tier, value, None, thr, 0.0,
                        "BLOCK" if tier == "hard" else "WARN",
                        f"baseline {key} is not one whole number >= 1 — the item "
                        "count varied across baseline runs or is corrupt, "
                        "regenerate it, fail closed", "INVALID_BASELINE"))
                    continue
        verdicts.append(judge_metric(spec, value, base, n_runs=n_runs,
                                     item_n=item_n, base_item_n=base_item_n,
                                     paired_items=paired_items))
    decision = "BLOCK" if any(v.status == "BLOCK" for v in verdicts) else "PROMOTE"
    return decision, verdicts
