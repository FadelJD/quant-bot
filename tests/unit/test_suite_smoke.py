"""Smoke tests of the shared setup (``tests/conftest.py`` and ``tests/helpers/``), unit tier.

They prove the guards are on and each shared fixture gives what ``tests/README.md`` promises.
Package behaviour is tested by the package lanes, not here.
"""

from __future__ import annotations

import os
import socket
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from kestrel.clock import SimClock
from kestrel.config import RiskConfig, RunConfig
from kestrel.data.calendar import nyse
from kestrel.data.schema import check_ohlcv
from kestrel.errors import ConfigError
from kestrel.execution.mock_adapter import MockAdapter, Scenario
from kestrel.execution.protocol import OrderRequest
from tests.helpers import (
    PROXY_BACKSTOP,
    REPO_ROOT,
    SIM_START,
    SocketBlockedError,
    SocketGuard,
    is_secret_name,
    load_scenario,
    ohlcv_frame,
    scenario_names,
)


def test_unmarked_test_gets_the_unit_tier(request: pytest.FixtureRequest) -> None:
    assert request.node.get_closest_marker("unit") is not None
    assert request.node.get_closest_marker("integration") is None


def test_working_folder_is_empty_and_outside_the_repo() -> None:
    cwd = Path.cwd()
    assert not cwd.is_relative_to(REPO_ROOT)
    assert list(cwd.iterdir()) == []


def test_environment_is_scrubbed_and_proxies_point_at_the_backstop() -> None:
    assert [name for name in os.environ if is_secret_name(name)] == []
    assert os.environ["HTTPS_PROXY"] == PROXY_BACKSTOP
    assert os.environ["HTTP_PROXY"] == PROXY_BACKSTOP
    assert "NO_PROXY" not in os.environ


@pytest.mark.parametrize(
    "name",
    ["KESTREL_CCXT_API_KEY", "APCA_API_SECRET_KEY", "OPENAI_API_KEY", "GH_TOKEN", "AWS_SECRET"],
)
def test_secret_names_are_recognised(name: str) -> None:
    assert is_secret_name(name)
    assert is_secret_name(name.lower())


@pytest.mark.parametrize("name", ["PATH", "HOME", "PYTHONPATH", "TZ", "UV_CACHE_DIR"])
def test_ordinary_names_are_kept(name: str) -> None:
    assert not is_secret_name(name)


def test_socket_guard_blocks_lookup_and_connect(network_guard: SocketGuard) -> None:
    with network_guard.expect_blocked() as seen:
        with pytest.raises(SocketBlockedError):
            socket.create_connection(("example.com", 443), timeout=1)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        with sock, pytest.raises(SocketBlockedError):
            sock.connect(("127.0.0.1", 9))  # loopback too: a local proxy forwards anywhere
    assert [a.call for a in seen] == ["getaddrinfo", "connect"]


def test_socket_guard_allows_socketpair() -> None:
    left, right = socket.socketpair()
    with left, right:
        left.sendall(b"ok")
        assert right.recv(2) == b"ok"


def test_make_synthetic_ohlcv_is_seeded_and_canonical(make_synthetic_ohlcv: Any) -> None:
    first = make_synthetic_ohlcv(seed=3, n=50)
    assert first.equals(make_synthetic_ohlcv(seed=3, n=50))
    assert not first.equals(make_synthetic_ohlcv(seed=4, n=50))
    assert len(check_ohlcv(first)) == 50
    assert str(first.index.tz) == "UTC"


def test_make_synthetic_ohlcv_takes_a_string_start(make_synthetic_ohlcv: Any) -> None:
    # 05h request: a bare ISO date means midnight UTC, the same as the aware datetime.
    from_text = make_synthetic_ohlcv(seed=3, n=5, start="2024-03-01")
    from_dt = make_synthetic_ohlcv(seed=3, n=5, start=datetime(2024, 3, 1, tzinfo=UTC))
    assert from_text.index[0] == pd.Timestamp("2024-03-01", tz="UTC")
    assert from_text.equals(from_dt)


def test_make_synthetic_frames_gives_one_frame_per_symbol(make_synthetic_frames: Any) -> None:
    frames = make_synthetic_frames(["A/USDT", "B/USDT"], n=20)
    assert sorted(frames) == ["A/USDT", "B/USDT"]
    assert set(frames["B/USDT"]["symbol"]) == {"B/USDT"}
    assert not frames["A/USDT"]["close"].equals(frames["B/USDT"]["close"])


