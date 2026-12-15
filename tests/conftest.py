"""Shared test setup for kestrel (plan 05, shared setup). Read ``tests/README.md`` first.

What every test gets without asking:

- a tier marker: ``integration`` under ``tests/integration/``, ``unit`` everywhere else, unless the
  test names one itself (``unit``, ``integration``, ``contract`` or ``benchmark``; at most one);
- the socket guard (``tests/helpers/guards.py``): a network attempt raises
  ``SocketBlockedError`` and fails the test, even when the code under test caught the error;
- a scrubbed environment: no ``KESTREL_*``, ``APCA_*`` or key, token or secret variable, and proxy
  variables pointing at a closed local port;
- its own empty working folder, so relative paths (``reports/``, ``logs/``, ``.env``) never touch
  the repository;
- process-wide state reset afterwards (``tests/helpers/isolation.py``), so the suite passes in
  any order and with ``-n auto``.

Rules enforced here (brief): ``xfail`` fails the test, and a ``slow`` test cannot be ``unit``.
``contract`` tests are skipped unless ``KESTREL_INTEGRATION=1``; when it is set (the owner's
machine, never CI) they run without the guard and with the real environment.
"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from hypothesis import settings

from kestrel.clock import SimClock
from kestrel.types import MarketMeta
from tests.helpers import isolation
from tests.helpers.config import make_run_config as _make_run_config
from tests.helpers.data import fixture_market_meta as _fixture_market_meta
from tests.helpers.data import load_fixture_frames as _load_fixture_frames
from tests.helpers.data import synthetic_frames as _synthetic_frames
from tests.helpers.data import synthetic_ohlcv as _synthetic_ohlcv
from tests.helpers.guards import SocketGuard, restore_environment, scrub_environment
from tests.helpers.paths import INTEGRATION_DIR
from tests.helpers.project import init_project
from tests.helpers.sim import make_mock_adapter as _make_mock_adapter
from tests.helpers.sim import make_sim_clock

TIERS = ("unit", "integration", "contract", "benchmark")
"""Exactly one per test; ``-m "unit or integration"`` is the CI selection."""
GUARD = SocketGuard()
"""The one socket guard of this test process (each xdist worker has its own)."""

_XFAIL_REJECTED = (
    "xfail is not allowed in kestrel's suite (brief: never skip or xfail to get green); "
    "fix the code or the test"
)
_CONTRACT_ENABLED = pytest.StashKey[bool]()
_WORKDIR_BASE = pytest.StashKey[Path]()

settings.register_profile("kestrel", deadline=None, database=None, print_blob=True)
"""No per-example deadline (shared CI runners), no example database written to disk."""


# --------------------------------------------------------------------------- session


def pytest_configure(config: pytest.Config) -> None:
    """Read the contract switch before any test scrubs it, load Hypothesis' profile, guard."""
    config.stash[_CONTRACT_ENABLED] = os.environ.get("KESTREL_INTEGRATION") == "1"
    # Added here, not in pyproject: an ini filter naming a kestrel class imports kestrel before
    # pytest-cov starts, so import-time lines of kestrel/errors.py went uncounted.
    config.addinivalue_line("filterwarnings", "error::kestrel.errors.NaiveDatetimeWarning")
    settings.load_profile("kestrel")
    GUARD.install()


def pytest_unconfigure(config: pytest.Config) -> None:
    """Remove the socket guard."""
    GUARD.uninstall()


def pytest_report_header(config: pytest.Config) -> str:
    """One header line saying which guards are on."""
    contract = "run" if config.stash[_CONTRACT_ENABLED] else "skipped (KESTREL_INTEGRATION != 1)"
    return (
        "kestrel: socket guard on, environment scrubbed, one working folder per test; "
        f"contract tests {contract}"
    )


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Give each test its tier, skip contract tests unless enabled, reject bad marker sets."""
    blocked = GUARD.take()
    if blocked:
        raise pytest.UsageError(
            "network attempted while collecting tests: " + "; ".join(a.describe() for a in blocked)
        )
    problems: list[str] = []
    enabled = config.stash[_CONTRACT_ENABLED]
    for item in items:
        names = {m.name for m in item.iter_markers()}
        tiers = sorted(names & set(TIERS))
        if len(tiers) > 1:
            problems.append(f"{item.nodeid}: more than one tier marker {tiers}")
            continue
        tier = tiers[0] if tiers else _default_tier(item)
        if not tiers:
            item.add_marker(tier)
        if "slow" in names and tier == "unit":
            problems.append(
                f"{item.nodeid}: a slow test cannot be unit (the unit set has a 10 s budget); "
                "move it to tests/integration/ or mark it integration"
            )
        if tier == "contract" and not enabled:
            item.add_marker(
                pytest.mark.skip(
                    reason="contract test: real paper endpoints, only with KESTREL_INTEGRATION=1 "
                    "on the owner's machine (never CI)"
                )
            )
    if problems:
        raise pytest.UsageError("test markers:\n  " + "\n  ".join(problems))


def _default_tier(item: pytest.Item) -> str:
    # Both sides resolved: a symlinked or short-name (Windows 8.3) checkout still matches.
    return "integration" if item.path.resolve().is_relative_to(INTEGRATION_DIR) else "unit"


def _contract_live(item: pytest.Item) -> bool:
    return item.get_closest_marker("contract") is not None and item.config.stash[_CONTRACT_ENABLED]


# --------------------------------------------------------------------------- per test


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(
    item: pytest.Item, nextitem: pytest.Item | None
) -> Generator[None, object, object]:
    """Lift the socket guard for a live contract test only, for exactly that test."""
    GUARD.allow_network = _contract_live(item)
    try:
        return (yield)
    finally:
        GUARD.allow_network = False


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Fail a test phase that tried the network, and any xfail (brief: never xfail to get green)."""
    report = yield
    blocked = GUARD.take()
    if blocked:
        text = "socket guard: this test tried to reach the network:\n" + "\n".join(
            f"  {a.describe()}" for a in blocked
        )
        _fail(report, text)
    if hasattr(report, "wasxfail"):
        del report.wasxfail
        _fail(report, _XFAIL_REJECTED)
    return report


