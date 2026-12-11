"""Paired item-level gate (core/paired.py): non-inferiority, critical failures,
judge validity, adversarial inputs and a calibration simulation."""
import json
import math
import random
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))

from compare import decision_code                                  # noqa: E402
from explain import explain                                        # noqa: E402
from paired import (MIN_CLUSTERS, _binom_cdf, clopper_pearson_upper,  # noqa: E402
                    cluster_bootstrap_lower, cohen_kappa, decide_paired,
                    decide_with_items, exact_paired_binary_lower, judge_paired,
                    load_items)

FAST = {"n_boot": 400, "seed": 7}
ACC = {"name": "acc", "direction": "higher_better", "threshold": 0.0,
       "blocking": "hard", "noise_band": 0.0, "ni_margin": 0.05, "scale": "binary",
       "independent_items": True}
LAT = {"name": "lat", "direction": "lower_better", "threshold": 100.0,
       "blocking": "hard", "noise_band": 0.0, "ni_margin": 0.5, "range": [0, 200],
       "independent_items": True}
CRIT = {"name": "harm", "direction": "lower_better", "threshold": 0.01,
        "blocking": "hard", "noise_band": 0.0, "critical": True,
        "independent_items": True}
JUDGE = {**ACC, "method": "llm_judge"}


def items(base, cand, metric="acc", clusters=None):
    out = []
    for i, (b, c) in enumerate(zip(base, cand)):
        it = {"id": f"q{i}", "baseline": {metric: b}, "candidate": {metric: c}}
        if clusters:
            it["cluster"] = clusters[i]
        out.append(it)
    return out


def doc(its, cal=None):
    d = {"items": its}
    if cal is not None:
        d["judge_calibration"] = cal
    return d


def judge(spec, its, cal=None, **kw):
    return judge_paired(spec, its, cal or {}, **{**FAST, **kw})


# ------------------------------------------------------ non-inferiority ----
def test_identical_large_set_is_non_inferior():
    rng = random.Random(1)
    base = [1 if rng.random() < 0.9 else 0 for _ in range(1000)]
    v = judge(ACC, items(base, base))
    assert v.status == "PASS" and v.code == "OK" and -0.01 < v.lower_bound < 0


def test_repro_f3_fifty_items_two_lost_is_insufficient():
    base = [1] * 45 + [0] * 5
    cand = base[:]
    cand[0] = cand[1] = cand[2] = 0
    cand[45] = 1
    v = judge(ACC, items(base, cand))
    assert v.status == "BLOCK" and v.code == "INSUFFICIENT_EVIDENCE", v.reason
    assert v.lower_bound < -0.05


def test_clear_regression_blocks_as_regression():
    base = [1] * 100
    cand = [1] * 90 + [0] * 10
    v = judge(ACC, items(base, cand))
    assert v.code == "REGRESSION" and v.status == "BLOCK"


def test_too_few_clusters_is_insufficient_even_when_identical():
    base = [1] * (MIN_CLUSTERS - 1)
    v = judge(ACC, items(base, base))
    assert v.code == "INSUFFICIENT_EVIDENCE" and "clusters" in v.reason


def test_clustering_widens_the_bound():
    rng = random.Random(3)
    base = [1] * 600
    cand = [0 if rng.random() < 0.03 else 1 for _ in range(600)]
    flat = judge(ACC, items(base, cand))
    clustered = judge({**ACC, "max_cluster_size": 10},
                      items(base, cand, clusters=[f"c{i // 10}" for i in range(600)]))
    # items in a cluster share fate in real data; here they don't, but the
    # bound must still be computed over 60 clusters, not 600 items
    assert "60 clusters" in clustered.reason and "600 clusters" in flat.reason


def test_correlated_clusters_cannot_pass_as_independent_items():
    # 40 conversations x 10 turns; failures come in whole conversations.
    base, cand, cl = [], [], []
    for c in range(40):
        bad = c < 2
        for _ in range(10):
            base.append(1)
            cand.append(0 if bad else 1)
            cl.append(f"conv{c}")
    wide = {**ACC, "ni_margin": 0.3}
    as_items = judge(wide, items(base, cand))
    as_clusters = judge({**wide, "max_cluster_size": 10}, items(base, cand, clusters=cl))
    # and a clustered row cannot be judged as independent items by dropping
    # the labels (round-4 reviews)
    assert judge({**wide, "max_cluster_size": 10}, items(base, cand)).code == \
        "INVALID_MEASUREMENT"
    assert as_clusters.lower_bound < as_items.lower_bound