def test_ohlcv_frame_builds_a_hand_written_frame() -> None:
    frame = ohlcv_frame([(10, 11, 9, 10.5, 100), (10.5, 12, 10, 11, 200)], start="2024-01-01")
    assert list(frame.index) == [
        pd.Timestamp("2024-01-01", tz="UTC"),
        pd.Timestamp("2024-01-02", tz="UTC"),
    ]
    assert frame["close"].tolist() == [10.5, 11.0]
    assert set(frame["timeframe"]) == {"1d"}


def test_fixture_frames_cover_the_committed_window(load_fixture_frames: Any) -> None:
    crypto = load_fixture_frames("crypto")
    assert sorted(crypto) == ["BNB/USDT", "BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT"]
    btc = crypto["BTC/USDT"]
    assert btc.index[0] == pd.Timestamp("2024-01-01", tz="UTC")
    assert btc.index[-1] == pd.Timestamp("2025-12-31", tz="UTC")
    assert len(btc) == 731  # every UTC day of 2024 (leap year) and 2025
    stocks = load_fixture_frames("equities", ["AAPL"], start="2025-01-01")
    sessions = nyse().session_dates(
        datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 12, 31, tzinfo=UTC)
    )
    assert stocks["AAPL"].index.equals(pd.DatetimeIndex(sessions, name="ts"))


def test_fixture_frames_are_fresh_copies(load_fixture_frames: Any) -> None:
    frame = load_fixture_frames("crypto", ["BTC/USDT"])["BTC/USDT"]
    frame.iloc[0, 0] = -1.0
    assert load_fixture_frames("crypto", ["BTC/USDT"])["BTC/USDT"].iloc[0, 0] > 0


def test_fixture_market_meta_reads_the_committed_rules(fixture_market_meta: Any) -> None:
    assert fixture_market_meta["BTC/USDT"].lot_step == 1e-5
    assert fixture_market_meta["AAPL"].taker_fee == 0.0


def test_sim_clock_starts_at_sim_start_and_only_moves_when_told(sim_clock: SimClock) -> None:
    assert sim_clock.now() == SIM_START
    sim_clock.advance(timedelta(hours=1))
    assert sim_clock.now() == SIM_START + timedelta(hours=1)


@pytest.mark.parametrize("name", scenario_names())
def test_every_committed_scenario_loads(name: str) -> None:
    assert isinstance(load_scenario(name), Scenario)


def test_scenario_overrides_are_validated_and_never_shared() -> None:
    scenario = load_scenario("partial_fill", fee_rate=0.0)
    assert (scenario.partial_fill_fraction, scenario.fee_rate) == (0.5, 0.0)
    with pytest.raises(ConfigError):
        load_scenario("partial_fill", partial_fill_fraction=0.0)
    first = load_scenario("place_order_fails_once")
    first.fail_calls.clear()
    assert load_scenario("place_order_fails_once").fail_calls == ["place_order"]


def test_mock_adapter_fills_at_the_last_closed_bar(make_mock_adapter: Any) -> None:
    adapter: MockAdapter = make_mock_adapter()
    order = adapter.place_order(OrderRequest("BTC/USDT", "buy", Decimal("0.5"), "smoke-1"))
    closed = adapter.bars["BTC/USDT"]["close"]
    last_closed_bar = pd.Timestamp(SIM_START) - pd.Timedelta(days=1)
    assert order.status == "filled"
    assert float(order.avg_fill_price or 0) == pytest.approx(closed[last_closed_bar])


def test_run_config_builder_merges_overrides(make_run_config: Any) -> None:
    cfg: RunConfig = make_run_config("fixtures_equities", risk={"max_daily_loss": 0.05})
    assert (cfg.market, cfg.universe, cfg.risk.max_daily_loss) == (
        "equities",
        "fixtures_equities_10",
        0.05,
    )
    assert cfg.risk.max_drawdown == RiskConfig().max_drawdown  # untouched fields keep defaults
    with pytest.raises(ConfigError, match="max_weight_per_symbol"):
        make_run_config(risk={"max_weight_per_symbol": "lots"})
