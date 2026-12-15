# 05-setup handoff · 2026-12-15

Summary line (goes to BUILD_LOG):
2026-12-15 · 05-setup test suite shared setup · `tests/conftest.py` (tiers by folder, socket guard that fails a test even when the error is swallowed, environment scrubber with a proxy backstop, one empty working folder per test, per-test reset of logging, structlog, registries and signal handlers, `xfail` fails, contract tests gated on `KESTREL_INTEGRATION=1`), `tests/helpers/` (synthetic and hand-written bars, committed fixtures, `SimClock`, `MockAdapter` with 8 YAML scenarios, `RunConfig` presets, in-process CLI and `kestrel init` project), `tests/README.md`; pytest and coverage config (strict markers and config, 3 warnings are errors, coverage exclusions only with a reason); a reason on every `# pragma: no cover` in `src/` (comment-only `fix(src):` commit); smoke tests per tier; `scripts/checks/05.py` 18 checks.

## Done

- **Markers and tiers** (`pyproject.toml` `[tool.pytest.ini_options]`, `tests/conftest.py`).
  `unit`, `integration`, `contract`, `benchmark` are tiers (exactly one per test); `slow` labels a
  long test. A test with no tier marker gets `integration` under `tests/integration/` and `unit`
  everywhere else. Two tiers, or `slow` on a unit test, stop the run with a usage error (exit 4)
  naming each test. `contract` is skipped unless `KESTREL_INTEGRATION=1` (read once at start,
  before any scrub). `benchmark` is outside `-m "unit or integration"`, so CI's test step never
  runs it; the benchmark job (`-m benchmark --benchmark-only`) does. `--strict-markers`,
  `--strict-config`, `xfail_strict = true`, `-p no:cacheprovider` (kept).
