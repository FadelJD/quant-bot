## What and why

<!-- One paragraph: what changes, which plan or defect (Dxx) it closes, and why. -->

## Checklist (master index section 4)

- [ ] Paper and sandbox only: no live endpoint added, the paper-only allowlist and the run gate are not loosened, no `--live` flag.
- [ ] No secrets: no key, token or account id in code, config, logs, tests or this description; `.env.example` keeps names only.
- [ ] Branch `feat/<plan_id>` from `develop`; this PR targets `develop` (only the final release-ready PR targets `main`).
- [ ] Only files this plan owns are edited; changes to other files are written as requests (exact file, exact diff, why) below.
- [ ] No new dependency without a request; `uv.lock` re-locked with `pyproject.toml` (`uv lock --check`).
- [ ] Clean: `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy --strict`, `uv run lint-imports`.
- [ ] Smoke gate green: `uv run python scripts/smoke.py` (no network, under 90 s).
- [ ] `scripts/checks/<plan_id>.py` re-runs every "Done when" line of the plan and passes.
- [ ] Google-style docstrings on public functions; AU/UK spelling; timezone-aware UTC only.
- [ ] Tests live in `tests/` and come from wave 5; nothing here skips, weakens or deletes a test.
- [ ] Conventional commits, one logical change each.
- [ ] Provider facts verified from installed SDK source only; anything else listed as an owner check.
- [ ] Anything that failed three logged attempts is parked and written up in `docs/handoff/<plan_id>.md`.
- [ ] `docs/handoff/<plan_id>.md` filled in from the template (defects closed, contract changes, decisions).

## Requests for other owners

<!-- Exact file, exact change, why. "None" if none. -->

## Checks run

<!-- Paste the tail of the smoke gate and of scripts/checks/<plan_id>.py. -->
