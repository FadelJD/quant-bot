"""``MockAdapter`` (spec section 12): deterministic and scriptable.

"Tests can inject rejections, partial fills, timeouts, and stale quotes." Each committed scenario
in ``tests/fixtures/scenarios/`` is run here against the committed fixture prices on a
``SimClock``; the arithmetic is checked by hand against the feed price.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from kestrel.clock import SimClock
from kestrel.errors import AdapterError, ConfigError
from kestrel.execution.mock_adapter import BarPriceFeed, MockAdapter, Scenario
from kestrel.execution.protocol import Order, OrderRequest
from kestrel.types import MarketMeta, Side, default_meta
from tests.helpers import SIM_START, load_scenario, scenario_names, scenario_path
from tests.unit.execution._doubles import nyse_calendar

MakeMock = Callable[..., MockAdapter]
T0 = datetime(2025, 6, 2, 15, 0, tzinfo=UTC)


def buy(m: MockAdapter, cid: str, symbol: str = "BTC/USDT", qty: str = "0.5") -> Order:
    return m.place_order(OrderRequest(symbol, "buy", Decimal(qty), cid))


def sell(m: MockAdapter, cid: str, symbol: str = "BTC/USDT", qty: str = "0.5") -> Order:
    return m.place_order(OrderRequest(symbol, "sell", Decimal(qty), cid))


def sim(m: MockAdapter) -> SimClock:
    """The adapter's simulated clock."""
    assert isinstance(m.clock, SimClock)
    return m.clock


def feed_price(m: MockAdapter, symbol: str, at: datetime | None = None) -> Decimal:
    return Decimal(str(m.price_feed(symbol, at or m.clock.now())))


def linear(start: datetime = T0) -> MockAdapter:
    """A mock whose price is 100 plus one per simulated minute since ``start``."""

    def feed(symbol: str, ts: datetime) -> float:
        return 100.0 + (ts - start).total_seconds() / 60

    return MockAdapter(clock=SimClock(start), price_feed=feed)


# --------------------------------------------------------------------------- committed scenarios


def test_default_scenario_fills_in_full_at_the_feed_price(make_mock_adapter: MakeMock) -> None:
    m = make_mock_adapter("default")
    price = feed_price(m, "BTC/USDT")
    o = buy(m, "a")
    assert o.status == "filled" and o.terminal
    assert o.filled_qty == Decimal("0.5") and o.avg_fill_price == price
    assert o.fee == Decimal("0.5") * price * Decimal("0.001")
    assert m.cash == Decimal(100_000) - Decimal("0.5") * price - o.fee
    assert o.submitted_at == o.updated_at == SIM_START


def test_rejection_by_symbol(make_mock_adapter: MakeMock) -> None:
    m = make_mock_adapter("reject_symbol")
    rejected = buy(m, "e", "ETH/USDT")
    assert rejected.status == "rejected" and rejected.filled_qty == 0
    assert rejected.avg_fill_price is None
    assert buy(m, "b", "BTC/USDT").status == "filled"
    assert m.cash < Decimal(100_000)
    assert [p.symbol for p in m.get_positions()] == ["BTC/USDT"]


def test_rejection_every_second_order_across_symbols(make_mock_adapter: MakeMock) -> None:
    m = make_mock_adapter("reject_every_2nd")
    symbols = ["BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT"]
    statuses = [buy(m, f"n{i}", s, "0.1").status for i, s in enumerate(symbols)]
    assert statuses == ["filled", "rejected", "filled", "rejected"]


def test_partial_fill(make_mock_adapter: MakeMock) -> None:
    m = make_mock_adapter("partial_fill")
    price = feed_price(m, "BTC/USDT")
    o = buy(m, "p", qty="1")
    assert o.status == "partially_filled" and o.terminal is False
    assert o.filled_qty == Decimal("0.5") and o.qty == Decimal(1)
    assert m.get_positions()[0].qty == Decimal("0.5")
    assert m.cash == Decimal(100_000) - Decimal("0.5") * price * Decimal("1.001")


