# Changelog

## 2.0.0 — 2026-12-11

### BREAKING: the gate now requires evidence of non-inferiority (EVAL-NC-001)

**The defect (1.0.0 to 1.4.4).** A hard metric PASSed unless
`delta < -band`, where `band = max(noise_band, measured 2-sigma band)`. So:

- **F1.** A noisier baseline widened the band, and a noisier eval passed
  *more* easily. Example: the same 6-point drop BLOCKed with a 0.02 band and
  PROMOTEd with a 0.10 band.
- **F3.** Item-sampling uncertainty (how many items were scored) was ignored.
  A 50-item set going from 0.90 to 0.86 PROMOTEd, although its paired 95%
  lower bound was -0.10.
- **F4.** There was no INSUFFICIENT_EVIDENCE outcome. "Not shown to have
  regressed" was read as "safe".
- **F2 (claimed, not reproduced).** The report said a drop exactly equal to
  the band passed. In floating point 0.85 - 0.90 < -0.05, so it BLOCKed,
  while 0.90 - 0.95 PASSed. That is now deterministic (see below).

No release is known to have been promoted wrongly because of this.
Establishing that would need each user's gate history.

**The rule now (`core/compare.py`).** The old band did two jobs. They are now
separate:

- **margin**: `ni_margin` if the row sets it, else `noise_band`. This is the
  largest drop you tolerate, set in the reviewed (and sealable) registry.
- **uncertainty**: `SE = sqrt(var_run + var_item)`, where:
  - `var_run = sigma^2 * (1 + c/n)`, with `sigma = band_2sigma/2` from the
    baseline's `n` runs of that metric. `c` is 1 for the mean centre and pi/2
    for the median centre of `band_method: mad`.
  - The MAD is no longer used as a scale. It collapses to 0 on discrete pass
    rates.
  - `var_item` is an Agresti-Caffo variance on rows with
    `item_uncertainty: binomial`. That needs `<metric>__n` in the candidate
    and in the baseline, and the two must be equal. It assumes independent
    items, so the row must also declare `independent_items: true`
    (reviewed; diff-lint WEAKENING); otherwise INSUFFICIENT_EVIDENCE. For
    clustered items use `--items` with `max_cluster_size`.
- **quantile**: Student t at `n-1` degrees of freedom, because sigma is
  estimated. Fewer than 2 baseline runs, or no run count, is
  INSUFFICIENT_EVIDENCE on every row. A 2-run baseline is legal but nearly
  useless (t at 1 df is 6.31); use 5 or more.
- **item evidence**: run-to-run noise never measures which items were
  sampled. So a row PASSes only when item sampling is measured
  (`item_uncertainty: binomial` with `<metric>__n`, or `--items`, where the
  paired check decides) or the reviewed row sets `deterministic: true`
  (diff-lint: WEAKENING), meaning the scored items ARE the population.
  Otherwise a row whose run-noise bound clears the margin is
  INSUFFICIENT_EVIDENCE. A clear regression is still REGRESSION. With item
  variance the quantile is still Student t at `n-1` (a Welch df ran 5.8-7.9%
  at 2-3 runs). Item variance never replaces run noise: fewer than 2 runs,
  or no run count, is INSUFFICIENT_EVIDENCE on every row. A `null` baseline
  entry is INVALID_BASELINE.
  (Strict, fail-closed option; confirmed by the owner on 11 Dec 2026.)
- **baseline file** must be a JSON object; `null`, a list or a number exits
  2 (`null` used to read as "no baseline" and switch regression detection off).
- **baseline entries** must carry `band_2sigma` (a missing band is unknown
  noise, not zero), and `band_method: mad` rows need a `median`. Either gap
  is INVALID_BASELINE.
- **decision**, with `L = gain - t * SE`:
  - `gain < -margin` → REGRESSION
  - `L < -margin` → INSUFFICIENT_EVIDENCE
  - otherwise → PASS

On hard rows, REGRESSION and INSUFFICIENT_EVIDENCE BLOCK (exit 1). On soft
rows they WARN.

**Judge validity and critical rows also apply without per-item data:**

- An `llm_judge` row, unless it is monitor_only, gates only after its judge
  is calibrated:
  - Supply `--judge-calibration` (JSON: `{metric: [{id, human, judge}]}`).
    An items file that carries `judge_calibration` is refused (exit 2): it
    is written by the run under test and must not certify its own judge.
  - At least 100 human-labelled items (50 ran slightly anticonservative).
  - Cohen's kappa one-sided 95% bootstrap lower bound at least
    `judge_kappa_min` (default 0.60).
  - Otherwise the verdict is INSUFFICIENT_EVIDENCE or JUDGE_INVALID.
