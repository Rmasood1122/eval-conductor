"""Release gate CLI: exit 0 = PROMOTE, exit 1 = BLOCK, exit 2 = bad input.

Repo-agnostic: reads the registry, baseline and candidate from the CURRENT
repository (defaults below), judges every registry metric fail-closed, prints
a decision table, and exits with a CI-consumable code.

Defaults (override with flags):
    registry   evals/registry.yaml
    baseline   evals/baseline.json      (optional — threshold-only gating without it)
    candidate  evals/candidate.json

Candidate shapes accepted:
  1. {"manifest": {...}, "scores": {"<metric>": <number>, ...}}   — preferred
  2. {"scores": {...}}                                            — no manifest
  3. {"<metric>": <number>, ...}                                  — flat adapter shape
Anything else fails loudly with exit 2 — never a bare KeyError.

Fail-closed rules (each one exists because a real gate was seen passing bad
runs without it):
  - invalid registry (schema lint)                       -> exit 2
  - NaN / inf / non-numeric score                        -> BLOCK
  - metric missing from candidate                        -> BLOCK
  - baseline carries a manifest and candidate's
    registry_hash/dataset_hash don't match ("stale
    baseline")                                           -> BLOCK before judging
  - hard metric threshold breach, regression beyond its
    margin (ni_margin, else noise_band), or a drop that
    cannot be ruled out larger than the margin
    (INSUFFICIENT_EVIDENCE; see compare.py, 2.0.0)      -> BLOCK
  - soft metric breach/regression                        -> WARN (human review)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import numbers
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from compare import decide, decision_code  # noqa: E402
from paired import decide_with_items        # noqa: E402
from registry_lint import lint_registry  # noqa: E402

MANIFEST_KEYS = ("registry_hash", "dataset_hash")
HEX_RE = re.compile(r"[0-9a-f]{8,64}$")


def registry_hash_mismatch(raw: object, registry_path: Path) -> str | None:
    """Verify the candidate's self-reported registry_hash against the ACTUAL
    registry file. Convention: registry_hash = sha256 of the registry file
    (full hexdigest or any prefix >= 8 hex chars). Manifest hashes compared
    only between candidate and baseline are attestations — both can carry the
    same stale value after the registry is edited, so the gate recomputes
    what it can. dataset_hash stays an attestation (the gate cannot know
    your dataset)."""
    cand_manifest = raw.get("manifest") if isinstance(raw, dict) else None
    if not isinstance(cand_manifest, dict):
        return None
    claimed = cand_manifest.get("registry_hash")
    if not isinstance(claimed, str) or not claimed:
        return None
    if not HEX_RE.fullmatch(claimed.lower()):
        return (f"registry_hash {claimed!r} is not a sha256 hex (prefix) of the "
                f"registry file — use sha256 of {registry_path} (>=8 hex chars)")
    try:
        actual = hashlib.sha256(registry_path.read_bytes()).hexdigest()
    except OSError:
        return None  # unreadable: load_registry reports it and exits 2
    if not actual.startswith(claimed.lower()):
        return (f"registry_hash mismatch: candidate attests {claimed!r} but "
                f"{registry_path} on disk hashes to {actual[:12]}… — the "
                f"registry changed after this candidate/baseline was produced")
    return None


def load_registry(path: Path) -> list[dict]:
    """Parsed, linted registry rows. Every unreadable or malformed registry
    raises ValueError (exit 2), except a missing file (FileNotFoundError)."""
    import yaml
    try:
        rows = yaml.safe_load(path.read_text())
    except FileNotFoundError:
        raise
    except (OSError, yaml.YAMLError, RecursionError, ValueError) as exc:
        raise ValueError(f"registry {path} could not be read: "
                         f"{type(exc).__name__}: {str(exc)[:200]}") from None
    errors = lint_registry(rows)
    if errors:
        raise ValueError("registry lint failed:\n  - " + "\n  - ".join(errors))
    return rows


def extract_scores(raw: object, source: str) -> dict:
    if isinstance(raw, dict) and isinstance(raw.get("scores"), dict):
        return raw["scores"]
    if (isinstance(raw, dict) and raw
            and all(isinstance(v, numbers.Real) for v in raw.values())):
        return raw  # flat adapter shape
    raise ValueError(
        f"{source}: candidate must be {{'scores': {{...}}}} or a flat "
        f"{{metric: number}} object; got {type(raw).__name__}"
    )


def manifest_mismatch(raw: object, baseline: dict | None) -> str | None:
    """Reason string when candidate/baseline manifests don't match, else None."""
    base_manifest = (baseline or {}).get("manifest")
    if not isinstance(base_manifest, dict):
        return None  # nothing to be stale against
    cand_manifest = raw.get("manifest") if isinstance(raw, dict) else None
    if not isinstance(cand_manifest, dict):
        return ("stale baseline: baseline carries a manifest but the candidate "
                "carries none — cannot prove they measured the same "
                "registry/dataset; fail closed")
    diffs = [f"{k}: candidate {cand_manifest.get(k)!r} vs baseline {base_manifest.get(k)!r}"
             for k in MANIFEST_KEYS
             if cand_manifest.get(k) != base_manifest.get(k)]
    if diffs:
        return "stale baseline: manifest mismatch — " + "; ".join(diffs)
    return None


