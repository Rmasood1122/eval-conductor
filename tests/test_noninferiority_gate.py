"""EVAL-NC-001: the gate must require positive evidence of non-inferiority.

Before 2.0.0 `judge_metric` returned PASS unless `delta < -band` with
`band = max(noise_band, measured band)`. Three consequences, each pinned here:

  F1  a noisier baseline widened the band, so noisier evals passed MORE easily;
  F3  item-sampling uncertainty (how many items were scored) was ignored;
  F4  there was no INSUFFICIENT_EVIDENCE outcome: "not shown to have
      regressed" was read as "safe".

The 2.0.0 rule (core/compare.py docstring) separates the two jobs the old band
did. The registry margin (`ni_margin`, else `noise_band`) is the largest drop
the team tolerates. The measured noise is UNCERTAINTY, and it can only make the
gate stricter. PASS needs the one-sided 95% lower bound on the change to clear
the margin.

The F2 boundary claim from the original defect report was NOT reproduced (in
floating point 0.85 - 0.90 < -0.05). 2.0.0 makes the boundary deterministic:
a drop exactly equal to the margin is tolerated, within a relative 1e-9.
"""
import math
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))

from compare import (NI_Z, decide, decision_code, judge_metric, t95)  # noqa: E402
from explain import explain                                      # noqa: E402
from registry_diff_lint import diff_registries, lint_diff        # noqa: E402
from registry_lint import lint_registry                          # noqa: E402

ROW = {"name": "pass_rate", "direction": "higher_better", "threshold": 0.50,
       "blocking": "hard", "noise_band": 0.0}
NI = {**ROW, "ni_margin": 0.05}
BIN = {**NI, "item_uncertainty": "binomial", "independent_items": True}
LAT = {"name": "lat", "direction": "lower_better", "threshold": 10.0,
       "blocking": "hard", "noise_band": 0.0, "ni_margin": 0.2}


def entry(mean, band=0.0, **kw):
    return {"mean": mean, "sigma": band / 2, "band_2sigma": band, **kw}


def baseline(mean, band=0.0, n_runs=5, **extra):
    return {"n_runs": n_runs, "metrics": {"pass_rate": entry(mean, band), **extra}}


def legacy_status(spec, cand, base_mean, band):
    """The pre-2.0.0 rule, re-stated for comparison (not imported: it is gone)."""
    b = max(float(spec.get("noise_band", 0.0)), band)
    higher = spec["direction"] == "higher_better"
    breach = cand < spec["threshold"] if higher else cand > spec["threshold"]
    d = cand - base_mean
    reg = (d < -b) if higher else (d > b)
    return "BLOCK" if (breach or reg) else "PASS"


# ---------------------------------------------------------------- F1 -------
def test_f1_noise_no_longer_loosens_the_gate():
    # Repro fixture F1: identical 6-point drop; only the baseline noise differs.
    quiet = judge_metric(ROW, 0.84, entry(0.90, 0.02), n_runs=5)
    noisy = judge_metric(ROW, 0.84, entry(0.90, 0.10), n_runs=5)
    assert quiet.status == "BLOCK" and noisy.status == "BLOCK", (quiet, noisy)


# deterministic: true so band 0 means "no noise" (round 3: without the flag a
# zero band is INSUFFICIENT_EVIDENCE, see test_zero_band_needs_item_evidence).
@pytest.mark.parametrize("spec", [{**r, "deterministic": True}
                                  for r in (ROW, NI, {**NI, "ni_margin": 0.2}, LAT)])
def test_more_noise_never_turns_block_into_pass(spec):
    higher = spec["direction"] == "higher_better"
    for cand in ([0.80, 0.84, 0.88, 0.90, 0.92] if higher else [0.9, 1.0, 1.1, 1.25]):
        base_mean = 0.90 if higher else 1.0
        seen_block = False
        for band in (0.0, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0):
            s = judge_metric(spec, cand, entry(base_mean, band), n_runs=5).status
            if seen_block:
                assert s == "BLOCK", (spec["name"], cand, band)
            seen_block = seen_block or s == "BLOCK"


