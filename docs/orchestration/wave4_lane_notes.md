# Wave 4 lane notes ({EXTRA} blocks for the lane brief template)

Order (brief): 04a alone first; after it merges, 04b and 04c in parallel. Every request addressed
to a lane is in `docs/orchestration/requests.md` (rows `passed to 04a`, `passed to 04b`,
`passed to 04c`) with the exact diffs in the requesting lane's `docs/handoff/<id>.md`. Do every one,
or record why not in your handoff note.

## 04a CLI and composition root
- Owns `src/kestrel/cli.py`, `src/kestrel/wiring.py` (new), the run-config templates
  `src/kestrel/_templates/*.yaml` (not `universes/`, not `env.example`) and their generated copies
  in `configs/` (run `uv run python scripts/sync_templates.py`; never edit `configs/` by hand).
- Defects: D04, D10, D25, D26 (logs already go to stderr since 02g; you own the `--json`
  contract: exactly one JSON document on stdout), and the CLI halves of D06 and D09.
- Requests passed to you come from 02a, 02b, 02d, 02e, 02g, 03a, 03b, 03c, 03d, 03e. The biggest:
  composition root in `wiring.py`; `validate --quick` with the ledger; `run` gated by
  `latest_verdict` (refuse when None, decision B07, stricter than the spec, and when the verdict is
  `fail` unless `--i-understand-this-is-overfit`, logged at CRITICAL); `backtest` runs quick
  validation by default with `--no-validate` (B06); `write_run_report` / `load_and_render`;
  `run.json` and the trial ledger on every run; `trials`, `features list`, `state export`,
  `explain` and `strategies describe` (the last two only when integrations are available); read-only
  store opens; `halt` / `resume --reason`; `run` through `build_adapter`, `DataService(purpose=
  "live")`, `run_forever(secrets=...)`.
- `kestrel run --rehearse <duration> --config <cfg> [--strategy X]` (I5) calls
  `LiveRunner.rehearse`. Decision for this lane (orchestrator, logged in DECISIONS.md): a rehearsal
  runs on `SimClock` + `MockAdapter` on synthetic bars generated for the config's universe and
  timeframe, offline, and never reaches a broker. The verdict gate guards real paper runs only, so
  the rehearsal does not require a verdict; it prints the strategy's current verdict status (or "no
  verdict") in its summary. The real `run` path keeps the gate exactly as specified. The definition
  of done runs `uv run kestrel run --rehearse 7d --config configs/paper_crypto.yaml` once per
  strategy (`--strategy sma_cross`, `boll_revert`, `xs_rank`) from a fresh checkout: all three must
  exit 0 with matching broker and local positions.
- `--strategy X` picks `strategy.params_by_name[X]` or X's defaults (D04). Every run config template
  gets `params_by_name` for all three strategies.
- Smoke steps `backtest-all-strategies` and `rehearse-cli-3d` are pending and flipped by you:
  `scripts/smoke.py` belongs to 04b, so write the flips (and switching the rehearsal step to
  `kestrel run --rehearse`) as a request in your handoff; make sure `uv run python scripts/smoke.py
  --all` passes them on your branch.
- Escape rich markup in human output (`[ml]` was being eaten). `NO_COLOR` respected. Default output
  readable in Windows PowerShell and cmd.

## 04b packaging, deployment and CI (after 04a merges)
- Owns `pyproject.toml`, `uv.lock`, `.pre-commit-config.yaml`, `.github/`, `Dockerfile`,
  `docker-compose.yml`, `deploy/`, `scripts/smoke.py`, `scripts/rehearse_check.py`, and
  `docs/CONTRACTS.md` from this wave on.
- Apply 04a's smoke-step requests (in `docs/handoff/04a.md`) as the owner, then flip `wheel-install`
  to required. All smoke steps must be `required` at the end, under 90 s.
- CONTRACTS requests passed to you: run ledger implementation line (02g), data conventions (02a),
  causality guard and Strategy helpers (02b), xs_rank surface (03d), usage store implementers (03e),
  live entries (03b), validation API (03a). Bring CONTRACTS up to date with what is merged.
- CI (gate schedule in CONTRACTS): turn on the Docker build gate now (plan 04b). Keep pytest,
  coverage and benchmark present and non-blocking: they turn on in plan 05. Add the xs_rank build
  step on every leg (03d), the `integrations-absent` smoke step (03e, code in its handoff), and drop
  the stale `_providers.py` coverage omit (03e). Wheel build and install check in CI. Triggers stay
  PRs into `develop` and `main` plus manual dispatch.
- No Docker daemon exists here: write the Dockerfile and compose file carefully and let CI's Docker
  job prove them (three attempts, then park).
- No release workflow that publishes anything (brief: no tag, no release, no package publish).
- 04c runs in parallel and may request a CI step (Windows quickstart); the orchestrator applies it
  after your merge.

## 04c documentation set (after 04a merges)
- Owns `README.md`, `docs/ARCHITECTURE.md`, `docs/KNOWLEDGE_BASE.md`, `docs/strategies.md`,
  `docs/runbook.md`, `docs/thailand.md`, `docs/integrations.md`, `docs/img/` (except
  `report_*.png`, which 03c owns and the orchestrator re-renders).
- Requests passed to you: OKX unsupported and testnet refills (02e), strategy docs and template path
  (02b), xs_rank page (03d), integrations guide (03e), `metrics.json` schema 2 and report sections
  (03c), runbook heartbeat, lock, SIGTERM and halt timing (03b).
- Every command and flag you show must exist: generate your check from `kestrel --help` output of the
  merged 04a CLI.
- Provider facts: only from the handoff notes' verified tables (installed SDK source) and
  `docs/OWNER_TODO.md`'s owner checks. Anything else is an owner check, never a claim.
- No Windows shell exists here: PowerShell blocks must be correct by construction; request (do not
  edit) a CI step that runs the quickstart on `windows-latest`.
- Style: AU/UK spelling, no exclamation marks, no emoji in the final docs, every command with its
  expected first line of output taken from a real run.