def test_timeout_then_success(make_mock_adapter: MakeMock) -> None:
    m = make_mock_adapter("timeout_then_fill")
    o = buy(m, "t")
    assert o.status == "open" and o.filled_qty == 0
    assert m.get_open_orders() == [o]
    assert m.get_positions() == [] and m.cash == Decimal(100_000)
    # Another symbol is not held up.
    assert buy(m, "e", "ETH/USDT").status == "filled"
    # The retry after the timeout carries the same client id: no second order.
    assert buy(m, "t") == o
    sim(m).advance(timedelta(days=1))
    later = feed_price(m, "BTC/USDT")
    m.settle_open()
    filled = m.get_order(o.order_id)
    assert filled.status == "filled" and filled.filled_qty == Decimal("0.5")
    assert filled.avg_fill_price == later
    assert filled.submitted_at == SIM_START
    assert filled.updated_at == SIM_START + timedelta(days=1)
    assert m.get_open_orders() == []


def test_stale_quote(make_mock_adapter: MakeMock) -> None:
    m = make_mock_adapter("stale_quote")
    q = m.get_quote("BTC/USDT")
    assert q.ts == SIM_START - timedelta(seconds=600)
    stale_price = feed_price(m, "BTC/USDT", q.ts)
    assert q.bid == stale_price * Decimal("0.9998")
    assert q.ask == stale_price * Decimal("1.0002")
    assert q.bid < q.ask


def test_fresh_quote_is_stamped_now_with_a_two_bp_half_spread(make_mock_adapter: MakeMock) -> None:
    m = make_mock_adapter("default")
    q = m.get_quote("ETH/USDT")
    p = feed_price(m, "ETH/USDT")
    assert q.ts == SIM_START
    assert (q.bid, q.ask) == (p * Decimal("0.9998"), p * Decimal("1.0002"))


def test_latency_fills_at_the_price_when_due(make_mock_adapter: MakeMock) -> None:
    m = make_mock_adapter("latency")
    o = buy(m, "l")
    assert o.status == "open"
    sim(m).advance(timedelta(seconds=29))
    assert m.get_order(o.order_id).status == "open"
    sim(m).advance(timedelta(seconds=1))
    done = m.get_order(o.order_id)
    assert done.status == "filled"
    assert done.avg_fill_price == feed_price(m, "BTC/USDT", SIM_START + timedelta(seconds=30))
    assert done.submitted_at == SIM_START


def test_place_order_fails_once_then_the_retry_succeeds(make_mock_adapter: MakeMock) -> None:
    m = make_mock_adapter("place_order_fails_once")
    with pytest.raises(AdapterError, match="scripted failure in place_order"):
        buy(m, "f")
    assert m.get_open_orders() == []  # nothing was placed
    assert buy(m, "f").status == "filled"
    assert m.calls.count("place_order") == 2


def test_every_committed_scenario_loads() -> None:
    names = scenario_names()
    assert {"default", "reject_symbol", "partial_fill", "timeout_then_fill", "stale_quote"} <= set(
        names
    )
    for name in names:
        assert isinstance(Scenario.from_yaml(scenario_path(name)), Scenario)


# --------------------------------------------------------------------------- order rules


def test_latency_measured_by_a_linear_feed() -> None:
    m = linear()
    m.scenario = Scenario(latency_seconds=30)
    o = buy(m, "l", qty="1")
    sim(m).advance(timedelta(seconds=10))
    assert m.get_order(o.order_id).status == "open"
    sim(m).advance(timedelta(seconds=25))
    f = m.get_order(o.order_id)
    assert f.status == "filled" and f.avg_fill_price == Decimal("100.5")


def test_a_cancelled_latency_order_never_fills() -> None:
    m = linear()
    m.scenario = Scenario(latency_seconds=30)
    o = buy(m, "lc")
    m.cancel_order(o.order_id)
    sim(m).advance(timedelta(seconds=60))
    c = m.get_order(o.order_id)
    assert c.status == "cancelled" and c.filled_qty == 0
    assert c.updated_at == T0 and m.get_positions() == []
    m.cancel_order(o.order_id)  # cancelling a terminal order changes nothing
    assert m.get_order(o.order_id) == c


def test_idempotent_on_the_client_order_id() -> None:
    m = linear()
    first = buy(m, "same")
    sim(m).advance(timedelta(minutes=5))
    again = buy(m, "same", qty="9")
    assert again == first
    assert len(m.get_positions()) == 1 and m.get_positions()[0].qty == Decimal("0.5")


def test_order_ids_count_up() -> None:
    m = linear()
    assert [buy(m, f"c{i}").order_id for i in range(3)] == ["mock-1", "mock-2", "mock-3"]


