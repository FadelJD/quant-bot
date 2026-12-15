# Wave 3 lane notes ({EXTRA} blocks for the lane brief template)

Five lanes branch from the same `develop` (wave 2 merged). Merge order: 03e, 03d, 03c, 03a, 03b.
Every lane also gets the requests addressed to it in `docs/orchestration/requests.md` (status
`passed to 03x`); they are repeated below so nothing is missed. The frozen wave 3 cross-lane
signatures are in `docs/CONTRACTS.md` "Cross-lane call signatures inside wave 3".

## 03a validation
- Owns `src/kestrel/validation/` except `validation/schema.py`, which is frozen (schema version 2).
  Every `ValidationReport` you write must pass `validation.schema`'s checker and match
  `src/kestrel/_templates/examples/validation_example.json` in shape. Additive fields need a
  request, not an edit.
- `purged_kfold` and `latest_verdict` signatures are frozen; 03d and 04a call them.
- Requests passed to you:
  - 02c: Monte Carlo input is `result.round_trips["pnl"]`; walk-forward and sensitivity use one
    `Backtester` per parameter set with windowed `run(start, end)` (D05 validation half).
  - 02g: `record_run("validation" | "sweep", ...)` with
    `metrics={**m, "periods_per_year": cfg.annualisation}`; `trials_for(strategy)` without a data
    fingerprint; `sharpe_variance` only with 5 or more trials.
  - 02b: build the lookahead audit (I3) on `kestrel.features.causality.find_lookahead`; there is a
    worked example in `scripts/checks/02b.py`.
- Smoke: the `validate` step is pending and flipped by you; `scripts/smoke.py` is not yours, so
  write the flip as a request and make sure `uv run python scripts/smoke.py --all` passes it.
- Defects: D05 (validation half), D24 (validation half: no wall-clock value inside the hashed
  payload).

## 03b live loop and state store
- Owns `src/kestrel/live/`. `LiveRunner.rehearse(...)` signature is frozen (04a calls it).
- `render_live_report(store, run_id, out_path, display_tz)` is 03c's, built in parallel: call it
  with exactly the frozen signature, import it inside the function that uses it, and let your
  check script stub it.
- Use `psutil` (already a dependency) for pid liveness in the lock on Windows.
- Requests passed to you:
  - 02g: `bind_run(run_id, strategy=..., market=...)` at start and `bind_cycle(cycle_id, bar_ts)`
    per cycle, inside the scheduler job (contextvars do not cross into APScheduler threads);
    `log_unhandled(exc)` in the single top-level `except Exception`; wrap the cycle in
    `timed("cycle", ...)`; add `provenance_json TEXT` to the `runs` table and fill it in
    `start_run` with `json.dumps(provenance(cfg.fingerprint(), None))`.
  - 02f: start the bot with `build_bot(...).start()` only from the live run path; give it its own
    `StateStore` connection (its commands run on the notifier thread); the halt callback only sets
    the flag (the loop flattens on its next cycle, D13).
  - 02e: in `_recover_orphans`, match broker orders to stored ids with
    `client_order_id_matches(cid, order.client_order_id)` (Binance and Bybit ids are shortened to
    36 characters); build order quantities with `to_decimal(intent.qty, meta.lot_step)` and
    `to_decimal(p.qty)` in the kill switch (D22 runner half); reconcile only universe symbols.
  - 02a: read live bars through `DataService` with `purpose="live"` (D21); a filled last bar
    raises the stale-data alert.
  - 02b: persist strategy state with `state_to_json` / `state_from_json`; fetch enough history
    that recursive indicators (RSI, ADX) match the backtest values.
  - 02d: wiring notes in `docs/handoff/02d.md` (`RiskEngine.state()` / `load_state()`, `Breach`).
- Defects: D06, D12 (wiring half), D13, D17, D21, D22 (runner half). Additions I4, I5, I6, I8.
- Hard rule: never start the loop against a real adapter. Everything runs on `SimClock` +
  `MockAdapter`.