def _fail(report: pytest.TestReport, text: str) -> None:
    if report.failed:
        report.sections.append(("kestrel", text))
    else:
        report.outcome = "failed"
        report.longrepr = text


@pytest.fixture(scope="session", autouse=True)
def _kestrel_session_cwd(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """A private working folder for the whole session, per xdist worker.

    Module- and session-scoped fixtures run before the per-test sandbox below. Without this, a
    fixture that writes through a relative path (``data/cache``, ``reports/``) wrote into the
    checkout, shared by every parallel worker, which raced under load.
    """
    saved = os.getcwd()
    os.chdir(tmp_path_factory.mktemp("session_cwd"))
    try:
        yield
    finally:
        os.chdir(saved)


@pytest.fixture(autouse=True)
def _kestrel_sandbox(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    """Scrubbed environment, an empty working folder, and global state put back afterwards."""
    live = _contract_live(request.node)
    saved_env = dict(os.environ)
    saved_cwd = os.getcwd()
    snapshot = isolation.begin_test()
    base = _workdir_base(request.config, tmp_path_factory)
    workdir = Path(tempfile.mkdtemp(prefix=_safe(request.node.name), dir=base))
    if not live:
        scrub_environment(os.environ)
    os.chdir(workdir)
    try:
        yield
    finally:
        os.chdir(saved_cwd)
        restore_environment(os.environ, saved_env)
        isolation.restore(snapshot)
        with contextlib.suppress(OSError):
            workdir.rmdir()  # only when the test left it empty


def _workdir_base(config: pytest.Config, factory: pytest.TempPathFactory) -> Path:
    if _WORKDIR_BASE not in config.stash:
        config.stash[_WORKDIR_BASE] = factory.mktemp("cwd", numbered=False)
    return config.stash[_WORKDIR_BASE]


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", name)[:40] + "-"


# --------------------------------------------------------------------------- fixtures


@pytest.fixture
def network_guard() -> SocketGuard:
    """The socket guard; ``with network_guard.expect_blocked() as seen:`` asserts an attempt."""
    return GUARD


@pytest.fixture
def make_synthetic_ohlcv() -> Callable[..., pd.DataFrame]:
    """``make_synthetic_ohlcv(seed=7, drift=0.1, vol=0.4, n=250, **kw)``: a seeded random walk."""
    return _synthetic_ohlcv


@pytest.fixture
def make_synthetic_frames() -> Callable[..., dict[str, pd.DataFrame]]:
    """``make_synthetic_frames(symbols=SYN1..SYN5/USDT, *, seed=7, n=250, ...)``: one per symbol."""
    return _synthetic_frames


@pytest.fixture
def load_fixture_frames() -> Callable[..., dict[str, pd.DataFrame]]:
    """``load_fixture_frames(market="crypto", symbols=None, *, start=None, end=None)``."""
    return _load_fixture_frames


@pytest.fixture
def fixture_market_meta() -> dict[str, MarketMeta]:
    """Trading rules of every fixture symbol, from ``tests/fixtures/market_meta.json``."""
    return _fixture_market_meta()


@pytest.fixture
def sim_clock() -> SimClock:
    """A fresh ``SimClock`` at ``SIM_START`` (2024-03-01 00:00 UTC)."""
    return make_sim_clock()


@pytest.fixture
def make_mock_adapter() -> Callable[..., Any]:
    """``make_mock_adapter(scenario=None, *, market="crypto", frames=None, clock=None, ...)``."""
    return _make_mock_adapter


@pytest.fixture
def make_run_config() -> Callable[..., Any]:
    """``make_run_config(preset="synthetic", **overrides)``: a validated ``RunConfig``."""
    return _make_run_config


@pytest.fixture
def kestrel_project(tmp_path: Path) -> Path:
    """A folder made by ``kestrel init``; the test's working folder is changed into it."""
    path = init_project(tmp_path / "project")
    os.chdir(path)
    return path
