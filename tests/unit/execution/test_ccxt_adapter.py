"""``CcxtAdapter`` over an offline CCXT double: quotes (D11), balances, metadata, orders, errors.

Spot only. Idempotency (spec section 12): before sending, the venue is asked whether an order
with this client id exists (open, then recent closed and cancelled); a failed lookup sends
nothing, so a retry after a timeout can never double-fill.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from kestrel.clock import SimClock
from kestrel.errors import AdapterError, ConfigError, RegionBlockedError
from kestrel.execution import ccxt_adapter as ccxt_module
from kestrel.execution.ccxt_adapter import CcxtAdapter
from kestrel.execution.protocol import OrderRequest
from kestrel.execution.safety import client_order_id, client_order_id_matches
from tests.unit.execution._doubles import (
    MONDAY_OPEN,
    PLACEHOLDER,
    AuthenticationError,
    DuplicateOrderId,
    FakeExchange,
    InsufficientFunds,
    InvalidOrder,
    NetworkError,
    OrderNotFound,
    RequestTimeout,
    ohlcv_rows,
)

QUOTE_TIME = datetime(2023, 11, 14, 22, 13, 20, 123000, tzinfo=UTC)
"""``_doubles.TICKER_MS`` (the fake ticker's venue time) as an aware UTC datetime."""


def adapter(fake: FakeExchange | None = None, exchange_id: str = "binance") -> CcxtAdapter:
    return CcxtAdapter(
        exchange_id,
        PLACEHOLDER,
        PLACEHOLDER,
        exchange=fake or FakeExchange(exchange_id),
        clock=SimClock(MONDAY_OPEN),
    )


def request(qty: str = "0.01", **kw: object) -> OrderRequest:
    cid = client_order_id("boll_revert", "BTC/USDT", MONDAY_OPEN, 3)
    return OrderRequest("BTC/USDT", "buy", Decimal(qty), cid, **kw)  # type: ignore[arg-type]


@pytest.fixture
def local_zone() -> Iterator[None]:
    """Put the process time zone back after a test changed ``TZ`` (POSIX ``tzset``)."""
    old = os.environ.get("TZ")
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        if hasattr(time, "tzset"):
            time.tzset()


# --------------------------------------------------------------------------- quotes (D11)


@pytest.mark.parametrize("zone", ["Asia/Bangkok", "America/New_York", "UTC", "Pacific/Kiritimati"])
def test_d11_ccxt_quote_timestamp_is_utc(zone: str, local_zone: None) -> None:
    """The quote carries the venue's own instant in UTC, whatever the machine's local zone."""
    os.environ["TZ"] = zone
    if hasattr(time, "tzset"):
        time.tzset()
    q = adapter().get_quote("BTC/USDT")
    assert q.ts == QUOTE_TIME
    assert q.ts.utcoffset() == timedelta(0)
    assert q.ts.tzinfo is UTC
    assert (q.bid, q.ask) == (Decimal("99.5"), Decimal("100.5"))


def test_quote_time_falls_back_to_the_iso_field() -> None:
    fake = FakeExchange()
    fake.tickers["BTC/USDT"] = {"bid": 1, "ask": 2, "datetime": "2023-11-14T22:13:20.123Z"}
    assert adapter(fake).get_quote("BTC/USDT").ts == QUOTE_TIME
    fake.tickers["BTC/USDT"] = {
        "bid": 1,
        "ask": 2,
        "timestamp": 0,
        "datetime": "2023-11-15T05:13:20.123+07:00",
    }
    assert adapter(fake).get_quote("BTC/USDT").ts == QUOTE_TIME


@pytest.mark.parametrize(
    "ticker",
    [
        {"bid": 1, "ask": 2},
        {"bid": 1, "ask": 2, "timestamp": None, "datetime": ""},
        {"bid": 1, "ask": 2, "timestamp": True},
        {"bid": 1, "ask": 2, "timestamp": -5},
    ],
)
def test_a_quote_without_a_time_is_an_error(ticker: dict[str, object]) -> None:
    fake = FakeExchange()
    fake.tickers["BTC/USDT"] = ticker
    with pytest.raises(AdapterError, match="has no timestamp"):
        adapter(fake).get_quote("BTC/USDT")


@pytest.mark.parametrize("missing", ["bid", "ask"])
def test_a_quote_without_bid_or_ask_is_an_error(missing: str) -> None:
    fake = FakeExchange()
    fake.tickers["BTC/USDT"][missing] = None
    with pytest.raises(AdapterError, match="no bid/ask for BTC/USDT"):
        adapter(fake).get_quote("BTC/USDT")


# --------------------------------------------------------------------------- balance, positions


def test_positions_are_non_quote_balances_with_zero_cost_basis() -> None:
    """D11's second half: a spot venue reports no cost basis; the state store carries it."""
    fake = FakeExchange()
    pos = adapter(fake).get_positions()
    assert [(p.symbol, p.qty) for p in pos] == [("BTC/USDT", Decimal("0.5"))]
    assert pos[0].avg_cost == Decimal(0)
    assert pos[0].market_value == Decimal("50.0")
    assert "state store carries the cost basis" in (CcxtAdapter.get_positions.__doc__ or "")
    assert fake.calls == ["fetch_balance", "load_markets", "fetch_tickers"]


def test_balance_is_free_quote_cash_and_marked_equity() -> None:
    bal = adapter().get_balance()
    assert bal.cash == Decimal("900.0")
    assert bal.equity == Decimal("1050.0")
    assert bal.currency == "USDT"


def test_balance_with_no_holdings_makes_no_ticker_call() -> None:
    fake = FakeExchange()
    fake.balance = {"free": {}, "total": {"USDT": 0}}
    bal = adapter(fake).get_balance()
    assert bal.cash == 0 and bal.equity == 0
    assert "fetch_tickers" not in fake.calls and "fetch_ticker" not in fake.calls


def test_prices_come_one_ticker_at_a_time_without_fetch_tickers() -> None:
    fake = FakeExchange()
    fake.has["fetchTickers"] = False
    fake.balance["total"]["ETH"] = 2
    pos = adapter(fake).get_positions()
    assert [(p.symbol, p.market_value) for p in pos] == [
        ("BTC/USDT", Decimal("50.0")),
        ("ETH/USDT", Decimal("20.0")),  # no "last": the "close" is used
    ]
    assert fake.calls.count("fetch_ticker") == 2


def test_a_holding_without_a_price_is_an_error() -> None:
    fake = FakeExchange()
    fake.tickers["BTC/USDT"] = {"bid": 1, "ask": 2}
    with pytest.raises(AdapterError, match="no last price for BTC/USDT"):
        adapter(fake).get_balance()


def test_another_quote_currency() -> None:
    fake = FakeExchange()
    fake.markets["BTC/USDC"] = {}
    fake.tickers["BTC/USDC"] = {"last": 200.0}
    fake.balance = {"free": {"USDC": 10}, "total": {"USDC": 10, "BTC": 1}}
    a = CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=fake, quote_currency="USDC")
    bal = a.get_balance()
    assert (bal.cash, bal.equity, bal.currency) == (Decimal(10), Decimal(210), "USDC")


