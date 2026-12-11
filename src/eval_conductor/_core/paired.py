"""Paired, item-level release checks (2.0.0, EVAL-NC-001).

The aggregate gate (compare.py) sees one number per metric. When per-item
results exist, this module ALSO judges the release on the items themselves:
the same items are scored by the baseline and the candidate, so the comparison
is PAIRED and item-sampling uncertainty is measured, not assumed.

`promote.py --items <file>` runs the aggregate rule AND these checks and
PROMOTEs only if both do: an items file can add BLOCKs, never remove one.
`explain.py --items` explains the same combined decision.

Items file (JSON):
  {"manifest": {...},                          # must equal the candidate's
   "items": [{"id": "q1", "cluster": "doc-7",  # cluster optional
              "baseline":  {"acc": 1, "harm": 0},
              "candidate": {"acc": 0, "harm": 0}}, ...],
   "judge_calibration": {"acc": [{"id": "c1", "human": "pass",
                                  "judge": "pass"}, ...]}}  # llm_judge rows

Per registry row whose metric appears in the items:

  quality rows   Paired non-inferiority on per-item gains d_i = cand_i -
                 base_i (sign flipped for lower_better). Every item must carry
                 the metric in both arms.
                 0/1 metrics: exact, distribution-free bound from the
                   discordant counts g (gains) and l (losses):
                   L = CP_lower(g, n, a/2) - CP_upper(l, n, a/2)  (Bonferroni
                   over the two Clopper-Pearson bounds; conservative).
                 other metrics: the lower of a percentile cluster bootstrap
                   (resampling whole clusters, widened by sqrt(k/(k-1))) and
                   a cluster-robust Student-t bound (t at k-1 df); a
                   degenerate (zero-variance) sample is INSUFFICIENT_EVIDENCE.
                 0/1 metrics with real clusters: the lower of the cluster
                   bootstrap and the exact bound over clusters (a cluster with
                   any loss counts as lost, only an all-gained cluster as
                   gained; valid for the cluster-averaged change, which equals
                   the item mean when clusters are the same size).
                   mean gain < -margin               -> REGRESSION
                   L < -margin                       -> INSUFFICIENT_EVIDENCE
                   fewer than 30 clusters            -> INSUFFICIENT_EVIDENCE
                   otherwise                         -> PASS
                 Each row is its own one-sided 5% test and every row must pass
                 (intersection-union), so a PROMOTE needs no multiplicity
                 correction.
  critical rows  `critical: true`, values 1 (critical failure) / 0 on the
                 tagged items only; threshold = r_max.
                   any item the baseline passed that the candidate fails
                                                     -> CRITICAL_FAILURE
                   observed rate > r_max             -> THRESHOLD_BREACH
                   Clopper-Pearson one-sided 95% upper bound > r_max
                                                     -> INSUFFICIENT_EVIDENCE
                 The zero-new-failures rule assumes deterministic replay (or
                 a per-item majority over repeats): with independent single
                 stochastic runs, spurious flips will BLOCK.
  llm_judge rows Validity first (also enforced by the aggregate gate): >= 50
                 human-labelled items in judge_calibration[<metric>], Cohen's
                 kappa one-sided 95% bootstrap lower bound >= judge_kappa_min
                 (default 0.60). Too few items or a single class ->
                 INSUFFICIENT_EVIDENCE; below the bar -> JUDGE_INVALID.

Every candidate arm mean must equal the candidate's reported score for that
metric (same run). Malformed input (duplicate ids, unpaired metric, non-finite
score, critical value not 0/1) is INVALID_MEASUREMENT or a ValueError (exit 2).
The bootstrap is deterministic (fixed seed and resample count, recorded in the
reason). Not covered: judge disagreement routing, judge miss rate on critical
items, weighted kappa, and whether the items represent production traffic.
"""
from __future__ import annotations

import functools
import math
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from compare import (NI_ALPHA, REL_TOL, Verdict, decision_code,  # noqa: E402
                     is_num, margin_of, needs_judge_check, t95, tier_status)

MIN_CLUSTERS = 30
N_BOOT = 10_000
SEED = 20261211
JUDGE_MIN_ITEMS = 50
JUDGE_KAPPA_MIN_DEFAULT = 0.60


def _finite(x) -> bool:
    try:
        return is_num(x) and math.isfinite(x)
    except OverflowError:
        return False


# ------------------------------------------------------------- statistics --
def _lower_index(n_boot: int, alpha: float) -> int:
    return max(0, math.floor(alpha * (n_boot + 1)) - 1)


