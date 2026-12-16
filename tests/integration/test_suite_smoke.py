"""Smoke tests of the shared setup, integration tier (plus one each for contract and benchmark).

The slow end-to-end test runs pytest in a child process on probe tests that misbehave on
purpose, and checks that ``tests/conftest.py`` fails or resets each one as ``tests/README.md``
promises: a network attempt fails its test even when the code swallowed the error (in a thread
too), secrets never reach a test, state one test leaves behind is gone for the next, ``xfail``
fails, and a contract test is skipped without ``KESTREL_INTEGRATION=1``.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from kestrel.clock import SimClock
from kestrel.config import Secrets, load_run_config
from kestrel.execution.protocol import OrderRequest
from kestrel.wiring import build_data_service, build_universe
from tests.helpers import PRESETS, PROXY_BACKSTOP, REPO_ROOT, SIM_START, SocketGuard, run_cli

_PROBE_CONFTEST = 'pytest_plugins = ["tests.conftest"]\n'
_PROBE_TESTS = """
import logging
import os
import socket
import threading
from pathlib import Path

import httpx
import pytest
import structlog

from kestrel.config import Secrets
from kestrel.logsetup import bind_run, configure_logging
from kestrel.strategies.base import STRATEGIES, Strategy, register_strategy


class ProbeStrategy(Strategy):
    name = "probe_strategy"


def test_net_swallowed_lookup():
    try:
        socket.create_connection(("example.com", 443), timeout=1)
    except Exception:
        pass


def test_net_swallowed_loopback():
    sock = socket.socket()
    try:
        sock.connect(("127.0.0.1", 9))
    except Exception:
        pass
    finally:
        sock.close()


def test_net_swallowed_httpx():
    try:
        httpx.get("https://example.com", timeout=1)
    except Exception:
        pass


def test_net_in_a_thread():
    def run():
        try:
            socket.getaddrinfo("example.com", 443)
        except Exception:
            pass

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()


def test_ok_env_scrubbed():
    leaked = [n for n in os.environ if n.startswith(("KESTREL_", "APCA_", "ANTHROPIC_", "PROBE_"))]
    assert leaked == []
    assert not any(Secrets.load().presence().values())  # reads ./.env: the empty work folder


def test_ok_a_leaves_state_behind():
    configure_logging(Path("logs"), level="DEBUG")
    register_strategy(ProbeStrategy)
    bind_run("probe-run")
    os.environ["KESTREL_LEFT_BEHIND"] = "1"
    Path("left_behind.txt").write_text("x")


def test_ok_b_sees_a_clean_process():
    assert "probe_strategy" not in STRATEGIES
    handlers = logging.getLogger().handlers
    assert [h for h in handlers if not type(h).__module__.startswith("_pytest")] == []
    assert structlog.contextvars.get_contextvars() == {}
    assert "KESTREL_LEFT_BEHIND" not in os.environ
    assert list(Path.cwd().iterdir()) == []


@pytest.mark.contract
def test_skip_contract():
    raise AssertionError("must not run without KESTREL_INTEGRATION=1")


@pytest.mark.xfail(reason="probe: xfail must fail")
def test_xfail_rejected():
    raise AssertionError("expected failure")
"""


def _outcomes(junit: Path) -> dict[str, tuple[str, str]]:
    """``{test name: (outcome, text)}`` from a JUnit XML report."""
    out: dict[str, tuple[str, str]] = {}
    for case in ET.parse(junit).getroot().iter("testcase"):
        outcome, text = "passed", ""
        for child in case:
            if child.tag in ("failure", "error", "skipped"):
                outcome = child.tag
                text = f"{child.get('message', '')} {child.text or ''}"
        out[case.get("name", "")] = (outcome, text)
    return out


_BAD_MARKERS = """
import pytest


@pytest.mark.slow
def test_slow_but_unit():
    pass


@pytest.mark.unit
@pytest.mark.integration
def test_two_tiers():
    pass
"""
_FAKE = "-".join(["not", "a", "real", "value"])  # assembled so the secrets scan stays quiet


def _run_probe(
    folder: Path, tests: str, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run pytest in a child process on ``tests``, with the repository's config and conftest.

    The child starts in ``folder``, which holds an ``.env`` with a fake token: a test must never
    read it, because each test runs in its own empty working folder.
    """
    folder.mkdir()
    (folder / "conftest.py").write_text(_PROBE_CONFTEST, encoding="utf-8")
    (folder / ".env").write_text(f"KESTREL_TELEGRAM_TOKEN={_FAKE}\n", encoding="utf-8")
    (folder / "test_probe.py").write_text(textwrap.dedent(tests), encoding="utf-8")
    child_env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_CORE_"))}
    child_env.update({"PYTHONPATH": str(REPO_ROOT), **(env or {})})
    config = ["-c", str(REPO_ROOT / "pyproject.toml"), "--rootdir", str(folder)]
    cmd = [sys.executable, "-m", "pytest", *config, "-p", "no:randomly", *args, "test_probe.py"]
    return subprocess.run(
        cmd, cwd=folder, env=child_env, capture_output=True, text=True, timeout=300, check=False
    )


