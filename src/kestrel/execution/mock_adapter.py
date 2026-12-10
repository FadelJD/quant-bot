"""Deterministic, scriptable mock adapter for tests, the backtester, and simulated paper runs.

Scenarios inject rejections (by symbol or every nth order), partial fills, timeouts (orders that
stay open until :meth:`MockAdapter.settle_open`), order latency in simulated seconds, stale
quotes, scripted failures per method and a fee rate. Scenarios load from YAML
(:meth:`Scenario.from_yaml`). Prices come from an injected feed; :class:`BarPriceFeed` serves the
last closed bar's close from in-memory frames in O(log n).

Money and quantities are :class:`~decimal.Decimal` throughout; the feed's float price, the
initial cash and the scenario's fractions are converted once, on the way in
(:func:`~kestrel.execution.money.to_decimal`).
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import pandas as pd
import yaml

from kestrel.clock import Clock, ensure_utc
from kestrel.config import TIMEFRAME_SECONDS
from kestrel.data.calendar import MarketCalendar, calendar_for
from kestrel.errors import AdapterError, ConfigError
from kestrel.execution.money import Number, to_decimal
from kestrel.execution.protocol import Balance, Order, OrderRequest, OrderStatus, Position, Quote
from kestrel.types import MarketMeta, default_meta

PriceFeed = Callable[[str, datetime], float]
"""``(symbol, ts) -> price`` used by :class:`MockAdapter` for fills and marks."""

_HALF_SPREAD_DOWN = Decimal("0.9998")
_HALF_SPREAD_UP = Decimal("1.0002")


@dataclass
class Scenario:
    """Scripted behaviours. Lists are consumed in order; empty means normal behaviour."""

    reject_symbols: list[str] = field(default_factory=list)
    """Orders for these symbols are rejected."""
    reject_every_nth: int = 0
    """Every nth order (1-based count across the run) is rejected; 0 turns it off."""
    partial_fill_fraction: float = 1.0
    """Fraction of each order that fills (``partially_filled`` below 1)."""
    timeout_symbols: list[str] = field(default_factory=list)
    """Orders for these symbols stay ``open`` until :meth:`MockAdapter.settle_open` is called."""
    latency_seconds: float = 0.0
    """Orders stay ``open`` for this many simulated seconds, then fill at the price at that time."""
    stale_quote_seconds: int = 0
    """Quotes are stamped this many seconds before ``clock.now()``."""
    fail_calls: list[str] = field(default_factory=list)
    """Method names that raise ``AdapterError`` on their next call (consumed one at a time)."""
    fee_rate: float = 0.001
    """Fee as a fraction of fill notional."""

    def __post_init__(self) -> None:
        """Validate ranges so a bad scenario fails at load time, not mid-run."""
        if not 0 < self.partial_fill_fraction <= 1:
            raise ConfigError("scenario partial_fill_fraction must be in (0, 1]")
        if self.reject_every_nth < 0:
            raise ConfigError("scenario reject_every_nth must be >= 0")
        if self.latency_seconds < 0 or self.stale_quote_seconds < 0:
            raise ConfigError("scenario latency_seconds and stale_quote_seconds must be >= 0")
        if self.fee_rate < 0:
            raise ConfigError("scenario fee_rate must be >= 0")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], source: str = "<dict>") -> Scenario:
        """Build a scenario from a mapping, naming any unknown or mistyped key.

        Args:
            raw: Scenario fields.
            source: Where the mapping came from, for error messages.

        Returns:
            The scenario.

        Raises:
            ConfigError: For unknown keys or values of the wrong type.
        """
        known = {f.name: f for f in fields(cls)}
        unknown = sorted(set(raw) - set(known))
        if unknown:
            raise ConfigError(
                f"{source}: unknown scenario key(s) {unknown}; valid keys: {sorted(known)}"
            )
        list_keys = {"reject_symbols", "timeout_symbols", "fail_calls"}
        for key, value in raw.items():
            if key in list_keys:
                ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
            elif key in {"reject_every_nth", "stale_quote_seconds"}:
                ok = isinstance(value, int) and not isinstance(value, bool)
            else:
                ok = isinstance(value, int | float) and not isinstance(value, bool)
            if not ok:
                raise ConfigError(f"{source}: scenario key {key!r} has the wrong type: {value!r}")
        kwargs: dict[str, Any] = {k: list(v) if isinstance(v, list) else v for k, v in raw.items()}
        return cls(**kwargs)

    @classmethod
    def from_yaml(cls, path: Path | str) -> Scenario:
        """Load a scenario from a YAML mapping of the fields above.

        Args:
            path: YAML file.

        Returns:
            The scenario.

        Raises:
            ConfigError: If the file is missing, not a mapping, or has unknown or mistyped keys.
        """
        p = Path(path)
        try:
            raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise ConfigError(f"cannot read mock scenario {p}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"{p}: a mock scenario must be a YAML mapping")
        return cls.from_dict(raw, source=str(p))


class BarPriceFeed:
    """``(symbol, ts) -> close`` of the newest bar that has closed by ``ts`` (no lookahead).

    Frames are indexed by bar open time (the canonical OHLCV frame). A bar that opens at ``t``
    closes at ``t + bar``, so at ``ts`` the newest known close is that of the last bar with
    ``t + bar <= ts``. Each lookup is a binary search, O(log n), with no refetching (prepares the
    D25 fix in ``kestrel run``).
    """

    def __init__(
        self, frames: Mapping[str, pd.DataFrame], *, bar_seconds: int | None = None
    ) -> None:
        """Index the frames once.

        Args:
            frames: Symbol to OHLCV frame (UTC ``DatetimeIndex`` of bar open times, ``close``).
            bar_seconds: Bar length. ``None`` reads it from the frame's ``timeframe`` column;
                pass ``0`` when the index already holds close times.

        Raises:
            ConfigError: If a frame has no ``close`` column, or the bar length is not given and
                cannot be read from the frame.
        """
        self._close_ns: dict[str, list[int]] = {}
        self._close: dict[str, list[float]] = {}
        for symbol, frame in frames.items():
            if "close" not in frame.columns:
                raise ConfigError(f"BarPriceFeed: frame for {symbol} has no close column")
            bar = bar_seconds if bar_seconds is not None else _frame_bar_seconds(symbol, frame)
            index = pd.DatetimeIndex(frame.index)
            if index.tz is None:
                raise ConfigError(f"BarPriceFeed: frame for {symbol} has a naive index")
            ordered = frame.sort_index()
            opens = pd.DatetimeIndex(ordered.index).as_unit("ns").asi8.tolist()
            step = bar * 1_000_000_000
            self._close_ns[symbol] = [t + step for t in opens]
            self._close[symbol] = ordered["close"].to_numpy(dtype="float64").tolist()

    def __call__(self, symbol: str, ts: datetime) -> float:
        """Close of the newest bar closed at or before ``ts``.

        Args:
            symbol: A symbol present in the frames.
            ts: Timezone-aware instant.

        Returns:
            The close price.

        Raises:
            AdapterError: For an unknown symbol, or when no bar has closed by ``ts``.
        """
        closes = self._close_ns.get(symbol)
        if closes is None:
            raise AdapterError(f"mock price feed: no bars for {symbol}")
        now_ns = pd.Timestamp(ensure_utc(ts)).as_unit("ns").value
        i = bisect_right(closes, now_ns) - 1
        if i < 0:
            raise AdapterError(f"mock price feed: no closed bar for {symbol} at {ts.isoformat()}")
        return self._close[symbol][i]


def _frame_bar_seconds(symbol: str, frame: pd.DataFrame) -> int:
    if "timeframe" in frame.columns and len(frame):
        tf = str(frame["timeframe"].iloc[0])
        if tf in TIMEFRAME_SECONDS:
            return TIMEFRAME_SECONDS[tf]
    raise ConfigError(
        f"BarPriceFeed: cannot tell the bar length of {symbol}; pass bar_seconds "
        "(0 when the index holds close times)"
    )


@dataclass
class _Pending:
    """An order waiting for its simulated latency to pass."""

    req: OrderRequest
    due: datetime


class MockAdapter:
    """In-memory broker with a scripted scenario."""

    market: Literal["crypto", "equities"]
    name = "mock"

    def __init__(
        self,
        *,
        market: Literal["crypto", "equities"] = "crypto",
        clock: Clock,
        price_feed: PriceFeed,
        bars: dict[str, pd.DataFrame] | None = None,
        initial_cash: Number = 100_000.0,
        scenario: Scenario | None = None,
        calendar: MarketCalendar | None = None,
        meta: dict[str, MarketMeta] | None = None,
    ) -> None:
        """Create a mock broker.

        Args:
            market: Which market rules to mimic.
            clock: Time source.
            price_feed: ``(symbol, ts) -> price`` used for fills and marks, for example
                :class:`BarPriceFeed`.
            bars: Optional frames served by :meth:`get_bars`.
            initial_cash: Starting cash.
            scenario: Scripted behaviours.
            calendar: Market calendar; defaults by market.
            meta: Per-symbol metadata; defaults by market.
        """
        self.market = market
        self.clock = clock
        self.price_feed = price_feed
        self.bars = bars or {}
        self.cash = to_decimal(initial_cash)
        self.scenario = scenario or Scenario()
        self.calendar = calendar or calendar_for(market)
        self._meta = meta or {}
        self._positions: dict[str, tuple[Decimal, Decimal]] = {}
        self._orders: dict[str, Order] = {}
        self._by_client: dict[str, str] = {}
        self._pending: dict[str, _Pending] = {}
        self._n = 0
        self.calls: list[str] = []

    # ------------------------------------------------------------------ helpers

    def _maybe_fail(self, method: str) -> None:
        self.calls.append(method)
        if self.scenario.fail_calls and self.scenario.fail_calls[0] == method:
            self.scenario.fail_calls.pop(0)
            raise AdapterError(f"mock: scripted failure in {method}")

    def _price(self, symbol: str, at: datetime | None = None) -> Decimal:
        return to_decimal(self.price_feed(symbol, at or self.clock.now()))

    def _settle_due(self) -> None:
        """Fill orders whose simulated latency has passed, at the price when they came due."""
        now = self.clock.now()
        for oid, pending in sorted(self._pending.items(), key=lambda kv: kv[1].due):
            if pending.due <= now:
                del self._pending[oid]
                self._refill(oid, pending.req, pending.due)

    def set_position(self, symbol: str, qty: Number, avg_cost: Number) -> None:
        """Force a broker-side position (to simulate drift).

        Args:
            symbol: Symbol.
            qty: New quantity.
            avg_cost: New average cost.
        """
        self._positions[symbol] = (to_decimal(qty), to_decimal(avg_cost))

    def drift(self, symbol: str, delta_qty: Number) -> Decimal:
        """Change a broker-side position without an order, as an outside actor would.

        Cash is untouched, so the broker's equity moves too; the reconciler should notice.

        Args:
            symbol: Symbol.
            delta_qty: Quantity to add (negative to remove); the result is floored at zero.

        Returns:
            The new broker-side quantity.
        """
        q0, c0 = self._positions.get(symbol, (Decimal(0), Decimal(0)))
        q1 = max(q0 + to_decimal(delta_qty), Decimal(0))
        cost = c0 if q0 > 0 else self._price(symbol)
        self._positions[symbol] = (q1, cost if q1 > 0 else Decimal(0))
        return q1

    def _order(
        self,
        oid: str,
        req: OrderRequest,
        status: OrderStatus,
        now: datetime,
        *,
        filled: Decimal | None = None,
        price: Decimal | None = None,
        fee: Decimal | None = None,
    ) -> Order:
        return Order(
            oid,
            req.client_order_id,
            req.symbol,
            req.side,
            req.qty,
            filled if filled is not None else Decimal(0),
            price,
            status,
            now,
            now,
            fee if fee is not None else Decimal(0),
        )

    # ------------------------------------------------------------------ protocol

    def is_open(self, ts: datetime) -> bool:
        """Delegate to the calendar."""
        return self.calendar.is_open(ts)

    def next_open(self, ts: datetime) -> datetime:
        """Delegate to the calendar."""
        return self.calendar.next_open(ts)

    def get_bars(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Slice the configured frames."""
        self._maybe_fail("get_bars")
        frame = self.bars.get(symbol)
        if frame is None:
            raise AdapterError(f"mock: no bars for {symbol}")
        s, e = pd.Timestamp(ensure_utc(start)), pd.Timestamp(ensure_utc(end))
        return frame[(frame.index >= s) & (frame.index <= e)]

    def get_quote(self, symbol: str) -> Quote:
        """Quote around the feed price with a 2 bps half-spread; possibly stale."""
        self._maybe_fail("get_quote")
        ts = self.clock.now() - timedelta(seconds=self.scenario.stale_quote_seconds)
        p = self._price(symbol, ts)
        return Quote(symbol, p * _HALF_SPREAD_DOWN, p * _HALF_SPREAD_UP, ts)

    def get_positions(self) -> list[Position]:
        """Open positions marked at the feed price."""
        self._maybe_fail("get_positions")
        self._settle_due()
        out = []
        for s, (q, c) in sorted(self._positions.items()):
            if q > 0:
                out.append(Position(s, q, c, q * self._price(s)))
        return out

    def get_balance(self) -> Balance:
        """Cash plus marked positions."""
        self._maybe_fail("get_balance")
        self._settle_due()
        mv = sum((q * self._price(s) for s, (q, _) in self._positions.items() if q > 0), Decimal(0))
        return Balance(self.cash, self.cash + mv)

    def place_order(self, req: OrderRequest) -> Order:
        """Fill at the feed price unless the scenario says otherwise. Idempotent on client id."""
        self._maybe_fail("place_order")
        self._settle_due()
        if req.client_order_id in self._by_client:
            return self._orders[self._by_client[req.client_order_id]]
        self._n += 1
        now = self.clock.now()
        oid = f"mock-{self._n}"
        rejected = req.symbol in self.scenario.reject_symbols or (
            self.scenario.reject_every_nth > 0 and self._n % self.scenario.reject_every_nth == 0
        )
        if rejected or req.qty <= 0:
            order = self._order(oid, req, "rejected", now)
        elif req.symbol in self.scenario.timeout_symbols:
            order = self._order(oid, req, "open", now)
        elif self.scenario.latency_seconds > 0:
            due = now + timedelta(seconds=self.scenario.latency_seconds)
            self._pending[oid] = _Pending(req, due)
            order = self._order(oid, req, "open", now)
        else:
            order = self._fill(oid, req, now)
        self._orders[oid] = order
        self._by_client[req.client_order_id] = oid
        return order

    def _fill(self, oid: str, req: OrderRequest, now: datetime) -> Order:
        price = self._price(req.symbol, now)
        qty = req.qty * to_decimal(self.scenario.partial_fill_fraction)
        fee_rate = to_decimal(self.scenario.fee_rate)
        q0, c0 = self._positions.get(req.symbol, (Decimal(0), Decimal(0)))
        if req.side == "buy":
            fee = qty * price * fee_rate
            cost = qty * price + fee
            if cost > self.cash:
                return self._order(oid, req, "rejected", now)
            self.cash -= cost
            new_q = q0 + qty
            self._positions[req.symbol] = (new_q, (q0 * c0 + qty * price) / new_q)
        else:
            if q0 <= 0:
                return self._order(oid, req, "rejected", now)
            qty = min(qty, q0)
            fee = qty * price * fee_rate
            self.cash += qty * price - fee
            self._positions[req.symbol] = (q0 - qty, c0 if q0 - qty > 0 else Decimal(0))
        status: OrderStatus = "filled" if qty == req.qty else "partially_filled"
        return self._order(oid, req, status, now, filled=qty, price=price, fee=fee)

    def settle_open(self) -> None:
        """Fill every open order now (simulates a delayed fill after a timeout)."""
        for oid, o in list(self._orders.items()):
            if o.status == "open":
                self._pending.pop(oid, None)
                req = OrderRequest(o.symbol, o.side, o.qty, o.client_order_id)
                self._refill(oid, req, self.clock.now())

    def _refill(self, oid: str, req: OrderRequest, at: datetime) -> None:
        """Fill a resting order at ``at``, keeping its original submission time."""
        submitted = self._orders[oid].submitted_at
        self._orders[oid] = replace(self._fill(oid, req, at), submitted_at=submitted)

    def cancel_order(self, order_id: str) -> None:
        """Cancel an open order."""
        self._maybe_fail("cancel_order")
        self._settle_due()
        o = self._orders.get(order_id)
        if o is None:
            raise AdapterError(f"mock: unknown order {order_id}")
        if not o.terminal:
            self._pending.pop(order_id, None)
            self._orders[order_id] = Order(
                o.order_id,
                o.client_order_id,
                o.symbol,
                o.side,
                o.qty,
                o.filled_qty,
                o.avg_fill_price,
                "cancelled",
                o.submitted_at,
                self.clock.now(),
                o.fee,
            )

    def get_order(self, order_id: str) -> Order:
        """Look up an order."""
        self._maybe_fail("get_order")
        self._settle_due()
        if order_id not in self._orders:
            raise AdapterError(f"mock: unknown order {order_id}")
        return self._orders[order_id]

    def get_open_orders(self) -> list[Order]:
        """Non-terminal orders."""
        self._maybe_fail("get_open_orders")
        self._settle_due()
        return [o for o in self._orders.values() if not o.terminal]

    def market_meta(self, symbol: str) -> MarketMeta:
        """Configured or default metadata."""
        return self._meta.get(symbol, default_meta(symbol, self.market))