def cluster_bootstrap_lower(clusters: list[tuple[float, int]], *,
                            alpha: float = NI_ALPHA, n_boot: int = N_BOOT,
                            seed: int = SEED) -> float | None:
    """One-sided (1-alpha) lower bound on sum(d)/count(d), resampling whole
    clusters. `clusters` is [(sum of item gains, item count), ...]. None when
    the bootstrap distribution is degenerate (all cluster means equal)."""
    k = len(clusters)
    if k < 2:
        raise ValueError("need at least 2 clusters")
    sums = [float(s) for s, _ in clusters]
    counts = [float(c) for _, c in clusters]
    means = [s / c for s, c in zip(sums, counts)]
    if max(means) - min(means) <= 1e-15:
        return None
    total = sum(sums) / sum(counts)
    rng = random.Random(seed)
    idx = range(k)
    sg, cg = sums.__getitem__, counts.__getitem__
    stats = []
    for _ in range(n_boot):
        pick = rng.choices(idx, k=k)
        stats.append(sum(map(sg, pick)) / sum(map(cg, pick)))
    stats.sort()
    q = stats[_lower_index(n_boot, alpha)]
    # The bootstrap variance of a mean is (k-1)/k of the unbiased one.
    return total - (total - q) * math.sqrt(k / (k - 1))


def cluster_t_lower(clusters: list[tuple[float, int]]) -> float:
    """One-sided 95% lower bound on sum(d)/count(d) from the cluster-robust
    (linearised ratio) standard error and Student t at k-1 df. Exact for
    normal gains; used alongside the bootstrap, whichever is lower."""
    k = len(clusters)
    total_n = sum(c for _, c in clusters)
    mean = sum(s for s, _ in clusters) / total_n
    resid = sum((s - mean * c) ** 2 for s, c in clusters)
    se = math.sqrt(resid * k / (k - 1)) / total_n
    return mean - t95(k - 1) * se


def _log_binom_pmf(x: int, n: int, p: float) -> float:
    return (math.lgamma(n + 1) - math.lgamma(x + 1) - math.lgamma(n - x + 1)
            + x * math.log(p) + (n - x) * math.log1p(-p))


def _binom_cdf(x: int, n: int, p: float) -> float:
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 1.0 if x >= n else 0.0
    return min(1.0, sum(math.exp(_log_binom_pmf(i, n, p)) for i in range(x + 1)))


@functools.lru_cache(maxsize=4096)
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


def clopper_pearson_lower(x: int, n: int, alpha: float = NI_ALPHA) -> float:
    """Exact one-sided (1-alpha) lower bound on a binomial rate."""
    return 0.0 if x == 0 else 1.0 - clopper_pearson_upper(n - x, n, alpha)


def exact_paired_binary_lower(gains: int, losses: int, n: int,
                              alpha: float = NI_ALPHA) -> float:
    """Conservative one-sided (1-alpha) lower bound on P(gain) - P(loss) for
    paired 0/1 outcomes: Bonferroni over two exact Clopper-Pearson bounds at
    alpha/2 each. Valid for any n; never degenerate."""
    return (clopper_pearson_lower(gains, n, alpha / 2)
            - clopper_pearson_upper(losses, n, alpha / 2))


def _label(x):
    # True == 1 in Python; keep labels of different types distinct.
    return (type(x).__name__, x)


def _kappa(pairs, n) -> float | None:
    po = sum(1 for h, j in pairs if h == j) / n
    hc, jc = {}, {}
    for h, j in pairs:
        hc[h] = hc.get(h, 0) + 1
        jc[j] = jc.get(j, 0) + 1
    pe = sum(hc.get(c, 0) * jc.get(c, 0) for c in set(hc) | set(jc)) / (n * n)
    if pe >= 1.0 - 1e-12:
        return None
    return (po - pe) / (1.0 - pe)


def cohen_kappa(pairs) -> float | None:
    """Unweighted Cohen's kappa of (human, judge) pairs. None when undefined
    (chance agreement is 1: a single class)."""
    if not pairs:
        return None
    return _kappa([(_label(h), _label(j)) for h, j in pairs], len(pairs))


def kappa_bootstrap_lower(pairs, *, alpha: float = NI_ALPHA, n_boot: int = N_BOOT,
                          seed: int = SEED) -> float:
    """One-sided (1-alpha) percentile lower bound on kappa. A resample where
    kappa is undefined counts as 0 (no evidence of agreement): conservative
    whenever the bar is above 0."""
    pairs = [(_label(h), _label(j)) for h, j in pairs]
    rng = random.Random(seed)
    n = len(pairs)
    stats = []
    for _ in range(n_boot):
        k = _kappa(rng.choices(pairs, k=n), n)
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


