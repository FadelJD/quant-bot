# Wave 2 lane notes ({EXTRA} blocks for the lane brief template)

Seven lanes branch from the same `develop` and change packages that call each other. These notes pin
the cross-lane interfaces so the merges compose. Merge order: 02g, 02f, 02a, 02b, 02d, 02c, 02e.

## 02a data
- `DataService.get_bars(symbol, timeframe, start, end, *, now=None)` and `get_universe_bars(...)`
  keep their signatures; `purpose: Literal["research", "live"] = "research"` is added as a keyword
  with a default. `DataService.from_config(cfg, market, *, root=None, alpaca_key=None)` stays.
- Commit the synthetic fixtures and `tests/fixtures/market_meta.json` in the format frozen in
  `docs/CONTRACTS.md`. 02c reads it in parallel through its own loader.
- Universe YAML: canonical copies under `src/kestrel/_templates/universes/`; regenerate the root
  copies with `uv run python scripts/sync_templates.py` (owned by 01; you run it, you don't edit it).
- Provider facts (pagination limits, sandbox URLs, Alpaca feeds and history depth): read them from
  the installed `ccxt` and `alpaca` packages. Record file paths and what each says.

## 02b features and strategies
- Keep `FeatureBuilder(per_year=...)`, `FeatureBuilder.build(frames, requires, *, timeframe,
  cross_sectional=None)`, `FeatureBuilder.warmup(requires)` and `build_features(frame, requires, *,
  per_year=...)` callable as they are today: 02c's engine and 03b's runner call them. Additive
  keywords only.
- `strategies/__init__.py` must keep importing `xs_rank` (03d owns that module, in wave 3).
- `BarContext`, `Fill`, `PositionView`, `Strategy` fields are frozen contracts: additive only.

## 02c backtest engine and metrics
- The risk lane changes `RiskEngine.on_equity` to return `Breach | None`, where `Breach` is truthy
  and `str(breach)` is the human-readable reason. Record events with `str(breach)`; never parse it.
- The risk lane adds the no-trade band inside `RiskEngine.targets_to_orders` (same signature). Do
  not duplicate it in the engine.
- The data lane commits `tests/fixtures/market_meta.json`. Your `load_market_meta(path)` must fall
  back to per-market defaults when the file is absent.
- `BacktestResult` existing fields are frozen (03a and 03c depend on them); add fields with
  defaults only. `save(dir)` and `load(dir)` are new.
- You own `src/kestrel/reporting/__init__.py` and `reporting/metrics.py`; 03c gets `__init__.py`
  after you.

## 02d risk
- `Breach`: frozen dataclass `(kind, reason, ts, until_next_day)`; `__str__` returns `reason`;
  always truthy. `on_equity(ts, equity) -> Breach | None` and `on_adapter_error(ts) -> Breach | None`.
- `targets_to_orders(targets, *, equity, positions, prices, meta, vols=None, reason="signal")` keeps
  its signature and return type `(list[OrderIntent], LimitReport)`. The band reads
  `cfg.rebalance_band` (default 0.02 per decision B08; plan 01 added the field — set the default
  in the risk package if 01 left it at 0.0, by reading the config default; request the config
  change if it must live in `config.py`).
- `RiskEngine(cfg, *, initial_equity)` constructor stays.

## 02e execution adapters
- `MockAdapter(...)` keeps its constructor keywords (the rehearsal check and 03b use them).
  `BarPriceFeed(frames)` is new.
- `build_adapter(cfg, secrets, clock) -> MarketAdapter` in `execution/factory.py`.
- OKX: if its demo-mode header cannot be verified in the installed ccxt source, drop it from the
  sandbox allowlist (decision B04) and say so.
- `KNOWN_LIVE_URLS` must be exhaustive for the listed venues; wave 5 iterates over it.

## 02f notify
- `build_notifier(cfg, secrets, *, transport=None, clock=None) -> Notifier` stays.
- `CommandHandlers(state, *, allowed_chat_id, halt, resume, display_tz)` stays (03b wires it).
- Never start anything against a real token; the PTB transport is constructed only when a token
  exists, and none exists here.

## 02g run ledger and observability
- `configure_logging(log_dir=None, level="INFO", console=True, retention_days=30)` stays. Console
  output must go to **stderr**, never stdout: 04a relies on it to fix D26 (`--json` on stdout).
- `RunLedger` protocol exactly as frozen in `docs/CONTRACTS.md`; implementation `SqliteRunLedger`
  at `state/ledger.db` by default, path injectable.
- `provenance()` must work outside a git checkout (installed wheel) and return `None` fields there.
