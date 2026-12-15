# Contracts

Frozen by plan 01 on 2026-12-10. Every lane in waves 2 to 6 reads this file. The code is the
source of truth; this file copies its signatures so lanes can work in parallel without reading each
other's packages. `scripts/checks/01.py` fails if a `RunConfig` field or a contract name listed
here disappears from the code.

## How a frozen contract changes

- **Additive** (a new optional field with a default, a new method with a default body, a new
  optional keyword argument): the lane makes it in a file it owns and lists it under "Contract
  changes" in its `docs/handoff/<plan>.md`.
- **Breaking** (renaming, removing, re-typing, changing a default's meaning): not allowed inside a
  wave. Write the request in the handoff note; the wave gate decides and applies it between waves.
- `src/kestrel/{types,errors,clock,config}.py`, `src/kestrel/ledger.py` (the protocol part) and
  `src/kestrel/validation/schema.py` are frozen after wave 1. No lane edits `config.py`: every field
  a later plan needs already exists below.
- A file you do not own is changed by a request in your PR description (exact file, exact diff,
  why); the orchestrator applies it after the owner's merge.

## Developer loop

Five commands. They are identical in PowerShell and bash because everything goes through `uv run`.

| Step | PowerShell | bash |
| --- | --- | --- |
| sync | `uv sync --all-extras --frozen` | `uv sync --all-extras --frozen` |
| format | `uv run ruff format .` | `uv run ruff format .` |
| lint | `uv run ruff check .` then `uv run lint-imports` | `uv run ruff check .` then `uv run lint-imports` |
| type | `uv run mypy --strict` | `uv run mypy --strict` |
| smoke | `uv run python scripts/smoke.py` | `uv run python scripts/smoke.py` |

Also useful: `uv run python scripts/rehearse_check.py` (7-day paper rehearsal, about 8 s),
`uv run python scripts/sync_templates.py` (after editing a packaged template),
`uv run pre-commit install` (runs the enforced checks on every commit), and
`uv run python scripts/smoke.py --all` (also runs the pending smoke steps, never fatal).

Local Python is 3.12 (`.python-version`); CI also runs 3.11. Line length is 100 and is not raised:
wrap instead. Ruff reads Python files only; Markdown is never reformatted.

## Staged gates

A gate that has been switched on is never switched off.

### CI (`.github/workflows/ci.yml`)

Runs on pull requests into `develop` and `main` and on manual dispatch. One run per ref; a new
push cancels the run in progress. Matrix: `ubuntu-latest` and `windows-latest` x Python 3.11 and
3.12. Every step runs in the locked all-extras environment.

| Gate | Command | On from |
| --- | --- | --- |
| Locked install | `uv sync --all-extras --frozen` | plan 01 |
| Secrets scan | `git ls-files -z \| xargs -0 uv run detect-secrets-hook --baseline .secrets.baseline` | plan 01 |
| Formatting | `uv run ruff format --check .` | plan 01 |
| Lint | `uv run ruff check .` | plan 01 (tree clean at switch-on) |
| Types | `uv run mypy --strict` | plan 01 (clean on 3.11, 3.12, linux and win32) |
| Import boundaries | `uv run lint-imports` | plan 01 |
| Import check | import every module, `kestrel --help` | plan 01 |
| Smoke gate | `uv run python scripts/smoke.py` | plan 01 |
| Tests and coverage | `pytest -m "unit or integration" --cov --cov-fail-under=85 -n auto` | plan 05 (present, `continue-on-error` until then) |
| 100% coverage on `backtest/`, `risk/`, `validation/` | `coverage report --include=... --fail-under=100` | plan 05 |
| Benchmark | `pytest -m benchmark --benchmark-only` (Ubuntu) | plan 05 (present, `continue-on-error`) |
| Docker build | `docker build .` (Ubuntu) | plan 04b (present, `continue-on-error`) |

### Per lane, at each merge (orchestrator)

The lane's own packages are clean under `ruff check`, `ruff format --check`, `mypy --strict` and
`lint-imports` (already true for the whole tree, and enforced by CI from plan 01), the smoke gate
and `scripts/rehearse_check.py` pass on `develop`, and `scripts/checks/<plan>.py` passes on
`develop`.

### Smoke steps (`scripts/smoke.py`)

| Step | Status | Flipped to required by |
| --- | --- | --- |
| `imports`: every module imports | required | plan 01 |
| `cli-help`: `--help` of every command and subcommand via typer's runner | required | plan 01 |
| `naive-datetime`: no `datetime.now()`, `utcnow()`, `utcfromtimestamp()`, `today()`, `Timestamp.now()` or `fromtimestamp()` without tz in `src/` | required | plan 01 |
| `templates`: every packaged YAML loads into `RunConfig`; universes load; env template has names only | required | plan 01 |
| `templates-sync`: `configs/` and `.env.example` byte-identical to `_templates/` | required | plan 01 |
| `contracts`: the example JSONs match the frozen shapes; `fingerprint()` stable | required | plan 01 |
| `init`: `kestrel init` writes `configs/` and `.env` | required | plan 01 |
| `backtest-sma_cross`: quickstart backtest writes `report.html` and `metrics.json` | required | plan 01 |
| `safety-urls`: `assert_paper_endpoint` refuses every `KNOWN_LIVE_URLS` entry for both providers | required | plan 01 |
| `rehearsal-7d`: `scripts/rehearse_check.py` | required | plan 01 |
| `backtest-all-strategies`: `--strategy` for `sma_cross`, `boll_revert`, `xs_rank` | pending | 04a (D04) |
| `validate`: `kestrel validate` writes a `validation.json` matching schema version 2 | required | 03a |
| `report-under-5mb`: `report.html` under 5 000 000 bytes | required | 03c (D01) |
| `rehearse-cli-3d`: `kestrel run --rehearse 3d --config configs/paper_crypto.yaml` | pending | 04a (I5) |
| `safety-adapters`: Alpaca and CCXT adapters refuse every known live URL at construction | required | 02e |
| `wheel-install`: wheel built, installed in a fresh venv offline, `init` and quickstart backtest | pending | 04b |

Budget: the required steps take about 16 s; the whole gate must stay under 90 s.

## Packaged templates and repo copies

The canonical default configs, universes, environment template and examples live in
`src/kestrel/_templates/` and ship in the wheel:

```
src/kestrel/_templates/
  *.yaml                 run configs            -> configs/*.yaml            (owner 04a)
  universes/*.yaml       universes              -> configs/universes/*.yaml  (owner 02a)
  env.example            environment variables  -> .env.example (repo), .env (kestrel init)
  examples/validation_example.json              frozen validation shape (owner 01)
  examples/market_meta_example.json             frozen market_meta.json shape (owner 01)
  strategy_template.py   starter strategy (02b; not copied by init)
```

- `kestrel.config.template_dir()` finds the folder through `importlib.resources`, so it works from
  a wheel. `kestrel init` calls `install_templates(path)`: it never overwrites `.env`, and keeps
  existing configs.
- The repo-root `configs/` and `.env.example` are **generated copies**. Edit the template, then run
  `uv run python scripts/sync_templates.py`. The smoke gate and pre-commit fail when a copy differs
  or a stale copy has no template. A copy belongs to whoever owns its template.

## Contracts

Each entry: where it lives, the exact signature from the code, one sentence of intent.

### Value types (`kestrel.types`)

```python
Side = Literal["buy", "sell"]
OrderReason = Literal["signal", "rebalance", "risk_exit", "eod_flat"]

@dataclass(frozen=True)
class MarketMeta:
    symbol: str
    min_notional: float = 10.0
    lot_step: float = 1e-6
    tick_size: float = 0.01
    taker_fee: float = 0.001
    def round_qty(self, qty: float) -> float: ...

@dataclass(frozen=True)
class OrderIntent:
    symbol: str
    side: Side
    qty: float
    est_price: float
    reason: OrderReason = "signal"
    @property
    def notional(self) -> float: ...

def default_meta(symbol: str, market: str) -> MarketMeta: ...
```

`MarketMeta` is a symbol's trading rules frozen from the adapter; `OrderIntent` is an order the
risk layer approved and nothing has executed yet.

### `market_meta.json` (`kestrel.types`)

Written by the fixture scripts (02a), read by the backtester's `load_market_meta(path)` (02c),
one file for both markets. Example: `_templates/examples/market_meta_example.json`.

```python
MARKET_META_SCHEMA_VERSION = 1

class MarketMetaEntry(TypedDict):
    market: Literal["crypto", "equities"]
    min_notional: float
    lot_step: float
    tick_size: float
    taker_fee: float

class MarketMetaFile(TypedDict):
    schema_version: int          # 1
    as_of: str                   # "2026-12-10"
    source: str                  # "synthetic" or "ccxt:binance"
    symbols: dict[str, MarketMetaEntry]   # keyed "BTC/USDT" or "AAPL"

def market_meta_from_entry(symbol: str, entry: MarketMetaEntry) -> MarketMeta: ...
```

### Errors (`kestrel.errors`)

```python
class KestrelError(Exception):        exit_code = 1
class ConfigError(KestrelError):      exit_code = 1
class DataError(KestrelError):        exit_code = 2
class AdapterError(KestrelError):     exit_code = 3
class RiskBreach(KestrelError):       exit_code = 4   # name fixed by the spec
class NaiveDatetimeWarning(UserWarning): ...

class RegionBlockedError(AdapterError):
    def __init__(self, provider: str, detail: str = "") -> None: ...
    provider: str
    detail: str

REGION_BLOCK_MARKERS: tuple[str, ...]
def is_region_block(exc: BaseException) -> bool: ...
def raise_if_region_blocked(exc: BaseException, provider: str) -> None: ...
```

Every kestrel error derives from `KestrelError`, and the CLI maps `exit_code` to the process exit
code. `raise_if_region_blocked` is the one shared translation of a location block for the data
sources (02a) and the adapters (02e): HTTP 451 always, HTTP 403 only with a location message, and
with no status a location message (for example Binance's "restricted location") or a literal
`451`. It raises `RegionBlockedError("provider X blocked from this region; see docs/thailand.md")`
chained from the original, and returns otherwise. Call it first in the `except` block.

### Clock (`kestrel.clock`)

```python
def ensure_utc(ts: datetime) -> datetime: ...          # raises ConfigError on naive input

class Clock(Protocol):
    def now(self) -> datetime: ...
    def sleep_until(self, when: datetime) -> None: ...

class RealClock:   # now() -> datetime.now(tz=UTC); sleep_until polls in 1 s slices
class SimClock:
    def __init__(self, start: datetime) -> None: ...
    def now(self) -> datetime: ...
    def sleep_until(self, when: datetime) -> None: ...  # jumps forward instantly
    def advance(self, delta: timedelta) -> None: ...
    def set(self, when: datetime) -> None: ...
```

All scheduling goes through a `Clock`, so the live loop runs on `SimClock` at any speed; every
timestamp is timezone-aware UTC.

### Run config (`kestrel.config`)

```python
Market = Literal["crypto", "equities"]
Timeframe = Literal["1m", "5m", "15m", "1h", "4h", "1d"]
TIMEFRAME_SECONDS: dict[str, int]

def load_run_config(path: Path | str) -> RunConfig: ...                  # ConfigError names the field
def parse_run_config(raw: dict[str, Any], source: str = "<dict>") -> RunConfig: ...
def annualisation_factor(market: str, timeframe: str) -> float: ...

class RunConfig(_Strict):                     # every section forbids unknown keys
    @property
    def bar_seconds(self) -> int: ...
    @property
    def annualisation(self) -> float: ...
    def to_yaml(self) -> str: ...
    def canonical_json(self) -> str: ...      # sorted keys, no whitespace, POSIX paths
    def fingerprint(self) -> str: ...         # SHA-256 hex of canonical_json()
    def with_strategy(self, name: str) -> RunConfig: ...

class StrategyConfig(_Strict):
    def params_for(self, name: str) -> dict[str, Any]: ...

class LiveConfig(_Strict):
    @property
    def heartbeat_file(self) -> Path: ...     # heartbeat_path or <state_dir>/heartbeat.json

ENV_TEMPLATE = "env.example"
def template_dir() -> Path: ...
def template_files(env_target: str = ".env.example") -> dict[str, Path]: ...
def install_templates(dest: Path, *, overwrite: bool = False) -> list[Path]: ...

class Secrets(BaseSettings):
    @classmethod
    def load(cls, env_file: Path | str | None = ".env") -> Secrets: ...
    def has(self, name: str) -> bool: ...
    def presence(self) -> dict[str, bool]: ...
    @property
    def integration_tests_enabled(self) -> bool: ...
```

- `fingerprint()` covers every field, defaults included: any change produces a new fingerprint.
  Validation verdicts and run provenance are keyed by it, so an old `pass` never vouches for
  changed parameters. The same YAML gives the same fingerprint on Windows and Linux.
- `with_strategy(name)` is the `--strategy` override (D04): it selects `params` when `name` is the
  configured strategy and `params` is set, else `params_by_name[name]`, else the strategy's own
  defaults. It never reuses another strategy's parameters. Setting both `params` and
  `params_by_name[<name>]` for the configured strategy with different values is a `ConfigError`.
- `Secrets()` reads the process environment only. `Secrets.load()` also reads `.env` (the CLI
  uses it); tests pass `env_file=None` or a temporary file, so a developer's `.env` is never read
  implicitly. Values are `SecretStr` and never serialised.

Every field, its type and default (generated from the models):
`RunConfig`

| Field | Type | Default |
| --- | --- | --- |
| `market` | `Literal['crypto', 'equities']` | `'crypto'` |
| `timeframe` | `Literal['1m', '5m', '15m', '1h', '4h', '1d']` | `'1d'` |
| `adapter` | `AdapterConfig` | `AdapterConfig()` |
| `data` | `DataConfig` | `DataConfig()` |
| `universe` | `str` | `'crypto_top20'` |
| `universe_dir` | `Path` | `Path('configs/universes')` |
| `strategy` | `StrategyConfig` | required |
| `risk` | `RiskConfig` | `RiskConfig()` |
| `backtest` | `BacktestConfig` | required |
| `validation` | `ValidationConfig` | `ValidationConfig()` |
| `live` | `LiveConfig` | `LiveConfig()` |
| `notify` | `NotifyConfig` | `NotifyConfig()` |
| `integrations` | `IntegrationsConfig` | `IntegrationsConfig()` |
| `display_tz` | `str` | `'Asia/Bangkok'` |
| `reports_dir` | `Path` | `Path('reports')` |
| `artifacts_dir` | `Path` | `Path('artifacts')` |

`AdapterConfig`

| Field | Type | Default |
| --- | --- | --- |
| `kind` | `Literal['mock', 'ccxt', 'alpaca']` | `'mock'` |
| `exchange` | `str` | `'binance'` |
| `mock_scenario` | `Path \| None` | `None` |

`DataConfig`

| Field | Type | Default |
| --- | --- | --- |
| `source` | `Literal['ccxt', 'alpaca', 'yfinance', 'fixtures', 'synthetic']` | `'ccxt'` |
| `exchange` | `str` | `'binance'` |
| `cache_dir` | `Path` | `Path('data/cache')` |
| `manifest_path` | `Path` | `Path('data/manifest.json')` |
| `fixtures_dir` | `Path \| None` | `None` |
| `allow_gaps` | `bool` | `False` |
| `max_partition_mb` | `int` | `50` |
| `rate_limit_per_second` | `float` | `5.0` |
| `cross_check_source` | `str \| None` | `None` |
| `cross_check_tolerance` | `float` | `0.005` |

`StrategyConfig`

| Field | Type | Default |
| --- | --- | --- |
| `name` | `str` | required |
| `params` | `dict[str, Any]` | `{}` |
| `params_by_name` | `dict[str, dict[str, Any]]` | `{}` |

`BacktestConfig`

| Field | Type | Default |
| --- | --- | --- |
| `start` | `date` | required |
| `end` | `date` | required |
| `initial_cash` | `float` | `100000.0` |
| `fill_at` | `Literal['next_open', 'this_close']` | `'next_open'` |
| `max_participation` | `float` | `0.05` |
| `fees` | `FeeConfig` | `FeeConfig()` |
| `slippage` | `SlippageConfig` | `SlippageConfig()` |
| `seed` | `int` | `42` |
| `participation_basis` | `Literal['prev_bar', 'fill_bar']` | `'prev_bar'` |

`FeeConfig`

| Field | Type | Default |
| --- | --- | --- |
| `rate_bps` | `float` | `10.0` |

`SlippageConfig`

| Field | Type | Default |
| --- | --- | --- |
| `base_bps` | `float` | `5.0` |
| `impact_k` | `float` | `0.1` |
| `cap_bps` | `float` | `50.0` |

`RiskConfig`

| Field | Type | Default |
| --- | --- | --- |
| `sizing` | `Literal['fixed_fraction', 'vol_target']` | `'fixed_fraction'` |
| `target_vol` | `float` | `0.15` |
| `vol_lookback` | `int` | `20` |
| `max_weight_per_symbol` | `float` | `0.25` |
| `max_gross_exposure` | `float` | `1.0` |
| `max_orders_per_bar` | `int` | `20` |
| `max_daily_loss` | `float` | `0.03` |
| `max_drawdown` | `float` | `0.15` |
| `max_consecutive_adapter_errors` | `int` | `5` |
| `stale_data_bars` | `int` | `2` |
| `stale_notify_after` | `int` | `3` |
| `rebalance_band` | `float` | `0.02` |
| `backtest_halts` | `Literal['record', 'enforce']` | `'record'` |

`ValidationConfig`

| Field | Type | Default |
| --- | --- | --- |
| `n_windows` | `int` | `6` |
| `walk_forward_mode` | `Literal['rolling', 'anchored']` | `'rolling'` |
| `n_trials` | `int \| None` | `None` |
| `dsr_fail` | `float` | `0.9` |
| `dsr_caution` | `float` | `0.95` |
| `oos_is_ratio_fail` | `float` | `0.3` |
| `oos_is_ratio_caution` | `float` | `0.5` |
| `min_trades` | `int` | `30` |
| `sensitivity_drop` | `float` | `0.5` |
| `sensitivity_step` | `float` | `0.2` |
| `mc_resamples` | `int` | `1000` |
| `bootstrap_resamples` | `int` | `1000` |
| `bootstrap_block` | `int` | `20` |
| `max_plausible_sharpe` | `float` | `5.0` |
| `max_plausible_hit_rate` | `float` | `0.9` |
| `memorisation_resamples` | `int` | `5` |
| `memorisation_retention` | `float` | `0.25` |
| `ruin_probability_caution` | `float` | `0.05` |
| `cost_stress_multiplier` | `float` | `2.0` |
| `lookahead_audit_bars` | `int` | `20` |
| `quick` | `bool` | `False` |

`LiveConfig`

| Field | Type | Default |
| --- | --- | --- |
| `state_dir` | `Path` | `Path('state')` |
| `order_timeout_s` | `int` | `60` |
| `poll_interval_s` | `float` | `2.0` |
| `drift_notify_fraction` | `float` | `0.01` |
| `daily_report_time` | `str` | `'08:00'` |
| `weekly_report_day` | `Literal['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']` | `'mon'` |
| `cycle_offset_s` | `int` | `5` |
| `heartbeat_path` | `Path \| None` | `None` |
| `dead_man_bars` | `int` | `3` |

`NotifyConfig`

| Field | Type | Default |
| --- | --- | --- |
| `kind` | `Literal['auto', 'telegram', 'console', 'null']` | `'auto'` |
| `rate_limit_minutes` | `int` | `15` |

`IntegrationsConfig`

| Field | Type | Default |
| --- | --- | --- |
| `llm` | `LLMConfig` | `LLMConfig()` |
| `news` | `NewsConfig` | `NewsConfig()` |

`LLMConfig`

| Field | Type | Default |
| --- | --- | --- |
| `enabled` | `bool` | `False` |
| `provider` | `Literal['auto', 'anthropic', 'openai']` | `'auto'` |
| `model` | `str \| None` | `None` |
| `monthly_token_budget` | `int` | `200000` |
| `max_output_tokens` | `int` | `800` |
| `effort` | `Literal['low', 'medium', 'high', 'xhigh', 'max']` | `'low'` |
| `price_table` | `dict[str, ModelPrice]` | `{}` |

`ModelPrice`

| Field | Type | Default |
| --- | --- | --- |
| `usd_per_million_input` | `float` | required |
| `usd_per_million_output` | `float` | required |

`NewsConfig`

| Field | Type | Default |
| --- | --- | --- |
| `enabled` | `bool` | `False` |
| `max_headlines` | `int` | `5` |

Fields added in plan 01 for later lanes (all optional, defaults chosen so nothing changes until
the owning lane uses them): `data.cross_check_source`, `data.cross_check_tolerance` (02a, I10);
`strategy.params_by_name` (04a, D04); `backtest.participation_basis` (02c, D19, decision B09);
`risk.rebalance_band` = 0.02 (02d, I9, decision B08) and `risk.backtest_halts` (02d);
`validation.cost_stress_multiplier`, `validation.lookahead_audit_bars`, `validation.quick` (03a,
I2, I3); `live.heartbeat_path`, `live.dead_man_bars` (03b, I6); `integrations.llm.price_table`
(03e; empty by default, kestrel ships no prices as facts).

### Strategy (`kestrel.strategies.base`)

Added by 02b (wave 2): `Strategy.schema_problems()`, `state_to_json` / `state_from_json`;
causality guard `kestrel.features.causality.assert_causal(fn, frame, *, cuts=None, n_cuts=...,
min_rows=..., perturb=..., rtol=..., atol=...)` and `find_lookahead(...)` returning `Mismatch` or
raising `CausalityError` (03a's lookahead audit builds on it). `FeatureBuilder(max_entries=...)`,
`clear()`, `stats`. Feature names must be canonical (`sma_20`, not `sma_20.0`).

```python
@dataclass(frozen=True)
class PositionView:
    symbol: str
    qty: float
    avg_cost: float
    market_value: float

@dataclass(frozen=True)
class Fill:
    ts: datetime
    symbol: str
    side: str
    qty: float
    price: float
    fee: float
    reason: str

@dataclass(frozen=True)
class BarContext:
    ts: datetime
    features: Mapping[str, pd.DataFrame]          # each frame ends at ts
    positions: Mapping[str, PositionView]
    cash: float
    equity: float
    regimes: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    bar_index: int = 0
    def last(self, symbol: str) -> pd.Series: ...
    def weight(self, symbol: str) -> float: ...

class StrategyParams(BaseModel):                  # extra="forbid", frozen=True

class Strategy:
    name: ClassVar[str] = "base"
    Params: ClassVar[type[StrategyParams]] = StrategyParams
    description: ClassVar[str] = ""
    cross_sectional: ClassVar[tuple[str, ...]] = ()
    def __init__(self, params: StrategyParams, *, timeframe: str = "1d", universe: str = "") -> None: ...
    @property
    def requires(self) -> list[str]: ...
    def warmup_bars(self) -> int: ...
    def on_bar(self, ctx: BarContext) -> dict[str, float]: ...
    def on_fill(self, fill: Fill) -> None: ...
    def state(self) -> dict[str, Any]: ...
    def load_state(self, s: dict[str, Any]) -> None: ...
    @classmethod
    def schema(cls) -> dict[str, Any]: ...

STRATEGIES: dict[str, type[Strategy]]
def register_strategy(cls: type[Strategy]) -> type[Strategy]: ...
def build_strategy(name: str, params: Mapping[str, Any] | None = None, *,
                   timeframe: str = "1d", universe: str = "") -> Strategy: ...
def validate_targets(targets: Mapping[str, float], universe: tuple[str, ...] | list[str]) -> dict[str, float]: ...
```

A strategy turns features into target weights in `[0, 1]` per symbol and never touches orders,
balances or the clock; the same code runs in backtest and paper.

### Backtest result (`kestrel.backtest.engine`)

```python
@dataclass
class BacktestResult:
    run_id: str
    strategy: str
    params: dict[str, Any]
    equity_curve: pd.DataFrame
    trades: pd.DataFrame
    metrics: dict[str, Any]
    config: dict[str, Any]
    events: list[dict[str, Any]] = field(default_factory=list)
    regimes: pd.DataFrame | None = None
    features: dict[str, pd.DataFrame] = field(default_factory=dict)
    @property
    def returns(self) -> pd.Series: ...

class Backtester:
    def __init__(self, cfg: RunConfig, strategy: Strategy, frames: dict[str, pd.DataFrame], *,
                 meta: dict[str, MarketMeta] | None = None, risk: RiskEngine | None = None,
                 enforce_halts: bool = False, run_id: str = "backtest") -> None: ...
    def run(self) -> BacktestResult: ...
```

Everything a backtest produces, enough to render a report or feed validation. 02c adds the
windowed `run(start, end)` and `save`/`load` additively.

Added by 02c (additive; wave 2):
- `BacktestResult.round_trips` (FIFO-matched trades: entry/exit time, qty, net `pnl`, `bars_held`),
  `banners` (diagnostic notices such as `fill_at: this_close`), `to_json()`, `save(dir)`,
  `load(dir)` (writes `equity.parquet`, `trades.parquet`, `events.jsonl`, `result.json`).
- `Backtester(..., strict=True)`, `run(start=None, end=None)` reusing built features,
  `prepare()`, `bars_required()`; `load_market_meta(path)`; `AccountingError`.
- `profit_factor` is `None` (not `inf`) when there are no losing round trips; `n_round_trips` is
  the FIFO count; hit rate, average win/loss and profit factor are per round trip.

### Risk engine (`kestrel.risk`, 02d)

```python
@dataclass(frozen=True)
class Breach(str):          # also a str of its reason; always truthy
    kind: Literal["daily_loss", "drawdown", "adapter_errors", "manual"]
    reason: str
    ts: datetime
    until_next_day: bool

class RiskEngine:
    def __init__(self, cfg: RiskConfig, *, initial_equity: float, session_tz: str | None = None) -> None: ...
    def on_equity(self, ts: datetime, equity: float) -> Breach | None: ...
    def on_adapter_error(self, ts: datetime) -> Breach | None: ...
    def targets_to_orders(self, targets, *, equity, positions, prices, meta, vols=None,
                          reason="signal") -> tuple[list[OrderIntent], LimitReport]: ...
    def flatten_orders(self, positions, prices) -> list[OrderIntent]: ...
    def state(self) -> dict[str, Any]: ...
    def load_state(self, s: dict[str, Any]) -> None: ...
```

Pipeline order (pure functions): clamp negatives → size (`fixed_fraction` | `vol_target`) → cap
per symbol → scale gross → no-trade band (`risk.rebalance_band`, 0.02) → delta orders → lot
rounding → minimum notional → `max_orders_per_bar`. `LimitReport.rows` / `explain()` give, per
symbol, raw target, sized weight, final weight and the rule that changed it. A resume re-arms
limits that are still breached.

### Market adapter (`kestrel.execution.protocol`)

Added by 02e (wave 2): safety helpers `assert_ccxt_sandbox`, `assert_alpaca_client`,
`venue_client_order_id`, `client_order_id_matches` (`kestrel.execution.safety`);
`kestrel.execution.money.to_decimal` / `to_float` (the only float/Decimal crossing);
`kestrel.execution.factory.build_adapter(cfg, secrets, clock, *, frames=None, price_feed=None)` and `BarPriceFeed`.
The CCXT sandbox allowlist is `binance` and `bybit` only (OKX dropped, decision B04): a
hard-coded per-exchange list of testnet hosts, re-checked after `load_markets` and before every
request. Alpaca's base URL must equal `https://paper-api.alpaca.markets` exactly.

```python
OrderStatus = Literal["new", "open", "filled", "partially_filled", "cancelled", "rejected", "expired"]

@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: Decimal
    ask: Decimal
    ts: datetime

@dataclass(frozen=True)
class Position:
    symbol: str
    qty: Decimal
    avg_cost: Decimal
    market_value: Decimal

@dataclass(frozen=True)
class Balance:
    cash: Decimal
    equity: Decimal
    currency: str = "USD"

@dataclass(frozen=True)
class OrderRequest:
    symbol: str
    side: Side
    qty: Decimal
    client_order_id: str
    order_type: Literal["market", "limit"] = "market"
    limit_price: Decimal | None = None
    time_in_force: Literal["day", "gtc", "ioc"] = "day"

@dataclass(frozen=True)
class Order:
    order_id: str
    client_order_id: str
    symbol: str
    side: Side
    qty: Decimal
    filled_qty: Decimal
    avg_fill_price: Decimal | None
    status: OrderStatus
    submitted_at: datetime
    updated_at: datetime
    fee: Decimal = Decimal(0)
    @property
    def terminal(self) -> bool: ...

class MarketAdapter(Protocol):
    market: Literal["crypto", "equities"]
    name: str
    def is_open(self, ts: datetime) -> bool: ...
    def next_open(self, ts: datetime) -> datetime: ...
    def get_bars(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame: ...
    def get_quote(self, symbol: str) -> Quote: ...
    def get_positions(self) -> list[Position]: ...
    def get_balance(self) -> Balance: ...
    def place_order(self, req: OrderRequest) -> Order: ...      # repeated client_order_id returns the existing order
    def cancel_order(self, order_id: str) -> None: ...
    def get_order(self, order_id: str) -> Order: ...
    def get_open_orders(self) -> list[Order]: ...
    def market_meta(self, symbol: str) -> MarketMeta: ...
```

Everything the live loop needs from a broker; money and quantities are `Decimal` at this
boundary. Real adapters refuse any non-paper endpoint before the SDK client exists
(`kestrel.execution.safety`: `ALPACA_PAPER_URL`, `KNOWN_LIVE_URLS`, `assert_paper_endpoint`,
`assert_sandbox_exchange`, `client_order_id`). There is no live mode and no configuration path to
one.

### Notifier and alert (`kestrel.notify.base`)

```python
AlertType = Literal["halt", "reconcile_drift", "adapter_error_streak", "stale_data",
                    "daily_report", "weekly_report", "budget_80pct", "info",
                    "dead_man", "parity_drift"]  # last two added by 02f (additive)
Severity = Literal["info", "warning", "critical"]

@dataclass(frozen=True)
class Alert:
    type: AlertType
    title: str
    body: str
    severity: Severity | None = None
    attachment: Path | None = None
    meta: dict[str, str] = field(default_factory=dict)
    @property
    def level(self) -> Severity: ...

class Notifier(Protocol):
    name: str
    def send(self, alert: Alert) -> bool: ...
```

One message for the owner's phone or console; `NullNotifier` and `ConsoleNotifier` are the
key-free implementations.

### Bar source (`kestrel.data.fetchers`)

```python
class BarSource(Protocol):
    name: str
    market: str
    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame: ...
```

Raw bars for one symbol with open time in `[start, end]` as a canonical frame (may be empty);
`DataService` adds caching and validation on top.

### State reader (`kestrel.notify.telegram`)

```python
class StateReader(Protocol):
    def status(self) -> dict[str, Any]: ...
    def equity_summary(self) -> dict[str, Any]: ...
    def positions(self) -> list[dict[str, Any]]: ...
    def recent_trades(self, n: int) -> list[dict[str, Any]]: ...
    def last_signals(self) -> dict[str, float]: ...
    def latest_report(self) -> Path | None: ...
```

What the Telegram handlers read, implemented structurally by `kestrel.live.state.StateStore`.
**Location note:** plan 01 named it `kestrel.live.state.StateReader`; it lives in
`kestrel.notify.telegram`, which keeps `notify/` from importing `live/`. That path is frozen.

### Usage store (`kestrel.integrations.llm`)

```python
class UsageStore(Protocol):
    def add_llm_usage(self, ts: datetime, provider: str, model: str,
                      input_tokens: int, output_tokens: int, purpose: str) -> None: ...
    def llm_tokens_since(self, since: datetime) -> int: ...
```

What the AI budget needs from the state store, implemented structurally by `StateStore`.

### Run ledger (`kestrel.ledger`)

```python
RunKind = Literal["backtest", "sweep", "validation", "paper"]

class RunLedger(Protocol):
    def record_run(self, kind: RunKind, strategy: str, params: Mapping[str, Any],
                   config_fingerprint: str, metrics: Mapping[str, Any], *,
                   data_fingerprint: str | None = None, verdict: str | None = None) -> str: ...
    def trials_for(self, strategy: str, data_fingerprint: str | None = None) -> int: ...
    def sharpe_variance(self, strategy: str) -> float | None: ...
    def provenance(self, config_fingerprint: str | None = None,
                   data_fingerprint: str | None = None) -> dict[str, Any]: ...
```

Records every backtest, sweep point and validation so the deflated Sharpe reads the real number of
distinct parameter sets tried (I1); `provenance()` feeds `run.json` (I7). 02g implements it in the
same module.

### Validation result (`kestrel.validation.schema`, schema version 2)

`ValidationResult` (a `TypedDict`) is the exact shape of `validation.json` and of
`ValidationReport.to_json()` from wave 3 on. 03a produces it; 03c renders it from
`_templates/examples/validation_example.json` while 03a is still building. Check a document with
`check_validation_result(obj) -> list[str]` (empty means it matches; unknown keys are errors).
Floats are finite or `null`. Timestamps are ISO 8601 UTC strings. `generated_at` is the only
wall-clock field and is excluded from payload hashes and determinism comparisons (D24).

```python
VALIDATION_SCHEMA_VERSION = 2
Verdict = Literal["pass", "caution", "fail"]
TrialsSource = Literal["cli", "sweep", "ledger", "default"]
CostStressFlag = Literal["ok", "caution", "fail"]
def check_validation_result(obj: object) -> list[str]: ...
```

| Field | Type | Example |
| --- | --- | --- |
| `schema_version` | int | `2` |
| `run_id` | string | `"sma_cross-crypto-20220101-20251231-8810596f"` |
| `strategy` | string | `"sma_cross"` |
| `market` | "crypto" \| "equities" | `"crypto"` |
| `config_fingerprint` | string | `"8810596f19f24026b5e5dc694ebbce37a8f01beac2675bc4859c6184...` |
| `params` | object of any | `{"fast": 10, "slow": 30}` |
| `quick` | bool | `false` |
| `verdict` | "pass" \| "caution" \| "fail" | `"fail"` |
| `reasons` | list[string] | `["fail: deflated Sharpe probability 0.71 is below the 0.9...` |
| `checks.sharpe` | number \| null | `0.28209` |
| `checks.n_trades` | int | `431` |
| `checks.n_round_trips` | int | `212` |
| `checks.n_windows` | int | `6` |
| `checks.oos_is_ratio` | number \| null | `0.62` |
| `checks.fraction_positive_oos` | number \| null | `0.666667` |
| `checks.dsr` | number \| null | `0.71365` |
| `checks.n_trials` | int | `9` |
| `checks.trials_source` | "cli" \| "sweep" \| "ledger" \| "default" | `"ledger"` |
| `checks.sharp_peak` | bool | `true` |
| `checks.probability_of_ruin` | number \| null | `0.031` |
| `checks.bootstrap_ci_low` | number \| null | `-0.68433` |
| `checks.bootstrap_n_obs` | int | `1460` |
| `checks.implausible` | bool | `false` |
| `checks.implausible_reason` | string | `""` |
| `checks.memorisation` | bool | `false` |
| `checks.memorisation_reason` | string | `""` |
| `checks.cost_stress_flag` | "ok" \| "caution" \| "fail" | `"caution"` |
| `checks.lookahead_passed` | bool | `true` |
| `walk_forward.mode` | "rolling" \| "anchored" | `"rolling"` |
| `walk_forward.windows` | list[`WalkForwardWindow`] | 6 items |
| `walk_forward.windows[].is_start` | string | `"2022-01-01T00:00:00+00:00"` |
| `walk_forward.windows[].is_end` | string | `"2022-07-27T00:00:00+00:00"` |
| `walk_forward.windows[].oos_start` | string | `"2022-07-28T00:00:00+00:00"` |
| `walk_forward.windows[].oos_end` | string | `"2023-02-20T00:00:00+00:00"` |
| `walk_forward.windows[].is_sharpe` | number \| null | `-1.182412` |
| `walk_forward.windows[].oos_sharpe` | number \| null | `0.273062` |
| `walk_forward.windows[].oos_return` | number \| null | `0.031204` |
| `walk_forward.windows[].params` | object of any | `{"fast": 10, "slow": 30}` |
| `walk_forward.is_sharpe_mean` | number \| null | `0.761` |
| `walk_forward.oos_sharpe_mean` | number \| null | `0.472` |
| `walk_forward.oos_is_ratio` | number \| null | `0.62` |
| `walk_forward.fraction_positive_oos` | number \| null | `0.666667` |
| `walk_forward.fraction_positive` | number \| null | `0.666667` |
| `sensitivity.centre` | number \| null | `0.28209` |
| `sensitivity.min_neighbour` | number \| null | `0.029984` |
| `sensitivity.sharp_peak` | bool | `true` |
| `sensitivity.axes` | list[string] | `["fast", "slow"]` |
| `sensitivity.points` | list[`SensitivityPoint`] | 9 items |
| `sensitivity.points[].params` | object of any | `{"fast": 8, "slow": 24}` |
| `sensitivity.points[].sharpe` | number \| null | `0.072211` |
| `monte_carlo.n_trades` | int | `212` |
| `monte_carlo.p05_max_drawdown` | number \| null | `-0.294413` |
| `monte_carlo.median_max_drawdown` | number \| null | `-0.186123` |
| `monte_carlo.probability_of_ruin` | number \| null | `0.031` |
| `bootstrap.sharpe` | number \| null | `0.28209` |
| `bootstrap.ci_low` | number \| null | `-0.68433` |
| `bootstrap.ci_high` | number \| null | `1.312036` |
| `bootstrap.n_obs` | int | `1460` |
| `deflated_sharpe.dsr` | number \| null | `0.71365` |
| `deflated_sharpe.psr_vs_zero` | number \| null | `0.84112` |
| `deflated_sharpe.sr_star` | number \| null | `0.01893` |
| `deflated_sharpe.n_trials` | int | `9` |
| `memorisation.flagged` | bool | `false` |
| `memorisation.original_sharpe` | number \| null | `0.28209` |
| `memorisation.resampled_sharpes` | list[number \| null] | `[0.658892, -0.041343, 0.126309, -0.403599, 0.305932]` |
| `memorisation.retained` | number \| null | `0.447766` |
| `memorisation.reason` | string | `""` |
| `trials.n_trials` | int | `9` |
| `trials.source` | "cli" \| "sweep" \| "ledger" \| "default" | `"ledger"` |
| `trials.sharpe_variance` | number \| null | `0.0412` |
| `cost_stress.multiplier` | number | `2.0` |
| `cost_stress.sharpe_base` | number \| null | `0.28209` |
| `cost_stress.sharpe_stressed` | number \| null | `0.11402` |
| `cost_stress.flag` | "ok" \| "caution" \| "fail" | `"caution"` |
| `lookahead_audit.n_bars_checked` | int | `20` |
| `lookahead_audit.passed` | bool | `true` |
| `lookahead_audit.first_mismatch_ts` | string \| null | `null` |
| `generated_at` | string | `"2026-12-10T00:00:00+00:00"` |

Rules the fields carry (03a implements, 03c displays):

- `trials.source`: where `n_trials` came from, in priority order: the CLI flag, the sweep grid
  size, the trial ledger, the default of 1. `sharpe_variance` is the ledger's value with at least
  5 trials, else `null`.
- `cost_stress.flag`: `caution` when the stressed Sharpe is below half the base, `fail` when a
  positive base turns negative, else `ok`.
- `lookahead_audit`: targets re-computed on frames truncated at `n_bars_checked` sampled bars must
  equal the full run's; `first_mismatch_ts` is the first difference, `null` when it passes.
- `walk_forward.fraction_positive_oos`: fraction of windows whose out-of-sample **return** is
  positive (spec section 10). `fraction_positive` is the schema 1 Sharpe-sign figure, kept for old
  readers; renderers use `fraction_positive_oos`.
- `sensitivity.points[].sharpe` is `null` for an invalid parameter combination (skipped, not
  failed).

### Cross-lane call signatures inside wave 3

Fixed here so parallel lanes can call each other blind. The owning lane implements them; the
signatures are frozen.

```python
# 03c, kestrel.reporting.html. `store` is any object with the state store's read methods
# (equity_frame, trades_since, positions, ...); reporting/ never imports live/.
def render_live_report(store: Any, run_id: str, out_path: Path,
                       display_tz: str = "Asia/Bangkok") -> Path: ...

# 03a, kestrel.validation (re-exported from the package). Newest report in reports_dir for this
# strategy and market whose config_fingerprint matches; None when there is none.
def latest_verdict(strategy: str, market: str, reports_dir: Path,
                   config_fingerprint: str) -> ValidationReport | None: ...

# 03a, kestrel.validation.purged_cv (unchanged from the skeleton; used by 03d).
def purged_kfold(n_samples: int, n_splits: int, *, label_horizon: int,
                 embargo: int | None = None) -> list[tuple[np.ndarray, np.ndarray]]: ...

# 03b, kestrel.live.runner. SimClock + MockAdapter fed from `frames`, a temporary state store,
# ConsoleNotifier. Returns a summary with at least: cycles, statuses (status -> count), fills,
# halts, drift_events, final_equity, positions_match (bool). 04a's `kestrel run --rehearse 7d`
# calls it.
class LiveRunner:
    @classmethod
    def rehearse(cls, cfg: RunConfig, *, start: datetime, duration: timedelta,
                 frames: dict[str, pd.DataFrame], scenario: Path | None = None) -> dict[str, Any]: ...
```

### Shared helpers in the foundation

- `errors.raise_if_region_blocked(exc, provider)`: see Errors above (02a and 02e).
- The `market_meta.json` format: see above (02a writes, 02c reads).
- `RunConfig.fingerprint()`, `template_dir()`, `install_templates()`: see Run config above.