# ---------------------------------------------------------- judge validity --
def judge_check(spec: dict, cal: dict, *, n_boot: int = N_BOOT, seed: int = SEED):
    """(code, reason) when the row's judge is not shown valid, else (None, note)."""
    name = spec["name"]
    kmin = spec.get("judge_kappa_min", JUDGE_KAPPA_MIN_DEFAULT)
    rows = cal.get(name) if isinstance(cal, dict) else None
    if not isinstance(rows, list):
        return ("INSUFFICIENT_EVIDENCE",
                f"INSUFFICIENT_EVIDENCE: llm_judge row with no judge calibration "
                f"for {name} — a judge must be calibrated against human labels "
                f"(--judge-calibration or the items file) before it can gate")
    pairs, ids = [], set()
    for r in rows:
        if (not isinstance(r, dict) or not isinstance(r.get("id"), str)
                or "human" not in r or "judge" not in r):
            return ("INVALID_MEASUREMENT", f"malformed judge calibration row for "
                    f"{name}: {r!r:.80} — fail closed")
        if r["id"] in ids:
            return ("INVALID_MEASUREMENT", f"duplicate judge calibration id "
                    f"{r['id']!r} for {name} — fail closed")
        h, j = r["human"], r["judge"]
        if not all(isinstance(x, (str, int, bool)) for x in (h, j)):
            return ("INVALID_MEASUREMENT", f"judge calibration labels must be "
                    f"strings, integers or booleans: {r!r:.80}")
        ids.add(r["id"])
        pairs.append((h, j))
    if len(pairs) < JUDGE_MIN_ITEMS:
        return ("INSUFFICIENT_EVIDENCE",
                f"INSUFFICIENT_EVIDENCE: judge calibration for {name} has "
                f"{len(pairs)} human-labelled items, needs >= {JUDGE_MIN_ITEMS}")
    k = cohen_kappa(pairs)
    if k is None:
        return ("INSUFFICIENT_EVIDENCE",
                f"INSUFFICIENT_EVIDENCE: judge calibration for {name} has a single "
                f"label class; kappa is undefined — include failures")
    lo = kappa_bootstrap_lower(pairs, n_boot=n_boot, seed=seed)
    if lo < kmin:
        return ("JUDGE_INVALID",
                f"judge not valid for {name}: kappa {k:.3f}, one-sided 95% lower "
                f"bound {lo:.3f} < {kmin} on {len(pairs)} items — demote the row "
                f"(reviewed registry change) or improve the judge")
    return None, f"; judge kappa {k:.3f} (lower {lo:.3f} >= {kmin}, n={len(pairs)})"


def judge_validity_verdict(spec: dict, cal: dict, candidate: float, *,
                           n_boot: int = N_BOOT, seed: int = SEED) -> Verdict | None:
    """A blocking/warning Verdict when an llm_judge row's judge is not shown
    valid, else None. Used by the aggregate gate too."""
    code, reason = judge_check(spec, cal, n_boot=n_boot, seed=seed)
    if code is None:
        return None
    blocking = spec.get("blocking", "soft")
    status = "BLOCK" if code == "INVALID_MEASUREMENT" else tier_status(blocking)
    return Verdict(spec["name"], blocking, candidate, None, float(spec["threshold"]),
                   0.0, status, reason, code)


# ---------------------------------------------------------------- judging --
def _pairs_for(items, name, critical: bool):
    """[(item, base, cand)] for items scored on `name`, or an error string.
    Critical rows apply to tagged items only; any other row must be scored on
    every item (a skipped item is how hard cases get dropped)."""
    out = []
    for it in items:
        has_b, has_c = name in it["baseline"], name in it["candidate"]
        if not has_b and not has_c:
            if critical:
                continue
            return None, f"item {it['id']!r} has no {name} in either arm"
        if has_b != has_c:
            arm = "candidate" if has_b else "baseline"
            return None, f"item {it['id']!r} has no {name} in the {arm} — unpaired"
        b, c = it["baseline"][name], it["candidate"][name]
        if not _finite(b) or not _finite(c):
            return None, (f"item {it['id']!r}: {name} is not a finite number "
                          f"(baseline {b!r:.40}, candidate {c!r:.40})")
        out.append((it, float(b), float(c)))
    return out, None


