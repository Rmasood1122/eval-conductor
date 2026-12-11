"""EVAL-NC-001 round 3: regression tests for every fail-open found by the
independent engineering and statistical reviews of eb48e86. Each test is the
reviewer's reproduction (or the closest deterministic stand-in)."""
import json
import math
import random
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))

from paired import (decide_with_items, eb_ratio_lower,         # noqa: E402
                    eb_ratio_passes, judge_check, judge_paired)
from registry_diff_lint import diff_rows                       # noqa: E402
from registry_lint import lint_registry                        # noqa: E402

ACC = {"name": "acc", "direction": "higher_better", "threshold": 0.0,
       "blocking": "hard", "noise_band": 0.0, "ni_margin": 0.05, "scale": "binary",
       "independent_items": True}
CONT = {"name": "score", "direction": "higher_better", "threshold": 0.0,
        "blocking": "hard", "noise_band": 0.0, "ni_margin": 0.05, "range": [0, 1],
        "independent_items": True}
HARM = {"name": "harm", "direction": "lower_better", "threshold": 0.05,
        "blocking": "hard", "noise_band": 0.01, "critical": True,
        "independent_items": True}
ALPHA_CAP = lambda reps: 0.05 + 2 * math.sqrt(0.05 * 0.95 / reps)  # noqa: E731


def items(base, cand, metric="acc", clusters=None):
    out = []
    for i, (b, c) in enumerate(zip(base, cand)):
        it = {"id": f"q{i}", "baseline": {metric: b}, "candidate": {metric: c}}
        if clusters:
            it["cluster"] = clusters[i]
        out.append(it)
    return out


def cal(n, agree, seed=0):
    rng = random.Random(seed)
    out = []
    for i in range(n):
        h = "fail" if rng.random() < 0.3 else "pass"
        j = h if rng.random() < agree else ("pass" if h == "fail" else "fail")
        out.append({"id": f"c{i}", "human": h, "judge": j})
    return out


# ------------------------------------------- engineering B1: calibration ----
REG_JUDGE = {"name": "acc", "level": "L1", "pillar": "quality", "method": "llm_judge",
             "detects": ["regression"], "direction": "higher_better",
             "threshold": 0.5, "noise_band": 0.05, "blocking": "hard",
             "online": False, "scale": "binary"}


def _run(tmp_path, tool, *extra, registry=None, baseline=None, cand=None,
         items_doc=None, calib=None):
    import yaml
    (tmp_path / "registry.yaml").write_text(yaml.safe_dump(registry or [REG_JUDGE]))
    (tmp_path / "candidate.json").write_text(
        cand if isinstance(cand, str) else json.dumps(cand or {"scores": {"acc": 0.9}}))
    if baseline is not None:
        (tmp_path / "baseline.json").write_text(
            baseline if isinstance(baseline, str) else json.dumps(baseline))
    args = [sys.executable, str(ROOT / "core" / tool), "--registry", "registry.yaml",
            "--candidate", "candidate.json", "--baseline", "baseline.json"]
    if tool == "promote.py":
        args.append("--no-receipt")
    if items_doc is not None:
        (tmp_path / "items.json").write_text(
            items_doc if isinstance(items_doc, str) else json.dumps(items_doc))
        args += ["--items", "items.json"]
    if calib is not None:
        (tmp_path / "cal.json").write_text(json.dumps(calib))
        args += ["--judge-calibration", "cal.json"]
    return subprocess.run(args + list(extra), cwd=tmp_path, capture_output=True,
                          text=True)


