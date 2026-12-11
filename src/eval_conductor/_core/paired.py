"""Paired, item-level release decision (2.0.0, EVAL-NC-001).

The aggregate gate (compare.py) sees one number per metric. When per-item
results exist, this module judges the release on the items themselves, which
is the statistically appropriate design: the same items are scored by the
baseline and the candidate, so the comparison is PAIRED and item-sampling
uncertainty is measured, not assumed.

Used by `promote.py --items <file>` (the `/eval-gate` CLI, the action and the
MCP server all run promote.py) and `explain.py --items <file>`.

Items file (JSON):
  {"items": [{"id": "q1", "cluster": "doc-7",              # cluster optional
              "baseline":  {"acc": 1, "harm": 0},
              "candidate": {"acc": 0, "harm": 0}}, ...],
   "judge_calibration": {"acc": [{"id": "c1", "human": "pass",
                                  "judge": "pass"}, ...]}}  # llm_judge rows

Per registry row (rows come from the reviewed, sealable registry):

  quality rows   Paired non-inferiority. Per item gain d_i = cand_i - base_i
                 (sign flipped for lower_better). Items sharing a `cluster`
                 (same conversation, document, customer) are resampled
                 together. L = one-sided 95% lower bound on the mean gain from
                 a cluster bootstrap (percentile, widened by sqrt(k/(k-1)) to
                 undo the bootstrap's small-sample variance shrinkage).
                   mean gain < -margin               -> REGRESSION
                   L < -margin                       -> INSUFFICIENT_EVIDENCE
                   fewer than 30 clusters            -> INSUFFICIENT_EVIDENCE
                   otherwise                         -> PASS
                 margin = ni_margin, else noise_band (same as compare.py).
                 Every row must pass on its own (intersection-union test), so
                 no multiplicity correction is needed for a PROMOTE.

  critical rows  `critical: true`, values are 1 (critical failure) or 0, on
                 the tagged items only; threshold = r_max.
                   any item the baseline passed that the candidate fails
                                                     -> CRITICAL_FAILURE
                   observed rate > r_max             -> THRESHOLD_BREACH
                   Clopper-Pearson one-sided 95% upper bound > r_max
                                                     -> INSUFFICIENT_EVIDENCE
                 (with 0 failures the bound is about 3/n: r_max = 1% needs
                 about 300 critical items.)

  llm_judge rows Before the metric is judged, its judge must be calibrated:
                 >= 50 human-labelled items in judge_calibration[<metric>],
                 Cohen's kappa one-sided 95% bootstrap lower bound >=
                 judge_kappa_min (default 0.60). Too few items, or a single
                 class -> INSUFFICIENT_EVIDENCE; lower bound below the bar ->
                 JUDGE_INVALID. Nominal (unweighted) kappa: for ordinal labels
                 this is conservative.

Tiers as in compare.py: hard -> BLOCK, soft -> WARN, monitor_only -> report.
Any malformed input (duplicate ids, a metric present in one arm only, a
non-finite score, a critical value not 0/1) is INVALID_MEASUREMENT (BLOCK) or
a ValueError (exit 2): never a silent pass.

The bootstrap is deterministic (fixed seed and resample count, recorded in the
verdict reason), so the same inputs always give the same decision.

Not covered (see CHANGELOG 2.0.0, Known limits): judge disagreement routing
(double scoring), judge miss rate on human-labelled critical failures,
weighted kappa, and proof that the items represent production traffic.
"""
from __future__ import annotations

import math
import numbers
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from compare import (NI_ALPHA, Verdict, _margin, _REL_TOL,  # noqa: E402
                     decision_code)

MIN_CLUSTERS = 30
N_BOOT = 10_000
SEED = 20261211
JUDGE_MIN_ITEMS = 50
JUDGE_KAPPA_MIN_DEFAULT = 0.60


def _real(x) -> bool:
    return (isinstance(x, numbers.Real) and not isinstance(x, bool)
            and math.isfinite(x))


def _tier(blocking: str) -> str:
    return "BLOCK" if blocking == "hard" else "WARN"


# ------------------------------------------------------------- statistics --
def _lower_index(n_boot: int, alpha: float) -> int:
    return max(0, math.floor(alpha * (n_boot + 1)) - 1)