@pytest.mark.parametrize("qty", ["0", "-1"])
def test_a_non_positive_quantity_is_rejected(qty: str) -> None:
    assert buy(linear(), "z", qty=qty).status == "rejected"


def test_a_sell_without_a_position_is_rejected() -> None:
    m = linear()
    assert sell(m, "s").status == "rejected"
    assert m.cash == Decimal(100_000)


def test_a_buy_beyond_the_cash_is_rejected() -> None:
    m = MockAdapter(clock=SimClock(T0), price_feed=lambda s, t: 100.0, initial_cash="50")
    assert buy(m, "big", qty="1").status == "rejected"
    assert m.cash == Decimal(50)


def test_round_trip_arithmetic_and_cost_basis() -> None:
    m = MockAdapter(clock=SimClock(T0), price_feed=lambda s, t: 100.0)
    buy(m, "b1", qty="2")
    m.price_feed = lambda s, t: 110.0
    buy(m, "b2", qty="2")
    pos = m.get_positions()[0]
    assert pos.qty == Decimal(4) and pos.avg_cost == Decimal(105)
    assert pos.market_value == Decimal(440)
    s = sell(m, "s1", qty="3")
    assert s.status == "filled" and s.filled_qty == Decimal(3)
    assert s.fee == Decimal(330) * Decimal("0.001")
    left = m.get_positions()[0]
    assert left.qty == Decimal(1) and left.avg_cost == Decimal(105)
    cash = (
        Decimal(100_000)
        - Decimal(200) * Decimal("1.001")
        - Decimal(220) * Decimal("1.001")
        + Decimal(330) * Decimal("0.999")
    )
    assert m.cash == cash
    bal = m.get_balance()
    assert bal.cash == cash and bal.equity == cash + Decimal(110)


def test_a_sell_larger_than_the_position_sells_what_is_held() -> None:
    m = MockAdapter(clock=SimClock(T0), price_feed=lambda s, t: 100.0)
    buy(m, "b", qty="1")
    s = sell(m, "s", qty="3")
    assert s.status == "partially_filled" and s.filled_qty == Decimal(1)
    assert s.fee == Decimal(100) * Decimal("0.001")
    assert m.get_positions() == []


def test_fee_rate_from_the_scenario() -> None:
    m = linear()
    m.scenario = Scenario(fee_rate=0.002)
    o = buy(m, "fee", qty="2")
    assert o.fee == Decimal(2) * Decimal(100) * Decimal("0.002")
    assert m.cash == Decimal(100_000) - Decimal(200) - o.fee


def test_equity_identity_holds_after_every_order(make_mock_adapter: MakeMock) -> None:
    m = make_mock_adapter("default")
    script: list[tuple[Side, str, str]] = [
        ("buy", "BTC/USDT", "0.3"),
        ("buy", "ETH/USDT", "2"),
        ("sell", "BTC/USDT", "0.1"),
    ]
    for i, (side, symbol, qty) in enumerate(script):
        m.place_order(OrderRequest(symbol, side, Decimal(qty), f"id{i}"))
        sim(m).advance(timedelta(days=1))
        bal = m.get_balance()
        assert bal.equity == bal.cash + sum(p.market_value for p in m.get_positions())


# --------------------------------------------------------------------------- scripted failures


@pytest.mark.parametrize(
    "method",
    [
        "get_bars",
        "get_quote",
        "get_positions",
        "get_balance",
        "cancel_order",
        "get_order",
        "get_open_orders",
    ],
)
def test_scripted_failure_for_each_method(method: str, make_mock_adapter: MakeMock) -> None:
    m = make_mock_adapter("default", fail_calls=[method])
    o = buy(m, "x")
    calls: dict[str, Callable[[], Any]] = {
        "get_bars": lambda: m.get_bars("BTC/USDT", "1d", SIM_START - timedelta(days=5), SIM_START),
        "get_quote": lambda: m.get_quote("BTC/USDT"),
        "get_positions": m.get_positions,
        "get_balance": m.get_balance,
        "cancel_order": lambda: m.cancel_order(o.order_id),
        "get_order": lambda: m.get_order(o.order_id),
        "get_open_orders": m.get_open_orders,
    }
    with pytest.raises(AdapterError, match=f"scripted failure in {method}"):
        calls[method]()
    calls[method]()  # consumed: the next call succeeds
    assert m.scenario.fail_calls == []


