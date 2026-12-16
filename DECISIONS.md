# Decisions

Every decision taken during the unattended run, dated. Owner decisions from the brief first, then
anything new (the safer option is always taken). Newest entries go at the bottom of the log.

## Adopted from docs/BRIEF.md (2026-12-10)

| Id | Decision | Source |
| --- | --- | --- |
| B01 | No tag and no release. Plan 06 stops at release-ready: CHANGELOG, version, wheel built and install-tested, final PR from `develop` into `main` open with green checks. | Brief |
| B02 | Seven lanes in wave 2. | Brief |
| B03 | Synthetic fixtures only; the owner runs `scripts/fetch_fixtures.py` later. | Brief |
| B04 | Drop OKX from the sandbox allowlist if its demo mode cannot be verified offline. | Brief |
| B05 | `xs_rank` ships behind the `[ml]` extra; marked experimental only if Windows CI fails. | Brief |
| B06 | `kestrel backtest` runs quick validation by default; `--no-validate` skips it. | Brief |
| B07 | `kestrel run` refuses when there is no validation verdict at all. **Stricter than the spec**, which only refuses a `fail` verdict. | Brief |
| B08 | No-trade rebalance band default 0.02. | Brief |
| B09 | Slippage and participation use the previous bar's volume (`participation_basis: prev_bar`). | Brief |
| B10 | Report charts: the first plotly option that keeps the report under 2 MB. | Brief |
| B11 | Add `pytest-randomly` and `psutil`; skip `mutmut`. | Brief |
| B12 | Spec section 21: keep the name `kestrel`; build both adapters, owner picks at run time; AI provider Anthropic first, OpenAI second, both optional and off; document all three hosting options, deploy nothing; dated universes kept and flagged for owner confirmation. | Brief |
| B13 | Branches: `main` created once at the head of `claude/new-session-u3eief` before plan 01 and never pushed again; `develop` is the integration branch; lanes on `feat/<plan>`. GitHub's default branch is left unchanged. | Brief |
| B14 | Provider facts are verified from installed SDK source and GitHub only; anything else becomes an owner check. No retries against blocked hosts. | Brief |

## Log