def judge_paired(spec: dict, items: list[dict], cal: dict, *,
                 candidate_score=None, n_boot: int = N_BOOT,
                 seed: int = SEED) -> Verdict | None:
    """Paired verdict for one row, or None when no item carries the metric
    (the aggregate verdict then stands alone; critical rows always need
    items) or the row is monitor_only."""
    name, direction = spec["name"], spec["direction"]
    blocking = spec.get("blocking", "soft")
    threshold = float(spec["threshold"])
    higher = direction == "higher_better"
    critical = spec.get("critical") is True
    nan = float("nan")

    def V(status, reason, code, cand=nan, base=None, margin=None, lb=None):
        return Verdict(name, blocking, cand, base, threshold, 0.0, status,
                       "paired: " + reason, code, margin, lb)

    if blocking == "monitor_only":
        return None
    if not any(name in it["baseline"] or name in it["candidate"] for it in items):
        if critical:
            return V("BLOCK", "critical metric missing from every item",
                     "MISSING_METRIC")
        return None
    pairs, err = _pairs_for(items, name, critical)
    if err:
        return V("BLOCK", f"{err} — fail closed", "INVALID_MEASUREMENT")
    n = len(pairs)
    cand_mean = sum(c for _, _, c in pairs) / n
    base_mean = sum(b for _, b, _ in pairs) / n
    if candidate_score is not None and _finite(candidate_score):
        if abs(cand_mean - candidate_score) > REL_TOL * max(1.0, abs(cand_mean)) + 1e-12:
            return V("BLOCK", f"candidate items average {cand_mean:.6f} but the "
                     f"candidate reports {name}={candidate_score:.6f} — not the same "
                     "run, fail closed", "INVALID_MEASUREMENT", cand_mean, base_mean)

    margin, bad = margin_of(spec)
    if bad:
        return V("BLOCK", f"invalid registry row ({bad}) — fail closed",
                 "INVALID_MEASUREMENT", cand_mean, base_mean)

    jnote = ""
    if needs_judge_check(spec):
        code, reason = judge_check(spec, cal, n_boot=n_boot, seed=seed)
        if code:
            status = "BLOCK" if code == "INVALID_MEASUREMENT" else tier_status(blocking)
            return V(status, reason, code, cand_mean, base_mean, margin)
        jnote = reason

    if critical:
        return _critical(spec, pairs, V, cand_mean, base_mean)

    if cand_mean < threshold if higher else cand_mean > threshold:
        return V(tier_status(blocking), f"threshold breach: {cand_mean:.4f} vs "
                 f"{threshold} ({direction}, mean of {n} items)", "THRESHOLD_BREACH",
                 cand_mean, base_mean, margin)

    gains = [((c - b) if higher else (b - c)) for _, b, c in pairs]
    by_cluster: dict[tuple, list[float]] = {}
    for (it, _, _), d in zip(pairs, gains):
        key = ("cluster", it["cluster"]) if "cluster" in it else ("item", it["id"])
        by_cluster.setdefault(key, []).append(d)
    clusters = [(sum(v), len(v)) for v in by_cluster.values()]
    k = len(clusters)
    gain = sum(gains) / n
    tol = REL_TOL * max(1.0, abs(cand_mean), abs(base_mean))
    if gain < -margin - tol:
        return V(tier_status(blocking), f"regression beyond margin: paired mean "
                 f"change {gain:+.4f} < -{margin:.4f} over {n} items", "REGRESSION",
                 cand_mean, base_mean, margin)
    if k < MIN_CLUSTERS:
        return V(tier_status(blocking), f"INSUFFICIENT_EVIDENCE: {k} independent "
                 f"clusters (< {MIN_CLUSTERS}) — add items", "INSUFFICIENT_EVIDENCE",
                 cand_mean, base_mean, margin)

    binary = all(b in (0.0, 1.0) and c in (0.0, 1.0) for _, b, c in pairs)
    methods = []
    lb = None
    if binary and k == n:
        g = sum(1 for d in gains if d > 0)
        lo = sum(1 for d in gains if d < 0)
        lb = exact_paired_binary_lower(g, lo, n)
        methods.append(f"exact paired binary ({g} gained, {lo} lost)")
    elif binary:
        # Clustered 0/1: items in a cluster are not independent, so count
        # clusters. A cluster with ANY loss counts as lost and only a cluster
        # where EVERY item gained counts as gained: both dominate the cluster's
        # true share pointwise, so the exact bound stays valid (and
        # conservative) for the cluster-averaged change.
        cg = sum(1 for v in by_cluster.values() if all(d > 0 for d in v))
        cl_ = sum(1 for v in by_cluster.values() if any(d < 0 for d in v))
        lb = exact_paired_binary_lower(cg, cl_, k)
        methods.append(f"exact clustered binary ({cg} clusters all gained, "
                       f"{cl_} with a loss)")
    if not binary or k < n:
        boot = cluster_bootstrap_lower(clusters, n_boot=n_boot, seed=seed)
        if boot is None and not binary:
            return V(tier_status(blocking), "INSUFFICIENT_EVIDENCE: every cluster "
                     "has the same mean change, so its variability cannot be "
                     "estimated — add items or clusters", "INSUFFICIENT_EVIDENCE",
                     cand_mean, base_mean, margin)
        if boot is not None:
            lb = boot if lb is None else min(lb, boot)
            methods.append(f"cluster bootstrap {n_boot} seed {seed}")
        if not binary:
            # The percentile bootstrap runs narrow at small k (simulated 8% at
            # 30 clusters); the cluster-robust t bound does not, for normal
            # gains. Take the lower.
            lb = min(lb, cluster_t_lower(clusters))
            methods.append("cluster-robust t")
    meta = f"{n} items, {k} clusters, " + " and ".join(methods)
    if lb < -margin - tol:
        return V(tier_status(blocking), f"INSUFFICIENT_EVIDENCE: paired change "
                 f"{gain:+.4f}, one-sided 95% lower bound {lb:+.4f} < -{margin:.4f} "
                 f"({meta}); cannot rule out a drop larger than the margin{jnote}",
                 "INSUFFICIENT_EVIDENCE", cand_mean, base_mean, margin, lb)
    return V("PASS", f"non-inferior: lower bound {lb:+.4f} >= -{margin:.4f} "
             f"({meta}){jnote}", "OK", cand_mean, base_mean, margin, lb)