@pytest.mark.parametrize("tool", ["promote.py", "explain.py"])
def test_items_file_cannot_certify_its_own_judge(tmp_path, tool):
    base = {"n_runs": 5, "metrics": {"acc": {"n": 5, "mean": 0.9, "band_2sigma": 0}}}
    bad_judge = cal(200, 0.45)
    r = _run(tmp_path, tool, baseline=base, calib={"acc": bad_judge})
    assert r.returncode == 1 and "judge not valid" in r.stdout
    # the reviewer's evil items file: a perfect self-made calibration
    evil = {"items": [{"id": "x", "baseline": {"zz": 1}, "candidate": {"zz": 1}}],
            "judge_calibration": {"acc": [{"id": f"e{i}", "human": h, "judge": h}
                                          for i, h in enumerate(["pass", "fail"] * 30)]}}
    r = _run(tmp_path, tool, baseline=base, calib={"acc": bad_judge}, items_doc=evil)
    assert r.returncode == 2 and "judge_calibration" in r.stderr, (r.stdout, r.stderr)
    assert "PROMOTE" not in r.stdout


def test_items_file_with_no_registry_metric_is_refused(tmp_path):
    base = {"n_runs": 5, "metrics": {"acc": {"n": 5, "mean": 0.9, "band_2sigma": 0.02}}}
    r = _run(tmp_path, "promote.py", baseline=base, calib={"acc": cal(200, 0.98)},
             items_doc={"items": [{"id": "x", "baseline": {"zz": 1},
                                   "candidate": {"zz": 1}}]})
    assert r.returncode == 2 and "no item carries any registry metric" in r.stderr


# --------------------------------- engineering M1: forged baseline arm ------
def test_forged_baseline_arm_on_a_critical_row_is_refused():
    base = {"n_runs": 5, "metrics": {"harm": {"n": 5, "mean": 0.0, "band_2sigma": 0.0}}}
    cand = [0] * 158 + [1]
    honest = items([0] * 159, cand, "harm")
    forged = items([0] * 158 + [1], cand, "harm")   # "the baseline failed it too"
    score = {"harm": 1 / 159}
    d, vs = decide_with_items([HARM], score, base, {"items": honest})
    assert d == "BLOCK" and any(v.code == "CRITICAL_FAILURE" for v in vs)
    d, vs = decide_with_items([HARM], score, base, {"items": forged})
    assert d == "BLOCK" and any(v.code == "INVALID_BASELINE" for v in vs), \
        [(v.code, v.reason) for v in vs]


# --------------------- statistics M2: binary is declared, never inferred ----
def test_binary_scale_rejects_other_values_and_undeclared_rows_are_insufficient():
    v = judge_paired(ACC, items([100] * 200, [100] * 200), {})
    assert v.code == "INVALID_MEASUREMENT" and "scale: binary" in v.reason
    v = judge_paired(ACC, items([1] * 199 + [0.5], [1] * 200), {})
    assert v.code == "INVALID_MEASUREMENT"
    undeclared = {k: v for k, v in ACC.items() if k != "scale"}
    v = judge_paired(undeclared, items([1] * 200, [1] * 200), {})
    assert v.code == "INSUFFICIENT_EVIDENCE" and "range" in v.reason
    v = judge_paired(CONT, items([0.5] * 200, [1.5] * 200, "score"), {})
    assert v.code == "INVALID_MEASUREMENT" and "outside the declared range" in v.reason


def test_lint_scale_range_deterministic_and_reserved_names():
    row = {"name": "acc", "level": "L1", "pillar": "quality", "method": "programmatic",
           "detects": ["x"], "direction": "higher_better", "threshold": 0.5,
           "noise_band": 0.0, "blocking": "hard", "online": False}
    assert lint_registry([{**row, "scale": "binary"}]) == []
    assert lint_registry([{**row, "range": [0, 1]}]) == []
    assert lint_registry([{**row, "deterministic": True}]) == []
    assert lint_registry([{**row, "scale": "0-100"}])
    assert lint_registry([{**row, "range": [1, 0]}])
    assert lint_registry([{**row, "range": [0, float("inf")]}])
    assert lint_registry([{**row, "scale": "binary", "range": [0, 1]}])
    assert lint_registry([{**row, "deterministic": "yes"}])
    assert lint_registry([{**row, "name": "acc__n"}])
    assert lint_registry([{**row, "max_cluster_size": 10}]) == []
    assert lint_registry([{**row, "max_cluster_size": 0}])
    assert lint_registry([{**row, "max_cluster_size": True}])