def test_more_baseline_runs_never_make_the_gate_stricter():
    for band in (0.01, 0.03, 0.08):
        prev_pass = False
        for n in (1, 2, 3, 5, 10, 50, 1000):
            ok = judge_metric(NI, 0.89, entry(0.90, band), n_runs=n).status == "PASS"
            assert ok or not prev_pass, (band, n)
            prev_pass = ok


def test_property_new_rule_is_never_looser_than_legacy_when_margin_is_noise_band():
    # Without an explicit ni_margin, margin == noise_band, so 2.0.0 can only
    # turn legacy PASSes into BLOCKs, never the reverse (up to the 1e-9 boundary).
    rng = random.Random(20261211)
    for _ in range(5000):
        higher = rng.random() < 0.5
        spec = {"name": "m", "direction": "higher_better" if higher else "lower_better",
                "threshold": rng.choice([0.0, 0.5, 0.8]) if higher else rng.choice([2.0, 5.0]),
                "blocking": "hard", "noise_band": rng.choice([0.0, 0.01, 0.03, 0.1])}
        base_mean = rng.uniform(0.3, 1.0)
        cand = base_mean + rng.uniform(-0.2, 0.2)
        band = rng.choice([0.0, 0.0, 0.01, 0.05, 0.2])
        new = judge_metric(spec, cand, entry(base_mean, band),
                           n_runs=rng.choice([1, 3, 10])).status
        if new == "PASS":
            old = legacy_status(spec, cand, base_mean, band)
            gap = abs((cand - base_mean) + (spec["noise_band"] if higher else -spec["noise_band"]))
            assert old == "PASS" or gap < 1e-8, (spec, cand, base_mean, band)


# ---------------------------------------------------------------- F3 -------
def test_f3_small_item_set_is_insufficient_evidence():
    # Repro fixture F3: 50 items, 0.90 -> 0.86 (net 2 items lost). The paired
    # bootstrap lower bound was -0.100; the gate used to PROMOTE.
    scores = {"pass_rate": 0.86, "pass_rate__n": 50}
    d, v = decide([BIN], scores, baseline(0.90, 0.0, pass_rate__n=entry(50.0)))
    assert d == "BLOCK"
    assert v[0].code == "INSUFFICIENT_EVIDENCE", v[0]
    assert v[0].lower_bound < -0.05
    assert decision_code(v) == "INSUFFICIENT_EVIDENCE"


def test_f3_large_item_set_with_small_change_promotes():
    scores = {"pass_rate": 0.90, "pass_rate__n": 2000}
    d, v = decide([BIN], scores, baseline(0.905, 0.0, pass_rate__n=entry(2000.0)))
    assert d == "PROMOTE", v[0].reason
    assert v[0].code == "OK" and v[0].lower_bound > -0.05


def test_item_uncertainty_is_never_zero_at_the_boundaries():
    # Wald SE at p=1 is 0, which would be NI-W02 again. Agresti-Caffo is not.
    scores = {"pass_rate": 1.0, "pass_rate__n": 10}
    d, v = decide([BIN], scores, baseline(1.0, 0.0, pass_rate__n=entry(10.0)))
    assert d == "BLOCK" and v[0].code == "INSUFFICIENT_EVIDENCE"


def test_item_uncertainty_shrinks_with_n():
    los = []
    for n in (20, 100, 500, 2500):
        _, v = decide([BIN], {"pass_rate": 0.9, "pass_rate__n": n},
                      baseline(0.9, 0.0, pass_rate__n=entry(float(n))))
        los.append(v[0].lower_bound)
    assert los == sorted(los), los


