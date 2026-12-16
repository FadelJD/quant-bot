# Changelog

All notable changes to kestrel are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and kestrel uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-16

The first release-ready version. kestrel backtests, validates and paper-trades strategies across
crypto and US equities, and tells you when a backtest is lying. It is paper trading only: there is
no live-money mode, and every broker adapter refuses anything but a paper or sandbox endpoint.
This version is built and install-tested but not tagged or published; install it from the wheel
built from this repository (`uv build`, then `pipx install dist/kestrel-0.1.0-py3-none-any.whl`)
or run it from a clone with `uv sync`.

### Added

- **Command line.** `kestrel init`, `doctor`, `data fetch`, `data check`, `backtest`, `validate`,
  `sweep`, `report`, `run`, `halt`, `resume`, `state show`, `state export`, `strategies list`,
  `strategies schema`, `features list`, `config show`, `config validate` and `trials`, each with
  an example in `--help`. Read commands take `--json` and print exactly one JSON document. Exit
  codes: 0 ok, 1 user error, 2 data error, 3 adapter error, 4 risk halt, 130 on Ctrl+C. Log lines
  go to stderr, so results on stdout stay clean.
- **Quickstart with no accounts.** `kestrel init` writes the default configs and a `.env` from
  the template into any folder, including from the installed wheel. The quickstart config runs a
  backtest on synthetic bars, offline, in about 8 seconds.
- **Data.** Crypto bars from an exchange's public API through CCXT (Binance by default, no key),
  US equities from Alpaca's free market-data tier (paper key), and `yfinance` for research only
  (`research` extra). An incremental Parquet cache that rewrites only the affected partition, a
  manifest with SHA-256 hashes, checks on every load (order, duplicates, prices, OHLC bounds),
  gaps checked against the NYSE calendar or the UTC grid, a token-bucket rate limiter with
  backoff on HTTP 429, a clear `provider X blocked from this region` error, and a cross-source
  close check (`kestrel data check --against`).
- **Features.** Fourteen feature families (simple and log returns, rolling volatility, SMA, EMA,
  MACD, ADX, Bollinger bands, z-score, RSI, volume z-score, dollar volume, and volatility and
  trend regimes), each declaring its lookback, plus cross-sectional ranks for the ranker. A
  causality guard proves that no feature looks ahead; `kestrel features list` prints them.
- **Strategies.** Three reference strategies: `sma_cross` (trend), `boll_revert` (mean
  reversion with a time exit and a volatility-regime filter) and `xs_rank` (a LightGBM
  cross-sectional ranker with an embargoed training window and per-fold model files, behind the
  `ml` extra). A starter template for your own strategy and `docs/strategies.md` for each one.
- **Backtester.** Event-driven, bar by bar: decisions at a bar's close, fills at the next bar's
  open, fees per market, slippage from the previous bar's volume, a 5% participation cap, lot
  and minimum-notional rounding, long-only with clamped shorts counted, per-symbol warm-up and
  round-trip trade statistics. The same config and data give byte-identical output. Three
  strategies on 20 symbols over four years of daily bars run in about 17 seconds.
- **Validation.** Walk-forward analysis, purged k-fold with an embargo, a deflated Sharpe ratio
  fed by a ledger of every variant you tried, a parameter-sensitivity surface, a Monte Carlo
  trade shuffle, a block bootstrap, a cost stress test at twice the fees and slippage, and a
  lookahead audit, rolled into one verdict: pass, caution or fail. `kestrel backtest` runs a
  quick validation by default (`--no-validate` skips it).
- **Run gate.** `kestrel run` refuses a strategy without a full validation verdict for that
  exact config, and refuses a `fail` unless you pass `--i-understand-this-is-overfit`, which is
  logged at CRITICAL.
- **Risk.** Fixed-fraction or volatility-target sizing, per-symbol and gross exposure caps, a
  cap on orders per bar, a no-trade band (default 0.02) that stops weight drift from being
  re-traded, and a kill switch that cancels open orders and flattens the book on a daily-loss
  or drawdown breach. An adapter error streak halts the loop and notifies you.
- **Paper adapters.** A scriptable mock broker, CCXT on the Binance spot testnet or the Bybit
  testnet, and Alpaca paper. A paper-only gate refuses 36 known live endpoints across seven
  venues before any client is built, and re-checks CCXT URLs before every request.
  Deterministic client order ids make a retried order safe, and money is `Decimal` at the
  broker boundary.
- **Paper loop.** One cycle per bar close that reconciles with the broker before it acts,
  stores each cycle in one SQLite transaction, survives restarts without replaying missed bars,
  takes an instance lock, writes a heartbeat for your supervisor, raises a dead-man alert when
  cycles stop, and compares each cycle with a shadow backtest step (parity monitor). The state
  database is versioned and `kestrel state export` backs it up.