@pytest.mark.parametrize("old,new,field", [
    ({}, {"deterministic": True}, "deterministic"),
    ({"range": [0, 10]}, {"range": [0, 1]}, "range"),
    ({"scale": "binary"}, {"range": [0, 1]}, "scale"),
    ({}, {"band_method": "mad"}, "band_method"),
    ({"max_cluster_size": 20}, {"max_cluster_size": 5}, "max_cluster_size"),
])
def test_diff_lint_flags_round3_weakenings(old, new, field):
    base = {"name": "m", "direction": "higher_better", "threshold": 0.5,
            "noise_band": 0.0, "blocking": "hard"}
    ch = [c for c in diff_rows({**base, **old}, {**base, **new}) if c.field == field]
    assert ch and ch[0].kind == "WEAKENING", ch


# ------------------------------------------- engineering m3: kappa bar ------
@pytest.mark.parametrize("bad", [float("nan"), -1, 0, 1.5, "0.6"])
def test_invalid_kappa_bar_fails_closed_even_without_lint(bad):
    code, _ = judge_check({"name": "acc", "judge_kappa_min": bad},
                          {"acc": cal(200, 0.5)})
    assert code == "INVALID_MEASUREMENT"


# --------------------- engineering m1/m2/m7: bad input and warnings ---------
def test_huge_int_and_deep_nesting_exit_2(tmp_path):
    row = {**REG_JUDGE, "method": "programmatic"}
    r = _run(tmp_path, "promote.py", registry=[row],
             cand='{"scores": {"acc": ' + "9" * 5000 + "}}")
    assert r.returncode == 2, (r.returncode, r.stderr)
    base = {"n_runs": 5, "metrics": {"acc": {"n": 5, "mean": 0.9, "band_2sigma": 0.02}}}
    r = _run(tmp_path, "promote.py", registry=[row], baseline=base,
             items_doc="[" * 100000 + "]" * 100000)
    assert r.returncode == 2, (r.returncode, r.stderr)


def test_explain_matches_gate_exit_codes_on_bad_input(tmp_path):
    row = {**REG_JUDGE, "blocking": "soft"}
    base = {"n_runs": 5, "metrics": {"acc": {"n": 5, "mean": 0.9, "band_2sigma": 0.02}}}
    for tool in ("promote.py", "explain.py"):
        r = _run(tmp_path, tool, registry=[row], baseline=base, calib=[1, 2])
        assert r.returncode == 2, (tool, r.returncode, r.stdout)
        r = _run(tmp_path, tool, registry=[row], baseline="{not json")
        assert r.returncode == 2 and "Traceback" not in r.stderr, (tool, r.stderr)


def test_items_without_baseline_warns(tmp_path):
    row = {**REG_JUDGE, "method": "programmatic"}
    r = _run(tmp_path, "promote.py", registry=[row], cand={"scores": {"acc": 1.0}},
             items_doc={"items": items([1] * 100, [1] * 100)})
    assert "WARNING: no baseline found" in r.stdout