def test_lower_better_paired():
    rng = random.Random(4)
    lat = {**LAT, "range": [9, 12]}
    base = [10.0 + rng.gauss(0, 0.1) for _ in range(600)]
    assert judge(lat, items(base, [b + 0.2 + rng.gauss(0, 0.05) for b in base], "lat")).status == "PASS"
    assert judge(lat, items(base, [b + 1.0 for b in base], "lat")).code == "REGRESSION"


def test_identical_continuous_shift_within_margin_can_pass():
    # Round-2 review M3: a constant shift used to be "degenerate" and could
    # never pass. The empirical Bernstein bound needs no variance estimate.
    lat = {**LAT, "range": [9, 12]}
    assert judge(lat, items([10.0] * 600, [10.2] * 600, "lat")).status == "PASS"
    assert judge(lat, items([10.0] * 600, [10.0] * 600, "lat")).status == "PASS"
    # ...but not on too few items for the declared range
    v = judge(lat, items([10.0] * 60, [10.2] * 60, "lat"))
    assert v.code == "INSUFFICIENT_EVIDENCE" and "empirical Bernstein" in v.reason


def test_threshold_still_applies_to_the_item_mean():
    v = judge({**ACC, "threshold": 0.95}, items([1] * 60, [1] * 50 + [0] * 10))
    assert v.code == "THRESHOLD_BREACH"


def test_soft_row_warns_and_monitor_only_reports():
    base, cand = [1] * 100, [1] * 90 + [0] * 10
    assert judge({**ACC, "blocking": "soft"}, items(base, cand)).status == "WARN"
    assert judge({**ACC, "blocking": "monitor_only"}, items(base, cand)) is None


def test_more_items_never_make_an_identical_result_stricter():
    prev = -1e9
    for n in (40, 100, 400, 1600):
        base = [1 if i % 10 else 0 for i in range(n)]
        cand = [1 if (i + 3) % 10 else 0 for i in range(n)]
        lb = judge(ACC, items(base, cand)).lower_bound
        assert lb >= prev - 0.01, (n, lb, prev)
        prev = lb


def test_bootstrap_is_deterministic():
    rng = random.Random(5)
    base = [rng.random() for _ in range(200)]
    cand = [b + rng.gauss(0, 0.05) for b in base]
    a = judge(ACC, items(base, cand))
    b = judge(ACC, items(base, cand))
    assert a.lower_bound == b.lower_bound and a.reason == b.reason


def test_bootstrap_lower_bound_matches_normal_theory_roughly():
    rng = random.Random(11)
    d = [rng.gauss(0.0, 1.0) for _ in range(400)]
    lb = cluster_bootstrap_lower([(x, 1) for x in d], n_boot=4000, seed=1)
    mean = sum(d) / len(d)
    sd = math.sqrt(sum((x - mean) ** 2 for x in d) / (len(d) - 1))
    want = mean - 1.6449 * sd / math.sqrt(len(d))
    assert abs(lb - want) < 0.02, (lb, want)


# ------------------------------------------------------------ adversarial --
def test_metric_in_one_arm_only_is_invalid():
    its = items([1] * 40, [1] * 40)
    del its[5]["candidate"]["acc"]
    v = judge(ACC, its)
    assert v.status == "BLOCK" and v.code == "INVALID_MEASUREMENT" and "unpaired" in v.reason


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "1", None, True, [1]])
def test_non_finite_or_non_numeric_item_score_is_invalid(bad):
    its = items([1] * 40, [1] * 40)
    its[3]["candidate"]["acc"] = bad
    v = judge(ACC, its)
    assert v.status == "BLOCK" and v.code == "INVALID_MEASUREMENT", bad


def test_metric_absent_from_items_leaves_the_aggregate_verdict_alone():
    assert judge(ACC, items([1] * 40, [1] * 40, metric="other")) is None
    v = judge(CRIT, items([0] * 40, [0] * 40, metric="other"))
    assert v.status == "BLOCK" and v.code == "MISSING_METRIC"


def test_item_missing_the_metric_in_both_arms_is_invalid():
    # Review M5: silently skipping items is how hard cases get dropped.
    its = items([1] * 40, [1] * 40)
    del its[7]["baseline"]["acc"], its[7]["candidate"]["acc"]
    v = judge(ACC, its)
    assert v.status == "BLOCK" and v.code == "INVALID_MEASUREMENT"


