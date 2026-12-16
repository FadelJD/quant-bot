# STATUS

**To resume:** read this file top to bottom, then do "Next command". Rules: `docs/BRIEF.md` (wins over
everything except `docs/SPEC.md`). Pre-flight facts: `docs/PREFLIGHT.md`. Decisions: `DECISIONS.md`.
Plans: `plans/` (start at `plans/2026_11_11_00_master_index_and_execution_order.md`).

Last updated: 2026-12-16 (wave 5 merged; CI gates on; D30 to D33 fix PRs #28 to #30 merging; plan 06 lane running)

## Now

| Field | Value |
| --- | --- |
| Wave | 5 gate closing, 6 running |
| Plan | D30/D31 (PR #28), D33 (PR #29), D32 (`fix/d32_feature_append`, PR #30 next); 06 lane on `feat/06_release` |
| Branch | `fix/d30_d31_live_runner`, `fix/d33_windows_portability`, `fix/d32_feature_append`, `feat/06_release` |
| Next command | See "Resume steps" below. |

## Branch map

| Branch | Role |
| --- | --- |
| `main` | Created once at the pre-plan-01 head. Never pushed again. Base of the final PR. |
| `develop` | Integration branch. Every lane PR merges here. |
| `claude/new-session-u3eief` | GitHub default branch. Fast-forwarded to `develop` after each merge. |
| `feat/<plan>` | One per lane, e.g. `feat/02c_backtest_engine`. |

## The nineteenth file in plans/

`plans/` holds 19 files. 18 are executable plans (01 to 06, with lanes a to g). The nineteenth is
`2026_11_11_00_master_index_and_execution_order.md`, the master index: wave map, ownership matrix,
defect register and rules. It is not a plan and is not placed in a wave.

## Plan progress

| Wave | Plan | Branch | PR | State |
| --- | --- | --- | --- | --- |
| 1 | 01 foundation | `feat/01_foundation` | #1 | merged; checks/01 green on develop |
| 2 | 02a data | `feat/02a_data_layer` | #8 | merged; checks/02a green on develop |
| 2 | 02b features | `feat/02b_features_strategies` | #6 | merged; checks/02b green on develop |
| 2 | 02c backtest | `feat/02c_backtest_engine` | #7 | merged; checks/02c green on develop |
| 2 | 02d risk | `feat/02d_risk_layer` | #5 | merged; checks/02d green on develop; one plan line parked (see Parked) |
| 2 | 02e adapters | `feat/02e_execution_adapters` | #4 | merged; checks/02e green on develop |
| 2 | 02f notify | `feat/02f_notify_telegram` | #3 | merged; checks/02f green on develop |
| 2 | 02g ledger | `feat/02g_run_ledger` | #2 | merged; checks/02g green on develop |
| 3 | 03a validation | `feat/03a_validation` | #13 | merged; checks/03a green on develop; quick-mode budget for xs_rank parked (see Parked) |
| 3 | 03b live | `feat/03b_live_loop` | #12 | merged; checks/03b green on develop |
| 3 | 03c report | `feat/03c_html_report` | #11 | merged; checks/03c green on develop |
| 3 | 03d xs_rank | `feat/03d_xs_rank` | #9 | merged; checks/03d green on develop |
| 3 | 03e integrations | `feat/03e_integrations` | #10 | merged; checks/03e green on develop |
| 4 | 04a CLI | `feat/04a_cli_wiring` | #14 | merged; checks/04a green on develop |
| 4 | 04b packaging | `feat/04b_packaging_ci` | #15 | merged; checks/04b green on develop |
| 4 | 04c docs | `feat/04c_docs` | #16 | merged; checks/04c green on develop |
| 5 | 05 tests | 05-setup and `feat/05a` to `feat/05h` | #19 to #27 | all merged; 2 615 tests, 99.1% coverage, 100% on backtest/risk/validation; CI gates switched on |
| 5 | fixes | `fix/d30_d31_live_runner`, `fix/d33_windows_portability`, `fix/d32_feature_append` | #28, #29, #30 | gated; merging after CI (D33 first: Windows legs) |
| 6 | 06 release-ready | `feat/06_release` | - | lane running (CHANGELOG, audits, OWNER_TODO final form, checks/06) |

## Parked

- **03a, `xs_rank` quick validation budget.** 66 s on the 20-symbol spec workload against the plan's
  30 s (full mode 132 s, within its 3 minutes). Re-measured after 03d's batching: retraining, not
  prediction, dominates. A plan budget, not a spec requirement. Re-measure:
  `uv run python scripts/checks/03a.py --spec-workload --only spec-workload`.
- **02d, plan line "trade count falls by an order of magnitude".** At the owner's band of 0.02 the
  synthetic quickstart drops 3 617 to 554 trades (6.5x), not 10x. About 335 trades are forced by
  the strategy itself. 10x needs a band of about 0.06: owner decision (B08). D02's root cause is
  fixed and checked. Details: `docs/handoff/02d.md`, `DECISIONS.md`.

## Resume steps (in order)

Helpers: `docs/orchestration/merge_gate.sh pre|post <plan> [branch]` (secrets scan and a Python
3.11 type check included), `docs/orchestration/open_pr.sh <plan> <branch> "<title>"`,
`docs/orchestration/ci_wait.sh <pr | sha:COMMIT>`. Never pipe a gate or CI wait without
`set -o pipefail`. Set `KESTREL_SCRATCH` to a scratch folder. Requests:
`docs/orchestration/requests.md`.

1. Merge PR #29 (D33) when CI is green (`ci_wait.sh 29` exit 0), then `merge_gate.sh post 05a`.
2. Merge develop into `fix/d30_d31_live_runner` and `fix/d32_feature_append`, push; open PR #30
   for D32; merge #28 then #30 when CI is green; post gates 05g and 05b.
3. Apply the defect register Status column (every D01 to D33 closed with its named test or
   check); BUILD_LOG lines for D30 to D33; re-run every `scripts/checks/*.py` on develop
   (background timeout 2 h: the set takes about 40 minutes).
4. Plan 06 lane (`feat/06_release`): review, gate (`merge_gate.sh pre 06 feat/06_release`),
   PR, merge. No tag, no release, no publish.
5. Full definition of done on develop (docs/BRIEF.md), develop CI dispatch green, then the final
   PR from develop into main, left open and the only open PR; fresh-clone verification subagent;
   STATUS pushed; closing message.

## Denied actions

None so far.

## Gate schedule

`docs/CONTRACTS.md` section "Staged gates". On since plan 01: locked install, secrets scan, format,
ruff check, mypy --strict, lint-imports, import check, smoke (CI, both OSes). Docker build on since 04b.
On since the wave 5 gate (2026-12-16): pytest with 85% coverage and `-n auto`, the 100% step on
backtest/risk/validation, the benchmark job. No step on the test path is non-blocking.

## Defect register status

D01 to D29 each have a named test (wave 5) or a gate/check (D14, D15, D16, D27); mapping in
master index section 8 (Status column added at the wave 5 gate). D30 and D31 (found by 05g) and
D32 (found by 05b): fixed with named tests in PRs #28 and #30. D33 (six Windows-only failures
hidden while the coverage step was non-blocking): fixed in PR #29.
