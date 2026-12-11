"""explain — turn a gate decision into a plain-English diagnosis.

Runs the SAME `decide()` the gate runs (never a second opinion), then for
every non-PASS metric says, in order:
  1. what the metric is and which way "better" points
  2. what happened — threshold breach (absolute) vs regression (a drop beyond
     the reviewed margin) vs INSUFFICIENT_EVIDENCE (not shown inside the
     margin) vs invalid/missing measurement
  3. how far past the line, in the metric's own units
  4. the ONE legitimate fix, and the moves that are theater (threshold edit,
     band widening, tier downgrade, metric deletion, "refresh the baseline"
     while red) — each named, so nobody can say they didn't know

Also answers the question people actually ask: "is it fair to refresh the
baseline?" Rule: only after an INTENDED change has landed on main and been
reviewed. Refreshing because the candidate is red is the threshold-editing
move in a different hat.

CLI (repo root):  python explain.py [--registry R] [--baseline B] [--candidate C]
Exit code mirrors the gate (0 PROMOTE, 1 BLOCK, 2 bad input) so it can stand
in for promote.py in a CI step that wants the explanation in the log.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from compare import Verdict, decide            # noqa: E402
from paired import decide_with_items           # noqa: E402
from promote import (extract_scores, load_registry, manifest_mismatch, items_manifest_mismatch,  # noqa: E402
                     missing_candidate_help, registry_hash_mismatch)

THEATER = (
    "What NOT to do (each turns a red gate green without fixing anything, and "
    "the diff lint will demand a written justification for it):\n"
    "    - raise/lower the threshold to just past the candidate\n"
    "    - widen noise_band until the regression fits inside it\n"
    "    - downgrade blocking: hard -> soft -> monitor_only\n"
    "    - delete the metric row\n"
    "    - 'refresh the baseline' while the gate is red"
)


def _units(v: float) -> str:
    return f"{v:.4f}"


def explain_verdict(v: Verdict, spec: dict, has_baseline: bool) -> str:
    better = "higher is better" if spec["direction"] == "higher_better" else "lower is better"
    lines = [f"## {v.metric}  [{v.blocking}]  -> {v.status}",
             f"   measures: {spec.get('detects', ['?'])[0]} ({better}); "
             f"threshold {_units(v.threshold)}"]
    r = v.reason.removeprefix("paired: ")

    if v.code == "MISSING_METRIC":
        lines += ["   what happened: the candidate run did not report this metric at all.",
                  "   how far: n/a — there is no number to judge.",
                  "   fix: make the eval emit it again. A missing metric is treated as a",
                  "        failure on purpose: deleting a metric must never be the easy pass."]
    elif r.startswith("non-numeric") or r.startswith("non-finite"):
        lines += [f"   what happened: the score is not a finite number ({r.split('(')[1].split(')')[0]}).",
                  "   how far: n/a — the instrument is broken, not the system under test.",
                  "   fix: repair the scorer. NaN/inf/strings block on every tier, including",
                  "        monitor_only, because `nan < threshold` is False in Python and a",
                  "        naive gate would have passed this silently."]
    elif r.startswith("threshold breach"):
        gap = (v.threshold - v.candidate) if spec["direction"] == "higher_better" \
              else (v.candidate - v.threshold)
        lines += [f"   what happened: ABSOLUTE floor broken. candidate {_units(v.candidate)} "
                  f"vs threshold {_units(v.threshold)}.",
                  f"   how far: {_units(gap)} past the line ({better}).",
                  "   fix: this is the bar the team set in a reviewed registry. The change",
                  "        under test made the system worse than that bar; find the change.",
                  "        If the bar itself is wrong, that is a separate reviewed PR with a",
                  "        justification in evals/registry_changes.yaml — not a tweak here."]
    elif r.startswith("regression beyond margin"):
        delta = v.candidate - (v.baseline_mean or 0.0)
        m = v.margin if v.margin is not None else 0.0
        lines += [f"   what happened: RELATIVE drop vs baseline. candidate {_units(v.candidate)} "
                  f"vs baseline centre {_units(v.baseline_mean or 0.0)}, margin {_units(m)}.",
                  f"   how far: moved {_units(delta)}; the registry tolerates a drop of at "
                  f"most {_units(m)} (±{_units(m)}).",
                  "   fix: the threshold is fine — the system got worse than it was. Diff the",
                  "        change set against the baseline commit. Measured noise no longer",
                  "        widens the margin (2.0.0): a noisy eval cannot pass more easily.",
                  "   is a baseline refresh fair here? Only if an INTENDED change already landed",
                  "        on main and was reviewed. Refreshing because this run is red is the",
                  "        threshold-editing move in a different hat."]
    elif v.code == "INSUFFICIENT_EVIDENCE":
        lines += ["   what happened: INSUFFICIENT EVIDENCE. No regression was shown, but the",
                  "        data cannot rule out a drop larger than the margin, so the release",
                  "        is not automatic. \"Not significantly worse\" is not \"safe\".",
                  f"   detail: {r}"]
        if v.lower_bound is not None and v.margin is not None:
            lines += [f"   how far: the smallest margin this evidence could certify is "
                      f"{_units(max(0.0, -v.lower_bound))}; the registry margin is "
                      f"{_units(v.margin)}."]
        if "independent_items" in r or "max_cluster_size" in r or "scale: binary" in r:
            lines += ["   fix: the registry row must declare how its items behave",
                      "        (independent_items: true, or max_cluster_size with a cluster",
                      "        label on every item; scale or range). That is a reviewed",
                      "        registry change: declare what is true, not what passes."]
        else:
            lines += ["   fix: gather more evidence: more items or more runs (a wider baseline",
                      "        with more runs shrinks run noise; a larger item set shrinks",
                      "        item-sampling error)."]
        lines += ["        Widening ni_margin is a reviewed registry change with a",
                  "        justification, never a way to turn this green."]
    elif v.code == "CRITICAL_FAILURE":
        lines += ["   what happened: CRITICAL FAILURE. An item the baseline handled now fails",
                  "        critically. Averages cannot offset this: one harmful answer blocks.",
                  f"   detail: {r}",
                  "   fix: inspect each listed item and fix the cause. Re-tagging an item as",
                  "        non-critical is a reviewed change to the critical set, not a fix."]
    elif v.code == "JUDGE_INVALID":
        lines += ["   what happened: the LLM judge for this metric does not agree with human",
                  "        labels well enough to gate a release (Cohen's kappa lower bound",
                  "        below the registry bar). Its scores are not a measurement yet.",
                  f"   detail: {r}",
                  "   fix: improve the judge prompt/model and re-calibrate on human labels,",
                  "        or demote the row to monitor_only in a reviewed registry change."]
    else:
        lines += [f"   what happened: {r}"]
    if not has_baseline and v.status != "BLOCK":
        lines += ["   note: no baseline — regression detection is OFF; only the absolute",
                  "         threshold was judged. Run /eval-baseline before trusting this."]
    return "\n".join(lines)


def explain(registry: list[dict], scores: dict, baseline: dict | None,
            items: object = None, judge_calibration: dict | None = None
            ) -> tuple[str, str]:
    """(decision, text). Same decision the gate makes (with `items`: the
    aggregate rule AND the paired checks, exactly as promote.py --items)."""
    if items is not None:
        decision, verdicts = decide_with_items(registry, scores, baseline, items,
                                               judge_calibration=judge_calibration)
    else:
        decision, verdicts = decide(registry, scores, baseline,
                                    judge_calibration=judge_calibration)
    specs = {s["name"]: s for s in registry}
    out = [f"DECISION: {decision}"]
    bad = [v for v in verdicts if v.status != "PASS"]
    if not bad:
        out.append("Every metric passed its threshold" +
                   (" and was shown non-inferior to the baseline." if baseline else
                    " (no baseline: regression detection OFF)."))
    for v in bad:
        out.append("")
        out.append(explain_verdict(v, specs[v.metric], baseline is not None))
    if any(v.status == "BLOCK" for v in bad):
        out += ["", THEATER]
    warns = [v for v in bad if v.status == "WARN"]
    if warns:
        out += ["", f"{len(warns)} soft WARN(s): these do not block, but they need a human",
                "decision recorded somewhere a reviewer will see — a shrug is not a decision."]
    return decision, "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--registry", default="evals/registry.yaml")
    ap.add_argument("--baseline", default="evals/baseline.json")
    ap.add_argument("--candidate", default="evals/candidate.json")
    ap.add_argument("--items", default=None,
                    help="per-item results (same file passed to the gate)")
    ap.add_argument("--judge-calibration", default=None,
                    help="human labels for llm_judge rows (same file as the gate)")
    args = ap.parse_args(argv)

    # Same checks, in the same order, with the same exit codes as promote.py:
    # explain stands in for the gate in CI, so the two must never disagree.
    bp, cp, rp = Path(args.baseline), Path(args.candidate), Path(args.registry)
    if not cp.exists():
        print(missing_candidate_help(cp, rp), file=sys.stderr); return 2
    try:
        raw = json.loads(cp.read_text())
    except (OSError, ValueError, RecursionError) as exc:
        print(f"FAIL: candidate {cp} is not valid JSON ({exc})", file=sys.stderr)
        return 2
    try:
        scores = extract_scores(raw, args.candidate)
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr); return 2
    baseline = None
    if bp.exists():
        try:
            baseline = json.loads(bp.read_text())
        except (OSError, ValueError, RecursionError) as exc:
            print(f"FAIL: baseline {bp} is not valid JSON ({exc}) — regenerate it "
                  "with the baseline runner", file=sys.stderr)
            return 2
        if not isinstance(baseline, dict):
            print(f"FAIL: baseline {bp} must be a JSON object, got "
                  f"{type(baseline).__name__} — regenerate it", file=sys.stderr)
            return 2

    stale = manifest_mismatch(raw, baseline)
    if stale:
        print("DECISION: BLOCK (before judging any metric)\n"
              f"   {stale}\n   fix: re-run the baseline AND candidate against the same "
              "registry/dataset; a baseline from a different setup gates nothing.")
        return 1
    tampered = registry_hash_mismatch(raw, rp) if rp.is_file() else None
    if tampered:
        print("DECISION: BLOCK (before judging any metric)\n"
              f"   {tampered}\n   fix: the registry on disk is not the one this candidate "
              "was produced under. Re-run the eval against the current registry. If the "
              "registry change was deliberate, it needs a justification "
              "(evals/registry_changes.yaml) and a re-run — not a bypass.")
        return 1
    try:
        registry = load_registry(rp)
    except FileNotFoundError:
        print(f"FAIL: registry not found: {rp} — run /eval-init first",
              file=sys.stderr); return 2
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr); return 2

    try:
        cal = (json.loads(Path(args.judge_calibration).read_text())
               if args.judge_calibration else None)
        if cal is not None and not isinstance(cal, dict):
            raise ValueError("judge calibration must be a JSON object keyed by metric")
        items = json.loads(Path(args.items).read_text()) if args.items else None
        if items is not None:
            stale_items = items_manifest_mismatch(raw, items)
            if stale_items:
                print(f"DECISION: BLOCK (before judging any metric)\n   {stale_items}")
                return 1
        decision, text = explain(registry, scores, baseline, items, cal)
    except (OSError, ValueError, OverflowError, TypeError, RecursionError) as exc:
        print(f"FAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(text)
    return 0 if decision == "PROMOTE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