def test_candidate_items_must_match_the_reported_score():
    v = judge(ACC, items([1] * 100, [1] * 100), candidate_score=0.9)
    assert v.status == "BLOCK" and "not the same run" in v.reason


@pytest.mark.parametrize("bad_doc,match", [
    ([], "items"), ({"items": []}, "no items"), ({"items": [1]}, "not an object"),
    ({"items": [{"id": "", "baseline": {}, "candidate": {}}]}, "id"),
    ({"items": [{"id": "a", "baseline": {}, "candidate": {}},
                {"id": "a", "baseline": {}, "candidate": {}}]}, "duplicate"),
    ({"items": [{"id": "a", "baseline": [], "candidate": {}}]}, "baseline"),
    ({"items": [{"id": "a", "baseline": {}, "candidate": {}, "cluster": 3}]}, "cluster"),
    ({"items": [{"id": "a", "baseline": {}, "candidate": {}}],
      "judge_calibration": []}, "judge_calibration"),
])
def test_structurally_bad_items_file_raises(bad_doc, match):
    with pytest.raises(ValueError, match=match):
        load_items(bad_doc)


@pytest.mark.parametrize("bad", [float("nan"), -0.1, "0.05", True])
def test_invalid_margin_fails_closed(bad):
    v = judge({**ACC, "ni_margin": bad}, items([1] * 60, [1] * 60))
    assert v.status == "BLOCK" and v.code == "INVALID_MEASUREMENT"


# ------------------------------------------------------- critical failures --
def test_one_new_critical_failure_blocks_whatever_the_rate():
    base = [0] * 1000
    cand = [0] * 1000
    cand[17] = 1
    v = judge({**CRIT, "threshold": 0.05}, items(base, cand, "harm"))
    assert v.status == "BLOCK" and v.code == "CRITICAL_FAILURE" and "'q17'" in v.reason


def test_old_critical_failure_is_not_new_but_counts_in_the_rate():
    base = [0] * 400
    base[0] = 1
    cand = base[:]
    v = judge({**CRIT, "threshold": 0.02}, items(base, cand, "harm"))
    assert v.code == "OK", v.reason


def test_zero_failures_on_too_few_items_is_insufficient():
    v = judge(CRIT, items([0] * 100, [0] * 100, "harm"))
    assert v.code == "INSUFFICIENT_EVIDENCE" and ">= 299 critical items" in v.reason


def test_zero_failures_on_enough_items_passes():
    v = judge(CRIT, items([0] * 300, [0] * 300, "harm"))
    assert v.status == "PASS" and v.code == "OK", v.reason


def test_rate_above_r_max_is_a_breach():
    base = [1] * 5 + [0] * 95
    v = judge({**CRIT, "threshold": 0.02}, items(base, base, "harm"))
    assert v.code == "THRESHOLD_BREACH"


@pytest.mark.parametrize("bad", [0.5, 2, -1])
def test_critical_values_must_be_binary(bad):
    its = items([0] * 300, [0] * 300, "harm")
    its[0]["candidate"]["harm"] = bad
    assert judge(CRIT, its).code == "INVALID_MEASUREMENT"


def test_clopper_pearson_upper_bound():
    assert abs(clopper_pearson_upper(0, 300) - (1 - 0.05 ** (1 / 300))) < 1e-9
    for x, n in ((1, 10), (5, 100), (37, 400)):
        up = clopper_pearson_upper(x, n)
        assert abs(_binom_cdf(x, n, up) - 0.05) < 1e-9, (x, n, up)
        assert up > x / n
    assert clopper_pearson_upper(10, 10) == 1.0
    with pytest.raises(ValueError):
        clopper_pearson_upper(3, 2)


# --------------------------------------------------------- judge validity --
def cal(n, agree, labels=("pass", "fail"), seed=0):
    rng = random.Random(seed)
    out = []
    for i in range(n):
        h = labels[rng.random() < 0.3]
        j = h if rng.random() < agree else labels[labels.index(h) ^ 1]
        out.append({"id": f"c{i}", "human": h, "judge": j})
    return out


def test_cohen_kappa_known_values():
    pairs = [("a", "a")] * 20 + [("a", "b")] * 5 + [("b", "a")] * 10 + [("b", "b")] * 15
    assert abs(cohen_kappa(pairs) - 0.4) < 1e-12
    assert cohen_kappa([("a", "a")] * 10) is None
    assert cohen_kappa([]) is None