@pytest.mark.parametrize("bad_n", [0, -5, 2.5, True, "50", None, float("nan")])
def test_binomial_row_rejects_bad_item_counts(bad_n):
    scores = {"pass_rate": 0.9}
    if bad_n is not None:
        scores["pass_rate__n"] = bad_n
    d, v = decide([BIN], scores, baseline(0.9, 0.0))
    assert d == "BLOCK", (bad_n, v[0])
    want = "INSUFFICIENT_EVIDENCE" if bad_n is None else "INVALID_MEASUREMENT"
    assert v[0].code == want, (bad_n, v[0])


def test_binomial_rejects_rate_inconsistent_with_item_count():
    # 0.87 of 50 items is 43.5 items: not a single-run pass rate.
    d, v = decide([BIN], {"pass_rate": 0.87, "pass_rate__n": 50},
                  baseline(0.9, 0.0, pass_rate__n=entry(50.0)))
    assert d == "BLOCK" and v[0].code == "INVALID_MEASUREMENT"


def test_binomial_rejects_rate_outside_unit_interval():
    d, v = decide([{**BIN, "threshold": 0.0}], {"pass_rate": 3.0, "pass_rate__n": 1},
                  baseline(0.9, 0.0, pass_rate__n=entry(1.0)))
    assert d == "BLOCK" and v[0].code == "INVALID_MEASUREMENT"


def test_binomial_rejects_item_count_differing_from_baseline():
    d, v = decide([BIN], {"pass_rate": 0.9, "pass_rate__n": 100},
                  baseline(0.9, 0.0, pass_rate__n=entry(50.0)))
    assert d == "BLOCK" and v[0].code == "INVALID_BASELINE"


def test_inflating_item_count_cannot_fake_evidence_against_baseline_count():
    # A candidate claiming 100000 items against a 50-item baseline is refused.
    d, v = decide([BIN], {"pass_rate": 0.9, "pass_rate__n": 100000},
                  baseline(0.9, 0.0, pass_rate__n=entry(50.0)))
    assert d == "BLOCK"


# ---------------------------------------------------------------- F4 -------
def test_f4_insufficient_evidence_is_a_first_class_state():
    # Repro fixture F4: a 2-point drop on a noisy metric. Not significant, but
    # it cannot be ruled out that the true drop exceeds the margin.
    v = judge_metric(NI, 0.88, entry(0.90, 0.06), n_runs=5)
    assert v.status == "BLOCK" and v.code == "INSUFFICIENT_EVIDENCE"
    assert v.reason.startswith("INSUFFICIENT_EVIDENCE")
    assert decision_code([v]) == "INSUFFICIENT_EVIDENCE"


def test_insufficient_on_soft_row_warns_and_is_visible():
    v = judge_metric({**NI, "blocking": "soft"}, 0.88, entry(0.90, 0.06), n_runs=5)
    assert v.status == "WARN" and v.code == "INSUFFICIENT_EVIDENCE"


def test_a_real_regression_beats_insufficient_in_the_decision_code():
    a = judge_metric(NI, 0.88, entry(0.90, 0.06), n_runs=5)        # insufficient
    b = judge_metric({**NI, "name": "b"}, 0.70, entry(0.90), n_runs=5)  # regression
    assert b.code == "REGRESSION"
    assert decision_code([a, b]) == "BLOCK"
    assert decision_code([]) == "PROMOTE"


def test_explicit_margin_without_baseline_is_insufficient():
    v = judge_metric(NI, 0.99, None)
    assert v.status == "BLOCK" and v.code == "INSUFFICIENT_EVIDENCE"


def test_no_margin_no_baseline_keeps_threshold_only_bootstrap():
    # First run of a new gate: no baseline exists yet. Unchanged from 1.x.
    assert judge_metric(ROW, 0.92, None).status == "PASS"
    assert judge_metric(ROW, 0.40, None).status == "BLOCK"


# ------------------------------------------------- boundary (F2, NI-W08) ----
@pytest.mark.parametrize("base_mean,cand", [(0.90, 0.85), (0.95, 0.90), (0.30, 0.25),
                                            (0.70, 0.65)])
def test_drop_exactly_at_margin_is_tolerated_deterministically(base_mean, cand):
    v = judge_metric({**NI, "threshold": 0.0, "deterministic": True}, cand,
                     entry(base_mean, 0.0), n_runs=5)
    assert v.status == "PASS", v


