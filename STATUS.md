# STATUS

**To resume:** read this file top to bottom, then do "Next command". Rules: `docs/BRIEF.md` (wins over
everything except `docs/SPEC.md`). Pre-flight facts: `docs/PREFLIGHT.md`. Decisions: `DECISIONS.md`.
Plans: `plans/` (start at `plans/2026_11_11_00_master_index_and_execution_order.md`).

Last updated: 2026-12-10 (wave 1 done, PR #1 merged at 9d57eeb)

## Now

| Field | Value |
| --- | --- |
| Wave | 2 |
| Plan | 02a to 02g, seven lane agents in parallel |
| Branch | `feat/02*` (lanes), `develop` (integration) |
| Next command | As each wave-2 lane reports: open its PR into `develop`. Merge in the order 02g, 02f, 02a, 02b, 02d, 02c, 02e, one at a time, each through the merge gate (master index section 6). Lane briefs: `docs/orchestration/lane_brief_template.md` + `docs/orchestration/wave2_lane_notes.md`. In a fresh session, check which `origin/feat/02*` branches exist and relaunch only the lanes with no complete handoff note. |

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
| 2 | 02a data | `feat/02a_data_layer` | - | lane agent running |
| 2 | 02b features | `feat/02b_features_strategies` | - | lane agent running |
| 2 | 02c backtest | `feat/02c_backtest_engine` | - | lane agent running |
| 2 | 02d risk | `feat/02d_risk_layer` | - | lane agent running |
| 2 | 02e adapters | `feat/02e_execution_adapters` | - | lane agent running |
| 2 | 02f notify | `feat/02f_notify_telegram` | - | lane agent running |
| 2 | 02g ledger | `feat/02g_run_ledger` | - | lane agent running |
| 3 | 03a validation | `feat/03a_validation` | - | not started |
| 3 | 03b live | `feat/03b_live_loop` | - | not started |
| 3 | 03c report | `feat/03c_html_report` | - | not started |
| 3 | 03d xs_rank | `feat/03d_xs_rank` | - | not started |
| 3 | 03e integrations | `feat/03e_integrations` | - | not started |
| 4 | 04a CLI | `feat/04a_cli_wiring` | - | not started |
| 4 | 04b packaging | `feat/04b_packaging_ci` | - | not started |
| 4 | 04c docs | `feat/04c_docs` | - | not started |
| 5 | 05 tests | `feat/05_tests` (may split by package) | - | not started |
| 6 | 06 release-ready | `feat/06_release_ready` | - | not started |

## Parked

Nothing parked.

## Denied actions

None so far.

## Gate schedule

`docs/CONTRACTS.md` section "Staged gates". On since plan 01: locked install, secrets scan, format,
ruff check, mypy --strict, lint-imports, import check, smoke (CI, both OSes). Pending: pytest and
coverage (05), benchmark (05), Docker build (04b).

## Defect register status

Closed in plan 01: D08, D14, D15 (lock and baseline half), D16, D27 (checks in `scripts/checks/01.py`
and `docs/handoff/01.md`). Open: everything else in master index section 8.
