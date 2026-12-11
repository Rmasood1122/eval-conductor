"""IE-06: registry schema validator — a typo cannot invert or downgrade a gate.

The registry is the single source of truth for release gates, which makes it the
single most attractive edit path for eval theater (FM-03: `direction: lower_beter`
silently disables a gate; FM-12: an unknown key rides along unread). This lint
fails closed: any structural error refuses the whole registry, so run_suite and
promote refuse to run against it.

Enforced (per consumer0_eval_spec IE-06):
  - registry is a non-empty list of mappings
  - required keys present, no unknown keys
  - direction / blocking / level / method / pillar are enum-checked
  - detects is a non-empty list of non-empty strings
  - threshold finite number; noise_band finite number >= 0; online is bool
  - judge_prompt only allowed on llm_judge rows
  - metric names unique

NOT covered here (IE-06b, CI process lint, still to build): a registry/threshold
diff without a linked justification. Schema lint cannot see intent — flipping
`higher_better` to the other *valid* enum value passes schema and must be caught
by the diff-justification lint + review, per "never edit a threshold to turn a
red gate green".

CLI: `python registry_lint.py [path]` — exit 0 clean, exit 2 with
every error printed otherwise. Wired into load_registry(), so an invalid
registry also hard-fails the suite runner and the promote gate (exit 2).
"""
from __future__ import annotations

import math
import numbers
import sys
from pathlib import Path

DIRECTIONS = {"higher_better", "lower_better"}
BLOCKING = {"hard", "soft", "monitor_only"}
LEVELS = {"L0", "L1", "L2", "L3", "L4", "L5"}
METHODS = {"programmatic", "llm_judge", "human"}
PILLARS = {"quality", "safety", "ops"}

REQUIRED_KEYS = {"name", "level", "pillar", "method", "detects",
                 "direction", "threshold", "noise_band", "blocking", "online"}
OPTIONAL_KEYS = {"judge_prompt", "band_method", "ni_margin", "item_uncertainty",
                 "critical", "judge_kappa_min", "scale", "range", "deterministic",
                 "max_cluster_size", "independent_items"}
ALLOWED_KEYS = REQUIRED_KEYS | OPTIONAL_KEYS
BAND_METHODS = {"sigma", "mad"}
ITEM_UNCERTAINTY = {"binomial"}


def _is_number(v: object) -> bool:
    if not isinstance(v, numbers.Real) or isinstance(v, bool):
        return False
    try:
        float(v)  # a 400-digit int would make math.isfinite raise
    except (OverflowError, ValueError):
        return False
    return True


