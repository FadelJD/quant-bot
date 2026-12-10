# Pre-flight answers

Written 2026-12-10, before plan 01, in answer to the owner's twelve pre-flight questions. Checked in
a throwaway clone; no tracked file was changed while answering. Where it says "guess", it was not
verified.

## How I'd run it

**1. Parallel subagents.** Yes. Background subagents, each in its own git worktree on its own
branch.
- Concurrency: the Agent tool states no hard cap (guess). The Workflow tool has a guideline of
  under 10 agents and only runs if the brief says "use a workflow".
- Machine: 4 CPUs and 60 GB free disk. Each worktree's environment is about 780 MB.
- Recommendation: 7 agents at once is feasible for wave 2. The limit is CPU when several run the
  30-second validate at once, not disk.
- Merging: subagents push their own branches. The orchestrator does every merge.

**2. Push and merge.** The token has admin rights on the repo, and nothing is protected.
- Branches at the time: only `claude/new-session-u3eief`, also GitHub's default branch. No `main`,
  no `develop`, 0 PRs.
- PRs: can be opened and merged through `gh api` REST. `gh pr` porcelain is refused.
- Needs explicit permission in the brief: creating `develop`, `feat/*` and `main`; opening PRs;
  merging them; tagging.
- "Merged" in the wave plan means merged into `develop`. `main` only appears in plan 06.

**3. CI.** Yes, `.github/workflows/ci.yml` is active.
- Runs: Ubuntu and Windows on Python 3.11 and 3.12; sync, secrets scan, ruff, format check, mypy,
  import-linter, pytest with an 85% coverage gate, `kestrel --help`; Ubuntu benchmark job.
- Triggers at the time: pushes to `main`, `develop`, `claude/**`, `feat/**`; PRs to `main`, `develop`.
- Status: all 3 runs failed at the first step: the uv setup step's cache needs a committed `uv.lock`.
- Next failures after that: missing secrets baseline, 385 ruff findings, 46 unformatted files,
  34 mypy errors, then "no tests collected" (pytest exits non-zero).

## The plans

**4. Plans, ownership and dependencies.**

| Wave | Plan | Owns | Needs |
| --- | --- | --- | --- |
| 1 | 01 foundation | pyproject, lock, pre-commit, secrets baseline, smoke script, CONTRACTS, `types/errors/clock/config`, `_templates/` | none |
| 2 | 02a data | `data/`, fixture scripts, universes | 01 |
| 2 | 02b features | `features/`, `strategies/` except xs_rank | 01 |
| 2 | 02c backtest | `backtest/`, `reporting/metrics.py`, bench script | 01 |
| 2 | 02d risk | `risk/` | 01 |
| 2 | 02e adapters | `execution/`, contract-check script | 01 |
| 2 | 02f notify | `notify/` | 01 |
| 2 | 02g ledger | `logsetup.py`, `ledger.py` | 01 |
| 3 | 03a validation | `validation/` | 02b, 02c, 02g |
| 3 | 03b live | `live/` | 02a, 02d, 02e, 02f, 02g |
| 3 | 03c report | `reporting/html.py`, `export.py`, templates | 02c, 02g |
| 3 | 03d xs_rank | `strategies/xs_rank.py` | 02b, 02c |
| 3 | 03e integrations | `integrations/` | 02g |
| 4 | 04a CLI | `cli.py`, `wiring.py`, run configs | waves 2 and 3 |
| 4 | 04b packaging/CI | pyproject, lock, `.github/`, Docker, `deploy/`, smoke script | wave 3 |
| 4 | 04c docs | README, `docs/*.md`, `docs/img/` | wave 3 notes |
| 5 | 05 tests | `tests/`, plus fixes anywhere a test exposes | wave 4 |
| 6 | 06 release | CHANGELOG, version, final OWNER_TODO, tag | 05 |

