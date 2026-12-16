# Requests register

Requests a lane made for files it does not own. The orchestrator applies a request after the
owner's merge, or passes it to the owning lane's brief when that lane has not run yet. Status:
`open`, `passed to <lane>`, `applied <sha>`, `declined (reason)`.

| From | For | Request | Status |
| --- | --- | --- | --- |
| 02g | 04a | Call `configure_logging(Path("logs"))` once in the app callback | passed to 04a |
| 02g | 04a | Write `run.json` beside each backtest and validate report via `write_run_json(out, {"run_id":..., **provenance(cfg.fingerprint(), data_fp)})`, `data_fp` from `manifest_fingerprint(...)` or `frames_fingerprint(frames)` | passed to 04a |
| 02g | 04a | Record every run in `SqliteRunLedger(Path(cfg.live.state_dir) / "ledger.db")` | passed to 04a |
| 02g | 04a | Add `kestrel trials` and `kestrel trials reset --strategy X` (warn that the deflated Sharpe gets less strict) | passed to 04a |
| 02g | 03a | `record_run("validation"/"sweep", ...)` with `metrics={**m, "periods_per_year": cfg.annualisation}`; `trials_for(strategy)` without a data fingerprint; `sharpe_variance` only with 5+ trials | passed to 03a |
| 02g | 03b | `bind_run` at start and `bind_cycle` per cycle inside the scheduler job; `log_unhandled(exc)` in the single top-level except; `timed("cycle", ...)`; `provenance_json TEXT` column on `runs`, filled in `start_run` | passed to 03b |
| 02g | 02c | Optional: wrap `Backtester.run` phases in `timed(...)` | declined (optional; 02c already exposes `bars_required()` timings in its bench) |
| 02g | 04b | `docs/CONTRACTS.md` "Run ledger": one line naming `SqliteRunLedger`, `provenance()`, `write_run_json()`, default path `state/ledger.db` | passed to 04b |
| 02f | 01→04b `docs/CONTRACTS.md` | Add `dead_man` and `parity_drift` to the `AlertType` literal | applied (this commit) |
| 02f | 01→04b `pyproject.toml` | import-linter contract: `kestrel.notify` must not import `kestrel.live` or `kestrel.execution` | applied (this commit) |
| 02f | 02g `logsetup.py` | Redact Telegram tokens inside httpx request URLs | declined: already done on develop by 02g (`_TELEGRAM_RE`; verified a fake `bot<token>` URL is masked) |
| 02f | 03b | Start the bot with `build_bot(...).start()` only in `kestrel run`; give it its own `StateStore` connection (commands run on the notifier thread); the halt callback only sets the flag | passed to 03b |
| 02f | 04b | Optional smoke step running `scripts/checks/02f.py --fast` | passed to 04b |
| 02e | 01→04b `scripts/smoke.py`, `docs/CONTRACTS.md` | Flip smoke step `safety-adapters` to required (tested replacement step in `docs/handoff/02e.md`, also covers the CCXT adapter) | applied (wave 2 gate) |
| 02e | 04a `_templates/paper_crypto.yaml`; 01 `_templates/env.example` | Remove OKX mentions (OKX dropped from the sandbox allowlist, B04), then `scripts/sync_templates.py` | env.example: applied (wave 2 gate); paper_crypto.yaml: passed to 04a |
| 02e | 04a `cli.py` | `run` uses `build_adapter` and `BarPriceFeed` (D25) | passed to 04a |
| 02e | 03b | Match stored orders with `client_order_id_matches` (Binance and Bybit ids shortened to 36 chars); quantities via `to_decimal` (D22 runner half); reconcile only universe symbols | passed to 03b |
| 02e | 01 `errors.py` | `raise_if_region_blocked` can crash on an alpaca-py error with a non-JSON body; make it tolerant | applied (wave 2 gate) |
| 02e | 04c | Docs: OKX not supported; testnet balance refills as owner check | passed to 04c |
| 02d | 01 `types.py` | `MarketMeta.round_qty` needs a relative tolerance (drops a whole lot one float step below the grid) | applied (wave 2 gate; capped at the input; checks 02c, 02d re-run green) |
| 02d | 04a `cli.py` | `--enforce-halts` sets `risk.backtest_halts` | passed to 04a |
| 02d | 01→04b `docs/CONTRACTS.md` | Risk-layer entry (Breach, state, LimitReport) for wave 3 | applied (wave 2 gate) |
| 02d | 03b | Wiring notes in `docs/handoff/02d.md` | passed to 03b |
| 02c | 01 `types.py` | Same `round_qty` float edge (`round_qty(500.0)` gives 499.99999); fix in `docs/handoff/02c.md` | applied (wave 2 gate) |
| 02c | 01→04b `docs/CONTRACTS.md` | Backtest block: `round_trips`, `banners`, `to_json/save/load`, `Backtester.run(start,end)`, `prepare()`, `bars_required()`, `profit_factor` None | applied (wave 2 gate) |
| 02c | 03c | `profit_factor` None shown as "n/a"; show result banners; add `n_round_trips` and `avg_bars_held` | passed to 03c |
| 02c | 03a | Monte Carlo on round-trip PnL; validation uses windowed `run(start, end)` | passed to 03a |
| 02c | 03d | Batched `predict` across symbols; document xs_rank's second seed | passed to 03d |
| 02a | 02b `features/builder.py` | `build_features` drops the internal `filled` column (`strip_internal`) so strategies never see it | applied (wave 2 gate) |
| 02a | 04a `cli.py` | `data fetch` prints the fetch count; `data check` reads the real config (D10) and takes `--against`; `kestrel run` passes `purpose="live"` | passed to 04a |
| 02a | 03b | Live bars through `DataService` with `purpose="live"` (D21); a filled last bar raises the stale-data alert | passed to 03b |
| 02a | 03c | Report data manifest from `DataService.data_manifest()` | passed to 03c |
| 02a | 04a, 02g | Data fingerprint: prefer `DataService.fingerprint()` over `manifest_fingerprint()` (which changes on every re-fetch) | passed to 04a |
| 02a | 01 `errors.py` | `_http_status`: read each attribute inside try/except (alpaca-py `APIError.code` crashes on an HTML 403); same issue as 02e's request | applied (wave 2 gate) |
| 02a | 02c | Optional: reuse `read_market_meta` and `check_market_meta` | declined (optional; 02c's loader already validates the same format) |
| 02a | 04b `docs/CONTRACTS.md` | One-line notes on data conventions | passed to 04b |
| 02b | 03a | Build the lookahead audit on `find_lookahead` (worked example in `scripts/checks/02b.py`) | passed to 03a |
| 02b | 03b | Persist strategy state with `state_to_json`/`state_from_json`; fetch enough history that recursive indicators (RSI, ADX) match the backtest | passed to 03b |
| 02b | 03d | `xs_rank`'s 11 params need descriptions and upper bounds | passed to 03d |
| 02b | 04a | `kestrel features list` prints `feature_table()` | passed to 04a |
| 02b | 04b `docs/CONTRACTS.md` | Add `assert_causal`/`find_lookahead` and the new Strategy helpers | passed to 04b |
| 02b | 04c | Strategy docs and the template path | passed to 04c |
| 03d | 04a `cli.py` | Escape strategy descriptions with `rich.markup.escape` in `strategies list` (rich eats `[ml]`); optional "available" column | passed to 04a |
| 03d | 02c→orchestrator `backtest/engine.py` | Call `strategy.bind_run(run_id)` (duck-typed) in `Backtester.__init__` before `_snapshot(strategy)`, so models go under `artifacts/models/<run_id>/` | applied (after #9; xs_rank models now under `artifacts/models/<run_id>/`, checks 02c and 03d green) |
| 03d | 03b | `bind_run(self.run_id)` before `load_state`; fetch at least `warmup + min_train_bars` bars | passed to 03b (sent to the running lane) |
| 03d | 03c, 04a | Optional purged-CV panel fed by `strategy.diagnostics()` | passed to 03c (optional, sent to the running lane) and 04a |
| 03d | 04b `ci.yml` | CI step on every leg: `uv run python -c "from kestrel.strategies import build_strategy; build_strategy('xs_rank')"` (Windows proves LightGBM imports, B05) | passed to 04b |
| 03d | 04b `docs/CONTRACTS.md` | List the additive xs_rank surface | passed to 04b |
| 03d | 04c `docs/strategies.md` | xs_rank page from `XsRank.schema()`; note top_k=5 holds every name on a 5-symbol universe | passed to 04c |
| 03e | 04a | Narrator wiring; `explain`/`strategies describe` only when `available().ai`; doctor spend line; a callable for the daily report (`live` cannot import integrations) | passed to 04a |
| 03e | 03b | Optional `StateStore.llm_usage_by_model_since(since)` for per-model spend | passed to 03b (optional, sent to the running lane) |
| 03e | 03c | Optional `narrative` and `headlines` keyword arguments on `render_live_report` (and `render_report`) | passed to 03c (optional, sent to the running lane) |
| 03e | 04b | Required `integrations-absent` smoke step (code in `docs/handoff/03e.md`); remove the stale `_providers.py` coverage omit | passed to 04b |
| 03e | 01 `config.py` | `LLMConfig.effort: Literal[...] = "low"` | applied (wave 3, with CONTRACTS row) |
| 03e | 04b `docs/CONTRACTS.md` | "Usage store": `StateStore` and `MemoryUsageStore` implement it | passed to 04b |
| 03e | 04c | `docs/integrations.md` from the extension guide in `docs/handoff/03e.md` | passed to 04c |
| 03c | 04a `cli.py` (R1) | `backtest` and `validate` call `write_run_report(...)` with validation, `service.data_manifest()`, provenance and diagnostics; `report --run-id` calls `load_and_render(reports_dir / run_id)` (D09 CLI half); `backtest` runs quick validation by default (B06); pass `narrative=`/`headlines=` when integrations are on | passed to 04a |
| 03c | 04b `scripts/smoke.py`, CONTRACTS (R2) | Flip `report-under-5mb` to required | applied (after #11) |
| 03c | 03b (R3) | Scheduler calls the frozen `render_live_report(store, run_id, out_path, display_tz)` | passed to 03b (already in its notes) |
| 03c | 03a / gate (R4) | Optional Monte Carlo quantiles in the frozen validation schema | declined: the frozen schema stays; the panel already shows p05 and median drawdown |
| 03c | 04c (R5) | Document `metrics.json` schema 2, the report sections and `kestrel report` | passed to 04c |
| 03c | orchestrator | Re-render `docs/img/report_*.png` after 03a merges: `uv run python scripts/checks/03c.py --screenshots` | applied f4825d8 |
| 03b | 01→04b `scripts/rehearse_check.py` | Build the data service with `purpose="live"` and pass `data=service` to `LiveRunner` (stops smoke writing `data/cache/` into the checkout; rehearsals 27 s to 16 s) | applied (after #12) |
| 03b | 04a `cli.py` | Read-only store opens for `state show`, `halt`, `resume` (D06); `halt` uses `request_halt`; `resume` requires `--reason` and uses `resume_halt`; `run` passes `data=DataService(..., purpose="live")`, uses `build_adapter`, calls `run_forever(secrets=...)`; `run --rehearse` calls `LiveRunner.rehearse`; new `state export` | passed to 04a |
| 03b | 04c `docs/runbook.md` | Heartbeat health check, lock file, SIGTERM, halt timing | passed to 04c |
| 03b | 04b `docs/CONTRACTS.md` | New live entries (open modes, `try_halt`/`resume`, `export`, `serve()`, rehearse keywords) | passed to 04b |
| 03a | 04a `cli.py` | `validate` passes the ledger and `root`, adds `--quick`, prints `rep.trials_text()`; `run` uses `latest_verdict(...)` and refuses when it returns None (B07); `backtest` runs quick validation by default (B06); `sweep` records each point in the ledger | passed to 04a |
| 03a | 04b `scripts/smoke.py`, CONTRACTS | Flip the `validate` smoke step to required; add the new validation API to CONTRACTS | smoke flip: applied (after #13); CONTRACTS: passed to 04b |
| 03a | 03c `reporting/templates/` | Template handles nulls (`oos_is_ratio` formatted with `%.2f`); sensitivity heatmap reads the 11-point design (first nine points) | declined: already handled by 03c's merged formatting (verified: a validation with null `oos_is_ratio`, walk-forward Sharpes, sensitivity centre and bootstrap renders with no raw None; the heatmap reads whatever points the design reports) |
| 03a | parked | `xs_rank` quick validation on the 20-symbol spec workload: 67.7 s vs 30 s budget (pre-03d batching). Re-measure: `scripts/checks/03a.py --spec-workload --only spec-workload` | PARKED: re-measured after #13 with 03d's batching: xs_rank quick 66 s, full 132 s (full within 3 min; quick over the plan's 30 s). Retraining dominates, not prediction. Plan budget, not a spec requirement (spec's 60 s backtest benchmark passes) |
| 04a | 04b `scripts/smoke.py` | Flip `backtest-all-strategies` and `rehearse-cli-3d` to required; smoke backtests use `--no-validate` and are cached, `validate` uses `--quick`, the rehearse step parses `--json` (52 s with this vs 125 s) | passed to 04b |
| 04a | 01 `scripts/checks/01.py` | `check_config` no longer assumes empty `params_by_name` (tested diff in `docs/handoff/04a.md`) | applied (after #14) |
| 04a | 02a `data/service.py` | `DataService.check`: wrap the per-series read in `try/except (OSError, ValueError)` and report `unreadable` | applied (proved on a corrupted parquet: that series `unreadable`, the next `ok`) |
| 04a | 03c/03e | Template section ids `narrative`/`headlines` vs integrations constants `ai-narrative`/`news-headlines`: align them so `integrations-absent` can catch a leak | applied: constants now `narrative`/`headlines`; 03e's check tests `id="..."` attributes (the bare words occur in report text) |
| 04a | 04b `docs/CONTRACTS.md` | "Composition root (`kestrel.wiring`)": builders, `resolve_config`, `run_gate` rules, exit codes 0-4 and 130, `--json` error document, AI commands registration rule | passed to 04b |
| 04a | 04c | CLI documentation points (item 6 of `docs/handoff/04a.md`) | passed to 04c |
| 04a | note | Validation of `xs_rank` also writes model files under an unbound `artifacts/models/xs_rank-<universe>-<tf>-<hash>/` folder; models are still persisted per fold as the spec asks | noted, no change |
| 04b | 01 `scripts/checks/01.py` | `check_ci` must accept the Docker job as blocking now that 04b turned it on (tested diff in `docs/handoff/04b.md`) | applied (after #15) |
| 04b | 04a→orchestrator `cli.py` | `kestrel --version` exited 2 ("Missing command"): make the option eager | applied (before #04b merge; prints `kestrel 0.1.0`, exit 0) |
| 04b | 04c | Runbook: Docker setup, `deploy/` files, health check, backups, pre-commit; mention `SECURITY.md` | passed to 04c (sent to the running lane) |
| 04b | owner | Turn on GitHub private vulnerability reporting (`SECURITY.md` points to it) | owner check (OWNER_TODO) |
| 04c | 04b `ci.yml` | README PowerShell quickstart step on the Windows 3.12 leg (`scripts/checks/04c.py --only quickstart --shell powershell`) | applied (after #16; first proven by the next PR's CI) |
| 04c | orchestrator `cli.py` | `kestrel --version` eager (same as 04b's request) | applied earlier |
| 04c | 03a/03d | `xs_rank` fails its own lookahead audit on the quickstart | investigated: D28, not a lookahead (see register); fix on `fix/d28_xs_rank_deepcopy` |
| 04c | orchestrator | Re-render `docs/img/report_*.png` (old run id) | applied (wave 4 gate) |
| 04c | 04b `pyproject.toml` | `mypy --strict` fails without the `ai` extra: add `anthropic.*` to the mypy overrides | applied (verified: mypy clean in an environment without `[ai]`) |
| 04c | orchestrator | Re-run `checks/04c.py` on develop after both merges | done (post-gate after #16: pass) |
| 05a | orchestrator `tests/conftest.py` / pyproject | `pytest --cov` undercounts `kestrel/errors.py` (69% vs 100%) and `kestrel/__init__.py`: the ini `filterwarnings` entry imports `kestrel.errors` before pytest-cov starts | applied: filter moved to `tests/conftest.py`; `errors.py` and `__init__.py` now read 100% under `pytest --cov` |
| 05a | 05g | Named test for D29's live half: the live store's config row equals `cfg.portable_dump()` | passed to 05g (sent to the running lane) |
| 05d | 04b→orchestrator `docs/CONTRACTS.md` | Risk section: buys scaled to fit the gross when a dust sell is dropped; `load_state` refuses a malformed state whole as `ValueError`; non-finite equity raises `DataError` | applied (wave 5 gate) |
| 05d | 05g | A NaN broker equity now stops the live runner at start with `DataError` | noted (05g's tests run against merged develop) |
| 05e | orchestrator | Integration tier ~150 s serial (the spec's three named validation tests); trim quick-mode halves? | declined: the spec's named tests stay whole; measured with `-n auto` at the wave 5 gate |
| 05h | 05-setup→orchestrator `tests/helpers/data.py` | `synthetic_ohlcv` fails when `start` is a string: convert with `to_utc` (or fix `tests/README.md`) | applied (wave 5 gate; test `test_make_synthetic_ohlcv_takes_a_string_start`) |
| 05h | 03b→orchestrator `live/state.py` | Optional: wrap raw `sqlite3.DatabaseError` in `ConfigError` at the source | declined: optional; the doctor now reports it (05h fix 7631c05) |
| orchestrator | `tests/conftest.py` | Per-worker session working folder: module fixtures wrote `data/` into the checkout and raced under xdist (found gating 05c) | applied (3823ac9) |