# --------------------------------------------------------------------------- market metadata


def test_market_meta_in_tick_size_mode() -> None:
    m = adapter().market_meta("BTC/USDT")
    assert (m.min_notional, m.lot_step, m.tick_size, m.taker_fee) == (5.0, 0.0001, 0.01, 0.001)
    assert all(isinstance(v, float) for v in (m.min_notional, m.lot_step, m.tick_size))


def test_market_meta_in_decimal_places_mode() -> None:
    fake = FakeExchange()
    fake.precisionMode = 2
    fake.markets["BTC/USDT"]["precision"] = {"amount": 4, "price": 2}
    m = adapter(fake).market_meta("BTC/USDT")
    assert (m.lot_step, m.tick_size) == (0.0001, 0.01)


def test_market_meta_refuses_significant_digits() -> None:
    fake = FakeExchange()
    fake.precisionMode = 3
    with pytest.raises(AdapterError, match="significant digits"):
        adapter(fake).market_meta("BTC/USDT")


def test_market_meta_falls_back_to_the_crypto_defaults() -> None:
    from kestrel.types import default_meta

    m = adapter().market_meta("ETH/USDT")
    d = default_meta("ETH/USDT", "crypto")
    assert (m.min_notional, m.lot_step, m.tick_size, m.taker_fee) == (
        d.min_notional,
        d.lot_step,
        d.tick_size,
        d.taker_fee,
    )