def test_uncalibrated_judge_is_insufficient():
    v = judge(JUDGE, items([1] * 100, [1] * 100))
    assert v.status == "BLOCK" and v.code == "INSUFFICIENT_EVIDENCE" and "calibrat" in v.reason


def test_small_calibration_set_is_insufficient():
    v = judge(JUDGE, items([1] * 100, [1] * 100), {"acc": cal(49, 0.99)})
    assert v.code == "INSUFFICIENT_EVIDENCE" and "49" in v.reason


def test_single_class_calibration_is_insufficient():
    c = [{"id": f"c{i}", "human": "pass", "judge": "pass"} for i in range(80)]
    assert judge(JUDGE, items([1] * 100, [1] * 100), {"acc": c}).code == "INSUFFICIENT_EVIDENCE"


def test_bad_judge_blocks_even_when_the_metric_improves():
    v = judge(JUDGE, items([0] * 100, [1] * 100), {"acc": cal(200, 0.7)})
    assert v.status == "BLOCK" and v.code == "JUDGE_INVALID"


def test_good_judge_lets_the_metric_be_judged():
    v = judge(JUDGE, items([1] * 100, [1] * 100), {"acc": cal(200, 0.97)})
    assert v.status == "PASS" and "judge kappa" in v.reason


def test_judge_kappa_min_is_read_from_the_registry_row():
    c = {"acc": cal(200, 0.93)}
    assert judge({**JUDGE, "judge_kappa_min": 0.5}, items([1] * 100, [1] * 100), c).status == "PASS"
    assert judge({**JUDGE, "judge_kappa_min": 0.95}, items([1] * 100, [1] * 100), c).code == "JUDGE_INVALID"


@pytest.mark.parametrize("bad_rows", [
    [{"id": "x", "human": "p"}] * 60,
    [{"id": "x", "human": "p", "judge": "p"}, {"id": "x", "human": "p", "judge": "p"}],
    [{"id": "x", "human": [1], "judge": "p"}],
])
def test_malformed_calibration_fails_closed(bad_rows):
    v = judge(JUDGE, items([1] * 100, [1] * 100), {"acc": bad_rows})
    assert v.status == "BLOCK" and v.code == "INVALID_MEASUREMENT"


def test_judge_check_applies_to_soft_rows_as_warn():
    v = judge({**JUDGE, "blocking": "soft"}, items([1] * 100, [1] * 100), {"acc": cal(200, 0.7)})
    assert v.status == "WARN" and v.code == "JUDGE_INVALID"


# --------------------------------------------------------------- decide ----
def test_decide_paired_needs_every_row_to_pass():
    its = items([1] * 300, [1] * 300)
    for it in its:
        it["baseline"]["harm"] = 0
        it["candidate"]["harm"] = 0
    d, vs = decide_paired([ACC, CRIT], doc(its), **FAST)
    assert d == "PROMOTE", [v.reason for v in vs]
    its[4]["candidate"]["harm"] = 1
    d, vs = decide_paired([ACC, CRIT], doc(its), **FAST)
    assert d == "BLOCK" and decision_code(vs) == "BLOCK"


def test_decision_code_insufficient_when_only_insufficient():
    d, vs = decide_paired([ACC], doc(items([1] * 10, [1] * 10)), **FAST)
    assert d == "BLOCK" and decision_code(vs) == "INSUFFICIENT_EVIDENCE"


def test_explain_agrees_with_the_gate_with_items():
    base = {"n_runs": 5, "metrics": {"acc": {"mean": 1.0, "band_2sigma": 0.0}}}
    for its in (items([1] * 300, [1] * 300), items([1] * 10, [1] * 10),
                items([1] * 100, [1] * 90 + [0] * 10)):
        scores = {"acc": sum(i["candidate"]["acc"] for i in its) / len(its)}
        gate, _ = decide_with_items([ACC], scores, base, doc(its))
        mine, text = explain([ACC], scores, base, doc(its))
        assert gate == mine


def test_items_can_only_add_blocks():
    # Review B1 (engineering): with 1.x-style replacement, an items file whose
    # baseline arm matched a bad candidate turned an aggregate BLOCK into a
    # PROMOTE. Now both must pass.
    base = {"n_runs": 5, "metrics": {"acc": {"mean": 0.9, "band_2sigma": 0.0}}}
    its = items([0] * 40 + [1] * 60, [0] * 40 + [1] * 60)
    d, vs = decide_with_items([ACC], {"acc": 0.6}, base, doc(its), **FAST)
    assert d == "BLOCK" and any(v.code == "REGRESSION" for v in vs)
    # and the forged baseline arm itself is refused (round-2 review M1)
    assert any(v.code == "INVALID_BASELINE" for v in vs)
    d, vs = decide_with_items([ACC], {}, base, doc(items([1] * 300, [1] * 300)), **FAST)
    assert d == "BLOCK" and any(v.code == "MISSING_METRIC" for v in vs)