- **Socket guard** (`tests/helpers/guards.py`). Patches `socket.socket.connect`, `connect_ex`,
  `sendto` (Internet families) and `getaddrinfo`, `gethostbyname`, `gethostbyname_ex`,
  `gethostbyaddr`; raises `SocketBlockedError`, records the attempt, and a
  `pytest_runtest_makereport` wrapper fails the phase in which it happened, so a test fails even
  when the code under test swallowed the error, or made the attempt from a thread. Loopback is
  blocked too (this sandbox's own egress proxy listens on 127.0.0.1). Allowed: `AF_UNIX` and
  `socket.socketpair()` (asyncio's self-pipe is a loopback pair on Windows). A network attempt
  during collection is a usage error. `network_guard.expect_blocked()` lets a test assert an
  attempt. For clients in C (`curl_cffi` in yfinance) every proxy variable points at
  `http://127.0.0.1:9` and `NO_PROXY` is removed.
- **Environment scrubber.** Before each test: every `KESTREL_*`, `APCA_*`, `ALPACA_*`,
  `ANTHROPIC_*`, `OPENAI_*`, `TELEGRAM_*`, `NEWSAPI_*` variable and every name containing
  `API_KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `ACCESS_KEY`, `CREDENTIAL` is removed; the whole
  environment is restored afterwards.
- **One working folder per test**: a new empty folder under pytest's base temp, removed when the
  test leaves it empty. `.env` is never read from the repository and nothing is written into it
  (the `no-repo-writes` check runs the suite and compares `git status`).
- **Per-test reset** (`tests/helpers/isolation.py`): root handlers and levels, every logger's
  level, structlog configuration and bound context, `STRATEGIES` and `FEATURES` (a test's own
  registration is removed, a kestrel module's import-time one kept; the feature parse caches are
  invalidated), `SIGINT`/`SIGTERM` handlers. Found while building it: every `kestrel` command
  calls `configure_logging`, which removes all root handlers, pytest's `caplog` handler
  included, and leaves a stream bound to that moment's captured stderr plus a daily file under
  `logs/`. `run_cli` (and `isolated_logging()`) put the exact handler list back.
- **Fixtures** (README table): `make_synthetic_ohlcv`, `make_synthetic_frames`,
  `load_fixture_frames`, `fixture_market_meta`, `sim_clock`, `make_mock_adapter`,
  `make_run_config`, `kestrel_project`, `network_guard`. Helpers in `tests.helpers` (paths,
  `ohlcv_frame` for hand-written worked examples, `to_utc`, scenarios, `run_cli`,
  `init_project`, `write_run_config`, ...). Presets `synthetic` (2022, generated),
  `fixtures_crypto` and `fixtures_equities` (2024 to 2025, committed fixtures); each is proven to
  load its universe's bars through `build_data_service`.
- **Scenarios** (`tests/fixtures/scenarios/`): `default`, `reject_symbol`, `reject_every_2nd`,
  `partial_fill`, `timeout_then_fill`, `latency`, `stale_quote`, `place_order_fails_once`. Each
  has a header comment and a README row; `load_scenario(name, **fields)` returns a validated deep
  copy (the adapter consumes `fail_calls`).
- **Warnings that fail** (plan 05 quality gate 2): `NaiveDatetimeWarning`, `FutureWarning`,
  `pandas.errors.Pandas4Warning`. Checked first that the quickstart backtest (all three
  strategies, `xs_rank` with its quick validation), `validate --quick` and `run --rehearse 3d`
  emit none of them, so no lane starts red.
- **Hypothesis profile `kestrel`**: no deadline, no example database, `print_blob`.
- **Coverage config audited** (`[tool.coverage.*]`). `exclude_lines` keeps three entries, each
  with its reason in a comment: `pragma: no cover` (a reason required on the line), `if
  TYPE_CHECKING:`, and bare `...` bodies, tightened from `\.\.\.$` to `^\s*\.\.\.\s*$`. Removed
  `raise NotImplementedError` (no stated reason; see "Notes for the package lanes"). No
  `fail_under`: the gates are the orchestrator's after wave 5.
- **Pragma reasons** (commit `fix(src): one-line reason on every coverage pragma`, comment and
  whitespace only, every file AST-identical): `cli.py:1262`, `validation/schema.py:302`,
  `data/calendar.py:169, 231, 331`, `live/runner.py:1527`, `live/kill_switch.py:224`,
  `execution/bitkub_adapter.py:29, 33, 39, 43, 47, 51, 55, 59, 63, 67, 71`. Three statements
  (`schema.py:302`, `calendar.py:331`, `kill_switch.py:224`) had no room for a reason within 100
  columns, so the statement is wrapped and the pragma sits on its first line; coverage's parser
  was checked to still exclude each whole statement.
- **Smoke tests**: `tests/unit/test_suite_smoke.py` (33 tests: guards, scrubber, working folder,
  each fixture and helper, every scenario loads) and `tests/integration/test_suite_smoke.py` (two
  `slow` end-to-end probes that run pytest in a child process on tests that misbehave on purpose,
  `kestrel_project`, `run_cli`, a scenario on the clock, each preset: 8 tests; one `contract` and
  one `benchmark` smoke). `uv run pytest -m "unit or integration" -n auto`: 41 passed in about 4 s
  with a random order, on Python 3.12 and 3.11 (Linux); unit set 0.3 s serial, integration set
  4.4 s serial.

## Not done and why

Nothing parked. Windows is unproven locally (Linux only here); the guard's Windows path
(`socketpair` fallback) and the child-process probes run on CI's Windows legs.

## Defects closed (ids from the register)

None owned by this lane. The defect tests are the package lanes' (wave 5 notes table).

## Notes for the package lanes

- Two lines now count towards coverage that `raise NotImplementedError` used to hide:
  `strategies/base.py:141` (`Strategy.on_bar` of the base class raises; 05b) and
  `execution/bitkub_adapter.py:27` (`BitkubAdapter()` raises; 05f). Both are one-line tests.
- `live/kill_switch.py:224` keeps its pragma ("1 000 flatten orders for one symbol in one
  halt"); it is reachable with a store holding 1 000 terminal flatten orders, so 05g may test it
  and drop the pragma instead.
- `kestrel.cli` decides at import, from `sys.argv`, whether `explain` and `strategies describe`
  exist (`AI_COMMANDS`); under pytest they never do (05h).
- Call the CLI through `run_cli`, not a bare `CliRunner`, or `caplog` stops capturing for the
  rest of the test.

## Contract changes (additive made / breaking requested)

None.

## Dependency requests

None.

## Requests for other owners

None.

## Decisions

- Loopback is blocked like any other address: a local proxy forwards anywhere (this sandbox's
  does). `AF_UNIX` and `socketpair()` stay allowed (no network).
- Proxy variables point at `127.0.0.1:9` in every test, so a client the guard cannot see (C
  code) fails without leaving the machine; contract tests with `KESTREL_INTEGRATION=1` keep the
  real environment and no guard.
- Scrubber patterns are wider than the brief's (`*_SECRET*`, `*PASSWORD*`, `*ACCESS_KEY*`,
  `*CREDENTIAL*` and the provider prefixes): the safer option.
- A per-test working folder for every test (not only those asking for `tmp_path`), so
  `Secrets.load()` and the CLI's `logs/`, `reports/`, `state/` never touch the repository.
- `xfail` (marker or call) fails the test: the brief forbids it, so the suite enforces it.
- `benchmark` is a tier of its own, outside `unit or integration`; `slow` is a label.
- `Pandas4Warning` joins `FutureWarning` as an error: pandas 3 reports behaviour removed in
  pandas 4 with it instead of `FutureWarning`.
- No `required_plugins`: it breaks `-p no:randomly`, the usual way to debug in a fixed order;
  `scripts/checks/05.py` checks the plugins instead.
- Default seed 7 for synthetic helpers; `SIM_START` 2024-03-01 00:00 UTC (two months into the
  committed fixtures, so closed bars exist).

## Owner decisions (dated, with the default taken)

None.

## Smoke gate

pass (52.7 s, every step required), tail:

```
PASS  required  report-under-5mb: report.html 1.37 MB [0.0s]
PASS  required  rehearse-cli-3d: rehearse sma_cross 1h: 72 cycles (ok 72), 177 orders, 177 fills, 0 halts, 0 drift events, 0 parity drifts, final equity 9,898.46; broker, runner and store match [14.4s]
PASS  required  safety-adapters: Alpaca and CCXT adapters refuse all 36 known live URLs [0.0s]
PASS  required  integrations-absent: no keys: AI and news absent even when enabled; report has neither section [0.0s]
PASS  required  wheel-install: kestrel-0.1.0-py3-none-any.whl: init and quickstart backtest ok from a fresh venv [2.9s]
smoke: ok in 52.7s
```

`scripts/checks/05.py`: 18 of 18 pass in 49 s (files, pytest-config, coverage-config,
pragma-reasons, ellipsis-exclusion, scenarios, readme-fixtures, init-files, plugins,
ci-selection, unit-serial, integration-serial, contract-gate, no-repo-writes, ruff, mypy,
lint-imports, secrets-scan).