def _critical(spec, pairs, V, cand_mean, base_mean) -> Verdict:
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
        return V(tier_status(blocking), f"{len(new)} new critical failure(s) on "
                 f"items the baseline passed: {shown}", "CRITICAL_FAILURE",
                 cand_mean, base_mean)
    if x / n > r_max:
        return V(tier_status(blocking), f"threshold breach: critical failure rate "
                 f"{x}/{n} = {x / n:.4f} > {r_max}", "THRESHOLD_BREACH",
                 cand_mean, base_mean)
    up = clopper_pearson_upper(x, n)
    if up > r_max:
        need = (math.ceil(math.log(NI_ALPHA) / math.log1p(-r_max))
                if 0 < r_max < 1 else None)
        hint = f"; with 0 failures that needs >= {need} critical items" if need else ""
        return V(tier_status(blocking), f"INSUFFICIENT_EVIDENCE: {x}/{n} critical "
                 f"failures, one-sided 95% upper bound {up:.4f} > r_max {r_max}{hint}",
                 "INSUFFICIENT_EVIDENCE", cand_mean, base_mean)
    return V("PASS", f"critical: {x}/{n} failures, upper bound {up:.4f} <= {r_max}, "
             "no new critical failures", "OK", cand_mean, base_mean)


def decide_paired(registry: list[dict], doc: object, *, candidate_scores=None,
                  n_boot: int = N_BOOT, seed: int = SEED):
    """Paired verdicts only: (PROMOTE|BLOCK, [Verdict]). The gate combines
    these with compare.decide via `decide_with_items`."""
    items, cal = load_items(doc)
    scores = candidate_scores or {}
    verdicts = []
    for spec in registry:
        v = judge_paired(spec, items, cal, candidate_score=scores.get(spec["name"]),
                         n_boot=n_boot, seed=seed)
        if v is not None:
            verdicts.append(v)
    decision = "BLOCK" if any(v.status == "BLOCK" for v in verdicts) else "PROMOTE"
    return decision, verdicts


def decide_with_items(registry, candidate_scores, baseline, doc, *,
                      n_boot: int = N_BOOT, seed: int = SEED):
    """The gate's decision with per-item results: the aggregate rule AND the
    paired checks. Paired verdicts can only add BLOCKs."""
    import compare
    _, cal = load_items(doc)
    _, agg = compare.decide(registry, candidate_scores, baseline,
                            judge_calibration=cal, paired_items=True)
    _, pv = decide_paired(registry, doc, candidate_scores=candidate_scores,
                          n_boot=n_boot, seed=seed)
    verdicts = agg + pv
    decision = "BLOCK" if any(v.status == "BLOCK" for v in verdicts) else "PROMOTE"
    return decision, verdicts


__all__ = ["decide_paired", "decide_with_items", "judge_paired",
           "cluster_bootstrap_lower", "clopper_pearson_upper",
           "clopper_pearson_lower", "exact_paired_binary_lower", "cohen_kappa",
           "kappa_bootstrap_lower", "judge_check", "judge_validity_verdict",
           "load_items", "decision_code", "MIN_CLUSTERS", "N_BOOT", "SEED"]