def test_market_meta_zero_tick_falls_back_and_bad_precision_is_refused() -> None:
    fake = FakeExchange()
    fake.markets["BTC/USDT"]["precision"] = {"amount": 0, "price": "0.5"}
    m = adapter(fake).market_meta("BTC/USDT")
    assert m.tick_size == 0.5 and m.lot_step == 1e-5
    fake2 = FakeExchange()
    fake2.markets["BTC/USDT"]["precision"] = {"amount": [1]}
    with pytest.raises(AdapterError, match="is not a number"):
        adapter(fake2).market_meta("BTC/USDT")


def test_market_meta_for_an_unlisted_symbol_is_a_config_error() -> None:
    with pytest.raises(ConfigError, match="'DOGE/USDT' not listed on binance sandbox"):
        adapter().market_meta("DOGE/USDT")


def test_markets_load_once() -> None:
    fake = FakeExchange()
    a = adapter(fake)
    a.market_meta("BTC/USDT")
    a.market_meta("ETH/USDT")
    assert fake.calls.count("load_markets") == 1


# --------------------------------------------------------------------------- orders


def test_place_order_is_idempotent_across_retries_and_restarts() -> None:
    fake = FakeExchange()
    a = adapter(fake)
    req = request()
    first = a.place_order(req)
    second = a.place_order(req)
    assert len(fake.created) == 1
    assert first.order_id == second.order_id
    assert first.client_order_id == req.client_order_id  # canonical id reported back
    sent = fake.created[0]["cid"]
    assert len(sent) <= 36 and sent.startswith("kst-") and sent != req.client_order_id
    assert first.status == "filled" and first.filled_qty == Decimal("0.01")
    assert first.avg_fill_price == Decimal("100.0") and first.fee == Decimal("0.01")
    # A fresh adapter (after a restart) finds the filled order among the closed ones.
    again = adapter(fake).place_order(req)
    assert len(fake.created) == 1 and again.order_id == first.order_id
    assert again.client_order_id == req.client_order_id


def test_an_order_read_back_after_a_restart_reports_the_venue_id() -> None:
    fake = FakeExchange()
    fake.resting = True
    req = request()
    adapter(fake).place_order(req)
    listed = adapter(fake).get_open_orders()  # this adapter never shortened the id
    assert len(listed) == 1
    reported = listed[0].client_order_id
    assert reported != req.client_order_id and len(reported) <= 36
    assert client_order_id_matches(req.client_order_id, reported)


def test_an_open_order_is_found_and_listed() -> None:
    fake = FakeExchange()
    fake.resting = True
    a = adapter(fake)
    o1 = a.place_order(request())
    o2 = adapter(fake).place_order(request())
    assert len(fake.created) == 1 and o1.order_id == o2.order_id
    assert o1.status == "open" and o1.avg_fill_price is None
    assert o1 in a.get_open_orders()


def test_a_partly_filled_open_order_reads_partially_filled() -> None:
    fake = FakeExchange()
    fake.resting = True
    a = adapter(fake)
    o = a.place_order(request("1"))
    fake.orders[o.order_id]["filled"] = 0.25
    got = a.get_order(o.order_id)
    assert got.status == "partially_filled" and got.filled_qty == Decimal("0.25")


def test_closed_and_cancelled_lookups_when_the_combined_call_is_missing() -> None:
    fake = FakeExchange()
    fake.has = {"fetchOpenOrders": True, "fetchClosedOrders": True, "fetchCanceledOrders": True}
    a = adapter(fake)
    a.place_order(request())
    a.place_order(request())
    assert len(fake.created) == 1
    assert {"fetch_closed_orders", "fetch_canceled_orders"} <= set(fake.calls)


def test_a_failed_lookup_sends_nothing() -> None:
    fake = FakeExchange()
    fake.raise_on["fetch_open_orders"] = RequestTimeout("timed out")
    with pytest.raises(AdapterError, match="network timeout"):
        adapter(fake).place_order(request())
    assert fake.created == []


