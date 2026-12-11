"""Gate logic: compare candidate vs baseline under the registry -> PROMOTE/BLOCK.

Pure functions so the tests can verify every branch. Rules:
  - NaN / non-finite / non-numeric score                 -> BLOCK, always (IE-07)
  - monitor_only                                         -> report only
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
  uncert. SE = sqrt(var_run + var_item), where
            var_run  = (band/2)^2 * (1 + 1/n_runs)  — band is the baseline's
                       2-sigma-equivalent band (band_2sigma, or band_mad for
                       `band_method: mad`); the candidate is one run and the
                       baseline centre is a mean of n_runs runs (n_runs
                       missing or invalid -> 1, the conservative choice).
            var_item = Agresti-Caffo variance of a difference of two
                       proportions, only on rows with `item_uncertainty:
                       binomial`; needs `<metric>__n` (items scored) in the
                       candidate, and the baseline's `<metric>__n` if present
                       must match. Unpaired, so conservative for a paired
                       design; never zero at p = 0 or 1.
  gain    candidate - baseline (higher_better) or baseline - candidate.
  L       gain - z * SE, z = 1.6449 (one-sided 95%).

  gain < -delta                        -> REGRESSION            (BLOCK/WARN)
  L    < -delta                        -> INSUFFICIENT_EVIDENCE (BLOCK/WARN)
  otherwise                            -> PASS (non-inferior)

Comparisons at the margin use a relative tolerance of 1e-9, so a drop exactly
equal to the margin is tolerated deterministically (the 1.x behaviour depended
on float rounding: 0.85 - 0.90 BLOCKed, 0.90 - 0.95 PASSed).

Without an explicit ni_margin the new rule is never looser than 1.x (margin =
noise_band <= old band; uncertainty only subtracts). With measured noise and a
zero margin nothing can be certified: set ni_margin, add items, or add runs.
Rows that set ni_margin explicitly with no baseline are INSUFFICIENT_EVIDENCE;
rows without it keep 1.x threshold-only gating on the first (baseline-less)
run.

For a paired, item-level analysis (cluster bootstrap, critical-failure and
judge-validity checks) see paired.py.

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

# One-sided 95% normal quantile (alpha = 0.05).
NI_ALPHA = 0.05
NI_Z = 1.6448536269514722
ITEM_UNCERTAINTY_METHODS = frozenset({"binomial"})
# Machine-readable verdict codes (NI-W07). `status` stays PASS/WARN/BLOCK.
CODES = frozenset({"OK", "MONITOR_ONLY", "THRESHOLD_BREACH", "REGRESSION",
                   "INSUFFICIENT_EVIDENCE", "INVALID_MEASUREMENT",
                   "INVALID_BASELINE", "MISSING_METRIC", "CRITICAL_FAILURE",
                   "JUDGE_INVALID"})
_REL_TOL = 1e-9


@dataclass
class Verdict:
    metric: str
    blocking: str
    candidate: float
    baseline_mean: float | None
    threshold: float
    band: float           # measured run-noise band (2-sigma equivalent)
    status: str           # PASS | WARN | BLOCK
    reason: str
    code: str = ""        # one of CODES
    margin: float | None = None       # tolerated drop (ni_margin or noise_band)
    lower_bound: float | None = None  # one-sided 95% lower bound on the gain


def _tier_status(blocking: str) -> str:
    return "BLOCK" if blocking == "hard" else "WARN"


def _real(x) -> bool:
    return isinstance(x, numbers.Real) and not isinstance(x, bool)


def _runs(n_runs) -> int:
    """Baseline run count; anything unusable is treated as 1 (conservative)."""
    if isinstance(n_runs, bool) or not isinstance(n_runs, numbers.Integral):
        if _real(n_runs) and math.isfinite(n_runs) and float(n_runs).is_integer():
            n_runs = int(n_runs)
        else:
            return 1
    return int(n_runs) if n_runs >= 1 else 1


def ac_variance(p_cand: float, n_cand: int, p_base: float, n_base: int) -> float:
    """Agresti-Caffo variance of p_cand - p_base: add one success and one
    failure to each arm. Positive for every p in [0, 1]."""
    pc = (p_cand * n_cand + 1.0) / (n_cand + 2.0)
    pb = (p_base * n_base + 1.0) / (n_base + 2.0)
    return pc * (1 - pc) / (n_cand + 2.0) + pb * (1 - pb) / (n_base + 2.0)


def _margin(spec: dict) -> tuple[float | None, str | None]:
    raw = spec["ni_margin"] if "ni_margin" in spec else spec.get("noise_band", 0.0)
    key = "ni_margin" if "ni_margin" in spec else "noise_band"
    if not _real(raw) or not math.isfinite(raw) or raw < 0:
        return None, f"{key}={raw!r} is not a finite number >= 0"
    return float(raw), None


def judge_metric(spec: dict, candidate: float, base: dict | None, *,
                 n_runs=None, item_n=None, base_item_n=None) -> Verdict:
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

    margin, bad_margin = _margin(spec)
    if bad_margin:
        # A registry that bypassed lint must not turn the comparison off.
        return V("BLOCK", f"invalid registry row ({bad_margin}) — fail closed",
                 "INVALID_MEASUREMENT")

    bad = _invalid_baseline_entry(base) if base is not None else None
    if bad:
        return V(_tier_status(blocking),
                 f"invalid baseline ({bad}) — regenerate it, fail closed",
                 "INVALID_BASELINE")
    base_mean = None
    if base is not None:
        method = spec.get("band_method", "sigma")
        if method == "mad" and "median" in base and "band_mad" in base:
            # F-E2 robust path: centre on the median, band from MAD.
            base_mean = float(base["median"])
            band = float(base["band_mad"])
        else:
            # sigma, or a pre-band_mad baseline: fall back to the sigma pair.
            base_mean = float(base["mean"])
            band = float(base.get("band_2sigma", 0.0))

    higher = direction == "higher_better"
    if candidate < threshold if higher else candidate > threshold:
        return V(_tier_status(blocking),
                 f"threshold breach: {candidate:.4f} vs {threshold} ({direction})",
                 "THRESHOLD_BREACH", base_mean, margin)

    if base_mean is None:
        if "ni_margin" in spec:
            return V(_tier_status(blocking),
                     "INSUFFICIENT_EVIDENCE: ni_margin is set but there is no "
                     "baseline to show non-inferiority against — fail closed",
                     "INSUFFICIENT_EVIDENCE", None, margin)
        return V("PASS", "ok", "OK", None, margin)

    var_item = 0.0
    if spec.get("item_uncertainty") == "binomial":
        if item_n is None:
            return V(_tier_status(blocking),
                     f"INSUFFICIENT_EVIDENCE: {name}__n (items scored) missing — "
                     "item_uncertainty: binomial needs it, fail closed",
                     "INSUFFICIENT_EVIDENCE", base_mean, margin)
        if not 0.0 <= candidate <= 1.0 or not 0.0 <= base_mean <= 1.0:
            return V("BLOCK", f"binomial item_uncertainty needs rates in [0, 1]; "
                     f"got candidate {candidate}, baseline {base_mean} — fail closed",
                     "INVALID_MEASUREMENT", base_mean, margin)
        x = candidate * item_n
        if abs(x - round(x)) > 1e-6 * max(1.0, item_n):
            return V("BLOCK", f"{name}={candidate} is not k/{item_n} for any whole k "
                     "— not a single-run pass rate over that many items, fail closed",
                     "INVALID_MEASUREMENT", base_mean, margin)
        if base_item_n is not None and base_item_n != item_n:
            return V(_tier_status(blocking),
                     f"candidate scored {item_n} items but the baseline scored "
                     f"{base_item_n} — not the same item set, regenerate the "
                     "baseline, fail closed", "INVALID_BASELINE", base_mean, margin)
        nb = base_item_n if base_item_n is not None else item_n
        var_item = ac_variance(candidate, item_n, base_mean, nb)

    var_run = (band / 2.0) ** 2 * (1.0 + 1.0 / _runs(n_runs))
    se = math.sqrt(var_run + var_item)
    gain = (candidate - base_mean) if higher else (base_mean - candidate)
    lb = gain - NI_Z * se
    tol = _REL_TOL * max(1.0, abs(candidate), abs(base_mean))
    if gain < -margin - tol:
        return V(_tier_status(blocking),
                 f"regression beyond margin: {candidate:.4f} vs baseline "
                 f"{base_mean:.4f}, change {gain:+.4f} < -{margin:.4f}",
                 "REGRESSION", base_mean, margin, lb)
    if lb < -margin - tol:
        return V(_tier_status(blocking),
                 f"INSUFFICIENT_EVIDENCE: change {gain:+.4f}, one-sided 95% lower "
                 f"bound {lb:+.4f} < -{margin:.4f} (se {se:.4f}); cannot rule out a "
                 f"drop larger than the margin", "INSUFFICIENT_EVIDENCE",
                 base_mean, margin, lb)
    return V("PASS", f"non-inferior: lower bound {lb:+.4f} >= -{margin:.4f}",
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


def _is_num(x) -> bool:
    return isinstance(x, numbers.Real) and not isinstance(x, bool)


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
        if not _is_num(v) or not math.isfinite(v):
            return f"{key}={v!r} is not a finite number"
        if key.startswith("band") and v < 0:
            return f"{key}={v!r} is negative"
    return None


def _whole(x) -> int | None:
    """A whole number >= 1, or None. Rejects bool, str, NaN, 2.5, 0."""
    if not _is_num(x) or not math.isfinite(x) or not float(x).is_integer() or x < 1:
        return None
    return int(x)


def decide(registry: list[dict], candidate_scores: dict, baseline: dict | None):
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
        raw_value = candidate_scores[name]
        if isinstance(raw_value, bool) or not isinstance(raw_value, numbers.Real):
            # IE-07: a non-numeric score (str "0.99", null, bool, list…) is not
            # a measurement, even when it would coerce cleanly — fail closed.
            verdicts.append(Verdict(name, tier, float("nan"), None, thr, 0.0, "BLOCK",
                                    f"non-numeric score ({raw_value!r}) — fail closed",
                                    "INVALID_MEASUREMENT"))
            continue
        item_n = base_item_n = None
        if spec.get("item_uncertainty") == "binomial" and tier != "monitor_only":
            key = f"{name}__n"
            if key in candidate_scores:
                item_n = _whole(candidate_scores[key])
                if item_n is None:
                    verdicts.append(Verdict(
                        name, tier, float(raw_value), None, thr, 0.0, "BLOCK",
                        f"{key}={candidate_scores[key]!r} is not a whole number "
                        ">= 1 — fail closed", "INVALID_MEASUREMENT"))
                    continue
            if base_metrics is not None and isinstance(base_metrics.get(key), dict):
                base_item_n = _whole(base_metrics[key].get("mean"))
                if base_item_n is None:
                    verdicts.append(Verdict(
                        name, tier, float(raw_value), None, thr, 0.0,
                        "BLOCK" if tier == "hard" else "WARN",
                        f"baseline {key} is not a whole number >= 1 — the item "
                        "count varied across baseline runs or is corrupt, "
                        "regenerate it, fail closed", "INVALID_BASELINE"))
                    continue
        verdicts.append(judge_metric(spec, float(raw_value), base, n_runs=n_runs,
                                     item_n=item_n, base_item_n=base_item_n))
    decision = "BLOCK" if any(v.status == "BLOCK" for v in verdicts) else "PROMOTE"
    return decision, verdicts
