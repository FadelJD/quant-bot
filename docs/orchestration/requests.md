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
| 02g | 02c | Optional: wrap `Backtester.run` phases in `timed(...)` | open (02c running in parallel; optional) |
| 02g | 04b | `docs/CONTRACTS.md` "Run ledger": one line naming `SqliteRunLedger`, `provenance()`, `write_run_json()`, default path `state/ledger.db` | passed to 04b |