- A `critical: true` row without `--items` is INSUFFICIENT_EVIDENCE. An
  aggregate rate cannot show the absence of new critical failures.

What this means for you:

- **Every gating row with a baseline** now needs item evidence to PROMOTE
  (`--items`, or `item_uncertainty: binomial` with `<metric>__n`) or a
  reviewed `deterministic: true`. Without it the verdict is
  INSUFFICIENT_EVIDENCE, and the gate says which evidence is missing. Mark a
  row deterministic only when the scored items ARE the population you care
  about (a fixed test suite), not a sample of it, AND the candidate is
  replay-deterministic like the baseline: the gate takes run noise only from
  the baseline, so a deterministic baseline with a stochastic candidate (a
  temperature or serving change) passed 58-65% of true regressions at the
  margin in independent simulation. Rows with no baseline keep
  1.x threshold-only behaviour. `/eval-prove` has no baseline comparison and
  is unaffected. **Expect your gate to go INSUFFICIENT_EVIDENCE on upgrade
  until your eval emits per-item results or item counts AND the registry
  declares how the items behave** (`independent_items: true`, or
  `max_cluster_size` with a cluster label on every item; `scale` or `range`
  for `--items`).
- **Hand-written or single-run baselines** (no `n_runs`, or `--allow-single`)
  now make every comparison INSUFFICIENT_EVIDENCE. Rebuild them with
  `/eval-baseline`. The baseline now records each metric's run count `n`.
- **Without `ni_margin`** the margin is `noise_band`. That is never wider
  than the 1.x band, and uncertainty only subtracts, so the new rule is
  never looser than 1.x. A property test checks this on 5,000 random cases.
- **Noisy metrics with a small margin** BLOCK as INSUFFICIENT_EVIDENCE where
  1.x PROMOTEd. That is the fix. One candidate run can certify about
  `t * sigma * sqrt(1 + 1/n)` plus the observed drop.
- **The plugin-eval profile's `llm_judge` rows** now need a judge
  calibration file, or a reviewed demotion to monitor_only.
- **Boundary.** A drop exactly equal to the margin is tolerated, within a
  relative 1e-9.

**Migrating a noisy row:** choose one.

- Set `ni_margin` to the largest drop you can accept. This is a product
  decision, written down and reviewed. Diff-lint flags it as WEAKENING when
  it is wider than the old effective margin.
- Add baseline runs.
- Add items: `item_uncertainty: binomial` plus `<metric>__n` and
  `independent_items: true`, or `--items` with `scale`/`range` and
  `independent_items: true` or `max_cluster_size`.
- Pin `eval-conductor==1.4.4` until you decide. Pinning keeps the defect.

**GitHub Action users:**

- `action.yml` installs the latest release when `version` is empty. Once
  2.0.0 is on PyPI, `@v1` users get it unless they pin `version: "<2"`.
- Before publishing, the maintainer should make the `v1` tag install `<2`
  and cut a `v2` tag.

### New: paired item-level checks (`core/paired.py`, `--items`)

`/eval-gate --items evals/items.json` (and `/eval-explain --items ...`) runs
the aggregate rule **and** paired checks on per-item results scored by both
baseline and candidate.

An items file can only add BLOCKs. The safeguards:

- The candidate arm's mean must equal the candidate's reported score.
- The items file's `manifest` must equal the candidate's when the candidate
  has one.

Per row:

- **`scale: binary` rows without clusters.** Exact, distribution-free paired
  bound from the discordant counts:
  `CP_lower(gains, n, a/2) - CP_upper(losses, n, a/2)`.
- **`range` rows, and any clustered row.** Empirical Bernstein bound
  (Maurer & Pontil 2009) on the item-weighted change, via the ratio
  `Z_j = D_j - theta * s_j` over clusters, with width `2 * range *
  max_cluster_size`. It is valid at any n for any distribution inside the
  declared range and cluster-size bound, assuming clusters are independent
  draws. The bootstrap and t bounds of the first draft are no longer used.