def test_a_venue_that_cannot_list_closed_orders_is_refused() -> None:
    fake = FakeExchange()
    fake.has = {"fetchOpenOrders": True}
    with pytest.raises(AdapterError, match="cannot list closed orders"):
        adapter(fake).place_order(request())
    assert fake.created == []


def test_a_duplicate_id_reply_resolves_to_the_existing_order() -> None:
    fake = FakeExchange()
    fake.duplicate_after_create = True
    o = adapter(fake).place_order(request())
    assert o.order_id == "1" and o.status == "filled"


def test_a_duplicate_id_reply_with_no_order_found_is_an_error() -> None:
    fake = FakeExchange()

    def refuse(*args: object, **kwargs: object) -> dict[str, object]:
        fake.calls.append("create_order")
        raise DuplicateOrderId("duplicate clientOrderId")

    fake.create_order = refuse  # type: ignore[method-assign]
    with pytest.raises(AdapterError, match="duplicate client order id"):
        adapter(fake).place_order(request())


def test_a_sparse_create_reply_falls_back_to_the_request() -> None:
    fake = FakeExchange("bybit")
    fake.sparse_create = True
    o = adapter(fake, "bybit").place_order(request())
    assert (o.side, o.qty, o.symbol, o.status) == ("buy", Decimal("0.01"), "BTC/USDT", "open")
    assert o.submitted_at == MONDAY_OPEN  # no venue time: the adapter's clock


def test_limit_orders_need_a_positive_price() -> None:
    fake = FakeExchange()
    for price in (None, Decimal(0), Decimal(-1)):
        with pytest.raises(AdapterError, match="a limit order needs limit_price"):
            adapter(fake).place_order(request(order_type="limit", limit_price=price))
    assert fake.created == []
    o = adapter(fake).place_order(request(order_type="limit", limit_price=Decimal("50")))
    assert o.status == "open" and fake.created[0]["type"] == "limit"
    assert fake.created[0]["price"] == 50.0


@pytest.mark.parametrize("qty", ["0", "-0.5"])
def test_a_non_positive_quantity_is_refused(qty: str) -> None:
    fake = FakeExchange()
    with pytest.raises(AdapterError, match="quantity must be positive"):
        adapter(fake).place_order(request(qty))
    assert fake.created == []


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        ({"id": None, "side": "buy"}, "without an id"),
        ({"id": "9", "side": "hold", "symbol": "BTC/USDT"}, "has side 'hold'"),
    ],
)
def test_unreadable_orders_are_errors(raw: dict[str, object], match: str) -> None:
    fake = FakeExchange()
    fake.orders["9"] = {**raw, "status": "open", "symbol": "BTC/USDT"}
    with pytest.raises(AdapterError, match=match):
        adapter(fake).get_open_orders()


def test_cancel_and_get_order() -> None:
    fake = FakeExchange()
    fake.resting = True
    a = adapter(fake)
    o = a.place_order(request())
    a.cancel_order(o.order_id)
    assert fake.cancelled == [(o.order_id, "BTC/USDT")]
    assert a.get_order(o.order_id).status == "cancelled"
    a.cancel_order(o.order_id)  # still known by symbol: the venue is asked again
    assert len(fake.cancelled) == 2


def test_cancel_an_order_the_adapter_never_saw_looks_it_up() -> None:
    fake = FakeExchange()
    fake.orders["7"] = {"id": "7", "symbol": "BTC/USDT", "side": "buy", "status": "open"}
    adapter(fake).cancel_order("7")
    assert fake.cancelled == [("7", "BTC/USDT")]
    fresh = FakeExchange()
    adapter(fresh).cancel_order("404")  # not open anywhere: nothing to cancel
    assert fresh.cancelled == []


def test_cancel_of_an_order_filled_meanwhile_is_not_an_error() -> None:
    fake = FakeExchange()
    fake.resting = True
    a = adapter(fake)
    o = a.place_order(request())
    fake.raise_on["cancel_order"] = OrderNotFound("gone")
    a.cancel_order(o.order_id)
    fake.raise_on["cancel_order"] = NetworkError("reset")
    with pytest.raises(AdapterError, match="network error"):
        a.cancel_order(o.order_id)


