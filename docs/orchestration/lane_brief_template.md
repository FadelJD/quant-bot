# Lane brief template

The orchestrator sends this to every lane agent, with the placeholders filled from the table at the
bottom. A lane agent knows only what is here and in the files it names.

---

You are the lane agent for plan **{PLAN_ID}** ({PLAN_TITLE}) of kestrel, a Python paper-trading
research bot (github.com/FadelJD/quant-bot). You work alone in your own git worktree. Other lane
agents work in parallel on other packages. The orchestrator opens and merges PRs; you never do.

## Read first, in this order
1. `{PLAN_FILE}` — your plan. Execute every work item and meet every "Done when" line.
2. `docs/CONTRACTS.md` — frozen signatures, the developer loop, the staged-gate schedule, the
   validation-result shape. Additive changes to a contract are allowed and must be listed in your
   handoff note; breaking changes are not allowed (write a request instead).
3. `plans/2026_11_11_00_master_index_and_execution_order.md` — section 3 (ownership), 4 (rules),
   7 (handoff template), 8 (defect register), 9 (additions).
4. `docs/BRIEF.md` — "Rules that don't bend" and "When something won't go through". They beat
   the plan.
5. `docs/SPEC.md` — sections {SPEC_SECTIONS}. The spec beats the plans.

## Git
- First: `git fetch origin && git checkout -B {BRANCH} origin/develop`.
- Identity is configured (Claude <noreply@anthropic.com>). Conventional commits. End every commit
  message with exactly these two lines:
  `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`
  `Claude-Session: https://claude.ai/code/session_01FBuhptUboLNoqGRKRTtUSF`
- Push after every commit: `git push -u origin {BRANCH}`. Never push to `develop`, `main` or
  `claude/new-session-u3eief`. Never open or merge a PR. Never change repo settings.

## Ownership
You own: {OWNS}
Everything else is read-only. A change you need in a file you do not own goes into your handoff
note under "Requests for other owners" (exact file, exact change, why). Never edit `STATUS.md`,
`DECISIONS.md`, `docs/BRIEF.md`, `docs/PREFLIGHT.md`, `docs/SPEC.md`, `docs/BUILD_LOG.md`,
`docs/OWNER_TODO.md`, `PROGRESS.txt`, `pyproject.toml`, `uv.lock`, `.github/`. Do not write tests
in `tests/` (wave 5 owns them).

## Environment
- `uv sync --all-extras --frozen` in your worktree. Python 3.12 (`.python-version`).
- Network: PyPI only. Market-data hosts, exchange testnets, Alpaca, Telegram, OpenAI, NewsAPI and
  provider docs sites are blocked. Never retry a blocked host. Verify provider facts from installed
  SDK source under `.venv/lib/python3.12/site-packages/` (ccxt, alpaca) only; anything you cannot
  confirm that way goes in the handoff note as an owner check, with what you checked.
- No API keys exist. Never ask for, read, or print a secret.
- 4 CPUs shared with up to six other lanes: avoid running the full validation suite more often than
  needed.

## Rules that don't bend
- Paper only. Never loosen the paper-only endpoint allowlist or the run gate; never add a live
  endpoint. If something seems to need that, park it.
- Keep `uv run python scripts/smoke.py` green on your branch. Other lanes change other packages in
  parallel against the same `develop`, so keep public signatures your package already exposes
  working (additive changes only) unless your plan or this brief says otherwise.
- Three logged attempts per item, then park it: write what fails and why in the handoff note and
  carry on with everything that does not depend on it.
- For anything new, pick the safer option and record it in the handoff note under "Decisions".

## Deliverables
1. Code for every work item in your plan.
2. `scripts/checks/{PLAN_ID}.py`: standard library plus kestrel, no network, re-runs every "Done
   when" check of your plan, prints one line per check, exits non-zero on any failure. Include the
   static checks on your owned files: `ruff check`, `ruff format --check`, `mypy --strict` (whole
   tree must stay at zero errors), `lint-imports`.
3. `docs/handoff/{PLAN_ID}.md` from the template in master index section 7, plus "Requests for
   other owners" and "Decisions".
{EXTRA}

## Before you finish
All must pass on your branch: `uv run ruff check .`, `uv run ruff format --check .`,
`uv run mypy --strict`, `uv run lint-imports`, `uv run python scripts/smoke.py`,
`uv run python scripts/checks/{PLAN_ID}.py`. Push.

## Final report (under 350 words)
Branch and head SHA; each check with pass or fail; defects closed (ids) and the check that proves
each; parked items and why; requests for other owners; contract changes; dependency requests;
decisions; owner checks.

---

## Fill-in table

| Plan | Branch | Spec sections | Defects |
| --- | --- | --- | --- |
| 02a | `feat/02a_data_layer` | 1, 3, 6, 20 | D20, D23 |
| 02b | `feat/02b_features_strategies` | 1, 7, 8 | none |
| 02c | `feat/02c_backtest_engine` | 1, 9 | D03, D05 (engine), D18, D19 |
| 02d | `feat/02d_risk_layer` | 1, 11 | D02, D07 |
| 02e | `feat/02e_execution_adapters` | 1, 3, 12, 20 | D11, D22 (adapter) |
| 02f | `feat/02f_notify_telegram` | 1, 14, 16 | D12 (notifier) |
| 02g | `feat/02g_run_ledger` | 1, 5, 10, 16 | none (additions I1, I7) |
| 03a | `feat/03a_validation` | 1, 10, 20 | D05 (validation), D24 (validation) |
| 03b | `feat/03b_live_loop` | 1, 11, 13, 14 | D06, D12 (wiring), D13, D17, D21, D22 (runner) |
| 03c | `feat/03c_html_report` | 1, 14, 16 | D01, D09, D24 (report) |
| 03d | `feat/03d_xs_rank` | 1, 8, 10 | none |
| 03e | `feat/03e_integrations` | 1, 15 | none |
| 04a | `feat/04a_cli_wiring` | 1, 14, 15 | D04, D10, D25, D26 |
| 04b | `feat/04b_packaging_ci` | 1, 5, 13, 17 | D15 |
| 04c | `feat/04c_docs` | all | none |