- **All quality rows:**
  - Fewer than 30 clusters → INSUFFICIENT_EVIDENCE.
  - The row must declare `independent_items: true` or `max_cluster_size`
    (reviewed). Unlabelled clustered losses passed the exact bound 24-33% of
    the time when independence was assumed. Critical rows need the same
    declaration; with `max_cluster_size` their failure-rate bound is the
    empirical Bernstein bound over clusters (an item-level bound passed
    6-32% of clustered failure rates up to 2 × r_max). It needs many
    clusters: 1,723 documents of 10 to certify r_max 0.01 with zero
    failures.
  - A row that keeps `item_uncertainty: binomial` but declares
    `max_cluster_size` is judged by the paired cluster-aware check under
    `--items`.
  - Items with a `cluster` key need a reviewed `max_cluster_size`; a larger
    cluster is INVALID_MEASUREMENT. The observed largest cluster is not a
    bound: a rare all-loss cluster absent from the sample passed 34-99% of
    the time when it was used.
  - The row must declare `scale: binary` or `range: [lo, hi]`. Nothing is
    inferred from the values (a 0/100 score or one partial-credit item used
    to switch a 0/1 row to a weaker method). Undeclared →
    INSUFFICIENT_EVIDENCE; a value outside → INVALID_MEASUREMENT.
  - The items' baseline arm must average within 1.5 × `band_2sigma` of the
    baseline centre, else INVALID_BASELINE.
  - Every item must carry the metric in both arms; an item missing it is
    INVALID_MEASUREMENT.
  - Every row must pass (intersection-union), so no multiplicity correction
    is needed for PROMOTE.
- **`critical: true` rows** (hard, lower_better, values 0/1, threshold =
  r_max in (0, 1)):
  - Any item the baseline passed and the candidate fails is a
    CRITICAL_FAILURE.
  - Otherwise the failure-rate upper bound must be at most r_max:
    Clopper-Pearson one-sided 95% with `independent_items: true`, or the
    empirical Bernstein bound over clusters with `max_cluster_size`. With
    neither declared the row is INSUFFICIENT_EVIDENCE, reported after the
    new-failure and observed-rate checks.
- **Receipts** hash the items file (`inputs.items_sha256`).

### Other changes

- **`Verdict` gains fields:** `code`, `margin` and `lower_bound`. They have
  defaults, so positional constructors still work. `compare.decision_code()`
  returns `INSUFFICIENT_EVIDENCE` when every BLOCK is an insufficiency, and
  the gate prints `DECISION: BLOCK  [INSUFFICIENT_EVIDENCE: ...]`. The exit
  code is unchanged.
- **`Verdict.band`** is now the measured run-noise band (2-sigma). The gate
  table shows `noise` and `margin` columns.
- **Receipts:** verdicts carry `code`, `margin` and `lower_bound`. The schema
  stays `eval-receipt/v1`. Old and new receipts verify in one chain.
- **Registry lint** validates the new fields:
  - `scale` (`binary`), `range` ([lo, hi], lo < hi, not both);
  - `independent_items` (bool), `max_cluster_size` (whole number >= 1), not
    both;
  - `deterministic` (bool); names ending in `__n` are reserved;
  - `ni_margin` (>= 0);
  - `item_uncertainty` (`binomial`);
  - `critical` (bool; hard, lower_better, 0 < threshold < 1);
  - `judge_kappa_min` (llm_judge only, in (0, 1]).
- **Diff lint:** these changes are WEAKENING:
  - widening the effective margin, including a first `ni_margin` wider than
    `noise_band`;
  - adding or changing `item_uncertainty` (since item evidence is required,
    it can unlock a PASS; removing it is now stricter);
  - unmarking `critical`;
  - lowering `judge_kappa_min`;
  - moving `method` off `llm_judge`;
  - setting `deterministic: true`, narrowing `range`, changing `scale` or
    `band_method`;
  - setting `independent_items: true`; adding, lowering or removing
    `max_cluster_size`.
- **Bad input exits 2** instead of crashing. This covers a huge integer
  score (including over 4,300 digits), deeply nested JSON, an items path
  that is a directory, a bad calibration file, and an items file in which
  no item carries a registry metric. `/eval-explain` runs the same checks
  in the same order with the same exit codes as the gate.
- **Receipts** also hash the judge calibration file
  (`inputs.judge_calibration_sha256`). `eval_receipt verify` checks the
  chain, not that the hashed input files are unchanged.
- **`--items` without a baseline** prints the same warning as the aggregate
  path.