def test_bybit_fetch_order_sends_acknowledged() -> None:
    fake = FakeExchange("bybit")
    fake.resting = True
    a = adapter(fake, "bybit")
    o = a.place_order(request())
    a.get_order(o.order_id)
    assert fake.fetch_order_params[-1] == {"acknowledged": True}
    b = FakeExchange()
    b.resting = True
    ab = adapter(b)
    ab.get_order(ab.place_order(request()).order_id)
    assert b.fetch_order_params[-1] == {}


# --------------------------------------------------------------------------- errors


@pytest.mark.parametrize(
    ("exc", "match"),
    [
        (InsufficientFunds("balance"), "insufficient funds"),
        (DuplicateOrderId("dup"), "duplicate client order id"),
        (OrderNotFound("nope"), "order not found"),
        (InvalidOrder("min notional"), "invalid order"),
        (RequestTimeout("slow"), "network timeout; the request may or may not"),
        (NetworkError("reset"), "network error"),
        (AuthenticationError("bad key"), "KESTREL_CCXT_API_KEY and KESTREL_CCXT_SECRET"),
        (TimeoutError("socket"), "network timeout"),
        (ValueError("odd"), "ValueError: odd"),
    ],
)
def test_venue_errors_become_readable_adapter_errors(exc: Exception, match: str) -> None:
    fake = FakeExchange()
    fake.raise_on["fetch_ticker"] = exc
    with pytest.raises(AdapterError, match=match) as info:
        adapter(fake).get_quote("BTC/USDT")
    assert "binance testnet: fetch ticker BTC/USDT" in str(info.value)
    assert info.value.__cause__ is exc


def test_a_region_block_is_its_own_error() -> None:
    fake = FakeExchange()

    class BlockedError(Exception):
        status_code = 451

    fake.raise_on["fetch_balance"] = BlockedError("Service unavailable from a restricted location")
    with pytest.raises(RegionBlockedError, match="blocked from this region"):
        adapter(fake).get_balance()


def test_a_failed_create_order_is_translated() -> None:
    fake = FakeExchange()

    def broke(*args: object, **kwargs: object) -> dict[str, object]:
        raise InsufficientFunds("not enough USDT")

    fake.create_order = broke  # type: ignore[method-assign]
    with pytest.raises(AdapterError, match="place buy BTC/USDT: insufficient funds"):
        adapter(fake).place_order(request())


def test_kind_classification_follows_the_class_hierarchy() -> None:
    assert ccxt_module._ccxt_kind(RequestTimeout("x")) == "timeout"  # before NetworkError
    assert ccxt_module._ccxt_kind(DuplicateOrderId("x")) == "duplicate"  # before InvalidOrder
    assert ccxt_module._ccxt_kind(OrderNotFound("x")) == "not_found"
    assert ccxt_module._ccxt_kind(RuntimeError("x")) == "other"


# --------------------------------------------------------------------------- bars and calendar


def test_get_bars_pages_through_the_gated_client() -> None:
    fake = FakeExchange()
    start = datetime(2025, 1, 1, tzinfo=UTC)
    fake.ohlcv = ohlcv_rows(start, 5)
    frame = adapter(fake).get_bars("BTC/USDT", "1d", start, start + timedelta(days=4))
    assert len(frame) == 5
    assert list(frame["close"]) == [100.5, 101.5, 102.5, 103.5, 104.5]
    assert str(pd.DatetimeIndex(frame.index).tz) == "UTC"
    assert "fetch_ohlcv" in fake.calls


def test_crypto_never_closes() -> None:
    a = adapter()
    saturday = datetime(2025, 6, 7, 3, 0, tzinfo=UTC)
    assert a.is_open(saturday)
    assert a.next_open(saturday) >= saturday
    assert a.market == "crypto"


def test_kestrel_errors_from_the_exchange_pass_through_unchanged() -> None:
    fake = FakeExchange()
    original = AdapterError("already readable")
    fake.raise_on["fetch_balance"] = original
    with pytest.raises(AdapterError) as info:
        adapter(fake).get_balance()
    assert info.value is original