## 03c HTML report and exports
- Owns `reporting/html.py`, `reporting/export.py`, `reporting/templates/`, and
  `reporting/__init__.py` (handed over from 02c). Render the validation panels against the frozen
  shape and the example JSON, not against 03a's work in progress.
- `render_live_report(store, run_id, out_path, display_tz)` signature is frozen (03b calls it).
  `store` is any object with the state store's read methods; `reporting/` never imports `live/`.
- Requests passed to you:
  - 02c: `profit_factor` `None` renders as "n/a (no losing round trips)"; show `result.banners`
    above the metrics; add `n_round_trips` and `avg_bars_held` to the headline metrics.
  - 02a: build the report's data manifest from `DataService.data_manifest()` (accept it as an
    argument; the report must not construct a data service).
- Screenshots: Python Playwright is not installed; Node Playwright with Chromium is
  (`require('playwright')`, `chromium.launch()` needs no options). Commit the screenshot script
  under `scripts/` (you own `scripts/screenshot_report.mjs`) and the PNGs under `docs/img/`.
- Smoke: the `report-under-5mb` step is pending and flipped by you (request it).
- Defects: D01, D09, D24 (report half). Decision B10: the first plotly option under 2 MB.

## 03d ML strategy xs_rank
- Owns `src/kestrel/strategies/xs_rank.py` only. Calls `validation.purged_kfold` with the frozen
  signature; does not edit `validation/`.
- Requests passed to you:
  - 02c: one batched `model.predict(X)` per rebalance across all symbols (single-row predicts were
    most of the profiled time); document that xs_rank has its own `seed` param besides
    `backtest.seed`.
  - 02b: all 11 params need a description and an upper bound.
- `kestrel[ml]` stays optional: `import kestrel.strategies` must work without LightGBM.
- Decision B05: experimental only if Windows CI fails.

## 03e optional integrations
- Owns `src/kestrel/integrations/`. The `UsageStore` protocol is frozen.
- **Anthropic provider: use the official `anthropic` Python SDK** (already added as the optional
  `[ai]` extra; version 2.21 is locked), not raw httpx. Import it lazily inside the client so the
  core install and the feature-absent path never import it. Facts to build on (from Anthropic's
  current API reference, 2026-12-15):
  - Default model id `claude-opus-5-5` (configurable). Use exact ids only, never date suffixes.
  - Call `client.beta.messages.create(model=..., max_tokens=..., system=..., messages=[...],
    output_config={"effort": "low"}, betas=["server-side-fallback-2026-07-01"],
    fallbacks="default")`. Effort `low` suits short summaries; make it configurable.
  - Claude Opus 5.5 always thinks: do not send `thinking` (`{"type": "disabled"}` and
    `budget_tokens` return 400). Do not send `temperature`, `top_p` or `top_k` (400). No
    assistant prefill (400).
  - Keep `max_tokens` generous enough for thinking plus a ~150-word answer (for example 4 000);
    limit length in the prompt, and count real usage against the monthly budget.
  - Read the reply by iterating `response.content` and taking blocks with `type == "text"`.
    Check `response.stop_reason` first: `"refusal"` (the whole fallback chain declined) and
    `"max_tokens"` both degrade to the non-AI report with one warning.
  - Usage: `response.usage.input_tokens`, `output_tokens`, `cache_read_input_tokens`,
    `cache_creation_input_tokens`; record input plus output in the budget.
  - Errors: catch the SDK's typed exceptions most-specific first (`anthropic.RateLimitError`,
    `anthropic.APIStatusError`, `anthropic.APIConnectionError`), never by string matching. The SDK
    retries by itself (`max_retries`, default 2): do not add a retry loop.
  - Construct the client with the key from `Secrets` (`anthropic.Anthropic(api_key=...)`), so the
    "absent key means absent feature" rule holds. Tests inject a fake object with the same
    `beta.messages.create` method; never make a real call (no key exists, and the brief forbids it).
- OpenAI provider: keep it a separate httpx implementation behind the same `LLMClient` protocol
  (spec section 15). Never mix the two providers in one file.
- Requests passed to you: none.
- The model sees aggregates only, through one `build_payload()` allowlist.