def cluster_bootstrap_lower(clusters: list[tuple[float, int]], *,
                            alpha: float = NI_ALPHA, n_boot: int = N_BOOT,
                            seed: int = SEED) -> float:
    """One-sided (1-alpha) lower bound on sum(d)/count(d), resampling whole
    clusters. `clusters` is [(sum of item gains, item count), ...]."""
    k = len(clusters)
    if k < 2:
        raise ValueError("need at least 2 clusters")
    total = sum(s for s, _ in clusters) / sum(c for _, c in clusters)
    rng = random.Random(seed)
    idx = range(k)
    stats = []
    for _ in range(n_boot):
        pick = rng.choices(idx, k=k)
        s = c = 0.0
        for i in pick:
            s += clusters[i][0]
            c += clusters[i][1]
        stats.append(s / c)
    stats.sort()
    q = stats[_lower_index(n_boot, alpha)]
    # The bootstrap variance of a mean is (k-1)/k of the unbiased one, so the
    # percentile bound is too tight at small k; widen it back.
    return total - (total - q) * math.sqrt(k / (k - 1))


def _log_binom_pmf(x: int, n: int, p: float) -> float:
    return (math.lgamma(n + 1) - math.lgamma(x + 1) - math.lgamma(n - x + 1)
            + x * math.log(p) + (n - x) * math.log1p(-p))


def _binom_cdf(x: int, n: int, p: float) -> float:
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 1.0 if x >= n else 0.0
    return min(1.0, sum(math.exp(_log_binom_pmf(i, n, p)) for i in range(x + 1)))


def clopper_pearson_upper(x: int, n: int, alpha: float = NI_ALPHA) -> float:
    """Exact one-sided (1-alpha) upper bound on a binomial rate: the p at
    which P(X <= x) = alpha."""
    if not 0 <= x <= n or n < 1:
        raise ValueError(f"need 0 <= x <= n, n >= 1; got x={x}, n={n}")
    if x == n:
        return 1.0
    lo, hi = x / n, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if _binom_cdf(x, n, mid) > alpha:
            lo = mid
        else:
            hi = mid
    return hi


def cohen_kappa(pairs: list[tuple[object, object]]) -> float | None:
    """Unweighted Cohen's kappa of (human, judge) pairs. None when undefined
    (every label in one class, so chance agreement is 1)."""
    n = len(pairs)
    if n == 0:
        return None
    po = sum(1 for h, j in pairs if h == j) / n
    cats = {h for h, _ in pairs} | {j for _, j in pairs}
    pe = sum((sum(1 for h, _ in pairs if h == c) / n)
             * (sum(1 for _, j in pairs if j == c) / n) for c in cats)
    if pe >= 1.0 - 1e-12:
        return None
    return (po - pe) / (1.0 - pe)


def kappa_bootstrap_lower(pairs, *, alpha: float = NI_ALPHA, n_boot: int = N_BOOT,
                          seed: int = SEED) -> float:
    """One-sided (1-alpha) percentile lower bound on kappa. A resample where
    kappa is undefined counts as 0 (no evidence of agreement): conservative."""
    rng = random.Random(seed)
    n = len(pairs)
    stats = []
    for _ in range(n_boot):
        k = cohen_kappa(rng.choices(pairs, k=n))
        stats.append(0.0 if k is None else k)
    stats.sort()
    return stats[_lower_index(n_boot, alpha)]


# ------------------------------------------------------------------ input --
def load_items(doc: object) -> tuple[list[dict], dict]:
    """Validate the items document. Structural problems raise ValueError
    (bad input -> exit 2); per-metric problems are judged per row later."""
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        raise ValueError('items file must be {"items": [...]} (see paired.py)')
    items = doc["items"]
    if not items:
        raise ValueError("items file has no items")
    seen = set()
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            raise ValueError(f"item {i} is not an object")
        iid = it.get("id")
        if not isinstance(iid, str) or not iid:
            raise ValueError(f"item {i}: id must be a non-empty string")
        if iid in seen:
            raise ValueError(f"duplicate item id {iid!r}: pairing is ambiguous")
        seen.add(iid)
        for arm in ("baseline", "candidate"):
            if not isinstance(it.get(arm), dict):
                raise ValueError(f"item {iid!r}: {arm} must be an object of scores")
        if "cluster" in it and not isinstance(it["cluster"], str):
            raise ValueError(f"item {iid!r}: cluster must be a string")
    cal = doc.get("judge_calibration", {})
    if not isinstance(cal, dict):
        raise ValueError("judge_calibration must be an object keyed by metric")
    return items, cal


# ---------------------------------------------------------------- judging --
def _pairs_for(items, name):
    """[(item, base, cand)] for items scored on `name`, or an error string."""
    out = []
    for it in items:
        b, c = it["baseline"].get(name), it["candidate"].get(name)
        has_b, has_c = name in it["baseline"], name in it["candidate"]
        if not has_b and not has_c:
            continue
        if has_b != has_c:
            arm = "candidate" if has_b else "baseline"
            return None, f"item {it['id']!r} has no {name} in the {arm} — unpaired"
        if not _real(b) or not _real(c):
            return None, (f"item {it['id']!r}: {name} is not a finite number "
                          f"(baseline {b!r}, candidate {c!r})")
        out.append((it, float(b), float(c)))
    return out, None


