# STATUS

**To resume:** read this file top to bottom, then do "Next command". Rules: `docs/BRIEF.md` (wins over
everything except `docs/SPEC.md`). Pre-flight facts: `docs/PREFLIGHT.md`. Decisions: `DECISIONS.md`.
Plans: `plans/` (start at `plans/2026_11_11_00_master_index_and_execution_order.md`).

Last updated: 2026-12-16 (DONE: definition of done met on develop; final PR #32 open for the owner)

## Now

| Field | Value |
| --- | --- |
| Wave | complete (1 to 6) |
| Plan | none running |
| Branch | `develop` (head is the final PR's head) |
| Next command | Nothing for the agent. The owner reviews and merges PR #32 (develop into main), then follows `docs/OWNER_TODO.md` "Start a paper run". |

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
| 5 | fixes | `fix/d30_d31_live_runner`, `fix/d33_windows_portability`, `fix/d32_feature_append` | #28, #29, #30 | merged; CI green on all 13 jobs |
| 6 | 06 release-ready | `feat/06_release` | #31 | merged; checks/06 green on develop; no tag, no release, no publish |
| verify | fresh-clone verifier findings | `fix/verifier_findings` | #33 | merged (D11 live cost basis; D15, D16, D27 as named tests; register and OWNER_TODO corrections) |
| final | develop into main | `develop` | #32 | OPEN, left for the owner and the only open PR |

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

The brief's run is complete. If anything is asked later:
1. Read `docs/release/0.1.0.md` (the release audit) and `docs/OWNER_TODO.md`.
2. Any change goes on a `fix/<topic>` branch from `develop`, through `merge_gate.sh pre <plan>`,
   a PR into `develop`, `ci_wait.sh` exit 0, merge; PR #32 then updates by itself. Never push
   `main`, never tag.

## Denied actions

None so far.

## Gate schedule

`docs/CONTRACTS.md` section "Staged gates". On since plan 01: locked install, secrets scan, format,
ruff check, mypy --strict, lint-imports, import check, smoke (CI, both OSes). Docker build on since 04b.
On since the wave 5 gate (2026-12-16): pytest with 85% coverage and `-n auto`, the 100% step on
backtest/risk/validation, the benchmark job. No step on the test path is non-blocking.

## Defect register status

D01 to D33 are all closed; none is deferred. Each has the named test (or, for D14, the blocking
lint and type gates) that fails if it comes back, in master index section 8's Status
column; `scripts/checks/06.py` verifies every cited test exists. A fresh-clone verifier ran the
definition of done and rated every cited test (2026-12-16); its findings were fixed in PR #33
(DECISIONS.md, BUILD_LOG).
