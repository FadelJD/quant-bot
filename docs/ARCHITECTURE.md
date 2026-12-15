# Architecture

How kestrel is put together, why the boundaries sit where they do, and what happens on every bar.
Read the [README](../README.md) first for what the tool does; terms are defined in the
[glossary](KNOWLEDGE_BASE.md#glossary). The exact signatures are frozen in
[CONTRACTS.md](CONTRACTS.md); this page explains them and links there rather than copying them.

## One pipeline, four side services

![kestrel architecture: interfaces, runner, features, strategy, risk and adapter in one pipeline, with the state store, reporting, notifications and optional integrations beside it](img/architecture.svg)

Interfaces call a runner. The runner reads bars through the data layer, builds causal features,
asks the strategy for target weights, passes them through the risk layer, and only then sends
orders to an adapter. A backtest and a paper run use the same strategy, feature and risk code; they
differ only in the clock and the adapter the runner is given:

| Run | Runner | Clock | Adapter |
| --- | --- | --- | --- |
| `kestrel backtest`, `validate`, `sweep` | `Backtester` (`backtest/engine.py`) | the bar calendar itself | none: the fill model in `backtest/fills.py` |
| `kestrel run --rehearse 7d` | `LiveRunner` (`live/runner.py`) | `SimClock` | `MockAdapter`, priced from synthetic bars |
| `kestrel run` | `LiveRunner` | `RealClock` | `CcxtAdapter` (sandbox), `AlpacaAdapter` (paper) or `MockAdapter` |

Four services sit beside the pipeline. They record and report; none of them feeds a decision:

- **State store** (`live/state.py`): SQLite with WAL, one transaction per cycle, the halt flag.
- **Reporting** (`reporting/`): `metrics.json`, the self-contained `report.html`, the live report.
- **Notify** (`notify/`): console and Telegram alerts, the Telegram command bot, rate limiting.
- **Integrations** (`integrations/`, optional): an AI narrative and news headlines. When no key is
  set, the dashed box in the drawing is simply absent at run time.

Validation (`validation/`) drives the backtester: it re-runs it over walk-forward windows, a
parameter grid, resampled prices and doubled costs, and writes a verdict that gates `kestrel run`.

## Packages

| Package | Job | Side effects |
| --- | --- | --- |
| `cli.py` | Parses arguments and prints; builds nothing itself | stdout and stderr only |
| `wiring.py` | The composition root: every builder takes `(cfg, secrets, clock)` | builds everything |
| `config.py` | `RunConfig` (YAML) and `Secrets` (environment, `SecretStr`) | none |
| `clock.py` | `RealClock` and `SimClock` behind the `Clock` protocol | none |
| `data/` | Fetchers, parquet cache, manifest, validation, calendars, synthetic bars | network, disk |
| `features/` | Indicator registry with declared lookbacks; the causality guard | none (pure) |
| `strategies/` | `sma_cross`, `boll_revert`, `xs_rank`; target weights only | `xs_rank` writes model files |
| `backtest/` | Event loop, fill model, portfolio accounting | none (pure) |
| `risk/` | Sizing, the nine-step limits pipeline, breaches, halt state | none (pure) |
| `validation/` | Walk-forward, purged CV, deflated Sharpe, sensitivity, Monte Carlo, bootstrap, cost stress, lookahead audit, verdict | ledger rows |
| `execution/` | Adapter protocol, safety gate, mock, CCXT and Alpaca adapters, `Decimal` boundary | network |
| `live/` | Runner, state store, reconciler, kill switch, lock, heartbeat, parity, reports | network, disk |
| `reporting/` | Metrics, `metrics.json`, HTML reports | disk |
| `notify/` | Notifiers, Telegram bot and transport | network |
| `integrations/` | Optional AI and news clients, the payload allowlist, the token budget | network |
| `ledger.py`, `logsetup.py` | Trial ledger and run provenance; structured, redacted logs | disk |

## Import rules and why

Imports flow down and right in the drawing, never back. `uv run lint-imports` enforces four
contracts from `pyproject.toml` on every commit and in CI:

| Contract | Rule | Why |
| --- | --- | --- |
| strategies never import execution or live | `kestrel.strategies` may not import `execution`, `live`, `notify` or `integrations` | A strategy that could place an order or read the clock could not run unchanged in a backtest. |
| numeric layers never import side-effect layers | `features`, `backtest`, `validation` and `reporting.metrics` may not import `execution`, `live`, `notify` or `integrations` | Numeric code stays pure, deterministic and testable without a network. |
| integrations never feed decisions | `strategies`, `risk`, `backtest` and `live.runner` may not import `integrations` | An AI narrative or a headline can never become a trading signal. |
| notify never imports live or execution | `kestrel.notify` may not import `live` or `execution` | The Telegram bot reads state through the frozen `StateReader` protocol; it cannot reach the broker. |

Two more rules are checked by plan 04a's script (`scripts/checks/04a.py`): `cli.py` constructs
nothing beyond calls into `wiring.py`, and `wiring.py` is the only place components are built.
The live runner receives the daily-report narrative as a callable built in `wiring.py`, which is
how it uses an integration without importing one.

## Contracts

The frozen interfaces, with their exact signatures, are in [CONTRACTS.md](CONTRACTS.md#contracts):
value types (`MarketMeta`, `OrderIntent`), errors, `Clock`, `RunConfig` and its sections,
`Strategy` with `BarContext` and `Fill`, `BacktestResult`, the risk engine, `MarketAdapter` and its
value types, `Notifier` and `Alert`, `BarSource`, `StateReader`, `UsageStore`, `RunLedger`, and the
`validation.json` shape (`ValidationResult`, schema version 2). A frozen contract changes only
additively inside a wave; a breaking change waits for a wave gate
([how a frozen contract changes](CONTRACTS.md#how-a-frozen-contract-changes)).

## A backtest bar and a live cycle, side by side

The backtest order is stated once in the `kestrel.backtest.engine` docstring, the live order in
the `kestrel.live.runner` docstring; this table copies both.

| Step | Backtest, bar `t` | Live, one cycle at a bar close |
| --- | --- | --- |
| 1 | **Fill** the orders queued at `t-1` at `open[t]`, sells before buys. | **Reconcile**: positions, balance and open orders from the broker, diffed with the local book; the broker wins; drift above 1% of equity alerts. |
| 2 | **Mark** the book at `close[t]`; append to the equity curve. | **Halt flag**: if set (by a breach, `kestrel halt` or `/halt`), flatten any positions and idle. |
| 3 | **Risk monitoring** on equity; a breach is recorded, or with `--enforce-halts` flattens the book. | **Bars** through the data layer (`purpose="live"`); a stale or made-up last bar is skipped. |
| 4 | **Context**: `BarContext(t)` from the symbols with enough history. | **Decide**: features, `strategy.on_bar`, the parity shadow step (I4), then risk sizing and limits. |
| 5 | **Strategy**: `on_bar` returns target weights. | **Execute**: sells before buys, idempotent client ids, poll until filled or `live.order_timeout_s`, then cancel. |
| 6 | **Risk**: sizing, limits and the no-trade band turn targets into orders. | **Persist** the cycle in one SQLite transaction keyed by `(run_id, bar_ts)`. |
| 7 | **Queue** the orders for `t+1`. | **Summary** to the log, to Telegram if anything changed, and the heartbeat file (I6). |

The two loops make the same decision on the same bar: the backtest decides at `close[t]` and fills
at `open[t+1]`; the live cycle starts just after the bar closes (`live.cycle_offset_s`, 5 seconds)
and fills at the price of that moment. The parity monitor (I4) runs a shadow copy of the strategy
through the backtest path on every cycle and raises a `parity_drift` alert if the targets differ.

Warm-up is per symbol in both loops (D18): a symbol becomes tradable once it has its own
`lookback + warmup_bars` bars of history, so a late-listed coin never reaches a strategy with
half-computed features.

## State store schema

`state/kestrel.db` is SQLite in WAL mode with `synchronous=NORMAL` and a 10-second busy timeout,
created by the first `kestrel run` (or a rehearsal with `--keep-state`). Its schema is version 2,
held in `meta`; a newer kestrel migrates an older file in place the next time `kestrel run` opens
it, and an older kestrel refuses a newer file. Read commands (`kestrel state show`, `halt`,
`resume`, `state export`) open it read-only or existing-only and never create it (D06).

| Table | Key | Holds |
| --- | --- | --- |
| `meta` | `key` | `schema_version` |
| `runs` | `run_id` | strategy, market, config JSON, start and last-seen times, provenance JSON, config fingerprint |
| `cycles` | `(run_id, bar_ts)` | cycle time, status (`ok`, `halted`, `stale_skipped`, `data_error`, `adapter_error`), summary, strategy state and risk state as JSON |
| `orders` | `client_order_id` | broker order id, symbol, side, quantity, filled quantity, average fill price, fee, status, reason, times |
| `fills` | `id` | run, bar, client order id, symbol, side, quantity, price, fee, time, reason |
| `positions_snapshot` | `(run_id, bar_ts, symbol)` | quantity, average cost, market value after each reconciled cycle |
| `equity` | `(run_id, bar_ts)` | equity and cash |
| `signals` | `(run_id, bar_ts, symbol)` | the strategy's target weight |
| `events` | `id` | typed events (`reconcile_drift`, `stale_data`, `risk_breach`, `order_timeout`, `missed_bars` and more) with a JSON payload |
| `halt` | `config_key` | halted flag, reason, since, breach kind, whether it lifts at the next day |
| `llm_usage` | `id` | tokens per AI call, for the monthly budget |
| `reports` | `id` | paths of the weekly HTML reports, for the Telegram `/report` command |

One cycle writes its cycle row, orders, fills, positions snapshot, equity, signals and events
under one `BEGIN IMMEDIATE`, so a crash leaves the previous state or the new one, never a mix.
Beside the database sit `state/kestrel.lock` (one running loop per database), the heartbeat
`state/heartbeat.json`, and the trial ledger `state/ledger.db`, a separate SQLite file with one
row per backtest, sweep point and validation (`run_id`, `kind`, `strategy`, parameters and their
hash, config and data fingerprints, Sharpe, verdict).

## Where Decimal and float meet

Numeric code works in `float64`: features, strategies, the backtester, risk and validation. Money
and quantities become `Decimal` at the execution boundary and stay `Decimal` until they are shown:

1. Every number from an SDK (CCXT, alpaca-py) enters through
   `kestrel.execution.money.to_decimal` exactly once, rounding toward zero by default, so a
   quantised order never exceeds what was asked. The adapter value types (`Quote`, `Position`,
   `Balance`, `Order`, `OrderRequest`) carry `Decimal` money fields.
2. The live runner turns float target weights into `Decimal` quantities with `to_decimal` on the
   market's lot step before it builds an `OrderRequest`.
3. The state store keeps money as decimal text and returns `Decimal` to the runner
   (`last_snapshot`, `order`, `open_orders`, `fills`).
4. Numbers leave as `float` only through `to_float`, the one `float()` in `execution/`, or through
   the display reads (`StateReader`, `equity_frame`, `trades_since`) that Telegram and the reports
   use.

The backtester never crosses this boundary: it has no broker, so it fills in `float64` with lot
and minimum-notional rounding read from `MarketMeta`.

## Files on disk

| Path | Written by | Notes |
| --- | --- | --- |
| `configs/*.yaml`, `configs/universes/*.yaml` | `kestrel init` | Copies of the packaged templates; edit freely. |
| `.env` | `kestrel init` | Copy of the template, never overwritten; Git ignores it. |
| `data/cache/<market>/<BASE_QUOTE>/<timeframe>.parquet` | `kestrel data fetch`, any run | For example `data/cache/crypto/BTC_USDT/1d.parquet`; incremental, split by year above 50 MB. |
| `data/manifest.json` | the data layer | Source, fetch time, rows, coverage and SHA-256 per series. |
| `reports/<run_id>/` | `backtest`, `validate` | `report.html`, `metrics.json`, `validation.json`, `run.json` and the saved result; see the [runbook](runbook.md#reports-and-run-folders). |
| `reports/sweeps/<strategy>-<market>-<hash>/` | `kestrel sweep` | `sweep.csv` and `heatmap.html`. |
| `state/kestrel.db`, `state/kestrel.lock`, `state/heartbeat.json` | `kestrel run` | The live loop's state, lock and heartbeat. |
| `state/ledger.db` | `backtest`, `validate`, `sweep` | The trial ledger (I1). |
| `logs/kestrel-YYYY-MM-DD.jsonl` | commands that do work | JSON lines, one file per UTC day, the newest 30 kept. |
| `artifacts/models/<run_id>/` | `xs_rank` | One LightGBM model and a JSON note per training fold. |

## Determinism and provenance

The same config, data and seed give byte-identical `result.json`, `metrics.json`,
`validation.json` payload and `report.html`: the engine iterates symbols in sorted order, draws no
unseeded random numbers, and keeps wall-clock time out of every result (D24). Each run folder holds
a `run.json` (I7) with the kestrel version, Git commit and dirty flag, Python version, platform,
the `uv.lock` hash, the config fingerprint, the data fingerprint and key package versions. The
config fingerprint is a SHA-256 over the whole resolved config, defaults included: any change, even
to a default after an upgrade, needs a fresh verdict before `kestrel run` will start.

## Errors and exit codes

Every kestrel error derives from `KestrelError`; the CLI turns each into one line on stderr and an
exit code (with `--json`, also an error document on stdout):

| Exit | Error | Typical cause |
| --- | --- | --- |
| 0 | none | Success. A `fail` verdict is a result, not an error. |
| 1 | `ConfigError` or any unexpected error | A bad config or parameter, a missing state database, a refused run gate, a forbidden endpoint. |
| 2 | `DataError` | Missing, malformed or gappy bars; a cache file that fails its hash. |
| 3 | `AdapterError`, `RegionBlockedError` | A broker or exchange failed, refused, or blocks your region. |
| 4 | `RiskBreach` | A hard risk limit halted the book. |
| 130 | none | Interrupted with Ctrl+C. |

The [runbook troubleshooting table](runbook.md#troubleshooting) lists the messages behind each
code and what to do about them.
