# kestrel tests

The suite proves that the backtester does not lie and the live loop does not lose state
(`docs/SPEC.md` section 17). It never touches the network, never sees a real key, and passes in
any order and in parallel. `tests/conftest.py` enforces all of that for every test; this page says
what it gives you and the rules that go with it.

## Running

The `uv run` commands are the same in PowerShell and bash.

| What | Command |
| --- | --- |
| What CI runs (must pass) | `uv run pytest -m "unit or integration" -n auto` |
| With coverage, as CI will | `uv run pytest -m "unit or integration" --cov --cov-report=term-missing -n auto` |
| Fast loop | `uv run pytest -m unit` |
| Skip the long ones | `uv run pytest -m "not slow"` |
| One area, with its coverage | `uv run pytest tests/unit/risk tests/integration/risk --cov=src/kestrel/risk --cov-report=term-missing` |
| Fixed order (debugging) | `uv run pytest tests/unit/risk -p no:randomly` |
| Replay a random order | `uv run pytest --randomly-seed=<seed from the header line "Using --randomly-seed=">` |
| Benchmarks | `uv run pytest -m benchmark --benchmark-only` |

Contract tests hit real paper endpoints with the owner's keys. They run only on the owner's
machine, never in CI and never by an agent:

```bash
KESTREL_INTEGRATION=1 uv run pytest -m contract
```

```powershell
$env:KESTREL_INTEGRATION = "1"; uv run pytest -m contract; Remove-Item Env:KESTREL_INTEGRATION
```

## Tiers and folders

Each test has exactly one tier marker. You rarely write one: the folder gives it.

| Tier | Where | Budget (whole set, CI) | Selected by |
| --- | --- | --- | --- |
| `unit` | default outside `tests/integration/` | under 10 s | `-m unit`, CI |
| `integration` | default in `tests/integration/` | under 2 min | `-m integration`, CI |
| `contract` | mark it; skipped unless `KESTREL_INTEGRATION=1` | owner only | `-m contract` |
| `benchmark` | mark it; uses the `benchmark` fixture | spec target 60 s | `-m benchmark --benchmark-only` |

- `slow` is not a tier: it labels a long `integration`, `contract` or `benchmark` test so a local
  run can deselect it. A `slow` test in the unit tier stops the run (exit code 4), as does a test
  with two tier markers.
- Lane folders are `tests/unit/<area>/` and `tests/integration/<area>/`. Every folder that holds
  tests needs an `__init__.py`; without it two test files with the same name in different folders
  clash at import (`scripts/checks/05.py` checks this).
- `pytest --strict-markers --strict-config` is on: an unknown marker or ini key is an error.

## What every test gets without asking

