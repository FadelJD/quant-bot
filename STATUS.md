# STATUS

**To resume:** read this file top to bottom, then do "Next command". Rules: `docs/BRIEF.md` (wins over
everything except `docs/SPEC.md`). Pre-flight facts: `docs/PREFLIGHT.md`. Decisions: `DECISIONS.md`.
Plans: `plans/` (start at `plans/2026_11_11_00_master_index_and_execution_order.md`).

Last updated: 2026-12-15 (wave 2 closed; wave 3 next)

## Now

| Field | Value |
| --- | --- |
| Wave | 3 |
| Plan | 03a to 03e, five lane agents in parallel |
| Branch | `feat/03*` (lanes), `develop` (integration) |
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
| 3 | 03a validation | `feat/03a_validation` | - | lane agent running |
| 3 | 03b live | `feat/03b_live_loop` | - | lane agent running |
| 3 | 03c report | `feat/03c_html_report` | - | lane agent running |
| 3 | 03d xs_rank | `feat/03d_xs_rank` | - | lane agent running |
| 3 | 03e integrations | `feat/03e_integrations` | - | lane agent running |
| 4 | 04a CLI | `feat/04a_cli_wiring` | - | not started |
| 4 | 04b packaging | `feat/04b_packaging_ci` | - | not started |
| 4 | 04c docs | `feat/04c_docs` | - | not started |
| 5 | 05 tests | `feat/05_tests` (may split by package) | - | not started |
| 6 | 06 release-ready | `feat/06_release_ready` | - | not started |

## Parked

- **02d, plan line "trade count falls by an order of magnitude".** At the owner's band of 0.02 the
  synthetic quickstart drops 3 617 to 554 trades (6.5x), not 10x. About 335 trades are forced by
  the strategy itself. 10x needs a band of about 0.06: owner decision (B08). D02's root cause is
  fixed and checked. Details: `docs/handoff/02d.md`, `DECISIONS.md`.

## Resume steps (in order)

Helpers: `docs/orchestration/merge_gate.sh pre|post <plan> [branch]` (includes a Python 3.11
type check), `docs/orchestration/open_pr.sh <plan> <branch> "<title>"`,
`docs/orchestration/ci_wait.sh <pr | sha:COMMIT>`. Never pipe a gate or CI wait without `set -o pipefail`: read their exit codes. Set
`KESTREL_SCRATCH` to a scratch folder. Requests: `docs/orchestration/requests.md`.

1. Wave 3 lanes 03a to 03e run from `docs/orchestration/lane_brief_template.md` plus their
   section of `docs/orchestration/wave3_lane_notes.md`. In a fresh session, a lane whose
   `origin/feat/03*` branch lacks `docs/handoff/<id>.md` saying it is complete is relaunched with
   the same brief and told to continue from its pushed branch.
2. As each lane reports: `merge_gate.sh pre`, `open_pr.sh`, `ci_wait.sh` (exit 0 required), merge,
   `merge_gate.sh post`. Merge order: 03e, 03d, 03c, 03a, 03b.
3. Apply the lanes' requests for files they do not own (register them first), re-run all
   `scripts/checks/*.py` on develop, close the wave 3 gate (BUILD_LOG, OWNER_TODO, STATUS), then
   wave 4: 04a alone, then 04b and 04c.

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

Open: D01, D04, D05 (validation half), D06, D09, D10, D12 (wiring half), D13, D15 (Docker half),
D17, D21, D22 (runner half), D24, D25, D26. D26 is partly done: logs no longer reach stdout (02g);
04a owns the `--json` contract.
