"""Alpaca adapter, paper only: US equities (and crypto) through ``alpaca-py``.

The trading base URL must equal :data:`~kestrel.execution.safety.ALPACA_PAPER_URL` before the SDK
client exists. The client is built with ``TradingClient(key, secret, paper=True)`` and no
``url_override`` (``alpaca/trading/client.py`` lines 53-86 select ``BaseURL.TRADING_PAPER``), and
its base URL is checked again afterwards and before every order. No URL is read from
configuration.

API surface used, verified against the installed alpaca-py 0.45.0 on 2026-12-10 (file paths under
``site-packages/alpaca``):

- ``TradingClient.submit_order``, ``get_orders(GetOrdersRequest)``, ``get_order_by_id``,
  ``get_order_by_client_id``, ``cancel_order_by_id``, ``get_all_positions``, ``get_account``,
  ``get_asset`` (``trading/client.py``);
- ``MarketOrderRequest(symbol, qty, side, time_in_force, client_order_id)`` with ``qty`` typed
  ``float`` and ``GetOrdersRequest(status, limit)`` (``trading/requests.py`` lines 205-226 and
  352-388);
- ``OrderSide.BUY/SELL``, ``TimeInForce.DAY/GTC/IOC``, ``OrderStatus``, ``QueryOrderStatus.OPEN``
  (``trading/enums.py`` lines 190-242, 346-368, 479-482);
- ``Order`` fields ``id, client_order_id, symbol, side, qty, filled_qty, filled_avg_price, status,
  submitted_at, updated_at``; ``Position`` fields ``symbol, qty, avg_entry_price, market_value``;
  ``TradeAccount`` fields ``cash, equity``; ``Asset`` fields ``fractionable, min_trade_increment,
  price_increment`` (``trading/models.py``);
- ``StockLatestQuoteRequest(symbol_or_symbols, feed=DataFeed.IEX)``,
  ``CryptoLatestQuoteRequest`` and ``Quote`` fields ``bid_price, ask_price, timestamp``
  (``data/requests.py``, ``data/models/quotes.py``, ``data/enums.py``);
- ``APIError.status_code`` (``common/exceptions.py``).

Equities: market orders only, time in force ``day``, fractional quantities allowed for market
orders, never submitted while :meth:`AlpacaAdapter.is_open` is false. Crypto: ``gtc`` (or ``ioc``
when asked) and symbols like ``BTC/USD``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, TypeVar

import pandas as pd

from kestrel.clock import Clock, RealClock, ensure_utc
from kestrel.data.calendar import CryptoCalendar, MarketCalendar, NyseCalendar
from kestrel.data.fetchers import AlpacaSource
from kestrel.errors import AdapterError, RegionBlockedError, raise_if_region_blocked
from kestrel.execution.money import to_decimal, to_float
from kestrel.execution.protocol import Balance, Order, OrderRequest, OrderStatus, Position, Quote
from kestrel.execution.safety import (
    ALPACA_PAPER_URL,
    assert_alpaca_client,
    assert_paper_endpoint,
    venue_client_order_id,
)
from kestrel.types import MarketMeta, default_meta

T = TypeVar("T")

OPEN_ORDERS_LIMIT = 500
"""Page size for open orders; alpaca-py's ``GetOrdersRequest.limit`` (server maximum is an owner
check)."""

CRYPTO_QUOTES: tuple[str, ...] = ("USDT", "USDC", "USD", "BTC")
"""Quote currencies used to restore the slash in crypto position symbols (``BTCUSD`` ->
``BTC/USD``)."""

_STATUS: dict[str, OrderStatus] = {
    # alpaca/trading/enums.py lines 226-242
    "new": "new",
    "pending_new": "new",
    "accepted": "open",
    "accepted_for_bidding": "open",
    "pending_cancel": "open",
    "pending_replace": "open",
    "done_for_day": "open",
    "calculated": "open",
    "stopped": "open",
    "suspended": "open",
    "partially_filled": "partially_filled",
    "filled": "filled",
    "canceled": "cancelled",
    "replaced": "cancelled",
    "expired": "expired",
    "rejected": "rejected",
}


def _status_code(exc: BaseException) -> int | None:
    """HTTP status of an alpaca-py ``APIError`` (or a test double), else ``None``."""
    try:
        value = getattr(exc, "status_code", None)
    except Exception:  # noqa: BLE001 - an SDK property failing while probing is not a status
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class AlpacaAdapter:
    """US equities (and crypto) paper trading through ``alpaca-py``."""

    def __init__(
        self,
        key_id: str,
        secret: str,
        *,
        market: Literal["crypto", "equities"] = "equities",
        base_url: str = ALPACA_PAPER_URL,
        trading_client: Any | None = None,
        data_client: Any | None = None,
        clock: Clock | None = None,
        calendar: MarketCalendar | None = None,
    ) -> None:
        """Create the adapter; the paper endpoint is checked before the SDK client exists.

        Args:
            key_id: Paper API key id (``APCA_API_KEY_ID``, from the environment only).
            secret: Paper secret (``APCA_API_SECRET_KEY``).
            market: ``equities`` or ``crypto``.
            base_url: Must equal :data:`ALPACA_PAPER_URL` exactly. It exists so the safety checks
                can prove every other URL is refused; no configuration field feeds it.
            trading_client: Injected ``TradingClient``-like object for tests (still checked).
            data_client: Injected market data client for tests.
            clock: Time source for the market-hours check; defaults to the wall clock.
            calendar: Market calendar; defaults to NYSE for equities, 24/7 for crypto.

        Raises:
            ConfigError: If ``base_url`` is not the paper endpoint, or the trading client does not
                point at it.
        """
        assert_paper_endpoint(base_url, provider="alpaca")
        self.market: Literal["crypto", "equities"] = market
        self.name = "alpaca:paper"
        self.base_url = ALPACA_PAPER_URL
        self.clock: Clock = clock or RealClock()
        if trading_client is None:
            from alpaca.trading.client import TradingClient

            trading_client = TradingClient(key_id, secret, paper=True)
        assert_alpaca_client(trading_client)
        self.client = trading_client
        self._source = AlpacaSource(market, key_id, secret, client=data_client)
        self.calendar: MarketCalendar = calendar or (
            NyseCalendar() if market == "equities" else CryptoCalendar()
        )
        self._cid_by_venue: dict[str, str] = {}

    # ------------------------------------------------------------------ errors

    def _translate(self, exc: BaseException, action: str) -> AdapterError:
        """Map an alpaca-py exception to a readable :class:`AdapterError`."""
        try:
            raise_if_region_blocked(exc, "alpaca")
        except RegionBlockedError:
            raise
        except Exception:  # noqa: BLE001 - probing an SDK error must never mask the error itself
            pass
        text = str(exc)
        low = text.lower()
        where = f"alpaca paper: {action}"
        if "pattern day" in low or "40310100" in low:
            return AdapterError(
                f"{where}: refused under pattern-day-trader protection (four or more day trades "
                f"in five business days with under $25,000 equity); trade daily bars ({text})"
            )
        if "insufficient" in low and ("buying power" in low or "balance" in low or "qty" in low):
            return AdapterError(f"{where}: insufficient funds ({text})")
        status = _status_code(exc)
        if status in (401, 403):
            return AdapterError(
                f"{where}: key rejected (HTTP {status}); check APCA_API_KEY_ID and "
                f"APCA_API_SECRET_KEY are paper keys ({text})"
            )
        if status == 404:
            return AdapterError(f"{where}: not found ({text})")
        if status == 422:
            return AdapterError(f"{where}: invalid order ({text})")
        if isinstance(exc, TimeoutError) or "timed out" in low or "timeout" in low:
            return AdapterError(f"{where}: network timeout ({text})")
        if isinstance(exc, ConnectionError) or "connection" in low:
            return AdapterError(f"{where}: network error ({text})")
        return AdapterError(f"{where}: {type(exc).__name__}: {text}")

    def _call(self, action: str, fn: Callable[..., T], *args: Any) -> T:
        try:
            result = fn(*args)
        except AdapterError:
            raise
        except Exception as exc:
            raise self._translate(exc, action) from exc
        if isinstance(result, dict):
            raise AdapterError(f"alpaca returned raw data for {action}; expected models")
        return result

    # ------------------------------------------------------------------ protocol

    def is_open(self, ts: datetime) -> bool:
        """Regular session check via the calendar (never submit outside regular hours)."""
        return self.calendar.is_open(ts)

    def next_open(self, ts: datetime) -> datetime:
        """Next session open."""
        return self.calendar.next_open(ts)

    def get_bars(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Bars through the market data client."""
        return self._source.fetch(symbol, timeframe, start, end)

    def get_quote(self, symbol: str) -> Quote:
        """Latest quote from the market data client (IEX feed for equities)."""
        try:
            if self.market == "equities":
                from alpaca.data.enums import DataFeed
                from alpaca.data.requests import StockLatestQuoteRequest

                quotes = self._source.client.get_stock_latest_quote(
                    StockLatestQuoteRequest(symbol_or_symbols=symbol, feed=DataFeed.IEX)
                )
            else:
                from alpaca.data.requests import CryptoLatestQuoteRequest

                quotes = self._source.client.get_crypto_latest_quote(
                    CryptoLatestQuoteRequest(symbol_or_symbols=symbol)
                )
            q = quotes[symbol]
        except Exception as exc:
            raise self._translate(exc, f"latest quote {symbol}") from exc
        return Quote(
            symbol, to_decimal(q.bid_price), to_decimal(q.ask_price), ensure_utc(q.timestamp)
        )

    def get_positions(self) -> list[Position]:
        """Open positions (crypto symbols get their slash back: ``BTCUSD`` -> ``BTC/USD``)."""
        raw = self._call("list positions", self.client.get_all_positions)
        return [
            Position(
                self._symbol(str(p.symbol)),
                to_decimal(p.qty),
                to_decimal(p.avg_entry_price),
                to_decimal(p.market_value) if p.market_value is not None else Decimal(0),
            )
            for p in raw
        ]

    def _symbol(self, symbol: str) -> str:
        if self.market != "crypto" or "/" in symbol:
            return symbol
        for quote in CRYPTO_QUOTES:
            if symbol.endswith(quote) and len(symbol) > len(quote):
                return f"{symbol[: -len(quote)]}/{quote}"
        return symbol

    def get_balance(self) -> Balance:
        """Cash and equity from the account."""
        acct = self._call("read account", self.client.get_account)
        if acct.cash is None or acct.equity is None:
            raise AdapterError("alpaca paper: account has no cash or equity figure")
        return Balance(to_decimal(acct.cash), to_decimal(acct.equity))

    def place_order(self, req: OrderRequest) -> Order:
        """Market order, idempotent on the client order id.

        An existing order with the same client id (open or closed) is returned without sending
        anything. Equities are submitted only while the market is open, with time in force
        ``day``; crypto uses ``gtc`` (``ioc`` when asked).

        Raises:
            AdapterError: ``market closed`` outside regular hours; a limit order; a failed lookup
                or submission, with a readable reason.
        """
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest

        venue_cid = venue_client_order_id(req.client_order_id, "alpaca")
        self._cid_by_venue[venue_cid] = req.client_order_id
        existing = self._by_client_id(venue_cid)
        if existing is not None:
            return existing
        if req.order_type != "market":
            raise AdapterError("alpaca paper: market orders only in kestrel v1")
        if req.qty <= 0:
            raise AdapterError("alpaca paper: order quantity must be positive")
        if self.market == "equities":
            if req.time_in_force != "day":
                raise AdapterError("alpaca paper: equities orders use time in force 'day'")
            if not self.is_open(self.clock.now()):
                raise AdapterError("market closed")
            tif = TimeInForce.DAY
        else:
            tif = TimeInForce.IOC if req.time_in_force == "ioc" else TimeInForce.GTC
        assert_alpaca_client(self.client)
        order = MarketOrderRequest(
            symbol=req.symbol,
            qty=to_float(req.qty),
            side=OrderSide.BUY if req.side == "buy" else OrderSide.SELL,
            time_in_force=tif,
            client_order_id=venue_cid,
        )
        try:
            raw = self.client.submit_order(order)
        except Exception as exc:
            if _status_code(exc) == 422 and "client_order_id" in str(exc).lower():
                again = self._by_client_id(venue_cid)
                if again is not None:
                    return again
            raise self._translate(exc, f"submit {req.side} {req.symbol}") from exc
        if isinstance(raw, dict):
            raise AdapterError("alpaca returned raw data for an order; expected a model")
        return self._to_order(raw)

    def _by_client_id(self, venue_cid: str) -> Order | None:
        """The order with this client id, open or closed, or ``None`` when the venue has none."""
        try:
            raw = self.client.get_order_by_client_id(venue_cid)
        except Exception as exc:
            if _status_code(exc) == 404:
                return None
            raise self._translate(exc, "look up order by client id") from exc
        if isinstance(raw, dict):
            raise AdapterError("alpaca returned raw data for an order; expected a model")
        return self._to_order(raw)

    def _to_order(self, raw: Any) -> Order:
        status = str(getattr(raw.status, "value", raw.status)).lower()
        side = str(getattr(raw.side, "value", raw.side)).lower()
        if side not in ("buy", "sell"):
            raise AdapterError(f"alpaca paper: order {raw.id} has side {side!r}")
        venue_cid = str(raw.client_order_id)
        return Order(
            str(raw.id),
            self._cid_by_venue.get(venue_cid, venue_cid),
            self._symbol(str(raw.symbol)),
            "buy" if side == "buy" else "sell",
            to_decimal(raw.qty or 0),
            to_decimal(raw.filled_qty or 0),
            to_decimal(raw.filled_avg_price) if raw.filled_avg_price else None,
            _STATUS.get(status, "open"),
            ensure_utc(raw.submitted_at),
            ensure_utc(raw.updated_at or raw.submitted_at),
        )

    def cancel_order(self, order_id: str) -> None:
        """Cancel by id."""
        self._call_none(f"cancel order {order_id}", self.client.cancel_order_by_id, order_id)

    def _call_none(self, action: str, fn: Callable[..., Any], *args: Any) -> None:
        try:
            fn(*args)
        except Exception as exc:
            raise self._translate(exc, action) from exc

    def get_order(self, order_id: str) -> Order:
        """Fetch by id."""
        return self._to_order(
            self._call(f"fetch order {order_id}", self.client.get_order_by_id, order_id)
        )

    def get_open_orders(self) -> list[Order]:
        """Open orders."""
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        request = GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=OPEN_ORDERS_LIMIT)
        raw = self._call("list open orders", self.client.get_orders, request)
        return [self._to_order(r) for r in raw]

    def market_meta(self, symbol: str) -> MarketMeta:
        """Lot step and tick size from the asset; minimum notional and fee from the defaults.

        Equities (commission-free, $1 minimum notional, spec section 20): fractionable assets
        trade in steps of ``1e-6`` shares, others in whole shares. Crypto: the asset's
        ``min_trade_increment`` and ``price_increment`` when reported, else the crypto defaults
        (Alpaca's crypto fee schedule is an owner check).
        """
        lookup = symbol.replace("/", "") if self.market == "crypto" else symbol
        asset = self._call(f"read asset {symbol}", self.client.get_asset, lookup)
        default = default_meta(symbol, self.market)
        if getattr(asset, "min_trade_increment", None):
            lot = to_decimal(asset.min_trade_increment)
        else:
            lot = to_decimal(default.lot_step if bool(asset.fractionable) else 1)
        tick = (
            to_decimal(asset.price_increment)
            if getattr(asset, "price_increment", None)
            else to_decimal(default.tick_size)
        )
        return MarketMeta(
            symbol=symbol,
            min_notional=default.min_notional,
            lot_step=to_float(lot),
            tick_size=to_float(tick),
            taker_fee=default.taker_fee,
        )