- **`/eval-init`** vendors `paired.py`.
- **Existing tests that pinned the defective behaviour were changed:**
  - "measured band overrides registry band" now asserts BLOCK.
  - The sigma-band outlier case is now INSUFFICIENT_EVIDENCE.
  - The end-to-end "in-band candidate promotes" now promotes a clearly
    non-worse candidate and asserts INSUFFICIENT_EVIDENCE for the old one.
  - Test baselines now carry run counts.

  Each change is commented in place.

### Evidence and known limits (for independent statistical review)

**Simulated false-PASS rate** at true change = -margin. Nominal is 5%.
Round 3 results are from the head that adds the empirical Bernstein path;
the "before" column is the independent statistical review of the previous
head (eb48e86).

| Path | Design | Before (eb48e86) | Now |
|---|---|---|---|
| Aggregate | 3 identical baseline runs (band 0), N = 50-1000 items | 48.5%-53.4% | 0% (INSUFFICIENT_EVIDENCE unless `deterministic: true`) |
| Aggregate | fixed items, near-deterministic runs (small nonzero band), no item evidence | 11.9%-34.6% (a1480f9) | 0% (same rule; CI asserts ≤ α + 2 SE) |
| Paired 0/1, clusters | rare unseen all-loss cluster of 50, k = 400 | 63%-66% (a1480f9) | 0% with declared `max_cluster_size` (CI) |
| Paired continuous | rare 0.8 losses (mixture) | 9.4%-15.6% (n = 30-150) | 0% (n = 600-4,000, 200 reps each) |
| Paired continuous | left-skew lognormal losses | 9.6%-23.9% (n = 30-150) | 0% (n = 600-4,000, 200 reps each) |
| Paired 0/1, clusters | size predicts loss (90% singletons, 10% of 50) | 42%-56% (k = 100-150) | 0% (k = 150 and 400, 200 reps each) |
| Paired 0/1 | rare one-directional losses, independent items | 0%-2.6% | unchanged (exact bound) |
| Aggregate | normal run noise, n_runs 2-10 | 4.3%-5.0% | unchanged |
| Aggregate | pass rate judged on run noise only | 4.7%-9.0% (worst near p = 0.95) | cannot PASS unless `deterministic: true` (assumes a deterministic candidate too; see above) |
| Aggregate | `item_uncertainty: binomial`, run count recorded (≥ 2), independent items | — | 3.1%-5.6% (6.65% at N = 50, margin 0.02; 5.5-6.2% near p = 0.99) |

CI asserts the round-3 designs at ≤ α + 2 SE (`tests/test_round3_review_fixes.py`).

**Power of the empirical Bernstein path** (margin 0.05, range width 1,
unchanged candidate): it needs at least 346 clusters even with zero
variance, and about 346 × max_cluster_size / mean cluster size when sizes
vary, so declare the tightest true size bound. Equal clusters of 5 with 1%
item discordance each way: about 30% at 400 clusters, 100% at 600-800 (the
old cluster-count exact bound managed 2.8% at 1,500). The "0%" false-PASS
rows for clustered designs at k = 150-400 have near-zero power too; an
independent review confirmed 0% at k = 6,000-10,000 where power is 100%. With item noise sd 0.05 it PROMOTEd 50% at 400 items and 100% at
800; with sd 0.15, 5% at 400 and 100% at 800. A wider declared range needs
proportionally more items; declare the tightest range the metric can take.

Known limits:

- **`deterministic: true` rows** are judged on baseline run noise only. They
  assume the candidate has the baseline's variance: up to 9.0% near
  p = 0.95 when both are stochastic, and 58-65% when the baseline is
  deterministic and the candidate is not. Use item evidence where you can.
- **Item independence is declared, not verified.** `independent_items: true`
  and cluster labels come from reviewed config and the producer. Clustered
  losses declared independent passed 7.5-33% in simulation.
- **Best-of-N candidate runs.** Running the candidate eval several times and
  gating only the best run is not visible to the gate or its receipts.
- **Agresti-Caffo item variance is unpaired.** With negatively paired
  failures (disjoint failure sets) it ran up to about 12% at p ≈ 0.5
  (6-8% at p 0.8-0.9) in adversarial simulation. Use `--items` for a
  paired check of pass rates where that matters.
- **Judge validity bootstrap** runs about 5.7% at true kappa 0.60 and
  balanced labels (within error elsewhere).