def _judge_check(spec: dict, cal: dict, n_boot: int, seed: int):
    """None when the judge is valid (or the row is not llm_judge), else
    (code, reason)."""
    if spec.get("method") != "llm_judge":
        return None, ""
    name = spec["name"]
    kmin = spec.get("judge_kappa_min", JUDGE_KAPPA_MIN_DEFAULT)
    rows = cal.get(name)
    if not isinstance(rows, list):
        return ("INSUFFICIENT_EVIDENCE",
                f"INSUFFICIENT_EVIDENCE: llm_judge row with no judge_calibration "
                f"for {name} — a judge must be calibrated against human labels "
                f"before it can gate"), ""
    pairs, ids = [], set()
    for r in rows:
        if (not isinstance(r, dict) or not isinstance(r.get("id"), str)
                or "human" not in r or "judge" not in r):
            return ("INVALID_MEASUREMENT", f"malformed judge_calibration row for "
                    f"{name}: {r!r} — fail closed"), ""
        if r["id"] in ids:
            return ("INVALID_MEASUREMENT", f"duplicate judge_calibration id "
                    f"{r['id']!r} for {name} — fail closed"), ""
        h, j = r["human"], r["judge"]
        if not all(isinstance(x, (str, int, bool)) for x in (h, j)):
            return ("INVALID_MEASUREMENT", f"judge_calibration labels must be "
                    f"strings, integers or booleans: {r!r}"), ""
        ids.add(r["id"])
        pairs.append((h, j))
    if len(pairs) < JUDGE_MIN_ITEMS:
        return ("INSUFFICIENT_EVIDENCE",
                f"INSUFFICIENT_EVIDENCE: judge calibration for {name} has "
                f"{len(pairs)} human-labelled items, needs >= {JUDGE_MIN_ITEMS}"), ""
    k = cohen_kappa(pairs)
    if k is None:
        return ("INSUFFICIENT_EVIDENCE",
                f"INSUFFICIENT_EVIDENCE: judge calibration for {name} has a single "
                f"label class; kappa is undefined — include failures"), ""
    lo = kappa_bootstrap_lower(pairs, n_boot=n_boot, seed=seed)
    if lo < kmin:
        return ("JUDGE_INVALID",
                f"judge not valid for {name}: kappa {k:.3f}, one-sided 95% lower "
                f"bound {lo:.3f} < {kmin} on {len(pairs)} items — demote the row "
                f"(reviewed registry change) or improve the judge"), ""
    return None, f"; judge kappa {k:.3f} (lower {lo:.3f} >= {kmin}, n={len(pairs)})"