def test_drop_just_beyond_margin_blocks():
    v = judge_metric(NI, 0.8499, entry(0.90, 0.0), n_runs=5)
    assert v.status == "BLOCK" and v.code == "REGRESSION"


def test_zero_band_needs_item_evidence():
    # Round-2 statistical review B1: the CHANGELOG's own F3 example (3
    # identical runs at 0.90, candidate 0.86, margin 0.05) PROMOTEd; ~50%
    # false PASS at the margin under deterministic replay.
    f3 = {"n_runs": 3, "metrics": {"pass_rate": entry(0.90, 0.0, n=3)}}
    d, (v,) = decide([{**NI, "threshold": 0.0}], {"pass_rate": 0.86}, f3)
    assert d == "BLOCK" and v.code == "INSUFFICIENT_EVIDENCE" and "--items" in v.reason
    # a clear regression is still called a regression, not "insufficient"
    d, (v,) = decide([{**NI, "threshold": 0.0}], {"pass_rate": 0.80}, f3)
    assert v.code == "REGRESSION"
    # only a reviewed registry flag restores point-estimate judging
    d, (v,) = decide([{**NI, "threshold": 0.0, "deterministic": True}],
                     {"pass_rate": 0.86}, f3)
    assert d == "PROMOTE" and "deterministic" in v.reason


def test_baseline_entry_without_band_is_invalid():
    # Round-2 engineering review M2: a missing band was read as 0 (noise-free).
    d, (v,) = decide([NI], {"pass_rate": 0.86},
                     {"n_runs": 10, "metrics": {"pass_rate": {"mean": 0.9}}})
    assert d == "BLOCK" and v.code == "INVALID_BASELINE"


def test_lower_better_boundary_and_regression():
    assert judge_metric({**LAT, "deterministic": True}, 1.2, entry(1.0, 0.0),
                        n_runs=5).status == "PASS"
    v = judge_metric(LAT, 1.25, entry(1.0, 0.0), n_runs=5)
    assert v.status == "BLOCK" and v.code == "REGRESSION"
    v = judge_metric(LAT, 1.05, entry(1.0, 0.3), n_runs=5)
    assert v.code == "INSUFFICIENT_EVIDENCE"
    assert judge_metric({**LAT, "deterministic": True}, 0.9, entry(1.0, 0.05),
                        n_runs=5).status == "PASS"
    # without the reviewed flag, run noise alone cannot certify it (round 4)
    assert judge_metric(LAT, 0.9, entry(1.0, 0.05), n_runs=5).code == "INSUFFICIENT_EVIDENCE"


def test_lower_bound_uses_one_sided_95_and_both_noise_terms():
    v = judge_metric({**NI, "ni_margin": 1.0}, 0.90, entry(0.90, 0.04), n_runs=4)
    sigma = 0.02
    # sigma is estimated from 4 runs: Student t with 3 df, not z (review M1)
    want = -t95(3) * sigma * math.sqrt(1 + 1 / 4)
    assert abs(v.lower_bound - want) < 1e-12
    assert abs(NI_Z - 1.6448536269514722) < 1e-15


def test_missing_n_runs_is_treated_as_one_run():
    v1 = judge_metric({**NI, "ni_margin": 1.0}, 0.9, entry(0.9, 0.04), n_runs=None)
    v2 = judge_metric({**NI, "ni_margin": 1.0}, 0.9, entry(0.9, 0.04), n_runs=1)
    assert v1.lower_bound == v2.lower_bound


@pytest.mark.parametrize("bad", [True, 0, -3, 2.5, "5", float("nan")])
def test_bad_n_runs_falls_back_to_the_conservative_one(bad):
    v = judge_metric({**NI, "ni_margin": 1.0}, 0.9, entry(0.9, 0.04), n_runs=bad)
    ref = judge_metric({**NI, "ni_margin": 1.0}, 0.9, entry(0.9, 0.04), n_runs=1)
    assert v.lower_bound == ref.lower_bound