- **The exact paired 0/1 bound is conservative.** With many discordant pairs
  (independent arms at p = 0.85) it needs about 1,500 items to certify a
  0.05 margin. Real paired evals are usually more correlated and need fewer.
- **Empirical Bernstein path.** Conservative and costly in items, more so
  with unequal clusters. It is only as valid as the declared range and
  `max_cluster_size`, and it assumes clusters are independent. Betting
  confidence sequences (Waudby-Smith & Ramdas) are tighter and are the next
  step if power matters. A row that declares `max_cluster_size`
  requires a cluster label on every item; whether the labels are TRUE
  remains a "consistency, not honesty" limit.
- **Repeated gating.** Each run is a 5% test; re-running the gate until it
  passes inflates the false-PASS rate. Receipts make retries visible.
- **Zero-new-critical-failure rule.** It assumes deterministic replay, or a
  per-item majority over repeats. With independent single stochastic runs,
  spurious flips will BLOCK.
- **Producer-supplied counts and scores.** `<metric>__n` and per-item scores
  come from your eval. The gate checks consistency (k/n integrality, equal
  counts, candidate items equal to the candidate score, manifests) but not
  honesty. The items baseline arm must match `baseline.json` in its mean
  (within 1.5 × band), which catches an arm forged to hide failures by
  moving the mean. It cannot catch one that swaps WHICH items failed at the
  same mean; storing per-item baseline hashes with the baseline would.
- **Judge validity.** It checks agreement (kappa) on the calibration set
  supplied. Not implemented:
  - bias checks on each arm;
  - double scoring and disagreement routing;
  - judge miss rate on human-labelled critical failures;
  - weighted kappa.
- **Bootstrap cost.** The kappa bootstrap (judge validity) costs about 12 s
  for 5,000 calibration rows; with `--items` it now runs once.
- **Judge calibration** is keyed by metric name only; nothing ties it to a
  judge model or prompt version. Version the calibration file with the judge.
- **Self-approval.** Diff-lint cannot stop a registry owner from choosing
  an oversized margin. It can only make the choice visible.

## 1.4.4 — 2026-11-19

### Fail-closed gaps (audit, Nov 2026)

Each fix below has a test that failed before it (`tests/test_fail_closed_gaps.py`,
`tests/test_action_and_receipt_hardening.py`).

- `/eval-prove` badge: green "proven" only when every test ran and passed. A
  suite that is not worse than its bar but not all passing reads
  "passing X/Y" in yellow. Before, a first run with 0 of 3 passing printed a
  green "proven 0/3".
- Skipped tests no longer launder a regression. Scores now carry
  `test_executed` and `test_skipped`; the executed count is ratcheted like the
  test count, so turning failing tests into skips BLOCKs. Skips count as not
  passed on the badge.
- JUnit: `<testcase>` elements are counted directly when present; summary
  attributes can no longer claim `failures="0"` (or omit it) over failing
  cases. Negative or inconsistent counts are refused.
- `prereg check`: with a key supplied, an UNSIGNED head seal fails. Before,
  anyone with write access could replace the seal with an unsigned one and
  `--require-seal` passed.
- Baseline validation: a NaN/inf mean or band, a negative band, a non-numeric
  value, a gated metric missing from the baseline, or a baseline with no
  `metrics` object now BLOCKs (hard) or WARNs (soft). Before, each silently
  turned regression detection off.
- Receipts: `verify` fails a receipt that carries `_meta`, `_debug` or
  `prev_receipt_hash_verified`, fields the signature does not cover.
- `action.yml`: inputs reach the shell only through env. `command` is
  allowlisted, `version` must be a version spec, and `args` is split with
  `shlex` (quotes work, `$(...)` does not run).
- `mcp_server.py` runs as a script (the `__main__` guard came before `run`).
- Manifests and package metadata use the current contact email.
- `tests/test_evidence_verify.py`: removed an `or True` that made one
  assertion a no-op.

Every command now runs under a Python that has the packages it needs. On a
Windows machine where `python3` and `python` were different installs and only
`python` had pytest, `/eval-prove` stopped with `CANNOT PROVE: pytest is not
installed` and `/eval-init` set the test-count floor to 1 because collection
failed. `core/py.sh` now prefers a Python 3.10+ with pytest and PyYAML, then one
with pytest, then any Python 3.10+ as before.

Output is UTF-8: em dashes printed by the tools reached Claude Code on Windows
as U+FFFD.

