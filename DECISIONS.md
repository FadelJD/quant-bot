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