**Socket guard.** Any Internet connection, datagram or host-name lookup from Python code raises
`SocketBlockedError` and fails the test, even when the code under test catches the error, and
even from a background thread. Loopback is blocked too (a local proxy forwards anywhere).
`AF_UNIX` sockets and `socket.socketpair()` (asyncio's self-pipe on Windows) are allowed. Clients
written in C (`curl_cffi`, used by yfinance) bypass Python sockets: for them the proxy variables
point at `http://127.0.0.1:9`, where nothing answers. Always inject a fake provider (`respx` for
`httpx`, a stub object for `ccxt`, `alpaca` and `yfinance`, the recording transport for
Telegram). To assert that code *would* reach out and was stopped:

```python
def test_doctor_online_probe_is_blocked(network_guard):
    with network_guard.expect_blocked() as seen:
        ...  # code that tries the network; the attempts here do not fail the test
    assert seen[0].call == "getaddrinfo"
```

**Scrubbed environment.** Removed before each test: every `KESTREL_*`, `APCA_*`, `ALPACA_*`,
`ANTHROPIC_*`, `OPENAI_*`, `TELEGRAM_*`, `NEWSAPI_*` variable and every name containing `API_KEY`,
`TOKEN`, `SECRET`, `PASSWORD`, `ACCESS_KEY` or `CREDENTIAL`. Set what a test needs with
`monkeypatch.setenv`. Fake values are assembled at run time (`"-".join(["not", "a", "key"])`),
never written as a literal, so the secrets scan stays quiet. The whole environment is put back
after the test.

**Its own working folder.** Each test starts in a new empty temporary folder, so `reports/`,
`logs/`, `state/`, `data/cache/` and `.env` (which `Secrets.load()` reads) never touch the
repository or another test. Reach committed files through `tests.helpers` (`REPO_ROOT`,
`FIXTURES_DIR`, `SCENARIOS_DIR`), never through a relative path. Use `tmp_path` for files you want
to name.

**A clean process afterwards** (`tests/helpers/isolation.py`): root logging handlers and levels,
structlog's configuration and bound context (`bind_run`, `bind_cycle`), the `STRATEGIES` and
`FEATURES` registries (a test's own registration is removed; prefer the `registry=` argument of
`kestrel.features.registry.register`), and the `SIGINT`/`SIGTERM` handlers are put back.

**Warnings that fail.** `NaiveDatetimeWarning`, every `FutureWarning` (pandas' included) and
`pandas.errors.Pandas4Warning`. Expect one with `pytest.warns`.

**Hypothesis profile `kestrel`.** No deadline (shared CI runners), no example database on disk,
the reproduction blob printed on failure. Set `max_examples` per test (`@settings(max_examples=500)`
for the risk property test).

## Fixtures (`tests/conftest.py`)

| Fixture | Gives |
| --- | --- |
| `make_synthetic_ohlcv` | `make_synthetic_ohlcv(seed=7, drift=0.1, vol=0.4, n=250, **kw)`: a seeded random walk, a canonical frame (UTC `ts` index of bar open times, OHLCV and meta columns); `kw`: `start` (aware datetime, date or ISO string, as `to_utc` takes), `timeframe`, `symbol`, `market`, `start_price`, `regime_length`, `volume` |
| `make_synthetic_frames` | `make_synthetic_frames(symbols=SYN1..SYN5/USDT, *, seed=7, n=250, ...)`: one frame per symbol, seeds `seed`, `seed + 1`, ... |
| `load_fixture_frames` | `load_fixture_frames(market="crypto", symbols=None, *, start=None, end=None)`: the committed daily fixtures (5 crypto pairs every UTC day, 10 stocks on NYSE sessions, 2024-01-01 to 2025-12-31), a fresh copy each call |
| `fixture_market_meta` | `{symbol: MarketMeta}` from `tests/fixtures/market_meta.json` |
| `sim_clock` | a fresh `SimClock` at `SIM_START` (2024-03-01 00:00 UTC) |
| `make_mock_adapter` | `make_mock_adapter(scenario=None, *, market="crypto", frames=None, clock=None, initial_cash=100_000.0, meta=None, **scenario_fields)`: a `MockAdapter` priced from the fixtures (or `frames`) by `BarPriceFeed`, on its own `SimClock` (`adapter.clock`) |
| `make_run_config` | `make_run_config(preset="synthetic", **overrides)`: a validated `RunConfig` (presets below) |
| `kestrel_project` | a folder made by `kestrel init` (configs, universes, `.env` with names only, `data/`, `state/`, `reports/doctor.json`, `logs/`); the working folder is changed into it |
| `network_guard` | the socket guard, for `expect_blocked()` |

## Helpers (`from tests.helpers import ...`)

- Paths: `REPO_ROOT`, `TESTS_DIR`, `UNIT_DIR`, `INTEGRATION_DIR`, `FIXTURES_DIR`, `SCENARIOS_DIR`,
  `OVERFIT_STRATEGY_FILE` (the strategy validation must fail), `universes_dir()`.
- Bars: `synthetic_ohlcv`, `synthetic_frames`, `load_fixture_frames`, `fixture_market_meta` (the
  functions behind the fixtures); `ohlcv_frame(rows, *, start="2024-01-01", timeframe="1d",
  symbol="TEST/USDT", market="crypto", index=None)` builds a frame from hand-written
  `(open, high, low, close, volume)` rows for worked examples and validates nothing, so a test can
  build a bad frame on purpose; `to_utc(value)` (a bare ISO date is midnight UTC; a naive time of
  day is a `ConfigError`). `synthetic_frames` is not the bars of `data.source: synthetic`, which
  seeds each symbol from its name (`kestrel.data.synthetic.anchored_synthetic_ohlcv`).
- Time and broker: `SIM_START`, `make_sim_clock(start)`, `scenario_names()`,
  `scenario_path(name)`, `load_scenario(name_or_path_or_scenario, **fields)` (a deep copy, fields
  validated again), `make_mock_adapter(...)`.
- Config: `PRESETS`, `make_run_config`, `run_config_dict` (the raw mapping), `write_run_config(path,
  preset, **overrides)` (YAML for a CLI test), `deep_merge`.
- CLI: `run_cli(*args, input=None, catch_exceptions=True)` runs `kestrel <args>` in-process and
  undoes its logging setup afterwards (a command removes every root handler, `caplog`'s
  included); `init_project(path)`.
- Guards: `SocketGuard`, `SocketBlockedError`, `BlockedAttempt`, `is_secret_name`,
  `PROXY_BACKSTOP`, `isolated_logging()`.

### `RunConfig` presets

Dict overrides merge key by key; anything else replaces:
`make_run_config("fixtures_equities", risk={"max_daily_loss": 0.05})`. A preset names its strategy
(`sma_cross`) without parameters, so `strategy={"name": "boll_revert"}` runs `boll_revert` with its
own defaults. `universe_dir` is the packaged universes folder; relative paths such as
`data/cache` resolve inside the test's working folder.

| Preset | Market | Universe | Data | Window |
| --- | --- | --- | --- | --- |
| `synthetic` | crypto | `synthetic_5` | `synthetic` (generated, no files) | 2022-01-01 to 2022-12-31 |
| `fixtures_crypto` | crypto | `fixtures_crypto_5` | `fixtures` (`tests/fixtures/`) | 2024-01-01 to 2025-12-31 |
| `fixtures_equities` | equities | `fixtures_equities_10` | `fixtures` (`tests/fixtures/`) | 2024-01-01 to 2025-12-31 |

### `MockAdapter` scenarios (`tests/fixtures/scenarios/`)

One `Scenario` mapping per file (`kestrel.execution.mock_adapter.Scenario`). Load by name and
change any field for one test: `make_mock_adapter("reject_symbol", reject_symbols=["SOL/USDT"])`.

| File | Behaviour |
| --- | --- |
| `default` | everything fills in full at the feed price; fresh quotes; the adapter's default fee |
| `reject_symbol` | orders for `ETH/USDT` are `rejected` |
| `reject_every_2nd` | every 2nd order of the run is `rejected` |
| `partial_fill` | every order fills half and ends `partially_filled` |
| `timeout_then_fill` | orders for `BTC/USDT` stay `open` until `adapter.settle_open()` fills them |
| `latency` | every order stays `open` for 30 simulated seconds, then fills at that moment's price |
| `stale_quote` | quotes are stamped 600 s before `clock.now()` |
| `place_order_fails_once` | the next `place_order` raises `AdapterError`; the retry succeeds |

A new scenario is a new YAML file with a comment saying what it scripts; the unit smoke test
loads every file.

## Rules (`docs/BRIEF.md`, `docs/orchestration/wave5_lane_notes.md`)

- Assert what the spec says, not what the code happens to do. When a test fails, fix the code:
  the smallest fix, in a separate commit whose subject starts `fix(src):` and names the test.
- Never skip, xfail, delete or weaken a test, lower a threshold, or exclude logic from coverage to
  get green. An `xfail` (marker or call) fails the test.
- A defect's test is named `test_dNN_<short_description>` and listed in the lane's handoff note
  as `DNN -> tests/...::test_name`.
- A coverage exclusion is `# pragma: no cover - <reason>` on the excluded line; a pragma without
  a reason fails `scripts/checks/05.py`. The other excluded lines are `if TYPE_CHECKING:` and the
  bare `...` bodies of `Protocol` methods.
- Deterministic: seeded data, `SimClock` instead of the wall clock, no `sleep`, no order
  dependence. Keep unit tests to a few hundred bars.
