# STATUS

**To resume:** read this file top to bottom, then do "Next command". Rules: `docs/BRIEF.md` (wins over
everything except `docs/SPEC.md`). Pre-flight facts: `docs/PREFLIGHT.md`. Decisions: `DECISIONS.md`.
Plans: `plans/` (start at `plans/2026_11_11_00_master_index_and_execution_order.md`).

Last updated: 2026-12-15 (05-setup merged as PR #19; lanes 05a to 05h running)

## Now

| Field | Value |
| --- | --- |
| Wave | 5 |
| Plan | 05a to 05h test lanes in parallel (05-setup merged) |
| Branch | `feat/05a_tests_data_config`, `feat/05b_tests_features_strategies`, `feat/05c_tests_backtest`, `feat/05d_tests_risk`, `feat/05e_tests_validation`, `feat/05f_tests_execution_notify`, `feat/05g_tests_live`, `feat/05h_tests_cli_e2e` |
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
| 5 | 05 tests | 05-setup `feat/05_setup` (#19, merged); lanes `feat/05a` to `feat/05h` | #19 | 05-setup merged; eight lanes running |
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

Helpers: `docs/orchestration/merge_gate.sh pre|post <plan> [branch]` (secrets scan and a Python
3.11 type check included), `docs/orchestration/open_pr.sh <plan> <branch> "<title>"`,
`docs/orchestration/ci_wait.sh <pr | sha:COMMIT>`. Never pipe a gate or CI wait without
`set -o pipefail`. Set `KESTREL_SCRATCH` to a scratch folder. Requests:
`docs/orchestration/requests.md`.

1. Wave 5 per `docs/orchestration/wave5_lane_notes.md`: 05-setup alone first (shared fixtures,
   pytest and coverage config, coverage-exclusion reasons), then lanes 05a to 05h in parallel.
   A lane whose branch lacks a complete `docs/handoff/05<x>.md` is relaunched from its branch.
2. Merge test PRs one at a time; review every `fix(src):` commit on its own before merging.
3. After wave 5: turn on pytest (85%), the 100% gate on backtest/risk/validation and the benchmark
   job in `ci.yml`; run the full definition of done (docs/BRIEF.md) on develop.
4. Plan 06: release-ready (no tag, no release, no publish), the final PR from develop into main
   left open, then a fresh subagent re-checks everything from a clone of develop.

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

- Orchestrator: D28 (PR #17), D29 (PR #18).

All D01 to D29 are fixed and proved by check scripts. Wave 5 writes each one's named test (mapping in `docs/orchestration/wave5_lane_notes.md`). Every closed defect still needs its named test in wave 5. Wave 5 turns each closing check into a named test.