def test_decide_reads_n_runs_from_the_baseline():
    _, v = decide([{**NI, "ni_margin": 1.0}], {"pass_rate": 0.9},
                  baseline(0.9, 0.04, n_runs=4))
    assert abs(v[0].lower_bound - (-t95(3) * 0.02 * math.sqrt(1.25))) < 1e-12


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -0.01, "0.05", True])
def test_invalid_margin_in_registry_fails_closed_at_the_gate(bad):
    v = judge_metric({**ROW, "ni_margin": bad}, 0.95, entry(0.90), n_runs=5)
    assert v.status == "BLOCK" and v.code == "INVALID_MEASUREMENT", v


def test_mad_rows_use_the_median_centre_but_the_sigma_scale():
    # Review M2: a MAD scale collapses to 0 on discrete pass rates, which would
    # judge on the point estimate. The scale is sigma; the centre is the median
    # with the median's pi/2 variance factor.
    spec = {**NI, "band_method": "mad"}
    b = {"mean": 0.85, "band_2sigma": 0.08, "median": 0.9, "band_mad": 0.0}
    v = judge_metric(spec, 0.89, b, n_runs=5)
    assert v.code == "INSUFFICIENT_EVIDENCE" and v.baseline_mean == 0.9
    v2 = judge_metric({**spec, "ni_margin": 1.0}, 0.9, b, n_runs=5)
    want = -t95(4) * 0.04 * math.sqrt(1 + (math.pi / 2) / 5)
    assert abs(v2.lower_bound - want) < 1e-12


def test_t_quantile_table_and_expansion():
    assert abs(t95(1) - 6.313752) < 1e-6 and abs(t95(30) - 1.697261) < 1e-6
    assert abs(t95(31) - 1.695519) < 2e-4 and abs(t95(1000) - 1.646379) < 1e-5
    assert all(t95(d) > t95(d + 1) > NI_Z for d in range(1, 200))
    with pytest.raises(ValueError):
        t95(0)


@pytest.mark.parametrize("n_runs", [None, 1, 0, True, "5", 1.5])
def test_noise_cannot_be_estimated_from_fewer_than_two_runs(n_runs):
    # Review B2: a single-run baseline has sigma 0; judging it as noise-free
    # PASSed 49% of true margin-sized regressions in simulation.
    v = judge_metric(NI, 0.89, entry(0.90, 0.0), n_runs=n_runs)
    assert v.status == "BLOCK" and v.code == "INSUFFICIENT_EVIDENCE"


def test_per_metric_run_count_wins_over_the_global_one():
    b = {**entry(0.9, 0.02), "n": 1}
    v = judge_metric({**NI, "ni_margin": 1.0}, 0.9, b, n_runs=10)
    assert v.code == "INSUFFICIENT_EVIDENCE"


def test_binomial_baseline_without_item_count_is_invalid():
    d, v = decide([BIN], {"pass_rate": 0.9, "pass_rate__n": 50}, baseline(0.9, 0.0))
    assert d == "BLOCK" and v[0].code == "INVALID_BASELINE"


def test_binomial_integrality_is_strict_at_large_n():
    n = 10 ** 7
    d, v = decide([BIN], {"pass_rate": 0.8912345678, "pass_rate__n": n},
                  baseline(0.9, 0.0, pass_rate__n=entry(float(n))))
    assert d == "BLOCK" and v[0].code == "INVALID_MEASUREMENT"


def test_varying_baseline_item_count_is_invalid():
    d, v = decide([BIN], {"pass_rate": 0.9, "pass_rate__n": 50},
                  baseline(0.9, 0.0, pass_rate__n=entry(50.0, 2.0)))
    assert d == "BLOCK" and v[0].code == "INVALID_BASELINE"


def test_huge_integer_score_is_invalid_not_a_crash():
    d, v = decide([NI], {"pass_rate": int("9" * 400)}, baseline(0.9))
    assert d == "BLOCK" and v[0].code == "INVALID_MEASUREMENT"