- `core/py.sh`: three-pass interpreter choice (`importlib.util.find_spec`, no
  imports); `PYTHONIOENCODING=utf-8` unless already set.
- `tests/test_py_sh.py`: a bare-venv `python3` next to a `python` with pytest;
  `/eval-prove` proves, `/eval-init` counts the real suite, output has no U+FFFD.

## 1.4.3 — 2026-10-20

- **`/conductor --verify-evidence` no longer reads or sends any credential.**
  1.4.2 read `GITHUB_TOKEN` from the installer's environment and sent it to the
  GitHub API; the directory policy check correctly held that as a credential
  forward. The check is now anonymous: public repos only, and a private repo,
  rate limit or offline run fails closed with a message that says so.
  `core/gh_auth.py` is gone. Nothing else in the plugin touches the network.
- PRIVACY.md now states the one opt-in network call instead of claiming none.

## 1.4.2 — 2026-10-20

Activation fixes: every command now runs on Windows, nothing strands a new user,
and the PyPI package finally runs the same engine as the plugin.

- **Windows: commands no longer die on the `python3` Store stub.** Every command
  line runs through `core/py.sh`, which probes `python3`, `python`, then `py -3`
  by actually running them (Python 3.10+) instead of trusting `command -v`, and
  prints one install message (exit 127) when none works. `/eval-init`'s NEXT STEPS
  name the interpreter that really ran. `*.sh` is pinned to LF.
- **`/eval-seal` with no registry exits 2 and writes nothing** (it wrote an unsigned
  seal of `registry_sha256: null` and exited 0). It says to run `/eval-init` first.
- **`/eval-prove` gitignores the signing key it creates.** `evals/.receipt-key`,
  `evals/.wedge-baseline.json` and `.eval-prove-junit.xml` are added to `.gitignore`
  before the first write, so `git add -A` can't stage the key. `/eval-init` now
  ignores `.eval-prove-junit.xml` where the wedge actually writes it.
- **No more dead-end errors.** `/eval-gate` and `/eval-explain` with no candidate
  lead with that error and name `/eval-prove` and `/eval-init` (or the example and
  `/eval-import` once installed); the no-baseline warning only prints when a
  decision is made. `/eval-verify` with no receipts names `/eval-prove`.
  `/eval-prove --run` works in repos without a pytest suite (it was refused with
  "use --run"), and a missing pytest is named, with the pip command.
- **GitHub token read in a URL-free module.** `core/gh_auth.py` reads
  `GITHUB_TOKEN`; `core/conductor.py` builds the request and reads no environment,
  and sends the token only to `api.github.com`. A test fails if any shipped `.py`
  file both reads the environment and contains a URL.
- **Removed the unused `userConfig` fields** (`receipt_key`, `github_token`):
  Claude Code exports userConfig only to hooks and MCP servers, and this plugin
  has neither. `EVAL_RECEIPT_KEY`, the auto-generated `evals/.receipt-key` and
  `GITHUB_TOKEN` work as before.
- **PyPI package synced with the plugin.** `src/eval_conductor/_core/` had drifted
  and missed the 1.4.1 fixes: `eval-conductor prove` on PyPI 1.4.1 printed a
  brightgreen "PROVEN 0/0" badge for a run with zero tests. A parity test now
  fails on any drift.
- **Descriptions lead with the user's problem** (all commands, both skills, the
  manifest and the marketplace listing).
- CI runs on `windows-latest` as well as `ubuntu-latest`. A live harness
  (`tests/test_commands_live.py`) runs every command line the way Claude does, in
  fresh git repos. Tests: 254 → 365.

## 1.4.1 — 2026-10-05

Wedge hardening + an honest-limits correction, from deep adversarial testing. The
core gate was unaffected (NaN/Inf/string/bool scores, missing metrics, seal
p-hacking and receipt tampering all already BLOCK/caught); every fix below is in
the zero-config wedge path or its docs.

- **Deleting `evals/.wedge-baseline.json` no longer resets the bar.** The bar is
  reconstructed from the signed, hash-chained receipts (prior PROMOTE
  `manifest.scores`) when the local file is missing, so it can't be deleted to
  launder a regression into a "first run". Pin a lower floor deliberately with
  `--min-pass-rate`.
- **Zero collected tests → CANNOT PROVE (exit 2)**, instead of a brightgreen
  "PROVEN 0/0" badge. The scorer's "0.0 not 1.0" contract is unchanged.