def test_failures_are_consumed_in_order_by_the_method_they_name() -> None:
    m = linear()
    m.scenario = Scenario(fail_calls=["get_balance", "place_order"])
    assert buy(m, "a").status == "filled"  # the head of the list names get_balance, not this
    with pytest.raises(AdapterError, match="get_balance"):
        m.get_balance()
    with pytest.raises(AdapterError, match="place_order"):
        buy(m, "b")
    assert buy(m, "b").status == "filled"
    assert m.get_balance().cash < Decimal(100_000)


# --------------------------------------------------------------------------- drift and helpers


def test_drift_changes_the_broker_position_without_an_order() -> None:
    m = linear()
    buy(m, "d", qty="1")
    cash = m.cash
    assert m.drift("BTC/USDT", "0.5") == Decimal("1.5")
    assert m.cash == cash
    assert m.drift("BTC/USDT", -5) == 0
    assert m.get_positions() == []
    assert m.drift("ETH/USDT", Decimal(2)) == Decimal(2)
    assert m.get_positions()[0].avg_cost == Decimal(100)


def test_set_position_forces_a_broker_side_position() -> None:
    m = linear()
    m.set_position("SOL/USDT", "3", 20)
    pos = m.get_positions()
    assert [(p.symbol, p.qty, p.avg_cost) for p in pos] == [("SOL/USDT", Decimal(3), Decimal(20))]


def test_get_bars_slices_the_window(make_mock_adapter: MakeMock) -> None:
    m = make_mock_adapter("default")
    start = SIM_START - timedelta(days=4)
    frame = m.get_bars("BTC/USDT", "1d", start, SIM_START)
    assert len(frame) == 5
    assert frame.index.min() == pd.Timestamp(start) and frame.index.max() == pd.Timestamp(SIM_START)
    with pytest.raises(AdapterError, match="no bars for DOGE/USDT"):
        m.get_bars("DOGE/USDT", "1d", start, SIM_START)


def test_unknown_orders_are_errors() -> None:
    m = linear()
    with pytest.raises(AdapterError, match="unknown order nope"):
        m.get_order("nope")
    with pytest.raises(AdapterError, match="unknown order nope"):
        m.cancel_order("nope")


def test_market_meta_and_calendar() -> None:
    meta = MarketMeta("BTC/USDT", min_notional=5, lot_step=0.001, tick_size=0.1, taker_fee=0.0)
    m = MockAdapter(clock=SimClock(T0), price_feed=lambda s, t: 1.0, meta={"BTC/USDT": meta})
    assert m.market_meta("BTC/USDT") == meta
    assert m.market_meta("ETH/USDT") == default_meta("ETH/USDT", "crypto")
    assert m.is_open(T0) and m.next_open(T0) > T0
    eq = MockAdapter(
        market="equities",
        clock=SimClock(T0),
        price_feed=lambda s, t: 1.0,
        calendar=nyse_calendar(),
    )
    saturday = datetime(2025, 6, 7, 15, tzinfo=UTC)
    assert eq.is_open(T0) and not eq.is_open(saturday)
    assert eq.next_open(saturday) == datetime(2025, 6, 9, 13, 30, tzinfo=UTC)
    assert eq.market_meta("AAPL").min_notional == 1.0


# --------------------------------------------------------------------------- scenario files