- **Rehearsal.** `kestrel run --rehearse 7d` replays the paper loop on a simulated clock and the
  mock broker, with no keys and no network, and exits 1 if broker, runner and store disagree.
- **Telegram (optional).** `/status`, `/equity`, `/positions`, `/trades`, `/signals`, `/halt`,
  `/resume`, `/report` and `/help`, accepted only from your chat id; push alerts for halts,
  drift, error streaks and stale data, rate-limited; daily and weekly reports. Without a token
  nothing is sent and the loop runs on.
- **Reports.** One self-contained HTML file per run (about 1.4 MB, no external requests,
  readable on a phone) with the verdict first, a `metrics.json` with stable keys and a schema
  version, and a `run.json` recording the git commit, config hash, data hash and lock hash.
- **Logs.** JSON lines in `logs/kestrel-YYYY-MM-DD.jsonl`, the newest 30 days kept, with keys,
  secrets and tokens redacted.
- **Optional AI and news.** A plain-language narrative around numbers kestrel has already
  computed (Anthropic through the `ai` extra, or OpenAI), `kestrel explain` and
  `kestrel strategies describe` when a key is set, a monthly token budget, and news headlines
  on the daily report. Without a key these features are simply absent.
- **Deployment.** A wheel with typed package data, a Docker image and Compose file with a health
  check, a systemd unit, NSSM and Task Scheduler files for Windows, and state-backup schedules,
  all under `deploy/` and described in `docs/runbook.md`.
- **Documentation.** README with a quickstart for PowerShell and bash, architecture, knowledge
  base, strategies, runbook, access notes for Thailand, and an integrations guide.
- **Quality.** More than 2,600 unit and integration tests, 99% line coverage overall and 100% on
  the backtester, risk layer and validation layer; CI on Ubuntu and Windows with Python 3.11 and
  3.12, plus a benchmark, a wheel install with pipx, a Docker build and a secrets scan.

### Known limitations

- **Paper and sandbox only, by design.** There is no live-money mode and none can be configured.
- **Long and flat only.** A negative target weight is clamped to zero and counted as a
  clamped short.
- **Static universes.** The 20 crypto pairs and 30 US stocks are dated lists from 2026-11-05.
  They carry survivorship bias; point-in-time universes are a later item.
- **Synthetic fixtures.** The test and quickstart bars are synthetic, because market-data hosts
  were not reachable from the build environment. `scripts/fetch_fixtures.py` replaces them with
  real Binance (and, with an Alpaca paper key, IEX) bars on a machine with network access.
- **Never run against a real paper account.** The paper-endpoint probes in `kestrel doctor`, the
  contract tests and a 7-day paper run have not been run, and several provider facts (client
  order id limits, rate limits, history depth, testnet refills, access from Thailand) come from
  the installed SDKs or are still unconfirmed. `docs/OWNER_TODO.md` lists each one.
- **Venues.** OKX is not supported: its demo mode uses the live host. Bitkub is a placeholder
  that raises `NotImplementedError`; it has no sandbox.
- **`xs_rank`.** Needs the `ml` extra. Its quick validation on 20 symbols takes about 66 seconds,
  most of it model retraining.
- **No-trade band.** At the default band of 0.02 the quickstart's trade count falls 6.5 times
  (3,617 to 554); a band near 0.06 would be needed for a tenfold drop.
- **Supervision.** The systemd unit and the Windows supervision files are checked and parsed,
  but NSSM, Task Scheduler and a Docker Compose deployment have not been run on a real host.
- **Optional providers.** The OpenAI and NewsAPI request shapes and NewsAPI's free-tier terms
  were not verifiable offline. kestrel ships no AI price table, so the spend estimate needs
  yours (`integrations.llm.price_table`).
- **Cost basis after a crash on a CCXT venue.** Spot venues report no average cost, so the live
  book keeps its own from kestrel's fills. If the process dies after placing orders but before
  saving that cycle, the cycle's fills are never stored (the broker's positions are adopted at
  restart, by design), so a symbol first bought in that cycle shows an unknown cost (0) until it
  is sold out, and a top-up in that cycle leaves the stored average slightly off. Quantities,
  cash and equity are unaffected. Alpaca reports its own cost basis and is not affected.
- **Deflated Sharpe.** The implementation matches the method of Bailey and Lopez de Prado (2014)
  but has not been compared with the paper's own worked example, which was not reachable
  offline.
- **Platforms.** Python 3.11 and 3.12 on Windows 10/11 and Ubuntu 22.04 or later. macOS is not
  a target.