def test_critical_row_without_items_is_insufficient():
    row = {**ROW, "name": "pass_rate", "direction": "lower_better", "threshold": 0.01,
           "critical": True}
    d, v = decide([row], {"pass_rate": 0.0}, baseline(0.0))
    assert d == "BLOCK" and v[0].code == "INSUFFICIENT_EVIDENCE" and "--items" in v[0].reason


def _cal(n, agree):
    rng = random.Random(0)
    out = []
    for i in range(n):
        h = "fail" if rng.random() < 0.3 else "pass"
        j = h if rng.random() < agree else ("pass" if h == "fail" else "fail")
        out.append({"id": f"c{i}", "human": h, "judge": j})
    return out


def test_uncalibrated_llm_judge_row_cannot_gate_in_aggregate_mode():
    row = {**NI, "method": "llm_judge", "deterministic": True}
    d, v = decide([row], {"pass_rate": 0.95}, baseline(0.95))
    assert d == "BLOCK" and v[0].code == "INSUFFICIENT_EVIDENCE"
    d, v = decide([row], {"pass_rate": 0.95}, baseline(0.95),
                  judge_calibration={"pass_rate": _cal(200, 0.7)})
    assert d == "BLOCK" and v[0].code == "JUDGE_INVALID"
    d, v = decide([row], {"pass_rate": 0.95}, baseline(0.95),
                  judge_calibration={"pass_rate": _cal(200, 0.98)})
    assert d == "PROMOTE", v[0].reason
    # monitor_only judge rows stay report-only
    d, v = decide([{**row, "blocking": "monitor_only"}], {"pass_rate": 0.95}, baseline(0.95))
    assert d == "PROMOTE"


def test_monitor_only_is_still_report_only():
    v = judge_metric({**NI, "blocking": "monitor_only"}, 0.1, entry(0.9, 0.5), n_runs=5)
    assert v.status == "PASS" and v.code == "MONITOR_ONLY"


def test_every_verdict_carries_a_code():
    cases = [({"pass_rate": 0.95}, baseline(0.9)), ({"pass_rate": 0.1}, baseline(0.9)),
             ({}, baseline(0.9)), ({"pass_rate": "x"}, baseline(0.9)),
             ({"pass_rate": float("nan")}, baseline(0.9)),
             ({"pass_rate": 0.9}, {"metrics": {"pass_rate": {"mean": "x"}}}),
             ({"pass_rate": 0.9}, {"nope": 1})]
    for scores, base in cases:
        _, vs = decide([NI], scores, base)
        for v in vs:
            assert v.code in {"OK", "MONITOR_ONLY", "THRESHOLD_BREACH", "REGRESSION",
                              "INSUFFICIENT_EVIDENCE", "INVALID_MEASUREMENT",
                              "INVALID_BASELINE", "MISSING_METRIC"}, (scores, v)


# ------------------------------------------------------------ explain -------
def test_explain_names_insufficient_evidence_and_the_certifiable_margin():
    d, t = explain([NI], {"pass_rate": 0.88}, baseline(0.90, 0.06))
    assert d == "BLOCK"
    assert "INSUFFICIENT EVIDENCE" in t and "smallest margin" in t
    assert "more items or more runs" in t


# --------------------------------------------------------------- lint -------
def _row(**kw):
    return {"name": "pass_rate", "level": "L1", "pillar": "quality",
            "method": "programmatic", "detects": ["regression"],
            "direction": "higher_better", "threshold": 0.8, "noise_band": 0.0,
            "blocking": "hard", "online": False, **kw}


def test_lint_requires_critical_rows_to_be_hard_lower_better_with_a_rate():
    ok = _row(name="harm", direction="lower_better", threshold=0.01, critical=True)
    assert lint_registry([ok]) == []
    assert lint_registry([{**ok, "blocking": "soft"}])
    assert lint_registry([{**ok, "direction": "higher_better"}])
    assert lint_registry([{**ok, "threshold": 0.0}])