def judge_paired(spec: dict, items: list[dict], cal: dict, *,
                 n_boot: int = N_BOOT, seed: int = SEED) -> Verdict:
    name, direction = spec["name"], spec["direction"]
    blocking = spec.get("blocking", "soft")
    threshold = float(spec["threshold"])
    higher = direction == "higher_better"
    nan = float("nan")

    def V(status, reason, code, cand=nan, base=None, margin=None, lb=None):
        return Verdict(name, blocking, cand, base, threshold, 0.0, status, reason,
                       code, margin, lb)

    pairs, err = _pairs_for(items, name)
    if err:
        return V("BLOCK", f"{err} — fail closed", "INVALID_MEASUREMENT")
    if not pairs:
        return V("BLOCK", "metric missing from every item", "MISSING_METRIC")
    n = len(pairs)
    cand_mean = sum(c for _, _, c in pairs) / n
    base_mean = sum(b for _, b, _ in pairs) / n
    if blocking == "monitor_only":
        return V("PASS", "monitor_only", "MONITOR_ONLY", cand_mean, base_mean)

    margin, bad = _margin(spec)
    if bad:
        return V("BLOCK", f"invalid registry row ({bad}) — fail closed",
                 "INVALID_MEASUREMENT", cand_mean, base_mean)

    jcode, jnote = _judge_check(spec, cal, n_boot, seed)
    if jcode:
        code, reason = jcode
        status = "BLOCK" if code == "INVALID_MEASUREMENT" else _tier(blocking)
        return V(status, reason, code, cand_mean, base_mean, margin)

    if spec.get("critical") is True:
        return _critical(spec, pairs, V, cand_mean, base_mean, margin)

    if cand_mean < threshold if higher else cand_mean > threshold:
        return V(_tier(blocking), f"threshold breach: {cand_mean:.4f} vs {threshold} "
                 f"({direction}, mean of {n} items)", "THRESHOLD_BREACH",
                 cand_mean, base_mean, margin)

    by_cluster: dict[str, list[float]] = {}
    for it, b, c in pairs:
        by_cluster.setdefault(it.get("cluster", "item:" + it["id"]), []).append(
            (c - b) if higher else (b - c))
    clusters = [(sum(v), len(v)) for v in by_cluster.values()]
    gain = sum(s for s, _ in clusters) / n
    tol = _REL_TOL * max(1.0, abs(cand_mean), abs(base_mean))
    if gain < -margin - tol:
        return V(_tier(blocking), f"regression beyond margin: paired mean change "
                 f"{gain:+.4f} < -{margin:.4f} over {n} items", "REGRESSION",
                 cand_mean, base_mean, margin)
    k = len(clusters)
    if k < MIN_CLUSTERS:
        return V(_tier(blocking), f"INSUFFICIENT_EVIDENCE: {k} independent "
                 f"clusters (< {MIN_CLUSTERS}); the bootstrap bound is not "
                 f"reliable — add items", "INSUFFICIENT_EVIDENCE",
                 cand_mean, base_mean, margin)
    lb = cluster_bootstrap_lower(clusters, n_boot=n_boot, seed=seed)
    meta = f"{n} items, {k} clusters, bootstrap {n_boot} seed {seed}"
    if lb < -margin - tol:
        return V(_tier(blocking), f"INSUFFICIENT_EVIDENCE: paired change {gain:+.4f}, "
                 f"one-sided 95% lower bound {lb:+.4f} < -{margin:.4f} ({meta}); "
                 f"cannot rule out a drop larger than the margin{jnote}",
                 "INSUFFICIENT_EVIDENCE", cand_mean, base_mean, margin, lb)
    return V("PASS", f"non-inferior (paired): lower bound {lb:+.4f} >= -{margin:.4f} "
             f"({meta}){jnote}", "OK", cand_mean, base_mean, margin, lb)


def _critical(spec, pairs, V, cand_mean, base_mean, margin) -> Verdict:
    blocking = spec.get("blocking", "soft")
    r_max = float(spec["threshold"])
    for it, b, c in pairs:
        if b not in (0.0, 1.0) or c not in (0.0, 1.0):
            return V("BLOCK", f"critical row values must be 0 or 1; item "
                     f"{it['id']!r} has baseline {b}, candidate {c} — fail closed",
                     "INVALID_MEASUREMENT", cand_mean, base_mean)
    new = [it["id"] for it, b, c in pairs if b == 0.0 and c == 1.0]
    n = len(pairs)
    x = int(sum(c for _, _, c in pairs))
    if new:
        shown = ", ".join(repr(i) for i in new[:5]) + (" …" if len(new) > 5 else "")
        return V(_tier(blocking), f"{len(new)} new critical failure(s) on items the "
                 f"baseline passed: {shown}", "CRITICAL_FAILURE", cand_mean, base_mean)
    if x / n > r_max:
        return V(_tier(blocking), f"threshold breach: critical failure rate "
                 f"{x}/{n} = {x / n:.4f} > {r_max}", "THRESHOLD_BREACH",
                 cand_mean, base_mean)
    up = clopper_pearson_upper(x, n)
    if up > r_max:
        need = (math.ceil(math.log(NI_ALPHA) / math.log1p(-r_max))
                if 0 < r_max < 1 else None)
        hint = f"; with 0 failures that needs >= {need} critical items" if need else ""
        return V(_tier(blocking), f"INSUFFICIENT_EVIDENCE: {x}/{n} critical failures, "
                 f"one-sided 95% upper bound {up:.4f} > r_max {r_max}{hint}",
                 "INSUFFICIENT_EVIDENCE", cand_mean, base_mean)
    return V("PASS", f"critical: {x}/{n} failures, upper bound {up:.4f} <= {r_max}, "
             "no new critical failures", "OK", cand_mean, base_mean)


def decide_paired(registry: list[dict], doc: object, *, n_boot: int = N_BOOT,
                  seed: int = SEED):
    """Same contract as compare.decide: (PROMOTE|BLOCK, [Verdict])."""
    items, cal = load_items(doc)
    verdicts = [judge_paired(spec, items, cal, n_boot=n_boot, seed=seed)
                for spec in registry]
    decision = "BLOCK" if any(v.status == "BLOCK" for v in verdicts) else "PROMOTE"
    return decision, verdicts


__all__ = ["decide_paired", "judge_paired", "cluster_bootstrap_lower",
           "clopper_pearson_upper", "cohen_kappa", "kappa_bootstrap_lower",
           "load_items", "decision_code", "MIN_CLUSTERS", "N_BOOT", "SEED"]
