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

Also useful: `uv run python scripts/rehearse_check.py` (7-day paper rehearsal, about 20 s),
`uv run python scripts/sync_templates.py` (after editing a packaged template),
`uv run pre-commit install` (runs the enforced checks on every commit; the same line in both
shells), `uv run python scripts/smoke.py --only <step>` (one smoke step), and `uv lock` after
any change to a dependency bound in `pyproject.toml` (commit `uv.lock` with it).

Local Python is 3.12 (`.python-version`); CI also runs 3.11. Line length is 100 and is not raised:
wrap instead. Ruff reads Python files only; Markdown is never reformatted.

## Staged gates

A gate that has been switched on is never switched off.

### CI (`.github/workflows/ci.yml`)

Runs on pull requests into `develop` and `main` and on manual dispatch. One run per ref; a new
push cancels the run in progress. Read-only permissions; no job publishes, tags, releases or
pushes anything (brief). Matrix (`test` job): `ubuntu-latest` and `windows-latest` x Python 3.11
and 3.12, every step in the locked all-extras environment. The other jobs are listed under the
table.

| Gate | Command | On from |
| --- | --- | --- |
| Locked install | `uv sync --all-extras --frozen` | plan 01 |
| Secrets scan | `git ls-files -z \| xargs -0 uv run detect-secrets-hook --baseline .secrets.baseline` | plan 01 |
| Formatting | `uv run ruff format --check .` | plan 01 |
| Lint | `uv run ruff check .` | plan 01 (tree clean at switch-on) |
| Types | `uv run mypy --strict` | plan 01 (clean on 3.11, 3.12, linux and win32) |
| Import boundaries | `uv run lint-imports` | plan 01 |
| Import check | import every module, `kestrel --help` | plan 01 |
| Smoke gate | `uv run python scripts/smoke.py` (every step required, wheel included) | plan 01 |
| `xs_rank` builds on every leg | `build_strategy('xs_rank')` (LightGBM imports, B05) | plan 04b |
| Core without extras (`core` job, both OSes, 3.12) | `uv sync --frozen`, no extra installed, import check, smoke gate | plan 04b |
| Wheel via pipx (`wheel` job, both OSes, 3.12) | `uv build --wheel`, `pipx install` it (dependencies from the wheel's metadata), `kestrel init` and the quickstart backtest in an empty folder | plan 04b |
| Lock file current (`deps` job) | `uv lock --check` | plan 04b |
| Docker build (`docker` job, Ubuntu) | `docker build --check`, `docker build`; uid 1000, health check, no `.env` or state in the image; `kestrel doctor --offline` and `kestrel run --rehearse 1d` with `--network none`; `xs_rank` in the image; health check script; `docker compose config` | plan 04b |
| Deploy files (`deploy`, `deploy-windows` jobs) | `systemd-analyze verify` with nothing reported; both `.ps1` files parse (Windows PowerShell 5.1) with no PSScriptAnalyzer error | plan 04b |
| Tests and coverage | `pytest -m "unit or integration" --cov --cov-fail-under=85 -n auto` | plan 05 (present, `continue-on-error` until then) |
| 100% coverage on `backtest/`, `risk/`, `validation/` | `coverage report --include=... --fail-under=100` | plan 05 (present, `continue-on-error` until then) |
| Benchmark | `pytest -m benchmark --benchmark-only` (Ubuntu) | plan 05 (present, `continue-on-error`) |
| Vulnerability audit (`deps` job) | `uv audit --frozen` | never blocking: information only (advisories change daily) |
| Task Scheduler XML registers (`deploy-windows`) | `Register-ScheduledTask -Xml` on the runner | never blocking: information only (runner policy) |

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
| `backtest-all-strategies`: `--strategy` for `sma_cross`, `boll_revert`, `xs_rank` (`--no-validate`, one run each, reused by later steps); without the `[ml]` extra `xs_rank` must exit 1 naming `kestrel[ml]` | required | 04a (D04), flipped by 04b |
| `validate`: `kestrel validate --quick` writes a `validation.json` matching schema version 2 | required | 03a |
| `report-under-5mb`: `report.html` under 5 000 000 bytes | required | 03c (D01) |
| `rehearse-cli-3d`: `kestrel run --rehearse 3d --config configs/paper_crypto.yaml --json`, cycles ran and broker, runner and store match | required | 04a (I5), flipped by 04b |
| `safety-adapters`: Alpaca and CCXT adapters refuse every known live URL at construction | required | 02e |
| `integrations-absent`: no keys means no AI or news integration (even when enabled) and no `id="narrative"` or `id="headlines"` section in the report | required | 04b (03e) |
| `wheel-install`: wheel built, installed in a fresh venv offline, `init` and quickstart backtest | required | 04b |

Budget: every step is required from plan 04b; the whole gate takes about 60 s and must stay under
90 s. The same command runs on both OSes and in CI's core job (no extras).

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

Helpers added by 02b (additive), in `kestrel.strategies.base`:

```python
class Strategy:
    @classmethod
    def schema_problems(cls) -> list[str]: ...   # params without a description or a range
def state_to_json(strategy: Strategy) -> str: ...
def state_from_json(strategy: Strategy, text: str) -> None: ...
```

`xs_rank` surface added by 03d (additive, `kestrel.strategies.xs_rank`; needs the `[ml]` extra to
run, imports without it):

```python
class XsRank(Strategy):
    @classmethod
    def available(cls) -> bool: ...          # lightgbm importable; False on a core install
    extra: str                               # "ml"
    def bind_run(self, run_id: str) -> None: ...   # models under artifacts/models/<run_id>/
    run_id; run_dir; model_file              # where the current model lives
    def training_frame(self, ctx: BarContext) -> pd.DataFrame: ...
    def diagnostics(self, n_splits: int = 5) -> dict[str, Any]: ...   # purged-CV rank IC per fold
def ml_available() -> bool: ...
def usable_rows(n_rows: int, horizon: int) -> int: ...
def rank_ic(ts: np.ndarray, predicted: np.ndarray, realised: np.ndarray) -> list[float]: ...
BASE_FEATURES; CROSS_SECTIONAL; MIN_TRAIN_SAMPLES; MIN_SYMBOLS_PER_TS; ML_EXTRA; STATE_VERSION
```

Constructing `xs_rank` without the extra raises `ConfigError` naming `kestrel[ml]`; `strategies
list` shows it as "needs [ml]". The backtester and the live runner call `bind_run` duck-typed.

### Causality guard (`kestrel.features.causality`, 02b)

```python
def assert_causal(fn: Callable[[Any], Output], frame: FrameInput, *,
                  cuts: Sequence[int | datetime | pd.Timestamp] | None = None, n_cuts: int = 20,
                  min_rows: int = 1, perturb: bool = True, rtol: float = 1e-09,
                  atol: float = 1e-12) -> None: ...        # raises CausalityError (a KestrelError)
def find_lookahead(fn, frame, *, cuts=None, n_cuts=20, min_rows=1, perturb=True,
                   rtol=1e-09, atol=1e-12) -> Mismatch | None: ...   # same arguments
```

`fn` maps a frame (or a per-symbol dict of frames) to an output; truncating the input at each cut,
and perturbing the rows after it, must leave every earlier output unchanged. 03a's lookahead audit
(I3) is built on `find_lookahead`; wave 5 asserts `assert_causal(feature_fn(name), frame)` for
every feature family. Also exported from `kestrel.features`.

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

Added by 05d (wave 5):
- A sell below the minimum notional is dropped and its holding reported as dust. When dropping it
  would leave the gross above `max_gross_exposure`, the buys of that bar are scaled down pro rata
  so the gross limit still holds.
- `load_state` refuses a malformed state whole: any missing, mistyped or non-finite field, an
  unknown breach kind or a wrong `schema_version` raises `ValueError`, and the engine is left as
  it was (no partial load).
- A non-finite equity raises `kestrel.errors.DataError`: `initial_equity` in the constructor, and
  `equity` in `on_equity` and `record_equity` (the state is left untouched). In the live
  runner a NaN broker equity therefore stops the run at start.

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

Data conventions (02a, `kestrel.data`):

- Bars are indexed by open time in UTC. Crypto bars sit on the UTC grid of their timeframe; daily
  equities bars are stamped with the session date at 00:00 UTC. Anything else is a `DataError`.
- With `data.allow_gaps` the missing bars are forward-filled as flat zero-volume candles and a
  boolean `filled` column (`FILLED_COLUMN`) marks them; it is never cached, and `build_features`
  drops it (`strip_internal`), so strategies never see it.
- `DataService(..., purpose="research" | "live")` (also on `from_config`, `get_bars`,
  `get_universe_bars`): a `live` request refuses a research-only source (yfinance) with
  `ConfigError`. `DataService.fingerprint()` is stable across re-fetches of the same bars (prefer
  it to `manifest_fingerprint()`); `data_manifest()` feeds the report; `cross_check(...)` compares
  closes with a second source.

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

What the AI budget needs from the state store. Implemented structurally by
`kestrel.live.state.StateStore` (the loop's database) and by
`kestrel.integrations.llm.MemoryUsageStore` (in memory, for tests and one-off commands).
`UsageBreakdown` (`llm_usage_by_model_since`) is an optional extension `StateStore` also has.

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
distinct parameter sets tried (I1); `provenance()` feeds `run.json` (I7). Implemented by
`SqliteRunLedger(path=Path("state/ledger.db"), *, clock=None)` (`DEFAULT_LEDGER_PATH`), with
module functions `provenance(config_fingerprint=None, data_fingerprint=None) -> dict` and
`write_run_json(out_dir, provenance_doc) -> Path` (writes `run.json`).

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

The API that produces it (03a, additive, `kestrel.validation`): `run_validation(cfg, frames, *,
result=None, strategy_factory=None, n_trials=None, grid=None, ledger=None, quick=None, meta=None,
root=None, clock=None, data_fingerprint=None) -> ValidationReport`; `ValidationReport.to_json()`,
`payload()`, `payload_json()`, `payload_hash()` (excludes `generated_at`), `problems()`,
`from_dict(doc, *, source=...)` and `trials_text()`; `latest_verdict` (below) is re-exported.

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

Live entries added by 03b (additive, `kestrel.live`):

- `LiveRunner.rehearse(..., notifier=None, workdir=None, prefill_cache=True, parity=True)`; its
  summary also has `run_id`, `strategy`, `timeframe`, `start`, `end`, `orders`, `parity_drifts`,
  `missed_bars`, `positions`, `orders_match` and `problems`; `summary_line(summary)` prints it on
  one line.
- `LiveRunner.serve(*, secrets=None, telegram_transport=None, telegram_updates=None, until=None,
  max_cycles=None, lock_path=None) -> int` and `run_forever(*, secrets=None, ...)`: take the
  instance lock (`<state_dir>/kestrel.lock`), start the Telegram bot, the report jobs and the
  dead-man thread, stop cleanly on SIGTERM; `kestrel run` calls `run_forever(secrets=...)`.
- `StateStore.open(path)` (create), `open_existing(path)` and `open_readonly(path)` (a missing
  file is a `ConfigError`, never an empty database, D06); `try_halt(reason, since, *,
  kind="manual", until_next_day=False) -> bool`, `resume(confirmation) -> bool`,
  `export(dest, *, overwrite=False) -> Path` (consistent single-file SQLite backup, I8).
- `kestrel.live.kill_switch.request_halt(store, reason, now) -> bool` and
  `resume_halt(store, confirmation) -> bool`: what `kestrel halt` and `kestrel resume --reason`
  call.
- The heartbeat (`live.heartbeat_file`, rewritten after every cycle: `run_id`, `last_bar_ts`,
  `cycle_ts`, `status`, `cycles`, `pid`) is what `deploy/healthcheck.py` reads.

### Composition root (`kestrel.wiring`, 04a)

`kestrel/wiring.py` is the only construction code; `cli.py` parses and prints. Every builder takes
`(cfg: RunConfig, secrets: Secrets, clock: Clock, ...)`: `build_universe`, `build_data_service(...,
purpose="research", cache_only=False)`, `build_bar_source`, `build_strategy(..., params=None)`,
`build_risk`, `build_adapter(..., frames=None)`, `build_notifier`, `build_ledger`,
`build_store(..., mode="create" | "existing" | "readonly")`, `build_narrator`,
`build_news_source`, `build_live_report_renderer`, `build_runner`.

- `resolve_config(path, *, strategy=None, start=None, end=None, enforce_halts=False) ->
  RunConfig`: applies `with_strategy(strategy or name)` on every command, so the verdict, the run
  gate and the reports share one fingerprint (D04).
- `run_gate(cfg, *, override, config_hint="<config>") -> GateResult`: `kestrel run` refuses
  (exit 1) when no validation verdict exists for the exact fingerprint, when only quick verdicts
  exist, and when the latest verdict or the latest full one is `fail` unless
  `--i-understand-this-is-overfit` (then logged CRITICAL as `overfit_override`). The override
  never covers a missing or quick-only verdict. Stricter than spec and B07.
- Exit codes: 0 ok; `KestrelError.exit_code` (1 config, 2 data, 3 adapter, 4 risk halt); any other
  exception 1; Ctrl+C 130. One line on stderr (`--debug` adds the traceback).
- `--json`: stdout holds exactly one JSON document; on failure
  `{"ok": false, "error": "<exception class>", "message": "...", "exit_code": N}`. Logs go to
  stderr and `logs/kestrel-YYYY-MM-DD.jsonl` (D26).
- `explain` and `strategies describe` are registered only when `--config` names a config that
  enables `integrations.llm` and its key is set (spec 15); otherwise they are absent from the CLI
  and its help.

### Packaging and deployment (04b)

- **Wheel**: `uv build --wheel` gives `kestrel-<version>-py3-none-any.whl` with `py.typed`,
  `_templates/` (configs, universes, `env.example`, examples, strategy template) and
  `reporting/templates/` (report template and the vendored plotly.js bundle). Console script
  `kestrel`. Extras: `ml` (lightgbm, scikit-learn), `research` (yfinance), `ai` (anthropic).
- **Dependency bounds**: every lower bound is the lowest version `uv.lock` resolved (CI runs it);
  an upper bound only on a major release known to break kestrel (today `apscheduler<4`).
  `scripts/checks/04b.py` (`deps-floors`) enforces both.
- **Docker image** (`Dockerfile`): two stages on `python:3.12-slim`; the wheel plus the locked,
  hash-checked dependencies with `[ml]` and `[ai]` in `/opt/kestrel`; uid and gid 1000; working
  folder `/app` with the packaged configs and empty `state/`, `data/`, `logs/`, `reports/`,
  `artifacts/`; no `.env` inside. `ENTRYPOINT ["kestrel"]`, default
  `run --config configs/paper_crypto.yaml`; `KESTREL_CONFIG` names the config for the health
  check. `docker-compose.yml`: `restart: always`, `env_file: .env`, bind mounts for those five
  folders and `configs/` (read-only).
- **Health check** (`deploy/healthcheck.py`, the image's `HEALTHCHECK`): exit 0 while the next
  `live.dead_man_bars` bar closes on the market calendar after the last completed cycle (or after
  the live lock holder started), plus `cycle_offset_s` and `order_timeout_s`, have not all
  passed; exit 1 otherwise or with neither a heartbeat nor a live lock holder.
- **Supervision files** (`deploy/`): `systemd/kestrel.service` (Restart=always, hardened),
  `windows/install-nssm.ps1`, `windows/kestrel-task.xml`, `schedules/state-backup.cron` and
  `schedules/state-backup.ps1` (daily `kestrel state export`, 30 days kept). Each starts with
  a header naming how to install and remove it.

### Shared helpers in the foundation

- `errors.raise_if_region_blocked(exc, provider)`: see Errors above (02a and 02e).
- The `market_meta.json` format: see above (02a writes, 02c reads).
- `RunConfig.fingerprint()`, `template_dir()`, `install_templates()`: see Run config above.