def test_receipt_records_the_judge_calibration(tmp_path):
    base = {"n_runs": 5, "metrics": {"acc": {"n": 5, "mean": 0.9, "band_2sigma": 0.0}}}
    row = {**REG_JUDGE, "deterministic": True}
    r = _run(tmp_path, "promote.py", registry=[row], baseline=base,
             calib={"acc": cal(200, 0.98)})
    assert r.returncode == 0, r.stdout + r.stderr
    r = subprocess.run([sys.executable, str(ROOT / "core/promote.py"), "--registry",
                        "registry.yaml", "--candidate", "candidate.json", "--baseline",
                        "baseline.json", "--judge-calibration", "cal.json", "--receipt"],
                       cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    rec = json.loads(next((tmp_path / "evals/receipts").rglob("*.json")).read_text())
    assert rec["inputs"]["judge_calibration_sha256"], rec["inputs"]


# ------------------ zero band + --items: a deferred row needs item evidence --
def test_deferred_row_without_item_results_is_insufficient():
    base = {"n_runs": 5, "metrics": {"acc": {"n": 5, "mean": 1.0, "band_2sigma": 0.0},
                                     "other": {"n": 5, "mean": 1.0, "band_2sigma": 0.0}}}
    other = {**ACC, "name": "other"}
    d, vs = decide_with_items([ACC, other], {"acc": 1.0, "other": 1.0}, base,
                              {"items": items([1] * 200, [1] * 200)})
    codes = {(v.metric, v.code) for v in vs}
    assert d == "BLOCK" and ("other", "INSUFFICIENT_EVIDENCE") in codes
    assert ("acc", "OK") in codes


# -------------- statistics B2 / M1: bounded-range bound, rare large losses --
def _sim(draw, n, reps, spec, seed, clusters_of=None):
    rng = random.Random(seed)
    passes = 0
    for _ in range(reps):
        base, cand, cl = [], [], []
        for c in range(n):
            for k in range(clusters_of(rng) if clusters_of else 1):
                b, cc = draw(rng, k)
                base.append(b)
                cand.append(cc)
                cl.append(f"c{c}")
        v = judge_paired(spec, items(base, cand, spec["name"],
                                     clusters=cl if clusters_of else None), {})
        passes += v.status == "PASS"
    return passes / reps


def test_eb_bound_is_exact_on_known_values():
    # zero variance: bound = mean - slack; slack = 7 W ln(2/a) / (3(k-1))
    k, m = 400, 0.0
    lb = eb_ratio_lower([(m, 1)] * k, 1.0)
    slack = 7 * 2 * math.log(40) / (3 * (k - 1))
    assert abs(lb - (m - slack)) < 1e-9
    assert eb_ratio_passes([(0.0, 1)] * k, 1.0, slack + 1e-9)
    assert not eb_ratio_passes([(0.0, 1)] * k, 1.0, slack - 1e-9)


@pytest.mark.parametrize("design", ["left_skew", "mixture"])
def test_rare_large_losses_on_continuous_scores_stay_below_alpha(design):
    # Round-2 statistical review B2: 10-24% false PASS with the bootstrap/t.
    margin = 0.05

    # Baselines sit in [0.85, 0.95] so no loss is clipped at 0 and the true
    # mean change is -margin (mixture exactly; left-skew up to the 0.8 cap).
    def draw(rng, _k):
        b = rng.uniform(0.85, 0.95)
        if design == "mixture":   # 0.8 loss with p = margin/0.8, plus noise
            d = (-0.8 if rng.random() < margin / 0.8 else 0.0) \
                + max(-0.04, min(0.04, rng.gauss(0, 0.01)))
        else:                     # left-skew: -(lognormal) rescaled to mean -margin
            d = -min(0.8, rng.lognormvariate(0, 1) * margin / math.exp(0.5))
        return b, b + d

    reps = 150
    rate = _sim(draw, 600, reps, {**CONT, "ni_margin": margin}, seed=11)
    assert rate <= ALPHA_CAP(reps), rate


def test_size_linked_cluster_losses_stay_below_alpha():
    # Round-2 statistical review M1: 90% singletons, 10% clusters of 50, the big
    # clusters lose; the cluster-count exact bound passed 56% at the margin.
    margin = 0.05

    def sizes(rng):
        return 50 if rng.random() < 0.1 else 1

    reps = 100
    # build directly: item-weighted loss share = margin, all in big clusters
    rng = random.Random(5)
    passes = 0
    for _ in range(reps):
        base, cand, cl = [], [], []
        for c in range(300):
            s = sizes(rng)
            # big clusters hold ~85% of items; lose them w.p. making mean loss = margin
            lost = s > 1 and rng.random() < margin * (0.1 * 50 + 0.9) / (0.1 * 50)
            for _k in range(s):
                base.append(1)
                cand.append(0 if lost else 1)
                cl.append(f"c{c}")
        v = judge_paired({**ACC, "ni_margin": margin, "max_cluster_size": 50},
                         items(base, cand, clusters=cl), {})
        passes += v.status == "PASS"
    assert passes / reps <= ALPHA_CAP(reps), passes / reps


def test_unchanged_candidate_with_enough_items_passes():
    # power check for the bounded path: identical arms, 0/1 with unequal clusters
    rng = random.Random(3)
    base, cl = [], []
    for c in range(800):
        for _ in range(rng.choice([1, 2, 3])):
            base.append(1 if rng.random() < 0.9 else 0)
            cl.append(f"c{c}")
    v = judge_paired({**ACC, "max_cluster_size": 3}, items(base, base, clusters=cl), {})
    assert v.status == "PASS" and "empirical Bernstein" in v.reason, v.reason


# ------------------------------------------------------ round 4 (a1480f9) --
@pytest.mark.parametrize("tool", ["promote.py", "explain.py"])
@pytest.mark.parametrize("bad", ["null", "[]", "0"])
def test_non_object_baseline_exits_2(tmp_path, tool, bad):
    # `null` used to read as "no baseline": regression detection off, PROMOTE.
    row = {**REG_JUDGE, "method": "programmatic", "ni_margin": 0.05}
    r = _run(tmp_path, tool, registry=[row], baseline=bad,
             cand={"scores": {"acc": 0.51}})
    assert r.returncode == 2 and "PROMOTE" not in r.stdout, (r.stdout, r.stderr)


@pytest.mark.parametrize("tool", ["promote.py", "explain.py"])
def test_more_bad_input_exits_2_without_traceback(tmp_path, tool):
    import yaml
    row = {**REG_JUDGE, "method": "programmatic"}
    cases = []
    (tmp_path / "regdir").mkdir()
    cases.append(["--registry", "regdir"])
    (tmp_path / "bad.yaml").write_text("- name: [unclosed\n")
    cases.append(["--registry", "bad.yaml"])
    (tmp_path / "huge.yaml").write_text(yaml.safe_dump([{**row, "threshold": 10 ** 400}]))
    cases.append(["--registry", "huge.yaml"])
    (tmp_path / "canddir").mkdir()
    cases.append(["--candidate", "canddir"])
    (tmp_path / "basedir").mkdir()
    cases.append(["--baseline", "basedir"])
    for extra in cases:
        r = _run(tmp_path, tool, *extra, registry=[row],
                 baseline={"n_runs": 5, "metrics": {"acc": {"n": 5, "mean": 0.9,
                                                             "band_2sigma": 0.02}}})
        assert r.returncode == 2 and "Traceback" not in r.stderr, (extra, r.stderr[-300:])


def test_rare_unseen_large_cluster_cannot_pass_with_a_declared_bound():
    # Round-3 statistical review MAJOR 2: one all-loss cluster of 50 with
    # p = 0.00105 per cluster, item-weighted change = -margin; 63-66% false PASS
    # at k = 400 when W used the observed largest cluster.
    margin, reps = 0.05, 200
    p_big = 0.00105
    rng = random.Random(21)
    passes = 0
    for _ in range(reps):
        base, cand, cl = [], [], []
        for c in range(400):
            big = rng.random() < p_big
            for _k in range(50 if big else 1):
                base.append(1)
                cand.append(0 if big else 1)
                cl.append(f"c{c}")
        v = judge_paired({**ACC, "ni_margin": margin, "max_cluster_size": 50},
                         items(base, cand, clusters=cl), {})
        passes += v.status == "PASS"
    assert passes / reps <= ALPHA_CAP(reps), passes / reps



# ------------------------------------------------------ round 5 (c5aa0fc) --
def test_null_baseline_entry_is_invalid_not_threshold_only():
    from compare import decide
    row = {**ACC, "threshold": 0.5}
    d, (v,) = decide([row], {"acc": 0.60}, {"n_runs": 10, "metrics": {"acc": None}})
    assert d == "BLOCK" and v.code == "INVALID_BASELINE"


@pytest.mark.parametrize("n_runs", [None, 1])
def test_binomial_row_needs_two_runs_too(n_runs):
    # Round-4 statistical F1: unknown / single run count dropped run noise and
    # binomial rows PASSed 14-42% of true regressions.
    from compare import judge_metric
    row = {**ACC, "item_uncertainty": "binomial", "ni_margin": 0.05}
    base = {"mean": 0.90, "band_2sigma": 0.30}
    v = judge_metric(row, 0.87, base, n_runs=n_runs, item_n=4000, base_item_n=4000)
    assert v.status == "BLOCK" and v.code == "INSUFFICIENT_EVIDENCE"


def test_run_noise_uses_t_at_runs_minus_one():
    from compare import judge_metric, t95
    row = {**ACC, "item_uncertainty": "binomial", "ni_margin": 1.0}
    base = {"mean": 0.5, "band_2sigma": 0.04, "n": 3}
    v = judge_metric(row, 0.5, base, item_n=1000, base_item_n=1000)
    var_run = 0.02 ** 2 * (1 + 1 / 3)
    var_item = (v.lower_bound / -t95(2)) ** 2 - var_run
    assert var_item > 0  # item variance included, q = t95(2) not Welch


def test_explain_names_a_metric_missing_from_the_baseline():
    from explain import explain
    _, t = explain([{**ACC, "threshold": 0.5}], {"acc": 0.9},
                   {"n_runs": 5, "metrics": {}})
    assert "did not report this metric" not in t and "baseline" in t


# ------------------------------------------------------ round 6 (dfa412a) --
def test_item_independence_must_be_declared():
    # Round-5 statistical review M1: binomial and exact paired paths assume
    # independent items; clustered losses passed 7.5-33% of the time.
    from compare import judge_metric
    plain = {k: v for k, v in ACC.items() if k != "independent_items"}
    v = judge_metric({**plain, "item_uncertainty": "binomial"}, 0.9,
                     {"mean": 0.9, "band_2sigma": 0.02, "n": 5},
                     item_n=1000, base_item_n=1000)
    assert v.code == "INSUFFICIENT_EVIDENCE" and "independent_items" in v.reason
    v = judge_paired(plain, items([1] * 400, [1] * 400), {})
    assert v.code == "INSUFFICIENT_EVIDENCE" and "independent_items" in v.reason


@pytest.mark.parametrize("old,new,field", [
    ({"max_cluster_size": 10}, {}, "max_cluster_size"),
    ({}, {"independent_items": True}, "independent_items"),
])
def test_diff_lint_flags_dropping_cluster_protection(old, new, field):
    base = {"name": "m", "direction": "higher_better", "threshold": 0.5,
            "noise_band": 0.0, "blocking": "hard"}
    ch = [c for c in diff_rows({**base, **old}, {**base, **new}) if c.field == field]
    assert ch and ch[0].kind == "WEAKENING", ch


def test_lint_independent_items():
    row = {"name": "acc", "level": "L1", "pillar": "quality", "method": "programmatic",
           "detects": ["x"], "direction": "higher_better", "threshold": 0.5,
           "noise_band": 0.0, "blocking": "hard", "online": False}
    assert lint_registry([{**row, "independent_items": True}]) == []
    assert lint_registry([{**row, "independent_items": "yes"}])
    assert lint_registry([{**row, "independent_items": True, "max_cluster_size": 5}])


# ------------------------------------------------------ round 7 (e128c04) --
def test_adding_max_cluster_size_is_weakening():
    # max_cluster_size: 1 plus per-item labels asserts independence (14-33%
    # false PASS on clustered losses); adding the key can unlock a PASS.
    base = {"name": "m", "direction": "higher_better", "threshold": 0.5,
            "noise_band": 0.0, "blocking": "hard"}
    ch = [c for c in diff_rows(base, {**base, "max_cluster_size": 1})
          if c.field == "max_cluster_size"]
    assert ch and ch[0].kind == "WEAKENING"
    ch = [c for c in diff_rows({**base, "max_cluster_size": 5},
                               {**base, "max_cluster_size": 10})
          if c.field == "max_cluster_size"]
    assert ch and ch[0].kind == "STRENGTHENING"


def test_critical_rows_must_declare_independence_or_clusters():
    plain = {k: v for k, v in HARM.items() if k != "independent_items"}
    v = judge_paired(plain, items([0] * 400, [0] * 400, "harm"), {})
    assert v.code == "INSUFFICIENT_EVIDENCE" and "independent_items" in v.reason


def test_clustered_critical_failures_cannot_pass_on_an_item_bound():
    # Round-6 review M2: 300 documents x 10 items, whole documents fail with
    # rate 0.015 > r_max 0.01, no new failures: an item-level bound passed 16%.
    row = {**{k: v for k, v in HARM.items() if k != "independent_items"},
           "threshold": 0.01, "max_cluster_size": 10}
    rng, reps, passes = random.Random(31), 200, 0
    for _ in range(reps):
        vals, cl = [], []
        for c in range(300):
            bad = rng.random() < 0.015
            vals += [1 if bad else 0] * 10
            cl += [f"d{c}"] * 10
        v = judge_paired(row, items(vals, vals, "harm", clusters=cl), {})
        passes += v.status == "PASS"
    assert passes / reps <= ALPHA_CAP(reps), passes / reps
    # with independent items asserted and labels present, it is refused
    v = judge_paired({**HARM, "threshold": 0.01},
                     items([0] * 3000, [0] * 3000, "harm", clusters=cl), {})
    assert v.code == "INSUFFICIENT_EVIDENCE" and "max_cluster_size" in v.reason


def test_clustered_binomial_row_can_use_paired_clusters():
    # Round-6 review m2: the documented migration (--items + max_cluster_size)
    # must not stay blocked by the unclustered binomial rule.
    from compare import judge_metric
    row = {**{k: v for k, v in ACC.items() if k != "independent_items"},
           "item_uncertainty": "binomial", "max_cluster_size": 10}
    v = judge_metric(row, 0.9, {"mean": 0.9, "band_2sigma": 0.02, "n": 5},
                     paired_items=True)
    assert v.code == "DEFERRED_TO_ITEMS"


# ------------------------------------------------------ round 8 (c194e44) --
def test_clustered_critical_bound_boundary_and_calibration():
    # power boundary documented in the CHANGELOG: zero failures, docs of 10
    assert not eb_ratio_passes([(0.0, 10)] * 1722, 1.0, 0.01, size_bound=10)
    assert eb_ratio_passes([(0.0, 10)] * 1723, 1.0, 0.01, size_bound=10)
    # false PASS at true rate 1.5 x r_max where the bound has real power
    rng, reps, passes = random.Random(41), 150, 0
    for _ in range(reps):
        cl = [(-10.0 if rng.random() < 0.015 else 0.0, 10) for _ in range(6000)]
        passes += eb_ratio_passes(cl, 1.0, 0.01, size_bound=10)
    assert passes / reps <= ALPHA_CAP(reps), passes / reps


def test_missing_declaration_does_not_hide_a_new_critical_failure():
    plain = {k: v for k, v in HARM.items() if k != "independent_items"}
    v = judge_paired(plain, items([0] * 400, [1] + [0] * 399, "harm"), {})
    assert v.code == "CRITICAL_FAILURE", v.reason
    acc = {k: v for k, v in ACC.items() if k != "independent_items"}
    v = judge_paired(acc, items([1] * 400, [0] * 100 + [1] * 300), {})
    assert v.code == "REGRESSION", v.reason


def test_adding_item_uncertainty_is_weakening():
    base = {"name": "m", "direction": "higher_better", "threshold": 0.5,
            "noise_band": 0.0, "blocking": "hard"}
    ch = [c for c in diff_rows(base, {**base, "item_uncertainty": "binomial"})
          if c.field == "item_uncertainty"]
    assert ch and ch[0].kind == "WEAKENING"
