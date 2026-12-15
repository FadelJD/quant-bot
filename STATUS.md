# STATUS

**To resume:** read this file top to bottom, then do "Next command". Rules: `docs/BRIEF.md` (wins over
everything except `docs/SPEC.md`). Pre-flight facts: `docs/PREFLIGHT.md`. Decisions: `DECISIONS.md`.
Plans: `plans/` (start at `plans/2026_11_11_00_master_index_and_execution_order.md`).

Last updated: 2026-12-15 (develop's Windows 3.12 leg red until PR #18 (D29) merges; then PR #17 (D28); then wave 4 gate)

## Now

| Field | Value |
| --- | --- |
| Wave | 4 |
| Plan | 04b and 04c in parallel (04a merged) |
| Branch | `feat/04b_packaging_ci`, `feat/04c_docs` (lanes), `develop` (integration) |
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
| 5 | 05 tests | `feat/05_tests` (may split by package) | - | not started |
| 6 | 06 release-ready | `feat/06_release_ready` | - | not started |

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

Helpers: `docs/orchestration/merge_gate.sh pre|post <plan> [branch]` (includes a Python 3.11
type check), `docs/orchestration/open_pr.sh <plan> <branch> "<title>"`,
`docs/orchestration/ci_wait.sh <pr | sha:COMMIT>`. Never pipe a gate or CI wait without
`set -o pipefail`: read their exit codes. Set `KESTREL_SCRATCH` to a scratch folder. Requests:
`docs/orchestration/requests.md`.

1. 04a runs from `docs/orchestration/lane_brief_template.md` plus its section of
   `docs/orchestration/wave4_lane_notes.md`. If `origin/feat/04a_cli_wiring` lacks a complete
   `docs/handoff/04a.md`, relaunch it with the same brief, told to continue from its branch.
2. When 04a reports: gate, PR, CI (exit 0), merge, post gate. Then launch 04b and 04c in parallel
   with their sections of the wave 4 notes.
3. Merge 04b, then 04c; apply 04c's CI request after 04b merges; re-run all
   `scripts/checks/*.py`; close wave 4; then plan 05 (tests, may split by package; source fixes
   through the orchestrator one at a time), then 06 (release-ready, no tag, no release).

## Denied actions

None so far.

## Gate schedule

`docs/CONTRACTS.md` section "Staged gates". On since plan 01: locked install, secrets scan, format,
ruff check, mypy --strict, lint-imports, import check, smoke (CI, both OSes). Pending: pytest and
coverage (05), benchmark (05), Docker build (04b).

## Defect register status

Closed, each with the check that fails if it returns (see the handoff notes):
- 01: D08, D14, D15 (lock and baseline half), D16, D27.
- 02a: D20, D23. 02c: D03, D05 (engine half), D18, D19. 02d: D02, D07. 02e: D11, D22 (adapter
  half). 02f: D12 (notifier half).

- 03a: D05 (validation half), D24 (validation half). 03b: D06, D12 (wiring half), D13, D17, D21,
  D22 (runner half). 03c: D01, D24 (report half), D09 (library half).

- 04a: D04, D09 (CLI half), D10, D25, D26, D06 (CLI half).

- 04b: D15 (Docker half; CI's docker job builds the image).

Open: D28 (`xs_rank` deep copy and the audit recorder; fix in PR #17), D29 (Windows paths in run ids; fix in PR #18). Named tests for both in wave 5. Every closed defect still needs its named test in wave 5. Wave 5 turns each closing check into a named test.
