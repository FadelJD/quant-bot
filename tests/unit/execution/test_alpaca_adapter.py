"""``AlpacaAdapter`` over offline doubles (spec section 12, Alpaca specifics).

Equities: market orders only, time in force ``day``, fractional quantities, never submitted
outside regular hours. Crypto: ``gtc`` (``ioc`` when asked). Idempotent on the client order id:
an existing order (open or closed) is returned without sending, and a failed lookup sends nothing.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Literal

import pandas as pd
import pytest

from kestrel.clock import SimClock
from kestrel.errors import AdapterError, RegionBlockedError
from kestrel.execution.alpaca_adapter import AlpacaAdapter
from kestrel.execution.protocol import OrderRequest
from kestrel.execution.safety import client_order_id
from tests.unit.execution._doubles import (
    MONDAY_OPEN,
    PLACEHOLDER,
    SATURDAY,
    FakeApiError,
    FakeDataClient,
    FakeTradingClient,
    nyse_calendar,
)

CID = client_order_id("sma_cross", "AAPL", MONDAY_OPEN, 0)


def make(
    market: Literal["crypto", "equities"] = "equities",
    at: datetime = MONDAY_OPEN,
    data: FakeDataClient | None = None,
) -> tuple[AlpacaAdapter, FakeTradingClient]:
    client = FakeTradingClient()
    adapter = AlpacaAdapter(
        PLACEHOLDER,
        PLACEHOLDER,
        market=market,
        trading_client=client,
        data_client=data or FakeDataClient(),
        clock=SimClock(at),
        calendar=nyse_calendar() if market == "equities" else None,
    )
    return adapter, client


def req(symbol: str = "AAPL", qty: str = "0.123456", cid: str = CID, **kw: Any) -> OrderRequest:
    return OrderRequest(symbol, "buy", Decimal(qty), cid, **kw)


# --------------------------------------------------------------------------- orders


def test_equities_orders_are_refused_while_the_market_is_closed() -> None:
    adapter, client = make(at=SATURDAY)
    with pytest.raises(AdapterError) as info:
        adapter.place_order(req())
    assert str(info.value) == "market closed"
    assert "submit_order" not in client.calls


def test_equities_market_order_is_sent_once_with_day_time_in_force() -> None:
    adapter, client = make()
    o1 = adapter.place_order(req())
    o2 = adapter.place_order(req())
    assert client.calls.count("submit_order") == 1
    assert o1.order_id == o2.order_id and o1.client_order_id == CID
    sent = client.submitted[0]
    assert str(sent.time_in_force.value) == "day"
    assert str(sent.side.value) == "buy"
    assert sent.qty == 0.123456 and isinstance(sent.qty, float)
    assert sent.client_order_id == CID  # 40 characters fit Alpaca's 128
    assert o1.status == "open" and o1.qty == Decimal("0.123456")
    assert o1.avg_fill_price is None and o1.filled_qty == 0


def test_a_sell_goes_out_as_a_sell() -> None:
    adapter, client = make()
    adapter.place_order(OrderRequest("AAPL", "sell", Decimal(1), "kst-s"))
    assert str(client.submitted[0].side.value) == "sell"


@pytest.mark.parametrize(
    ("kw", "match"),
    [
        ({"order_type": "limit", "limit_price": Decimal(1)}, "market orders only"),
        ({"time_in_force": "gtc"}, "equities orders use time in force 'day'"),
        ({"time_in_force": "ioc"}, "equities orders use time in force 'day'"),
    ],
)
def test_equities_rules_refuse_before_sending(kw: dict[str, Any], match: str) -> None:
    adapter, client = make()
    with pytest.raises(AdapterError, match=match):
        adapter.place_order(req(cid="kst-r", **kw))
    assert "submit_order" not in client.calls


@pytest.mark.parametrize("qty", ["0", "-1"])
def test_a_non_positive_quantity_is_refused(qty: str) -> None:
    adapter, client = make()
    with pytest.raises(AdapterError, match="quantity must be positive"):
        adapter.place_order(req(qty=qty))
    assert "submit_order" not in client.calls


@pytest.mark.parametrize(("tif", "want"), [("day", "gtc"), ("gtc", "gtc"), ("ioc", "ioc")])
def test_crypto_uses_gtc_or_ioc_at_any_hour(tif: str, want: str) -> None:
    adapter, client = make("crypto", SATURDAY)
    adapter.place_order(req("BTC/USD", "0.001", "kst-c", time_in_force=tif))
    sent = client.submitted[0]
    assert str(sent.time_in_force.value) == want and sent.symbol == "BTC/USD"


def test_an_existing_order_is_returned_without_sending() -> None:
    adapter, client = make()
    adapter.place_order(req())
    restarted = AlpacaAdapter(
        PLACEHOLDER,
        PLACEHOLDER,
        trading_client=client,
        clock=SimClock(MONDAY_OPEN),
        calendar=nyse_calendar(),
    )
    again = restarted.place_order(req())
    assert client.calls.count("submit_order") == 1
    assert again.client_order_id == CID


def test_a_failed_lookup_sends_nothing() -> None:
    adapter, client = make()
    client.lookup_error = FakeApiError(500, "internal error")
    with pytest.raises(AdapterError, match="look up order by client id"):
        adapter.place_order(req())
    assert "submit_order" not in client.calls


def test_a_duplicate_client_id_reply_resolves_to_the_existing_order() -> None:
    adapter, client = make()
    client.submit_error = FakeApiError(422, '{"message":"client_order_id must be unique"}')
    o = adapter.place_order(req())
    assert o.client_order_id == CID and client.calls.count("submit_order") == 1


@pytest.mark.parametrize(
    ("error", "match"),
    [
        (
            FakeApiError(403, '{"code":40310100,"message":"pattern day trading protection"}'),
            "pattern-day-trader protection",
        ),
        (FakeApiError(403, "insufficient buying power"), "insufficient funds"),
        (FakeApiError(401, "unauthorized"), "APCA_API_KEY_ID and APCA_API_SECRET_KEY"),
        (FakeApiError(403, "forbidden"), "key rejected \\(HTTP 403\\)"),
        (FakeApiError(404, "no such asset"), "not found"),
        (FakeApiError(422, "qty must be > 0"), "invalid order"),
        (TimeoutError("read timed out"), "network timeout"),
        (ConnectionError("reset by peer"), "network error"),
        (RuntimeError("boom"), "RuntimeError: boom"),
    ],
)
def test_submission_errors_are_readable(error: BaseException, match: str) -> None:
    adapter, client = make()
    client.submit_error = error
    with pytest.raises(AdapterError, match=match) as info:
        adapter.place_order(req())
    assert "alpaca paper: submit buy AAPL" in str(info.value)


def test_a_region_block_is_its_own_error() -> None:
    adapter, client = make()
    client.error = FakeApiError(451, "unavailable for legal reasons")
    with pytest.raises(RegionBlockedError, match="alpaca blocked from this region"):
        adapter.get_balance()


def test_an_error_whose_status_property_raises_is_still_translated() -> None:
    class BrokenError(Exception):
        @property
        def status_code(self) -> int:
            raise ValueError("body is not JSON")

    adapter, client = make()
    client.error = BrokenError("<html>bad gateway</html>")
    with pytest.raises(AdapterError, match="BrokenError"):
        adapter.get_balance()


def test_raw_data_replies_are_refused() -> None:
    adapter, client = make()
    client.raw_dict = True
    with pytest.raises(AdapterError, match="expected a model"):
        adapter.place_order(req())
    with pytest.raises(AdapterError, match="expected models"):
        adapter.get_positions()
    # An existing order that comes back as raw data is refused too.
    adapter2, client2 = make()
    adapter2.place_order(req())
    client2.raw_dict = True
    with pytest.raises(AdapterError, match="expected a model"):
        adapter2.place_order(req())


def test_an_order_with_an_unknown_side_is_refused() -> None:
    adapter, client = make()
    o = adapter.place_order(req())
    client.orders[o.order_id].side = "hold"
    with pytest.raises(AdapterError, match="has side 'hold'"):
        adapter.get_order(o.order_id)


def test_get_cancel_and_list_orders() -> None:
    adapter, client = make()
    o = adapter.place_order(req())
    assert [x.order_id for x in adapter.get_open_orders()] == [o.order_id]
    adapter.cancel_order(o.order_id)
    got = adapter.get_order(o.order_id)
    assert got.status == "cancelled" and got.terminal
    assert adapter.get_open_orders() == []
    client.error = FakeApiError(404, "order not found")
    with pytest.raises(AdapterError, match=r"cancel order .*: not found"):
        adapter.cancel_order(o.order_id)


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("new", "new"),
        ("pending_new", "new"),
        ("accepted", "open"),
        ("partially_filled", "partially_filled"),
        ("filled", "filled"),
        ("canceled", "cancelled"),
        ("expired", "expired"),
        ("rejected", "rejected"),
        ("replaced", "cancelled"),
        ("held", "open"),
    ],
)
def test_order_status_mapping(raw: str, want: str) -> None:
    adapter, client = make()
    o = adapter.place_order(req())
    client.orders[o.order_id].status = SimpleNamespace(value=raw.upper())
    client.orders[o.order_id].filled_qty = "0.1"
    client.orders[o.order_id].filled_avg_price = "190.5"
    client.orders[o.order_id].updated_at = MONDAY_OPEN + timedelta(seconds=2)
    got = adapter.get_order(o.order_id)
    assert got.status == want
    assert got.filled_qty == Decimal("0.1") and got.avg_fill_price == Decimal("190.5")
    assert got.updated_at == MONDAY_OPEN + timedelta(seconds=2)


# --------------------------------------------------------------------------- account


def test_positions_restore_the_crypto_slash() -> None:
    adapter, client = make("crypto")
    client.positions = [
        SimpleNamespace(symbol="BTCUSD", qty="0.5", avg_entry_price="90", market_value="50"),
        SimpleNamespace(symbol="ETHUSDT", qty="1", avg_entry_price="2", market_value="3"),
        SimpleNamespace(symbol="SOL/USD", qty="1", avg_entry_price="2", market_value="3"),
        SimpleNamespace(symbol="USD", qty="1", avg_entry_price="1", market_value="1"),
        SimpleNamespace(symbol="WEIRD", qty="1", avg_entry_price="1", market_value=None),
    ]
    pos = adapter.get_positions()
    assert [p.symbol for p in pos] == ["BTC/USD", "ETH/USDT", "SOL/USD", "USD", "WEIRD"]
    assert pos[0].qty == Decimal("0.5") and pos[0].avg_cost == Decimal(90)
    assert pos[-1].market_value == Decimal(0)


def test_equities_positions_keep_their_ticker() -> None:
    adapter, _ = make()
    assert [p.symbol for p in adapter.get_positions()] == ["BTCUSD", "AAPL"]


def test_balance_reads_cash_and_equity() -> None:
    adapter, client = make()
    bal = adapter.get_balance()
    assert (bal.cash, bal.equity) == (Decimal("1000.25"), Decimal("1050.25"))
    client.account = SimpleNamespace(cash=None, equity="1")
    with pytest.raises(AdapterError, match="no cash or equity figure"):
        adapter.get_balance()


def test_equities_market_meta() -> None:
    adapter, client = make()
    meta = adapter.market_meta("AAPL")
    assert (meta.min_notional, meta.lot_step, meta.tick_size, meta.taker_fee) == (
        1.0,
        1e-6,
        0.01,
        0.0,
    )
    client.asset = SimpleNamespace(
        fractionable=False, min_trade_increment=None, price_increment=None
    )
    assert adapter.market_meta("BRK.A").lot_step == 1.0
    assert client.asset_lookups == ["AAPL", "BRK.A"]


def test_crypto_market_meta_reads_the_asset_increments() -> None:
    adapter, client = make("crypto")
    client.asset = SimpleNamespace(
        fractionable=True, min_trade_increment="0.0001", price_increment="0.5"
    )
    meta = adapter.market_meta("BTC/USD")
    assert (meta.lot_step, meta.tick_size) == (0.0001, 0.5)
    assert client.asset_lookups == ["BTCUSD"]


# --------------------------------------------------------------------------- market data


def test_equities_quote_uses_the_iex_feed() -> None:
    data = FakeDataClient()
    adapter, _ = make(data=data)
    q = adapter.get_quote("AAPL")
    assert (q.bid, q.ask, q.ts) == (Decimal("189.5"), Decimal("189.75"), MONDAY_OPEN)
    assert str(data.requests[0].feed.value) == "iex"


def test_crypto_quote() -> None:
    data = FakeDataClient()
    adapter, _ = make("crypto", data=data)
    q = adapter.get_quote("BTC/USD")
    assert q.symbol == "BTC/USD" and q.bid < q.ask
    assert type(data.requests[0]).__name__ == "CryptoLatestQuoteRequest"


def test_a_quote_failure_is_readable() -> None:
    data = FakeDataClient()
    data.error = TimeoutError("timed out")
    adapter, _ = make(data=data)
    with pytest.raises(AdapterError, match="latest quote AAPL: network timeout"):
        adapter.get_quote("AAPL")


def test_bars_come_through_the_data_client() -> None:
    idx = pd.DatetimeIndex(
        [datetime(2025, 6, 2, 4, tzinfo=UTC), datetime(2025, 6, 3, 4, tzinfo=UTC)], name="timestamp"
    )
    frame = pd.DataFrame(
        {
            "open": [1.0, 2.0],
            "high": [1.5, 2.5],
            "low": [0.5, 1.5],
            "close": [1.2, 2.2],
            "volume": [10.0, 20.0],
        },
        index=idx,
    )
    data = FakeDataClient(bars=frame)
    adapter, _ = make(data=data)
    out = adapter.get_bars(
        "AAPL", "1d", datetime(2025, 6, 2, tzinfo=UTC), datetime(2025, 6, 3, tzinfo=UTC)
    )
    assert list(out["close"]) == [1.2, 2.2]
    assert list(out.index) == [
        pd.Timestamp("2025-06-02", tz="UTC"),
        pd.Timestamp("2025-06-03", tz="UTC"),
    ]


def test_calendar_follows_the_market() -> None:
    equities, _ = make()
    crypto, _ = make("crypto")
    assert equities.is_open(MONDAY_OPEN) and not equities.is_open(SATURDAY)
    assert equities.next_open(SATURDAY) == datetime(2025, 6, 9, 13, 30, tzinfo=UTC)
    assert crypto.is_open(SATURDAY)
    assert crypto.next_open(SATURDAY) >= SATURDAY


def test_kestrel_errors_from_the_client_pass_through_unchanged() -> None:
    adapter, client = make()
    original = AdapterError("already readable")
    client.error = original
    with pytest.raises(AdapterError) as info:
        adapter.get_balance()
    assert info.value is original


def test_a_failing_region_probe_never_masks_the_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """alpaca-py's ``APIError.code`` parses the body as JSON and can raise while probed."""
    import json

    from kestrel.execution import alpaca_adapter as module

    def probe(exc: BaseException, provider: str) -> None:
        raise json.JSONDecodeError("Expecting value", "<html>", 0)

    monkeypatch.setattr(module, "raise_if_region_blocked", probe)
    adapter, client = make()
    client.error = FakeApiError(502, "<html>bad gateway</html>")
    with pytest.raises(AdapterError, match="read account: FakeApiError"):
        adapter.get_balance()