- 2026-12-10 · D01 · The nineteenth file in `plans/` is the master index (`..._00_...`); it is not an executable plan and is not placed in a wave.
- 2026-12-10 · D02 · `claude/new-session-u3eief` is fast-forwarded to `develop` after every merge so a fresh session on GitHub's default branch sees the current STATUS.md. STATUS.md updates are committed directly to `develop` by the orchestrator (never by lanes).
- 2026-12-10 · 01 · `risk.rebalance_band` default set to 0.02 in config by plan 01 (B08), so 02d never edits `config.py`.
- 2026-12-10 · 01 · `ruff check`, `mypy --strict` and `lint-imports` enforced in CI from plan 01 (tree clean at switch-on), earlier than the brief's minimum.
- 2026-12-10 · 01 · Ruff reads Python files only, so it can never reformat `docs/SPEC.md` or the plans.
- 2026-12-10 · 01 · Ruff blind-except rule `BLE` enabled; every blind except needs a reason.
- 2026-12-10 · 01 · `RunConfig.fingerprint()` covers the whole config: any edit needs a fresh verdict (stricter).
- 2026-12-10 · 01 · Packaged env template is `_templates/env.example`; repo copy `.env.example`; `.env` on init.
- 2026-12-10 · 01 · Report size limit is 5 000 000 bytes (stricter decimal reading).
- 2026-12-10 · 01 · CI uses `astral-sh/setup-uv@v7` with uv pinned to 0.11.32 and `actions/checkout@v5`.
- 2026-12-10 · 01 · pre-commit hooks run through `uv run`, so pre-commit and CI share tool versions.
- 2026-12-10 · 01 · `StateReader` is frozen in `kestrel.notify.telegram` (not `live.state`) so `notify/` never imports `live/`.
- 2026-12-10 · 01 · `Secrets()` no longer reads `.env` implicitly; `Secrets.load(env_file)` does (tests stay hermetic).
- 2026-12-10 · 02d · PARKED plan line "trade count falls by an order of magnitude": at the owner's band 0.02 (B08) the quickstart drops 3 617 to 554 trades (6.5x). Three attempts logged in `docs/handoff/02d.md`; ~335 trades are forced by the strategy itself. 10x needs a band of about 0.06, which is an owner decision. D02's root cause (re-trading weight drift) is closed by checks `band-mechanism` and `band-quickstart` (asserts at least 5x).
- 2026-12-10 · 02e · OKX dropped from the sandbox allowlist (B04): ccxt's OKX demo mode keeps the live host and only adds a header, which can never meet spec section 12's testnet-URL rule. CCXT gate is now a hard-coded per-exchange allowlist of sandbox hosts.
- 2026-12-10 · 02c · `profit_factor` is None (not inf) with no losing round trips, so `metrics.json` stays valid JSON.
- 2026-12-10 · orchestration · The machine restarted once during wave 2; lanes resumed by message with no work lost.
- 2026-12-15 · orchestration · PROCESS SLIP: PR #7 (02c) was merged while CI failed `mypy --strict` on Python 3.11 (numpy 2.4 stubs). A `| grep` after `ci_wait.sh` hid its failure code. Fixed on develop in the next commit; the merge gate now type-checks under Python 3.11 too, and `ci_wait.sh` is never piped.
- 2026-12-15 · 03e (pre-launch) · The Anthropic narrative client uses the official `anthropic` SDK (optional `[ai]` extra), default model `claude-opus-5-5`, effort `low`, server-side refusal fallbacks (`fallbacks="default"`) on by default; the OpenAI client stays a separate httpx implementation. Safer than a hand-rolled HTTP client: typed errors, built-in retries, current request shape.
- 2026-12-15 · orchestration · PROCESS SLIP (second): PR #11 (03c) was opened while its pre-merge gate failed, because `merge_gate.sh ... | tail` hid the exit code. Nothing was merged. The failure (a check comparing against the example JSON's stored config fingerprint, stale after `LLMConfig.effort` was added) was fixed on the lane branch without changing what it asserts. All gate chains now run under `set -o pipefail`.
- 2026-12-15 · 04a (pre-launch) · `kestrel run --rehearse` runs on SimClock + MockAdapter over synthetic bars for the config's universe, offline, and never reaches a broker. The verdict gate guards real paper runs, so a rehearsal does not need a verdict; it prints the verdict status. The real `run` gate is unchanged (B07 still applies).
- 2026-12-15 · 03a · PARKED: `xs_rank` quick validation on the 20-symbol spec workload takes 66 s against the plan's 30 s budget (full mode 132 s, within 3 min). Retraining dominates. A plan budget, not a spec requirement; the spec's 60 s backtest benchmark passes.
- 2026-12-15 · orchestration · PR #14 (04a) failed CI's secrets scan on two false positives (a placeholder test key and a handoff summary line) that the local gate did not run. Marked with the scanner's inline allowlist comment; the merge gate now runs the CI-form secrets scan too.
- 2026-12-15 · 05 · The spec's tier budgets (unit under 10 s, integration under 2 min) are measured as CI and the definition of done run the suite: `pytest -n auto`. Thresholds unchanged. Serial times are larger and reported in the closing message (integration 175 s serially with 05a to 05e merged, dominated by the spec's named validation tests).
- 2026-12-15 · 05 · The kestrel `NaiveDatetimeWarning` error filter moved from the pytest ini to `tests/conftest.py` (`pytest_configure`): naming a kestrel class in the ini imported kestrel before pytest-cov started, so `errors.py` read 69% instead of 100% (found by 05a).
- 2026-12-15 · 05 · Random-walk named test: seeds 6 and 18's pinned Sharpe and DSR moved by under 0.002 after 05d's gross-fit fix (6f3a0ca, confirmed by reverting it); verdicts unchanged and never `pass`. The two rows were updated; the spec assertion was not touched.
- 2026-12-15 · orchestration · Slip: a fix to 05g's test file was pushed to its lane branch while the secrets scan still failed (a `;` instead of `&&`); corrected in the next commit before any gate or merge.
- 2026-12-16 · orchestration · PROCESS GAP: while the pytest-with-coverage step was `continue-on-error`, `ci_wait.sh` judged a PR only by the job's conclusion, which stays green when a non-blocking step fails. Six Windows-only test failures stayed hidden through wave 5 (and the earlier stale PR #27 run also hid a 77.7% partial-tree coverage). Switching the gate on exposed them; they became D33 (PR #29). `ci_wait.sh` now requires every job to succeed, and no step on the test path is non-blocking any more.
- 2026-12-16 · orchestration · D30's re-read after an adapter error covers any cycle that traded (step 5, and step 2's halt flatten), not only step 5 as first written; when the re-read also fails the step-1 snapshot is kept and the cycle is marked `snapshot_stale` (the broker wins at the next reconcile). D32 (05b's observation) is fixed rather than deferred: a one-line change with a named test.
- 2026-12-16 · orchestration · D33: paths are written with forward slashes on every platform wherever kestrel serialises them (canonical JSON, config YAML, log lines, `config show --json`), matching D29's `portable_dump`. Linux output is unchanged byte for byte.
- 2026-12-16 · orchestration · Fresh-clone verification (brief): every definition-of-done command passed from a clean clone of `develop` at 52c3bbf, and 30 of 33 defects were rated STRONG (revert experiments on D07, D13, D19, D29 to D33 failed their tests). Fixed what it found: D11's cost-basis half was not closed as claimed (the live store kept the broker's 0 for CCXT; the runner now keeps a weighted-average cost from its own fills); D15, D16 and D27 were closed only by a hand-run check script, now named tests in every CI test job; D23's register row now cites the test that catches the rewrite; D27's wording corrected; OWNER_TODO's `--strategy` advice no longer applies it to `data fetch`. Branch protection (CI does not block direct pushes) is a repository setting the brief reserves for the owner: added to OWNER_TODO.