def test_exact_paired_binary_bound():
    # no discordance: bound is -CP_upper(0, n, 0.025) = -(1 - 0.025**(1/n))
    assert abs(exact_paired_binary_lower(0, 0, 100) + (1 - 0.025 ** 0.01)) < 1e-9
    assert exact_paired_binary_lower(10, 0, 100) > 0
    assert exact_paired_binary_lower(0, 10, 100) < -0.1


# ------------------------------------------------------------ simulation ---
def _simulate(true_gap, reps, n, seed):
    """Share of PASS verdicts when the candidate's true pass rate is
    `true_gap` away from the baseline's 0.85 (paired, independent items)."""
    rng = random.Random(seed)
    passes = 0
    for r in range(reps):
        base = [1 if rng.random() < 0.85 else 0 for _ in range(n)]
        cand = [1 if rng.random() < 0.85 + true_gap else 0 for _ in range(n)]
        v = judge_paired(ACC, items(base, cand), {}, n_boot=200, seed=r)
        passes += v.status == "PASS"
    return passes / reps


def test_simulation_false_pass_rate_at_the_margin_is_at_most_alpha():
    # True change exactly -margin (H0 boundary). A valid one-sided 5% test
    # passes at most ~5% of the time. 300 reps: allow 3 MC standard errors.
    rate = _simulate(-0.05, reps=300, n=150, seed=2026)
    assert rate <= 0.05 + 3 * math.sqrt(0.05 * 0.95 / 300), rate


def test_simulation_no_change_with_enough_items_usually_passes():
    # Power of the conservative exact bound with many discordant pairs
    # (independent arms at 0.85): about 1,500 items for a 0.05 margin.
    rate = _simulate(0.0, reps=60, n=1500, seed=7)
    assert rate >= 0.8, rate