def lint_registry(rows: object) -> list[str]:
    """Return every schema error found; [] means the registry is valid."""
    errors: list[str] = []
    if not isinstance(rows, list) or not rows:
        return [f"registry must be a non-empty list, got {type(rows).__name__}"]

    seen: set[str] = set()
    for i, row in enumerate(rows):
        where = f"row {i}"
        if not isinstance(row, dict):
            errors.append(f"{where}: must be a mapping, got {type(row).__name__}")
            continue
        name = row.get("name")
        if isinstance(name, str) and name:
            where = f"row {i} ({name})"
            if name in seen:
                errors.append(f"{where}: duplicate metric name")
            seen.add(name)
        else:
            errors.append(f"{where}: name must be a non-empty string")

        missing = REQUIRED_KEYS - row.keys()
        if missing:
            errors.append(f"{where}: missing required keys {sorted(missing)}")
        unknown = row.keys() - ALLOWED_KEYS
        if unknown:
            errors.append(f"{where}: unknown keys {sorted(unknown)} — "
                          f"unread keys are how gate edits hide")

        for key, allowed in (("direction", DIRECTIONS), ("blocking", BLOCKING),
                             ("level", LEVELS), ("method", METHODS),
                             ("pillar", PILLARS)):
            if key in row and row[key] not in allowed:
                errors.append(f"{where}: {key}={row[key]!r} not in {sorted(allowed)}")

        detects = row.get("detects")
        if "detects" in row and (
                not isinstance(detects, list) or not detects
                or not all(isinstance(d, str) and d for d in detects)):
            errors.append(f"{where}: detects must be a non-empty list of "
                          f"non-empty strings, got {detects!r}")

        thr = row.get("threshold")
        if "threshold" in row and (not _is_number(thr) or not math.isfinite(thr)):
            errors.append(f"{where}: threshold must be a finite number, got {thr!r}")
        band = row.get("noise_band")
        if "noise_band" in row and (
                not _is_number(band) or not math.isfinite(band) or band < 0):
            errors.append(f"{where}: noise_band must be a finite number >= 0, "
                          f"got {band!r}")
        if "online" in row and not isinstance(row["online"], bool):
            errors.append(f"{where}: online must be a bool, got {row['online']!r}")
        if "judge_prompt" in row and row.get("method") != "llm_judge":
            errors.append(f"{where}: judge_prompt only allowed on llm_judge rows")
        # 2.0.0 non-inferiority fields (EVAL-NC-001); see core/compare.py
        nim = row.get("ni_margin")
        if "ni_margin" in row and (not _is_number(nim) or not math.isfinite(nim)
                                   or nim < 0):
            errors.append(f"{where}: ni_margin must be a finite number >= 0, "
                          f"got {nim!r}")
        if "item_uncertainty" in row and row["item_uncertainty"] not in ITEM_UNCERTAINTY:
            errors.append(f"{where}: item_uncertainty={row['item_uncertainty']!r} "
                          f"not in {sorted(ITEM_UNCERTAINTY)}")
        if "critical" in row:
            if not isinstance(row["critical"], bool):
                errors.append(f"{where}: critical must be a bool")
            elif row["critical"]:
                if row.get("blocking") != "hard":
                    errors.append(f"{where}: a critical row must be blocking: hard "
                                  f"— one new critical failure has to block")
                if row.get("direction") != "lower_better":
                    errors.append(f"{where}: a critical row counts failures, so its "
                                  f"direction must be lower_better")
                if _is_number(thr) and not 0 < thr < 1:
                    errors.append(f"{where}: a critical row's threshold is the max "
                                  f"failure rate r_max and must be in (0, 1) — a "
                                  f"zero rate can never be certified, got {thr!r}")
        kmin = row.get("judge_kappa_min")
        if "judge_kappa_min" in row:
            if row.get("method") != "llm_judge":
                errors.append(f"{where}: judge_kappa_min only allowed on llm_judge rows")
            if not _is_number(kmin) or not math.isfinite(kmin) or not 0 < kmin <= 1:
                errors.append(f"{where}: judge_kappa_min must be in (0, 1], got {kmin!r}")
        if isinstance(name, str) and name.endswith("__n"):
            errors.append(f"{where}: names ending in __n are reserved for item "
                          "counts (item_uncertainty: binomial)")
        if "scale" in row and row["scale"] != "binary":
            errors.append(f"{where}: scale={row['scale']!r} not in ['binary'] "
                          "(declare range: [lo, hi] for other scores)")
        if "range" in row:
            r = row["range"]
            if (not isinstance(r, list) or len(r) != 2
                    or not all(_is_number(x) and math.isfinite(x) for x in r)
                    or not r[0] < r[1]):
                errors.append(f"{where}: range must be [lo, hi] finite numbers "
                              f"with lo < hi, got {r!r}")
            elif row.get("scale") == "binary":
                errors.append(f"{where}: set scale: binary or range, not both")
        mcs = row.get("max_cluster_size")
        if "max_cluster_size" in row and (isinstance(mcs, bool) or not isinstance(mcs, int)
                                          or mcs < 1):
            errors.append(f"{where}: max_cluster_size must be a whole number >= 1, "
                          f"got {mcs!r}")
        if "independent_items" in row:
            if not isinstance(row["independent_items"], bool):
                errors.append(f"{where}: independent_items must be a bool")
            elif row["independent_items"] and "max_cluster_size" in row:
                errors.append(f"{where}: set independent_items: true or "
                              "max_cluster_size, not both")
        if "deterministic" in row and not isinstance(row["deterministic"], bool):
            errors.append(f"{where}: deterministic must be a bool")
        if "band_method" in row and row["band_method"] not in BAND_METHODS:
            errors.append(f"{where}: band_method={row['band_method']!r} not in "
                          f"{sorted(BAND_METHODS)}")
    return errors


def main(argv: list[str]) -> int:
    import yaml
    default = Path.cwd() / "evals/registry.yaml"
    path = Path(argv[1]) if len(argv) > 1 else default
    errors = lint_registry(yaml.safe_load(path.read_text()))
    if errors:
        print(f"IE-06 registry lint: {len(errors)} error(s) in {path}", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 2
    print(f"IE-06 registry lint: OK ({path})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