@pytest.mark.slow
def test_suite_guards_end_to_end(tmp_path: Path) -> None:
    probe = tmp_path / "probe"
    junit = tmp_path / "junit.xml"
    secrets = ("KESTREL_CCXT_API_KEY", "APCA_API_KEY_ID", "ANTHROPIC_API_KEY", "PROBE_TOKEN")
    proc = _run_probe(probe, _PROBE_TESTS, f"--junitxml={junit}", env=dict.fromkeys(secrets, _FAKE))
    assert junit.exists(), proc.stdout + proc.stderr
    got = _outcomes(junit)
    expected = {
        "test_net_swallowed_lookup": "failure",
        "test_net_swallowed_loopback": "failure",
        "test_net_swallowed_httpx": "failure",
        "test_net_in_a_thread": "failure",
        "test_ok_env_scrubbed": "passed",
        "test_ok_a_leaves_state_behind": "passed",
        "test_ok_b_sees_a_clean_process": "passed",
        "test_skip_contract": "skipped",
        "test_xfail_rejected": "failure",
    }
    assert {name: outcome for name, (outcome, _) in got.items()} == expected, proc.stdout
    for name, (_, text) in got.items():
        if name.startswith("test_net_"):
            assert "socket guard" in text, (name, text)
    assert "xfail is not allowed" in got["test_xfail_rejected"][1]
    assert "KESTREL_INTEGRATION=1" in got["test_skip_contract"][1]
    assert proc.returncode == 1


@pytest.mark.slow
def test_suite_rejects_a_slow_unit_test_and_two_tiers(tmp_path: Path) -> None:
    proc = _run_probe(tmp_path / "probe", _BAD_MARKERS, "--collect-only", "-q")
    assert proc.returncode == pytest.ExitCode.USAGE_ERROR, proc.stdout + proc.stderr
    assert "test_slow_but_unit: a slow test cannot be unit" in proc.stderr
    assert "test_two_tiers: more than one tier marker ['integration', 'unit']" in proc.stderr


def test_kestrel_project_is_a_fresh_init(kestrel_project: Path) -> None:
    assert Path.cwd() == kestrel_project
    cfg = load_run_config("configs/quickstart_synthetic.yaml")
    assert cfg.data.source == "synthetic"
    assert (kestrel_project / "reports" / "doctor.json").is_file()
    assert not any(Secrets.load(".env").presence().values())  # names only, no values


def test_run_cli_leaves_logging_as_it_found_it(kestrel_project: Path) -> None:
    before = list(logging.getLogger().handlers)
    result = run_cli(
        "backtest", "--config", "configs/quickstart_synthetic.yaml", "--no-validate", "--json"
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)  # the command's one JSON document
    assert list(logging.getLogger().handlers) == before
    assert list((kestrel_project / "logs").glob("kestrel-*.jsonl"))


def test_mock_adapter_follows_the_scenario_and_the_clock(make_mock_adapter: Any) -> None:
    adapter = make_mock_adapter("timeout_then_fill")
    held = adapter.place_order(OrderRequest("BTC/USDT", "buy", Decimal("0.5"), "smoke-btc"))
    other = adapter.place_order(OrderRequest("ETH/USDT", "buy", Decimal("0.5"), "smoke-eth"))
    assert (held.status, other.status) == ("open", "filled")
    adapter.clock.advance(timedelta(days=2))
    adapter.settle_open()
    filled = adapter.get_order(held.order_id)
    day = pd.Timestamp(SIM_START) + pd.Timedelta(days=1)  # newest bar closed after two days
    assert filled.status == "filled"
    assert float(filled.avg_fill_price or 0) == pytest.approx(
        float(adapter.bars["BTC/USDT"].loc[day, "close"])
    )


@pytest.mark.parametrize("preset", sorted(PRESETS))
def test_every_preset_loads_its_universe_bars(preset: str, make_run_config: Any) -> None:
    cfg = make_run_config(preset, backtest={"start": "2024-01-01", "end": "2024-01-31"})
    clock = SimClock(cfg.backtest.end_ts + timedelta(days=2))
    secrets = Secrets.load(None)
    universe = build_universe(cfg, secrets, clock)
    service = build_data_service(cfg, secrets, clock)
    frames = service.get_universe_bars(
        list(universe.symbols), cfg.timeframe, cfg.backtest.start_ts, cfg.backtest.end_ts
    )
    assert sorted(frames) == sorted(universe.symbols)
    assert all(len(f) >= 20 for f in frames.values())  # 31 crypto days, 20 NYSE sessions


@pytest.mark.contract
def test_contract_tier_runs_with_the_real_environment(network_guard: SocketGuard) -> None:
    # Runs only on the owner's machine with KESTREL_INTEGRATION=1: contract tests see the real
    # environment and the socket guard is lifted for them. This one makes no request itself.
    assert os.environ.get("KESTREL_INTEGRATION") == "1"
    assert os.environ.get("HTTPS_PROXY") != PROXY_BACKSTOP
    assert network_guard.allow_network


@pytest.mark.benchmark
def test_benchmark_tier_smoke(benchmark: Any, make_synthetic_ohlcv: Any) -> None:
    frame = benchmark(make_synthetic_ohlcv, n=1_000)
    assert len(frame) == 1_000