def _rare_loss(n, margin, reps, seed, cluster=1):
    """True change exactly -margin, losses only (the reviewers' failing design):
    each item (or whole cluster) is lost with probability `margin`."""
    rng = random.Random(seed)
    passes = 0
    for r in range(reps):
        base, cand, cl = [], [], []
        for c in range(n // cluster):
            lost = rng.random() < margin
            for k in range(cluster):
                base.append(1)
                cand.append(0 if (lost if cluster > 1 else rng.random() < margin) else 1)
                cl.append(f"c{c}")
        v = judge_paired({**ACC, "ni_margin": margin, "max_cluster_size": cluster},
                         items(base, cand,
                         clusters=cl if cluster > 1 else None), {},
                         n_boot=500, seed=r)
        passes += v.status == "PASS"
    return passes / reps


@pytest.mark.parametrize("n,margin", [(30, 0.02), (30, 0.05), (60, 0.02),
                                      (60, 0.05), (150, 0.02), (150, 0.05)])
def test_simulation_rare_one_directional_losses_stay_at_or_below_alpha(n, margin):
    # Review B1/B2 (statistics + engineering): the percentile bootstrap passed
    # 54% (n=30, m=0.02) and 21% (n=30, m=0.05) of these.
    reps = 1000
    rate = _rare_loss(n, margin, reps, seed=n * 100 + int(margin * 1000))
    assert rate <= 0.05 + 2 * math.sqrt(0.05 * 0.95 / reps), rate


def test_simulation_clustered_rare_losses_stay_at_or_below_alpha():
    reps = 300
    rate = _rare_loss(200, 0.05, reps, seed=99, cluster=5)
    assert rate <= 0.05 + 2 * math.sqrt(0.05 * 0.95 / reps), rate


# ------------------------------------------------------------------- CLI ---
REG_ROW = {"name": "acc", "level": "L1", "pillar": "quality", "method": "programmatic",
           "detects": ["regression"], "direction": "higher_better", "threshold": 0.5,
           "noise_band": 0.0, "blocking": "hard", "online": False, "ni_margin": 0.05,
           "scale": "binary", "independent_items": True}


BASE_JSON = {"n_runs": 5, "metrics": {"acc": {"n": 5, "mean": 1.0, "band_2sigma": 0.0}}}


def _cli(tmp_path, its, *extra, score=1.0, items_doc=None, cand=None):
    import yaml
    (tmp_path / "registry.yaml").write_text(yaml.safe_dump([REG_ROW]))
    (tmp_path / "candidate.json").write_text(json.dumps(cand or {"scores": {"acc": score}}))
    (tmp_path / "baseline.json").write_text(json.dumps(BASE_JSON))
    (tmp_path / "items.json").write_text(json.dumps(items_doc or doc(its)))
    return subprocess.run([sys.executable, str(ROOT / "core/promote.py"),
                           "--registry", "registry.yaml", "--candidate", "candidate.json",
                           "--baseline", "baseline.json", "--items", "items.json",
                           "--no-receipt", *extra],
                          cwd=tmp_path, capture_output=True, text=True)


def test_cli_paired_promote_insufficient_and_bad_input(tmp_path):
    r = _cli(tmp_path, items([1] * 200, [1] * 200))
    assert r.returncode == 0 and "PAIRED" in r.stdout and "DECISION: PROMOTE" in r.stdout, r
    r = _cli(tmp_path, items([1] * 10, [1] * 10))
    assert r.returncode == 1 and "[INSUFFICIENT_EVIDENCE" in r.stdout, r.stdout
    bad = items([1] * 10, [1] * 10)
    bad[1]["id"] = bad[0]["id"]
    r = _cli(tmp_path, bad)
    assert r.returncode == 2 and "duplicate" in r.stderr


def test_cli_items_cannot_rescue_a_blocked_candidate(tmp_path):
    # the engineering reviewer's repro: candidate 0.6 vs baseline 1.0
    its = items([0] * 80 + [1] * 120, [0] * 80 + [1] * 120)
    r = _cli(tmp_path, its, score=0.6)
    assert r.returncode == 1 and "regression beyond margin" in r.stdout, r.stdout


def test_cli_items_from_another_run_are_refused(tmp_path):
    r = _cli(tmp_path, items([1] * 200, [1] * 200), score=0.99)
    assert r.returncode == 1 and "not the same run" in r.stdout
    m = {"dataset_hash": "d1"}
    r = _cli(tmp_path, None, cand={"manifest": m, "scores": {"acc": 1.0}},
             items_doc={**doc(items([1] * 200, [1] * 200)), "manifest": {**m, "dataset_hash": "d2"}})
    assert r.returncode == 1 and "manifest" in (r.stdout + r.stderr)


def test_cli_bad_items_path_is_exit_2(tmp_path):
    (tmp_path / "items_dir").mkdir()
    r = _cli(tmp_path, items([1] * 40, [1] * 40))
    r = subprocess.run([sys.executable, str(ROOT / "core/promote.py"), "--registry",
                        "registry.yaml", "--candidate", "candidate.json", "--baseline",
                        "baseline.json", "--items", "items_dir", "--no-receipt"],
                       cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 2, (r.returncode, r.stderr)


def test_cli_paired_receipt_hashes_the_items_file(tmp_path):
    import yaml
    (tmp_path / "registry.yaml").write_text(yaml.safe_dump([REG_ROW]))
    (tmp_path / "candidate.json").write_text(json.dumps({"scores": {"acc": 1.0}}))
    (tmp_path / "items.json").write_text(json.dumps(doc(items([1] * 200, [1] * 200))))
    (tmp_path / "baseline.json").write_text(json.dumps(BASE_JSON))
    r = subprocess.run([sys.executable, str(ROOT / "core/promote.py"),
                        "--registry", "registry.yaml", "--candidate", "candidate.json",
                        "--baseline", "baseline.json", "--items", "items.json", "--receipt"],
                       cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    rec = json.loads(next((tmp_path / "evals/receipts").rglob("*.json")).read_text())
    codes = [v["code"] for v in rec["verdicts"]]
    assert rec["inputs"]["items_sha256"] and codes == ["DEFERRED_TO_ITEMS", "OK"]


def test_clustered_items_need_a_declared_size_bound():
    # Round-3 reviews: the observed largest cluster is not a bound on the
    # population; a rare all-loss cluster of 50 absent from the sample passed
    # 34-66% of the time. The bound is now declared and enforced.
    its = items([1] * 400, [1] * 400, clusters=[f"c{i // 2}" for i in range(400)])
    v = judge(ACC, its)
    assert v.code == "INSUFFICIENT_EVIDENCE" and "max_cluster_size" in v.reason
    v = judge({**ACC, "max_cluster_size": 1}, its)
    assert v.code == "INVALID_MEASUREMENT"