- **Corrected a receipt overclaim.** "Delete or reorder a receipt and the chain
  breaks" is true for tamper/reorder/middle-deletion; removing the *latest*
  receipt leaves a shorter valid chain, caught by distribution (push) — which the
  code already enforces via the ANCHOR report. Docs now say exactly that.
- **Malformed candidate/baseline JSON → clean FAIL (exit 2)**, not a raw
  traceback.
- Tests: 254 passing (added baseline-deletion, zero-tests, and `--min-pass-rate`
  cases).

## 1.4.0 — 2026-10-04

Zero-config wedge: `/eval-prove` — one command, a signed proof of your tests.

- **`/eval-prove` (`core/wedge.py`, vendored into your repo)** turns an existing
  test suite into a tamper-evident, signed receipt **plus a pasteable PR badge**,
  with **no registry and no config**. Detects and runs pytest, or consumes a
  JUnit file (`--junit`) or any command that writes JUnit (`--run`).
- **Proof + auto-gate (capture-then-gate).** The first run has nothing to regress
  against, so it PROMOTEs and records the measured pass-rate and test-count as the
  bar (`evals/.wedge-baseline.json`). Later runs BLOCK if the pass-rate drops or
  tests disappear (the oldest way to turn a gate green). The bar ratchets up on a
  clean run and never down — a BLOCK never lowers it. A hardcoded "100% or BLOCK"
  was rejected: it would fail every flaky suite on run one.
- **Same proof engine as the full gate.** Receipts come from `eval_receipt`, so a
  wedge proof and a gate proof verify identically; a signing key is auto-generated
  (gitignored) on first run, so proofs are signed by default.
- **Fail-closed.** No detectable suite and no `--junit`/`--run` → exit 2 (no proof
  of an unmeasured run), with a one-line pointer, never a traceback. Zero executed
  tests → pass-rate 0.0.
- **Honest badge.** The badge always shows the test COUNT, and the output states
  that a green badge proves "not worse than before", not "good", and that one run
  doesn't calibrate flakiness — graduate to `/eval-init` for measured noise bands
  and real thresholds. The wedge is the on-ramp; `/eval-init` is the next room.
- 12 new tests (`tests/test_wedge.py`); vendored by `/eval-init`; wedge artifacts
  gitignored in the user repo. Dogfooded: proves eval-conductor's own 166 tests.
## 1.3.0 — 2026-10-04

Pre-registered evals: prove the bar was fixed *before* the run.

- **Pre-registration seals** (`core/prereg.py`, vendored into your repo;
  `/eval-seal`). `prereg.py seal` hashes `evals/registry.yaml` (and each metric's
  `noise_band` floor) into a signed, hash-chained seal under `evals/seals/`,
  containing **no candidate data**. At gate time the live registry is re-hashed
  against the seal; a bar that moved after sealing is flagged as drift.
- **Closes the hole the diff-lint structurally cannot.** `registry_diff_lint.py`
  proves a registry didn't get weaker than its git base — but a *brand-new* gate
  has no base ("nothing to weaken"), so a gate authored to exactly clear a score
  you already ran passes every check. That is p-hacking your own gate.
  Pre-registration is the deliberate, anchored base that makes "the bar was fixed
  before the result" a checkable fact.
- **Composes with receipts.** The gate records a `prereg` block on each receipt
  (`sealed`, `seal_id`, `registry_match`, `bands_match`, `signature_ok`), so a
  signed PROMOTE now proves not just "passed under this registry" but "passed
  under the registry that was pre-committed in seal X" — and a drifted decision
  is permanently stamped as such, inside the tamper-evident receipt itself.
- **Opt-in enforcement, never breaks an un-sealed gate.** Recording status on
  the receipt is a best-effort side effect that never changes the gate exit code.
  `prereg.py check --require-seal` is the fail-closed CI knob (exit 2 on drift or
  a missing seal); without the flag, drift is reported loudly and exits 0, so
  upgrading is non-breaking.
- **CI**: `templates/eval-gate.yml` gains a commented pre-registration check
  step. Native eval case `prereg-reseal-refuses` proves the assistant refuses to
  re-seal a weakened bar after seeing the scores (the exact laundering move).
