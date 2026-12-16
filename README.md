# kestrel

Backtest, validate, and paper-trade strategies across crypto and US equities,
and find out when your backtest is lying.

> Paper trading only. kestrel has no live-money mode and refuses non-paper endpoints.
> Nothing here is financial advice.

## Why

Most hobby trading bots optimise the strategy and ignore the backtester; kestrel inverts that.
The validation layer is the product: no backtest number is shown without a verdict of pass,
caution or fail. The rest is plumbing, built so it can be trusted.

## Quickstart (5 minutes, no accounts needed)

You need Git and [uv](https://docs.astral.sh/uv/getting-started/installation/). uv reads
`.python-version` and uses Python 3.12, fetching it if your machine has none. Everything below
runs offline on synthetic bars: no account, no key, no market-data download.

Each command is followed by a `# =>` comment holding the first line it printed in a clean run on
Ubuntu on 2026-12-15; `<...>` marks a part that depends on your machine. The comments are ignored
by both shells, so you can paste a whole block. kestrel writes its log lines to stderr, above the
results; `uv run kestrel -q ...` shows warnings only.

**Windows (PowerShell)**

```powershell
# PowerShell
git clone https://github.com/FadelJD/quant-bot.git kestrel
# => Cloning into 'kestrel'...
cd kestrel
# => (no output)
uv sync
# => Using CPython 3.12.<patch> interpreter at: <path to python.exe>
uv run kestrel init
# => wrote .env
uv run kestrel data fetch --config configs/quickstart_synthetic.yaml
# => SYN1/USDT: 1461 bars 2022-01-01 to 2025-12-31
uv run kestrel backtest --config configs/quickstart_synthetic.yaml
# => sma_cross: sma_cross-crypto-20220101-20251231-81406ca5
Invoke-Item reports\sma_cross-crypto-20220101-20251231-81406ca5\report.html
# => (no output)
```

**Ubuntu (bash)**

```bash
# bash
git clone https://github.com/FadelJD/quant-bot.git kestrel
# => Cloning into 'kestrel'...
cd kestrel
# => (no output)
uv sync
# => Using CPython 3.12.<patch> interpreter at: <path to python3.12>
uv run kestrel init
# => wrote .env
uv run kestrel data fetch --config configs/quickstart_synthetic.yaml
# => SYN1/USDT: 1461 bars 2022-01-01 to 2025-12-31
uv run kestrel backtest --config configs/quickstart_synthetic.yaml
# => sma_cross: sma_cross-crypto-20220101-20251231-81406ca5
xdg-open reports/sma_cross-crypto-20220101-20251231-81406ca5/report.html
# => (no output)
```

The backtest takes about 8 seconds, including a quick validation, and ends with
`verdict: fail (quick)`. That is the right answer: the quickstart bars are a random walk, so any
edge the strategy shows is luck, and kestrel says so. `kestrel init` creates `configs/`, `.env`,
`data/`, `state/`, `reports/` and `logs/`, and keeps whatever already exists.

Three things to try next. The first runs another reference strategy, the second runs the full
validation suite (about 20 seconds), and the third replays seven days of the paper loop on a
simulated clock and a mock broker, with no keys and no network.

```shell
# PowerShell and bash
uv run kestrel backtest --config configs/quickstart_synthetic.yaml --strategy boll_revert
# => boll_revert: boll_revert-crypto-20220101-20251231-c7490f51
uv run kestrel validate --config configs/quickstart_synthetic.yaml
# => sma_cross validation: sma_cross-crypto-20220101-20251231-81406ca5
uv run kestrel run --rehearse 7d --config configs/paper_crypto.yaml
# => rehearse sma_cross 1h: 168 cycles (ok 168), 378 orders, 378 fills, 0 halts, 0 drift events, 0 parity drifts, final equity 9,728.86; broker, runner and store match
```

The third reference strategy, `xs_rank`, needs LightGBM: run `uv sync --extra ml` first.

## What it does

![The verdict banner at the top of a kestrel report: Validation verdict FAIL, with its reasons](docs/img/report_verdict.png)

- **Backtester.** Event-driven, bar by bar: decisions at a bar's close, fills at the next bar's
  open, with fees, volume-based slippage and a cap of 5% of the previous bar's volume per order.
  Same config and data, same bytes out.
- **Validation.** Walk-forward analysis, purged k-fold with an embargo, the deflated Sharpe ratio
  fed by a ledger of every variant you tried, a parameter-sensitivity surface, a Monte Carlo
  trade shuffle, a block bootstrap, a cost stress test and a lookahead audit, rolled into one
  verdict. `kestrel run` refuses a strategy without a full verdict, and refuses a `fail` unless
  you override it on the record.
- **Risk.** Fixed-fraction or volatility-target sizing, per-symbol and gross caps, a no-trade
  band, and a kill switch that flattens the book on a daily-loss or drawdown breach.
- **Paper loop.** One cycle per bar close that reconciles with the broker before it acts, stores
  every cycle in one SQLite transaction, survives restarts without replaying, and writes a
  heartbeat for your supervisor.
- **Telegram.** Status, equity, positions, trades, halt and resume from your phone, with daily
  and weekly reports. Optional: without a token, nothing is sent.
- **Reports.** One self-contained HTML file per run (about 1.4 MB, no external requests, readable
  on a phone) and a `metrics.json` with stable keys.
- **Optional AI.** A plain-language narrative around numbers the bot has already computed. Off
  unless you enable it and set a key.

## Paper trading

kestrel never sees an account you have not created. Create a paper account at Alpaca, or an API
key on the Binance spot testnet or the Bybit testnet (OKX is not supported: its demo mode uses the
live host). What each provider offers from Thailand, and what is still unconfirmed, is in
[docs/thailand.md](docs/thailand.md).

Put the keys in `.env`, which `kestrel init` created from the template and Git ignores:
`APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` for Alpaca, or `KESTREL_CCXT_EXCHANGE`,
`KESTREL_CCXT_API_KEY` and `KESTREL_CCXT_SECRET` for a testnet.

```powershell
# PowerShell
notepad .env
# => (no output)
```

```bash
# bash
nano .env
# => (no output)
```

Then check the setup, fetch real bars, validate, and start the loop in the foreground:

```shell
# PowerShell and bash
uv run kestrel doctor --config configs/paper_crypto.yaml
# => (not run here: it probes the paper endpoints, which the build container cannot reach)
uv run kestrel data fetch --config configs/paper_crypto.yaml
# => (not run here: needs Binance market data)
uv run kestrel validate --config configs/paper_crypto.yaml
# => (not run here: needs Binance market data)
uv run kestrel run --config configs/paper_crypto.yaml
# => (not run here: needs your testnet keys and a verdict)
```

`kestrel doctor` reports which keys are present (never their values) and whether each paper
endpoint answers. `kestrel run` refuses to start without a full validation verdict for that exact
config and strategy, and refuses a `fail` unless you pass `--i-understand-this-is-overfit`, which is
logged at CRITICAL. For unattended runs, supervision, halting, alerts and backups, read
[docs/runbook.md](docs/runbook.md).

## From Thailand

kestrel is built and documented for a Thai residential connection: it stores UTC and shows
`Asia/Bangkok` by default, and a provider that blocks your region fails with a clear
`provider X blocked from this region` error instead of a stack trace. The provider checklist,
NYSE hours in Bangkok time and the regulatory warning are in [docs/thailand.md](docs/thailand.md).

## Writing a strategy

A strategy turns features into target weights between 0 and 1. It never sees orders, balances or
the clock, so the same class runs in a backtest and in the paper loop. This is the whole contract
in 15 lines, cut down from the starter template
[`src/kestrel/_templates/strategy_template.py`](src/kestrel/_templates/strategy_template.py):

```python
from pydantic import Field
from kestrel.strategies.base import BarContext, Strategy, StrategyParams, register_strategy
class MomentumParams(StrategyParams):
    window: int = Field(default=20, ge=2, le=400, description="Return lookback in bars")
@register_strategy
class Momentum(Strategy):
    name = "my_momentum"
    Params = MomentumParams
    description = "Long every symbol whose window-bar return is positive, equal weight."
    @property
    def requires(self) -> list[str]:
        return [f"ret_{self.params.window}"]
    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        longs = [s for s in sorted(ctx.features) if float(ctx.last(s)[self.requires[0]]) > 0]
        return {s: 1.0 / len(longs) for s in longs}
```

Save a copy of the template as `src/kestrel/strategies/<name>.py` and add `<name>` to the import
line in `src/kestrel/strategies/__init__.py`; there is no plugin loader.
`uv run kestrel features list` names every feature you can put in `requires`. How each reference
strategy works, and why most strategies end up with `caution` or `fail`, is in
[docs/strategies.md](docs/strategies.md).

## Optional integrations

| Integration | What it adds | What it costs | Without it |
| --- | --- | --- | --- |
| AI narrative (`ANTHROPIC_API_KEY`, or `OPENAI_API_KEY`) | A short plain-language summary in the daily and weekly reports; `kestrel explain --run-id` and `kestrel strategies describe` | Tokens, capped by `integrations.llm.monthly_token_budget` (200 000 a month by default); `kestrel doctor` estimates the spend from prices you enter | Nothing breaks: the commands and report sections are simply absent |
| News headlines (`KESTREL_NEWS_API_KEY`) | Up to five headlines on the daily report, for context only, never a signal | At most 20 requests a day, cached per day | Nothing breaks: no headlines section |

Both are off until you set `enabled: true` under `integrations` in a config and the key is present.
The AI client also needs the `ai` extra: `uv sync --extra ai`, plus `--extra ml` if you also run
`xs_rank`, because `uv sync` installs exactly the extras you name. A model sees aggregates only,
never keys, account ids, orders or the trade log; details in
[docs/integrations.md](docs/integrations.md).

## Architecture

![kestrel architecture: interfaces, runner, features, strategy, risk and adapter in one pipeline, with the state store, reporting, notifications and optional integrations beside it](docs/img/architecture.svg)

One pipeline runs the same strategy code in a backtest and in the paper loop; only the clock and
the adapter change. The side services record and report but never feed a decision, and
`import-linter` enforces that. Loop order, the import rules, the state store schema and where
`Decimal` meets `float` are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). The build spec is
[docs/SPEC.md](docs/SPEC.md); the frozen interfaces are in [docs/CONTRACTS.md](docs/CONTRACTS.md).
Definitions of the terms used across these pages are in the
[glossary](docs/KNOWLEDGE_BASE.md#glossary).

## Development

Developers install every extra from the lock file; `mypy --strict` needs the `ai` extra's types.
Five commands make the loop, identical in both shells:

```shell
# PowerShell and bash
uv sync --all-extras --frozen
# => (installs every extra; on a fresh clone the first line names the Python, as above)
uv run ruff format .
# => (prints the number of files changed or left unchanged)
uv run ruff check .
# => All checks passed!
uv run lint-imports
# => (an ASCII-art banner; the last line is "Contracts: 4 kept, 0 broken.")
uv run mypy --strict
# => Success: no issues found in <n> source files
uv run python scripts/smoke.py
# => PASS  required  imports: <n> modules import [<seconds>s]
```

`uv run pre-commit install` runs the same checks on every commit, plus the secrets scan. Tests
use the `pytest` markers `unit`, `integration`, `contract` (real paper endpoints, only with
`KESTREL_INTEGRATION=1`, never in CI) and `slow`. CI runs on pull requests into `develop` and
`main`: Ubuntu and Windows, Python 3.11 and 3.12, plus an install without extras, a wheel
installed with pipx, a lock check, the Docker build, checks of the supervision files and a
backtest benchmark.
Work happens on `feat/<area>` branches merged into `develop`; `main` is for releases. Commits
follow Conventional Commits (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`). Every lane's own
checks live in `scripts/checks/`; this documentation is checked by
`uv run python scripts/checks/04c.py`. Report a security problem, above all any way to reach a
live endpoint, privately as [SECURITY.md](SECURITY.md) describes, not in a public issue.

## Roadmap

Candidates for a second version, none promised:

- **Shorting**, behind a flag; 0.1.0 is long and flat only.
- **Point-in-time universes**, to remove the survivorship bias of today's dated lists.
- **More adapters** behind the same protocol: other brokers, and OKX if its demo mode ever gets
  a separate host.
- **Bitkub**, for THB pairs; 0.1.0 has a placeholder that refuses to start.
- **Combinatorial purged cross-validation**, many train and test paths instead of one sequence
  of folds.
- **Correlation-aware sizing**, so two positions that move together count as one bet.

What 0.1.0 does and does not do is in [CHANGELOG.md](CHANGELOG.md).

## Licence

MIT; the full text is in [the licence file](LICENSE).

---

> **Draft for Med to edit.** I write developer documentation for a living, and I wanted a trading
> tool that is as honest as good documentation: one that tells me when a result is too good to be
> true instead of flattering me. kestrel is a sibling of
> [cvforge](https://github.com/FadelJD/Help-me-resume), which builds CVs from a plain-text profile:
> one command, one output, no surprises. More about me at [asohail.dev](https://asohail.dev).
