# STATUS

**To resume:** read this file top to bottom, then do "Next command". Rules: `docs/BRIEF.md` (wins over
everything except `docs/SPEC.md`). Pre-flight facts: `docs/PREFLIGHT.md`. Decisions: `DECISIONS.md`.
Plans: `plans/` (start at `plans/2026_11_11_00_master_index_and_execution_order.md`).

Last updated: 2026-12-10, stopped at the owner's request mid wave 2

## Now

| Field | Value |
| --- | --- |
| Wave | 2 |
| Plan | 02a to 02g, seven lane agents in parallel |
| Branch | `feat/02*` (lanes), `develop` (integration) |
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
| 2 | 02a data | `feat/02a_data_layer` | - | lane told to wrap up and push; check `docs/handoff/02a.md` on the branch |
| 2 | 02b features | `feat/02b_features_strategies` | - | lane told to wrap up and push; check `docs/handoff/02b.md` and `scripts/checks/02b.py` on the branch |
| 2 | 02c backtest | `feat/02c_backtest_engine` | - | lane done (b88cdf8); pre-merge gate not run yet |
| 2 | 02d risk | `feat/02d_risk_layer` | - | lane done (a28c36e); pre-merge gate passed; one plan line parked (see Parked) |
| 2 | 02e adapters | `feat/02e_execution_adapters` | #4 | lane done (c49eeca); pre-merge gate passed; PR open, CI not yet checked |
| 2 | 02f notify | `feat/02f_notify_telegram` | #3 | merged; checks/02f green on develop |
| 2 | 02g ledger | `feat/02g_run_ledger` | #2 | merged; checks/02g green on develop |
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

- **02d, plan line "trade count falls by an order of magnitude".** At the owner's band of 0.02 the
  synthetic quickstart drops 3 617 to 554 trades (6.5x), not 10x. About 335 trades are forced by
  the strategy itself. 10x needs a band of about 0.06: owner decision (B08). D02's root cause is
  fixed and checked. Details: `docs/handoff/02d.md`, `DECISIONS.md`.

## Resume steps (in order)

Helpers: `docs/orchestration/merge_gate.sh pre|post <plan> [branch]`, `docs/orchestration/open_pr.sh
<plan> <branch> "<title>"`, `docs/orchestration/ci_wait.sh <pr>`. Set `KESTREL_SCRATCH` to a scratch
folder. Requests to apply: `docs/orchestration/requests.md` (status `open`).

1. Check 02a and 02b: on each `origin/feat/...` branch, does `docs/handoff/<id>.md` say the plan
   is complete, and does `scripts/checks/<id>.py` exist? If not, relaunch that lane with
   `docs/orchestration/lane_brief_template.md` and the matching section of
   `docs/orchestration/wave2_lane_notes.md`, telling it to continue from its pushed branch.
2. PR #4 (02e): `ci_wait.sh 4`; if the four test jobs pass, merge, then `merge_gate.sh post 02e`.
3. 02d: `open_pr.sh 02d feat/02d_risk_layer "feat: plan 02d risk layer"`, CI, merge, post gate.
4. 02b, then 02c, then 02a: `merge_gate.sh pre`, open PR, CI, merge, post gate. (02c calls
   02b's and 02d's APIs, so it goes after them.)
5. Apply the `open` requests in `docs/orchestration/requests.md` that belong to the orchestrator
   (round_qty tolerance, safety-adapters flip, OKX out of env.example, region helper non-JSON,
   CONTRACTS entries for risk and backtest), re-running checks 02c and 02d after the round_qty fix.
6. Close the wave 2 gate (master index section 6): BUILD_LOG lines from each handoff, owner items
   to OWNER_TODO, STATUS. Then write wave 3 notes and launch the five wave 3 lanes, passing each
   the requests marked `passed to 03x`.

## Denied actions

None so far.

## Gate schedule

`docs/CONTRACTS.md` section "Staged gates". On since plan 01: locked install, secrets scan, format,
ruff check, mypy --strict, lint-imports, import check, smoke (CI, both OSes). Pending: pytest and
coverage (05), benchmark (05), Docker build (04b).

## Defect register status

Closed in plan 01: D08, D14, D15 (lock and baseline half), D16, D27 (checks in `scripts/checks/01.py`
and `docs/handoff/01.md`). Open: everything else in master index section 8.