Same-wave overlaps found:
- `scripts/smoke.py` in wave 4: 04b owns it, but 04a's last item edits it.
- `.github/workflows/ci.yml` in wave 4: 04b owns it, but 04c adds a Windows quickstart step.
- 04c's docs-versus-`--help` check needs 04a's final CLI, so 04c should finish after 04a.
- 03c renders panels for checks 03a is still building, so the data shape must be frozen in plan 01.
- `src/kestrel/reporting/__init__.py` has no owner.

Wave 1 and wave 4 both own pyproject and the lock, but at different times.

**5. Provable "done".**
- Command-checkable: 01, 02b, 02c, 02d, 02f, 02g, 03a, 03b, 03c, 03d, 03e, 04a, 05, 06.
- Weak spot: most wave 2 and 3 "done when" items say "from a scratch script". Each lane should
  commit that script under `scripts/checks/<plan>.py`.
- Partly uncheckable: 02a and 02e require provider facts verified against live docs, and the docs
  sites are blocked. 04b requires a Docker build, but there is no Docker daemon here, so only CI can
  do it; `systemd-analyze` exists, `pwsh` does not. 04c's prose quality is judgement only.

**6. Defects.** All 25 have an owning plan.
- 01: D08, D14, D15, D16 · 02a: D20, D23 · 02c: D03, D05, D18, D19 · 02d: D02, D07
- 02e: D11, D22 · 02f and 03b: D12 · 03a and 03c: D24
- 03b: D06, D13, D17, D21, D22 · 03c: D01, D09 · 04a: D04, D10, D25

New findings:
- D26: log lines go to stdout, so `--json` output is not valid JSON (plan 04a item 6).
- D27: CI fails without `uv.lock` (plan 01).

**7. After-merge smoke, until tests exist.** Measured: backtest 3 s with exit 0, validate 30 s.

```bash
uv sync --all-extras
uv run python -c "import importlib,pkgutil,kestrel; [importlib.import_module(m.name) for m in pkgutil.walk_packages(kestrel.__path__,'kestrel.')]"
uv run kestrel --help
mkdir -p "$SMOKE" && cp -r configs "$SMOKE"/ && cd "$SMOKE"
uv run --project "$REPO" kestrel backtest --config configs/quickstart_synthetic.yaml
uv run --project "$REPO" kestrel validate --config configs/quickstart_synthetic.yaml
python3 -c "import json,glob; json.load(open(glob.glob('reports/*/metrics.json')[0])); assert json.load(open(glob.glob('reports/*/validation.json')[0]))['verdict'] in ('pass','caution','fail')"
```

Also commit the 7-day simulated paper-loop script from answer 9. Do not parse `--json` until D26 is
fixed. After plan 01, this collapses into `uv run python scripts/smoke.py`.

## Environment and finish line

**8. What's available from outside.** None of the 12 keys from `.env.example` is set; no `.env`.

| Need | Reachable here |
| --- | --- |
| PyPI, GitHub | Yes |
| Binance, Bybit, OKX, Kraken, Yahoo, Alpaca data and paper | Blocked by network policy |
| Exchange testnets | Blocked |
| Telegram | Blocked |
| Anthropic API host | Reachable |
| OpenAI, NewsAPI, Bitkub | Blocked |
| Provider docs sites (Alpaca, CCXT) | Blocked |
| Docker daemon | Not running (guess: the client reports no server) |
| Node Playwright with Chromium | Present |
| Python Playwright | Not installed |

No plan needs a key by design.

**9. Paper loop with no keys.** Already works on the simulated clock with the fake broker: 7
simulated days of `sma_cross` on synthetic data gave 7 cycles all ok, 11 fills, and matching broker
and local positions. Real orders, real data, Telegram delivery and LLM calls cannot be exercised.
Guess: constructing the real adapters for the safety-gate check works offline.

**10. Definition of done.** See docs/BRIEF.md, which adopted this list.

**11. Open decisions and defaults.** Adopted, with changes, in docs/BRIEF.md and logged in
DECISIONS.md.

**12. Most likely stalls.**
1. Permissions for branches, PRs and merges: named explicitly in the brief.
2. Windows CI has never been green: fix the lock and CI in wave 1, watch check-runs via `gh api`.
3. Blocked hosts: no retries; record as owner checks.
