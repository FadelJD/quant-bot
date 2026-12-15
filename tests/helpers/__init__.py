"""Helpers shared by every test lane; ``tests/README.md`` lists them with examples.

Import from here (``from tests.helpers import make_run_config``); the fixtures in
``tests/conftest.py`` are thin wrappers around the same functions.
"""

from tests.helpers.config import (
    PRESETS,
    deep_merge,
    make_run_config,
    run_config_dict,
    write_run_config,
)
from tests.helpers.data import (
    FIXTURE_CRYPTO,
    FIXTURE_END,
    FIXTURE_START,
    FIXTURE_STOCKS,
    SYNTHETIC_SYMBOLS,
    fixture_market_meta,
    load_fixture_frames,
    ohlcv_frame,
    synthetic_frames,
    synthetic_ohlcv,
    to_utc,
)
from tests.helpers.guards import (
    PROXY_BACKSTOP,
    BlockedAttempt,
    SocketBlockedError,
    SocketGuard,
    is_secret_name,
)
from tests.helpers.isolation import isolated_logging
from tests.helpers.paths import (
    FIXTURES_DIR,
    INTEGRATION_DIR,
    OVERFIT_STRATEGY_FILE,
    REPO_ROOT,
    SCENARIOS_DIR,
    TESTS_DIR,
    UNIT_DIR,
    universes_dir,
)
from tests.helpers.project import init_project, run_cli
from tests.helpers.sim import (
    SIM_START,
    load_scenario,
    make_mock_adapter,
    make_sim_clock,
    scenario_names,
    scenario_path,
)

__all__ = [
    "FIXTURES_DIR",
    "FIXTURE_CRYPTO",
    "FIXTURE_END",
    "FIXTURE_START",
    "FIXTURE_STOCKS",
    "INTEGRATION_DIR",
    "OVERFIT_STRATEGY_FILE",
    "PRESETS",
    "PROXY_BACKSTOP",
    "REPO_ROOT",
    "SCENARIOS_DIR",
    "SIM_START",
    "SYNTHETIC_SYMBOLS",
    "TESTS_DIR",
    "UNIT_DIR",
    "BlockedAttempt",
    "SocketBlockedError",
    "SocketGuard",
    "deep_merge",
    "fixture_market_meta",
    "init_project",
    "is_secret_name",
    "isolated_logging",
    "load_fixture_frames",
    "load_scenario",
    "make_mock_adapter",
    "make_run_config",
    "make_sim_clock",
    "ohlcv_frame",
    "run_cli",
    "run_config_dict",
    "scenario_names",
    "scenario_path",
    "synthetic_frames",
    "synthetic_ohlcv",
    "to_utc",
    "universes_dir",
    "write_run_config",
]
