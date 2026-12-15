"""``kestrel.live.feed`` (rehearsal bars and prices) and ``kestrel.live.rehearsal`` (the checks)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from kestrel.errors import AdapterError
from kestrel.execution.protocol import OrderRequest
from kestrel.execution.safety import client_order_id, venue_client_order_id
from kestrel.live.feed import CalendarPriceFeed, FrameSource
from kestrel.live.rehearsal import orders_problems, positions_problems
from kestrel.live.state import StateStore
from tests.helpers import SIM_START, make_mock_adapter, ohlcv_frame

D = Decimal


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def test_frame_source_serves_an_inclusive_window_without_internal_columns() -> None:
    frame = ohlcv_frame([(1, 2, 0.5, 1.5, 10)] * 5, start="2024-03-01", timeframe="1h")
    frame["filled"] = False
    source = FrameSource({"TEST/USDT": frame}, "crypto")
    out = source.fetch("TEST/USDT", "1h", utc("2024-03-01T01:00:00"), utc("2024-03-01T03:00:00"))
    assert list(out.index) == list(frame.index[1:4])
    assert "filled" not in out.columns
    assert source.fetch("NOPE/USDT", "1h", SIM_START, SIM_START).empty
    assert source.calls == 2 and source.name == "frames" and source.market == "crypto"


def test_calendar_price_feed_uses_real_close_times_for_equities() -> None:
    days = ["2024-07-02", "2024-07-03", "2024-07-06"]  # a full session, an early close, a Saturday
    frame = ohlcv_frame(
        [(1, 1, 1, 10, 1), (1, 1, 1, 11, 1), (1, 1, 1, 12, 1)],
        index=days,
        symbol="AAA",
        market="equities",
    )
    feed = CalendarPriceFeed({"AAA": frame}, "equities", "1d")
    with pytest.raises(AdapterError, match="no closed bar for AAA"):
        feed("AAA", utc("2024-07-02T19:59:59"))
    assert feed("AAA", utc("2024-07-02T20:00:00")) == 10  # 16:00 New York (EDT)
    assert feed("AAA", utc("2024-07-03T16:59:59")) == 10
    assert feed("AAA", utc("2024-07-03T17:00:00")) == 11  # 13:00 early close before 4 July
    # No session on a Saturday: the bar is taken to close one bar after it opens.
    assert feed("AAA", utc("2024-07-06T23:59:59")) == 11
    assert feed("AAA", utc("2024-07-07T00:00:00")) == 12
    with pytest.raises(AdapterError, match="no bars for ZZZ"):
        feed("ZZZ", utc("2024-07-07T00:00:00"))


def test_calendar_price_feed_closes_crypto_bars_one_bar_after_they_open() -> None:
    frame = ohlcv_frame([(1, 1, 1, c, 1) for c in (5, 6, 7)], start="2024-03-01", timeframe="4h")
    feed = CalendarPriceFeed({"X/USDT": frame.iloc[::-1]}, "crypto", "4h")  # order does not matter
    assert feed("X/USDT", utc("2024-03-01T04:00:00")) == 5
    assert feed("X/USDT", utc("2024-03-01T11:59:59")) == 6
    assert feed("X/USDT", utc("2024-03-02T00:00:00")) == 7


def test_positions_problems_names_every_difference() -> None:
    broker = {"A": D(1), "B": D(2)}
    assert positions_problems(broker, {"A": D(1), "B": D(2)}, "local") == []
    assert positions_problems(broker, {"A": D("1.5"), "C": D(3)}, "stored") == [
        "A: broker 1 != stored 1.5",
        "B: broker 2 != stored 0",
        "C: broker 0 != stored 3",
    ]


def test_orders_problems_compares_every_stored_order_with_the_broker(tmp_path: Path) -> None:
    adapter = make_mock_adapter("timeout_then_fill")
    cid_ok = client_order_id("s", "ETH/USDT", SIM_START, 0)
    cid_venue = client_order_id("strategy_with_a_long_name", "SOL/USDT", SIM_START, 1)
    cid_status = client_order_id("s", "BTC/USDT", SIM_START, 2)  # stays open at the broker
    ok = adapter.place_order(OrderRequest("ETH/USDT", "buy", D(1), cid_ok))
    venue = adapter.place_order(
        OrderRequest("SOL/USDT", "buy", D(1), venue_client_order_id(cid_venue, "binance"))
    )
    stuck = adapter.place_order(OrderRequest("BTC/USDT", "buy", D("0.01"), cid_status))
    other = adapter.place_order(OrderRequest("ETH/USDT", "buy", D(1), "someone-else"))

    def row(cid: str, oid: str | None, status: str, filled: Decimal) -> dict[str, object]:
        return {
            "client_order_id": cid,
            "order_id": oid,
            "symbol": "X",
            "side": "buy",
            "qty": D(1),
            "filled_qty": filled,
            "status": status,
        }

    with StateStore.open(tmp_path / "s.db") as store:
        store.record_execution(
            "r",
            orders=[
                row(cid_ok, ok.order_id, "filled", D(1)),
                row(cid_venue, venue.order_id, "filled", venue.filled_qty),
            ],
        )
        assert orders_problems(store, "r", adapter) == (2, [])
        store.record_execution(
            "r",
            orders=[
                row(cid_status, stuck.order_id, "filled", D("0.01")),
                row("kst-s-X-1", None, "new", D(0)),
                row("kst-s-X-2", "mock-999", "filled", D(1)),
                row("kst-s-X-3", other.order_id, "filled", D(2)),
            ],
        )
        n, problems = orders_problems(store, "r", adapter)
    assert n == 6
    assert problems == [
        f"order {cid_status}: stored status filled != broker open",
        f"order {cid_status}: stored filled 0.01 != broker 0",
        "order kst-s-X-1: stored without a broker order id (new)",
        "order kst-s-X-2: broker lookup failed: mock: unknown order mock-999",
        "order kst-s-X-3: broker has client id someone-else",
        "order kst-s-X-3: stored filled 2 != broker 1.0",
    ]


def test_frame_source_window_is_utc_aware() -> None:
    frame = ohlcv_frame([(1, 1, 1, 1, 1)] * 3, start="2024-03-01", timeframe="1d")
    source = FrameSource({"T": frame}, "crypto")
    out = source.fetch("T", "1d", SIM_START, SIM_START + timedelta(days=1))
    assert isinstance(out.index, pd.DatetimeIndex) and str(out.index.tz) == "UTC"
    assert len(out) == 2
