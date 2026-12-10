# STATUS

**To resume:** read this file top to bottom, then do "Next command". Rules: `docs/BRIEF.md` (wins over
everything except `docs/SPEC.md`). Pre-flight facts: `docs/PREFLIGHT.md`. Decisions: `DECISIONS.md`.
Plans: `plans/` (start at `plans/2026_11_11_00_master_index_and_execution_order.md`).

Last updated: 2026-12-10 (main and develop created at f9690ce)

## Now

| Field | Value |
| --- | --- |
| Wave | 1 |
| Plan | 01 foundation (lane agent running in its own worktree) |
| Branch | `feat/01_foundation` (lane), `develop` (integration) |
| Next command | When `feat/01_foundation` is pushed and its report is in: open PR into `develop`, run the merge gate (master index section 6), merge, then launch the seven wave-2 lanes. If no lane agent is running (fresh session), check `git log origin/feat/01_foundation`; if it is incomplete, re-run plan 01 from that branch. |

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
| 1 | 01 foundation | `feat/01_foundation` | - | in progress |
| 2 | 02a data | `feat/02a_data_layer` | - | not started |
| 2 | 02b features | `feat/02b_features_strategies` | - | not started |
| 2 | 02c backtest | `feat/02c_backtest_engine` | - | not started |
| 2 | 02d risk | `feat/02d_risk_layer` | - | not started |
| 2 | 02e adapters | `feat/02e_execution_adapters` | - | not started |
| 2 | 02f notify | `feat/02f_notify_telegram` | - | not started |
| 2 | 02g ledger | `feat/02g_run_ledger` | - | not started |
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

Defined by plan 01 in `docs/CONTRACTS.md` once it exists. Until then: lock file, secrets scan,
formatting, import check, smoke (per docs/BRIEF.md "Gates").