def items_manifest_mismatch(raw: object, items_doc: object) -> str | None:
    """An items file must come from the same run as the candidate: when the
    candidate carries a manifest, the items file must carry an equal one."""
    cand = raw.get("manifest") if isinstance(raw, dict) else None
    if not isinstance(cand, dict):
        return None
    mine = items_doc.get("manifest") if isinstance(items_doc, dict) else None
    if not isinstance(mine, dict):
        return ("items file carries no manifest but the candidate does — cannot "
                "prove the items came from the same run; fail closed")
    diffs = [f"{k}: items {mine.get(k)!r} vs candidate {cand.get(k)!r}"
             for k in sorted(set(MANIFEST_KEYS) | set(cand) | set(mine))
             if mine.get(k) != cand.get(k)]
    if diffs:
        return "items manifest differs from the candidate's — " + "; ".join(diffs)
    return None


def _shape_hint(candidate: Path) -> str:
    example = candidate.parent / "candidate.example.json"
    return f" (shape: {example})" if example.exists() else ""


def missing_candidate_help(candidate: Path, registry: Path) -> str:
    """What to do when there are no scores to judge yet — naming a next command
    that exists from where the user is standing."""
    lines = [f"FAIL: candidate not found: {candidate} — there are no scores to gate yet."]
    if registry.exists():
        lines.append(f"  Your eval run must write it{_shape_hint(candidate)}, or convert "
                     f"output you already have with /eval-import.")
    else:
        lines += ["  Zero setup: /eval-prove proves your existing tests now — no "
                  "registry, no candidate file.",
                  "  Full gate:  /eval-init installs a registry and CI; your eval run "
                  "(or /eval-import) then writes the candidate."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--registry", default="evals/registry.yaml")
    ap.add_argument("--baseline", default="evals/baseline.json")
    ap.add_argument("--candidate", default="evals/candidate.json")
    ap.add_argument("--items", default=None,
                    help="per-item results (JSON, see paired.py): judge the "
                         "release on paired items IN ADDITION to the aggregate "
                         "scores (it can only add BLOCKs)")
    ap.add_argument("--judge-calibration", default=None,
                    help="JSON {metric: [{id, human, judge}]}: human labels that "
                         "llm_judge rows need before they can gate")
    # Eval receipts: a tamper-evident, signed proof of this decision. Emission
    # is a fail-OPEN side effect — it never changes the exit code below.
    ap.add_argument("--receipt", dest="receipt", action="store_true", default=None,
                    help="force-emit a signed eval receipt for this decision")
    ap.add_argument("--no-receipt", dest="receipt", action="store_false",
                    help="never emit a receipt (default without a key)")
    ap.add_argument("--receipts-dir", default="evals/receipts")
    ap.add_argument("--receipt-key", default="evals/.receipt-key")
    # Pre-registration: if a seal exists, record on the receipt whether this
    # decision was judged under the pre-committed bar. Read-only here; enforce
    # drift with `prereg.py check --require-seal` in CI.
    ap.add_argument("--seals-dir", default="evals/seals")
    args = ap.parse_args(argv)

    # The candidate comes first: with nothing to judge, every other message
    # (a missing baseline included) is noise in front of the one that matters.
    cp, rp = Path(args.candidate), Path(args.registry)
    if not cp.exists():
        print(missing_candidate_help(cp, rp), file=sys.stderr)
        return 2
    try:
        raw = json.loads(cp.read_text())
    except (OSError, ValueError, RecursionError) as exc:  # JSONDecodeError, huge ints
        print(f"FAIL: candidate {cp} is not valid JSON ({exc}) — your eval run "
              f"must write a well-formed JSON file{_shape_hint(cp)}",
              file=sys.stderr)
        return 2
    try:
        scores = extract_scores(raw, args.candidate)
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2

    baseline = None
    bp = Path(args.baseline)
    if bp.exists():
        try:
            baseline = json.loads(bp.read_text())
        except (OSError, ValueError, RecursionError) as exc:
            print(f"FAIL: baseline {bp} is not valid JSON ({exc}) — regenerate it "
                  f"with the baseline runner", file=sys.stderr)
            return 2
        if not isinstance(baseline, dict):
            # `null` used to read as "no baseline" and switch regression
            # detection off (round-3 review MAJOR-2).
            print(f"FAIL: baseline {bp} must be a JSON object, got "
                  f"{type(baseline).__name__} — regenerate it", file=sys.stderr)
            return 2

    stale = manifest_mismatch(raw, baseline)
    if stale:
        print(f"\nDECISION: BLOCK — {stale}", file=sys.stderr)
        return 1
    if rp.is_file():
        tampered = registry_hash_mismatch(raw, rp)
        if tampered:
            print(f"\nDECISION: BLOCK — {tampered}", file=sys.stderr)
            return 1

    try:
        registry = load_registry(rp)
    except FileNotFoundError:
        print(f"FAIL: registry not found: {args.registry} — run /eval-init first",
              file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2

    items_path = Path(args.items) if args.items else None
    try:
        cal = None
        if args.judge_calibration:
            cal = json.loads(Path(args.judge_calibration).read_text())
            if not isinstance(cal, dict):
                raise ValueError("judge calibration must be a JSON object keyed by metric")
        if items_path is not None:
            items_doc = json.loads(items_path.read_text())
            stale_items = items_manifest_mismatch(raw, items_doc)
            if stale_items:
                print(f"\nDECISION: BLOCK — {stale_items}", file=sys.stderr)
                return 1
            if baseline is None:
                print("WARNING: no baseline found — gating on thresholds and "
                      "per-item checks only. Run /eval-baseline before trusting "
                      "regression detection.")
            decision, verdicts = decide_with_items(registry, scores, baseline,
                                                   items_doc, judge_calibration=cal)
            print(f"PAIRED: aggregate rule AND per-item checks on {items_path}")
        else:
            if baseline is None:
                print("WARNING: no baseline found — gating on thresholds only. "
                      "Run /eval-baseline before trusting regression detection.")
            decision, verdicts = decide(registry, scores, baseline,
                                        judge_calibration=cal)
    except json.JSONDecodeError as exc:
        print(f"FAIL: not valid JSON ({exc})", file=sys.stderr)
        return 2
    except (OSError, ValueError, OverflowError, TypeError, RecursionError) as exc:
        print(f"FAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    w = max(len(v.metric) for v in verdicts)
    print(f"\n{'metric'.ljust(w)}  {'block':6} {'cand':>8} {'base':>8} {'noise':>7} "
          f"{'margin':>7}  status  reason")
    for v in verdicts:
        base_s = f"{v.baseline_mean:.4f}" if v.baseline_mean is not None else "   -  "
        marg_s = f"{v.margin:7.4f}" if v.margin is not None else "     - "
        print(f"{v.metric.ljust(w)}  {v.blocking:6} {v.candidate:8.4f} {base_s:>8} "
              f"{v.band:7.4f} {marg_s}  {v.status:6}  {v.reason}")

    warns = [v for v in verdicts if v.status == "WARN"]
    code = decision_code(verdicts)
    print(f"\nDECISION: {decision}"
          + (f"  [{code}: not shown non-inferior — gather more evidence]"
             if code == "INSUFFICIENT_EVIDENCE" else "")
          + (f"  ({len(warns)} soft warning(s) -> human review)" if warns else ""))

    _maybe_emit_receipt(args, decision, verdicts, rp, cp,
                        bp if bp.exists() else None, raw, items_path,
                        Path(args.judge_calibration) if args.judge_calibration else None)
    return 0 if decision == "PROMOTE" else 1


def _maybe_emit_receipt(args, decision, verdicts, registry_path, candidate_path,
                        baseline_path, raw, items_path=None,
                        calibration_path=None) -> None:
    """Emit a tamper-evident receipt for this decision. Entirely best-effort:
    any failure here is swallowed so the gate's PROMOTE/BLOCK verdict and exit
    code are never affected."""
    try:
        import eval_receipt  # noqa: E402  (same dir; sys.path set above)
        receipts_dir = Path(args.receipts_dir)
        key = eval_receipt.load_key_from(args.receipt_key)
        enabled = args.receipt
        if enabled is None:  # auto: on once a key exists or receipts already do
            enabled = key is not None or (
                receipts_dir.exists() and any(receipts_dir.rglob("*.json")))
        if not enabled:
            return
        manifest = raw.get("manifest") if isinstance(raw, dict) else None
        prereg = _prereg_status(args, registry_path, key)
        eval_receipt.emit(decision, verdicts, registry_path=registry_path,
                          candidate_path=candidate_path, baseline_path=baseline_path,
                          manifest=manifest, receipts_dir=receipts_dir, key=key,
                          prereg=prereg, items_path=items_path,
                          calibration_path=calibration_path)
    except Exception as exc:  # noqa: BLE001 - never let receipting break the gate
        print(f"RECEIPT: skipped ({type(exc).__name__}: {exc})", file=sys.stderr)


def _prereg_status(args, registry_path, key) -> dict | None:
    """Pre-registration status for this decision, recorded on the receipt so it
    proves the bar was (or was NOT) pre-committed. Best-effort and read-only:
    any failure returns None and never affects the gate. Enforcement of drift
    is a SEPARATE opt-in CI step (prereg.py check --require-seal), not here —
    the gate's exit code stays a pure function of the verdicts."""
    try:
        seals_dir = Path(getattr(args, "seals_dir", "evals/seals"))
        if not seals_dir.exists() or not any(seals_dir.rglob("*.json")):
            return None  # unsealed gate: record nothing, stay byte-compatible
        import prereg  # noqa: E402  (same dir; sys.path set above)
        bands = prereg.bands_from_registry(registry_path)
        status = prereg.check_drift(registry_path, seals_dir=seals_dir,
                                    key=key, bands=bands)
        if status.get("registry_match") is False:
            print("PRE-REG: the registry drifted from the sealed bar — this "
                  "decision was NOT made under the pre-committed registry. "
                  "Run 'prereg.py check --require-seal' in CI to enforce.",
                  file=sys.stderr)
        return {k: status[k] for k in
                ("sealed", "seal_id", "registry_match", "bands_match",
                 "signature_ok", "chain_ok")}
    except Exception as exc:  # noqa: BLE001 - never let pre-reg break the gate
        print(f"PRE-REG: status unavailable ({type(exc).__name__}: {exc})",
              file=sys.stderr)
        return None


if __name__ == "__main__":
    raise SystemExit(main())
