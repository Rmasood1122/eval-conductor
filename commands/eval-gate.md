---
description: Did this change make my evals worse? Judge the latest scores against the baseline and thresholds, PROMOTE or BLOCK, with a per-metric table that says why
argument-hint: "[--candidate PATH] [--baseline PATH] [--registry PATH]"
---

Run the release gate in the user's repository:

```
TOOL="evals/tools/promote.py"; [ -f "$TOOL" ] || TOOL="${CLAUDE_PLUGIN_ROOT}/core/promote.py"; sh "${CLAUDE_PLUGIN_ROOT}/core/py.sh" "$TOOL" $ARGUMENTS
```

(Runs from the installed plugin, but the gate needs a registry: if `evals/registry.yaml` doesn't exist yet, run `/eval-init` first to create one, then re-run this.)

Interpret the result for the user honestly:

- **Exit 0 (PROMOTE)** — report it plainly. If the output shows WARNs, list
  them: soft-metric warnings require a human decision, not a shrug.
- **Exit 1 (BLOCK)** — show WHICH metric blocked and why (threshold breach vs
  regression beyond the margin vs INSUFFICIENT_EVIDENCE vs non-finite score vs
  stale baseline). INSUFFICIENT_EVIDENCE means "not shown safe": the fix is
  more evidence (per-item results with `--items`, item counts with
  `item_uncertainty: binomial`, more runs) plus the registry declarations
  the reason names (`independent_items` or `max_cluster_size`, `scale` or
  `range`), never a wider band. LLM-judged
  rows need `--judge-calibration` (a reviewed human-label file). Then help
  diagnose the underlying change. NEVER "fix" a block by raising the
  threshold, widening the noise band, downgrading `hard` to `soft`, or
  deleting the metric — if the user asks for that, tell them that decision
  needs a reviewed commit with a written justification, and say what evidence
  would justify it.
- **Exit 2 (bad input)** — the candidate/registry/baseline is malformed or
  missing; fix the input, don't bypass the gate.

If there is no baseline yet, the gate runs threshold-only and says so —
recommend `/eval-baseline` before trusting regression detection.