def test_diff_lint_flags_leaving_llm_judge():
    old = _row(method="llm_judge")
    assert ("method", "WEAKENING") in [(c.field, c.kind) for c in
                                       diff_registries([old], [_row()])]


def test_lint_accepts_the_new_fields():
    assert lint_registry([_row(ni_margin=0.05, item_uncertainty="binomial")]) == []
    assert lint_registry([_row(ni_margin=0)]) == []


@pytest.mark.parametrize("kw", [{"ni_margin": -0.1}, {"ni_margin": math.nan},
                                {"ni_margin": "0.05"}, {"ni_margin": True},
                                {"item_uncertainty": "wald"}, {"item_uncertainty": True}])
def test_lint_rejects_bad_values(kw):
    assert lint_registry([_row(**kw)]), kw


def test_diff_lint_tracks_the_effective_margin():
    def kinds(old, new):
        return [(c.field, c.kind) for c in diff_registries([old], [new])]
    # first adoption of a margin wider than the old noise_band is a weakening
    assert ("ni_margin", "WEAKENING") in kinds(_row(noise_band=0.01), _row(noise_band=0.01, ni_margin=0.10))
    # removing a margin narrower than noise_band falls back to noise_band: weaker
    assert ("ni_margin", "WEAKENING") in kinds(_row(noise_band=0.10, ni_margin=0.02), _row(noise_band=0.10))
    assert ("ni_margin", "STRENGTHENING") in kinds(_row(ni_margin=0.05), _row(ni_margin=0.03))
    # Since round 4 a row needs item evidence to PASS: adding binomial item
    # variance can unlock a PASS (WEAKENING); removing it is stricter.
    assert ("item_uncertainty", "STRENGTHENING") in kinds(_row(item_uncertainty="binomial"), _row())
    assert ("item_uncertainty", "WEAKENING") in kinds(_row(), _row(item_uncertainty="binomial"))
    # an unjustified weakening is a lint error
    assert lint_diff([_row(ni_margin=0.05)], [_row(ni_margin=0.10)], {})
    assert lint_diff([_row(ni_margin=0.05)], [_row(ni_margin=0.03)], {}) == []


def test_near_zero_band_cannot_bypass_the_item_rule():
    # Round-3 engineering review MAJOR-1: runs 0.1+0.2, 0.3, 0.3, 0.1+0.2 give a
    # band of 6.4e-17, which slipped past an exact "band == 0" check and
    # PROMOTEd 0.2501 against 0.30 with margin 0.05.
    row = {**ROW, "threshold": 0.0, "ni_margin": 0.05}
    v = judge_metric(row, 0.2501, entry(0.30, 6.4e-17), n_runs=4)
    assert v.status == "BLOCK" and v.code == "INSUFFICIENT_EVIDENCE"


def test_near_deterministic_runs_on_a_fixed_item_set_need_item_evidence():
    # Round-3 statistical review BLOCKER 1: per-item flip rates 0.2-5% per run
    # gave a small nonzero band and 22-35% false PASS at the margin.
    rng = random.Random(8)
    n_items, reps, passes = 200, 300, 0
    for _ in range(reps):
        p_item = [0.9] * n_items
        base_items = [rng.random() < p for p in p_item]
        runs = []
        for _ in range(5):
            runs.append(sum((not x) if rng.random() < 0.01 else x
                            for x in base_items) / n_items)
        mean = sum(runs) / 5
        sd = (sum((r - mean) ** 2 for r in runs) / 4) ** 0.5
        cand_items = [rng.random() < 0.85 for _ in range(n_items)]
        cand = sum(cand_items) / n_items
        v = judge_metric({**ROW, "threshold": 0.0, "ni_margin": 0.05}, cand,
                         entry(mean, 2 * sd), n_runs=5)
        passes += v.status == "PASS"
    assert passes / reps <= 0.05 + 2 * math.sqrt(0.05 * 0.95 / reps), passes / reps