def test_scenario_from_yaml_reads_every_field(tmp_path: Path) -> None:
    path = tmp_path / "s.yaml"
    path.write_text(
        "reject_symbols: [ETH/USDT]\nreject_every_nth: 3\npartial_fill_fraction: 0.5\n"
        "timeout_symbols: [SOL/USDT]\nlatency_seconds: 2.5\nstale_quote_seconds: 60\n"
        "fail_calls: [get_quote]\nfee_rate: 0.0005\n",
        encoding="utf-8",
    )
    sc = Scenario.from_yaml(path)
    assert sc == Scenario(
        reject_symbols=["ETH/USDT"],
        reject_every_nth=3,
        partial_fill_fraction=0.5,
        timeout_symbols=["SOL/USDT"],
        latency_seconds=2.5,
        stale_quote_seconds=60,
        fail_calls=["get_quote"],
        fee_rate=0.0005,
    )
    path.write_text("", encoding="utf-8")
    assert Scenario.from_yaml(path) == Scenario()


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("reject_symbol: [ETH/USDT]\n", "unknown scenario key.*reject_symbol"),
        ("reject_every_nth: two\n", "'reject_every_nth' has the wrong type"),
        ("reject_every_nth: true\n", "'reject_every_nth' has the wrong type"),
        ("reject_symbols: ETH/USDT\n", "'reject_symbols' has the wrong type"),
        ("reject_symbols: [1, 2]\n", "'reject_symbols' has the wrong type"),
        ("fee_rate: cheap\n", "'fee_rate' has the wrong type"),
        ("partial_fill_fraction: 0\n", r"partial_fill_fraction must be in \(0, 1\]"),
        ("partial_fill_fraction: 1.5\n", r"partial_fill_fraction must be in \(0, 1\]"),
        ("reject_every_nth: -1\n", "reject_every_nth must be >= 0"),
        ("latency_seconds: -1\n", "must be >= 0"),
        ("stale_quote_seconds: -5\n", "must be >= 0"),
        ("fee_rate: -0.1\n", "fee_rate must be >= 0"),
        ("- a\n- b\n", "must be a YAML mapping"),
        ("key: [unclosed\n", "cannot read mock scenario"),
    ],
)
def test_bad_scenario_files_name_the_problem(tmp_path: Path, text: str, match: str) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        Scenario.from_yaml(path)


def test_a_missing_scenario_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read mock scenario"):
        Scenario.from_yaml(tmp_path / "missing.yaml")


def test_load_scenario_returns_a_copy_the_adapter_can_consume() -> None:
    first = load_scenario("place_order_fails_once")
    first.fail_calls.pop()
    assert load_scenario("place_order_fails_once").fail_calls == ["place_order"]


# --------------------------------------------------------------------------- BarPriceFeed


def _daily(symbols: tuple[str, ...], n: int = 5) -> dict[str, pd.DataFrame]:
    idx = pd.date_range("2025-01-01", periods=n, freq="1D", tz="UTC", name="ts")
    out = {}
    for k, s in enumerate(symbols):
        close = [100.0 + 10 * k + i for i in range(n)]
        out[s] = pd.DataFrame({"close": close, "timeframe": ["1d"] * n}, index=idx)
    return out


def test_bar_price_feed_serves_the_last_closed_bar_without_lookahead() -> None:
    feed = BarPriceFeed(_daily(("BTC/USDT", "ETH/USDT")))
    t0 = datetime(2025, 1, 1, tzinfo=UTC)
    assert feed("BTC/USDT", t0 + timedelta(days=1)) == 100.0  # first bar closes at its close time
    assert feed("BTC/USDT", t0 + timedelta(days=2, hours=5)) == 101.0  # not the open bar's close
    assert feed("ETH/USDT", t0 + timedelta(days=30)) == 114.0
    with pytest.raises(AdapterError, match="no closed bar"):
        feed("BTC/USDT", t0 + timedelta(hours=23))
    with pytest.raises(AdapterError, match="no bars for SOL/USDT"):
        feed("SOL/USDT", t0 + timedelta(days=2))


def test_bar_price_feed_bar_length() -> None:
    bare = {s: f.drop(columns="timeframe") for s, f in _daily(("BTC/USDT",)).items()}
    with pytest.raises(ConfigError, match="cannot tell the bar length"):
        BarPriceFeed(bare)
    t0 = datetime(2025, 1, 1, tzinfo=UTC)
    assert BarPriceFeed(bare, bar_seconds=0)("BTC/USDT", t0) == 100.0
    assert BarPriceFeed(bare, bar_seconds=3600)("BTC/USDT", t0 + timedelta(hours=1)) == 100.0


def test_bar_price_feed_refuses_bad_frames() -> None:
    frames = _daily(("BTC/USDT",))
    with pytest.raises(ConfigError, match="has no close column"):
        BarPriceFeed({"BTC/USDT": frames["BTC/USDT"].drop(columns="close")})
    naive = frames["BTC/USDT"].copy()
    naive.index = pd.DatetimeIndex(naive.index).tz_localize(None)
    with pytest.raises(ConfigError, match="naive index"):
        BarPriceFeed({"BTC/USDT": naive})


def test_bar_price_feed_sorts_its_input() -> None:
    frame = _daily(("BTC/USDT",))["BTC/USDT"].iloc[::-1]
    feed = BarPriceFeed({"BTC/USDT": frame})
    assert feed("BTC/USDT", datetime(2025, 1, 3, tzinfo=UTC)) == 101.0