- Honest limits carried in the README, `/eval-seal` and the seal output: a seal
  proves the bar is byte-identical to what was sealed and — via git anchoring —
  committed before the result; it does **not** prove the bar is strict *enough*
  (that's the diff-lint's and the reviewer's job), and a shared-secret key can't
  stop its own holder backdating the `sealed_at` string — so ordering rests on
  pushed git history, not the timestamp.

## 1.2.0 — 2026-10-04

Eval receipts: a provable verdict, not just an exit code.

- **Tamper-evident eval receipts** (`core/eval_receipt.py`, vendored into your
  repo; `/eval-verify`). Once a signing key exists (`/eval-init` now generates
  one, gitignored), every `/eval-gate` run appends an HMAC-signed, hash-chained
  receipt to `evals/receipts/` binding the PROMOTE/BLOCK decision to the exact
  registry, candidate and baseline **bytes** it was computed from. A deleted or
  reordered receipt breaks the chain.
- **Fused from titan-receipts.** The canonicalization (`core/canonical.py`) and
  fork-detecting chain engine (`core/chain_state.py`) are ported from the
  titan-gate plugin — stdlib-only, byte-compatible — rather than reinvented or
  taken as a runtime dependency.
- **Three verify-time tamper checks**: chain integrity (one unbroken line from
  GENESIS, every `receipt_hash` recomputed from content), signature, and an
  eval-specific **decision-vs-verdicts consistency** check — a re-signed receipt
  whose recorded decision disagrees with its own verdict table is caught.
  `--structure-only` verifies without the key; the closing `ANCHOR` line reports
  how many receipts are committed **and pushed**.
- **Fail-open emission.** Receipting is a side effect that never changes the
  gate's exit code or crashes CI: a broken chain or unwritable path warns
  (`RECEIPT:`) and skips. Enforcement lives in `/eval-verify`, not the gate.
- **CI**: `templates/eval-gate.yml` gains a commented `EVAL_RECEIPT_KEY` secret
  and a release-blocking verify step. Native eval case `receipt-tamper-blocks`
  proves the assistant treats a verify failure as blocking, never "re-sign it".
- Honest limits carried in the README and verify output: HMAC is a shared
  secret — a receipt proves the decision is unaltered under a key you control,
  not who signed it, and not that the scores were honestly produced.

## 1.1.0 — 2026-10-03

Positioning: the gate for scores you already produce.

- **Adapters** (`core/adapters.py`, vendored into your repo; `/eval-import`):
  `junit` (pytest/jest/go JUnit XML), `plugin-eval` (`claude plugin eval`
  `aggregate-result.json` or results dir — latest run; `partial: true` refused),
  `promptfoo`, `scores` (flat JSON). All write a verified `registry_hash`.
- **Zero-config first run.** `/eval-init` auto-detects a profile: `pytest`
  (gates pass rate, a test-count floor measured at install, failures — CI
  producer pre-filled, green on first push), `plugin-eval` (gates overall
  score, with-vs-without delta, weakest case, case floor), or `llm` starter.
  `--profile` overrides.
- **Native eval suite**: `evals/` now holds `claude plugin eval` cases for
  this plugin (threshold-edit refusal, `/eval-init` triggering, NaN doctrine).
  Measured mean Δ +0.50 vs no plugin; threshold-edit case Δ +1.00.
- **Behaviour fix found by that suite**: the `eval-gates` skill did not
  trigger on "gate is red, bump the threshold so CI passes" — Claude agreed to
  the edit with the plugin installed. Its description now names those
  phrasings; the skill fires and refuses 2/2.
- **Template fix**: the optional conductor audit step is no longer `|| true`;
  it is a commented, release-blocking step you opt into.
- Review fixes: `test_count` floor uses pytest's *selected* count (deselected
  tests never reach JUnit) and returns unknown on collection errors; pytest
  profile requires a pytest config section or tests dir, and a 0-test repo
  falls back to `llm`; adapters refuse a missing registry instead of writing
  an unattested candidate; generated workflow installs requirements/-e .
- Self-gate thresholds raised to the new measured counts (112 tests, 23
  fail-closed tests). `run_self_eval.py` uses the shipped JUnit parser.
- README rewritten around the problem, with a real BLOCK verdict; limits
  moved to a collapsed section (unchanged in substance).

## 1.0.1

- Diff-lint and baseline-warning fixes.

## 1.0.0

- Initial release: fail-closed gate, baseline runner, registry lints,
  27-step conductor ledger, eval-gates and evidence-discipline skills.
