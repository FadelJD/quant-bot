"""CCXT adapter, sandbox only: Binance spot testnet or Bybit testnet.

The constructor refuses any exchange off the allowlist, calls ``set_sandbox_mode(True)`` and then
checks every URL in ``exchange.urls["api"]`` against the hard-coded sandbox hosts
(:func:`~kestrel.execution.safety.assert_ccxt_sandbox`) before any network call. The same check
runs again after ``load_markets`` and before every request, because CCXT can rewrite URLs.

Spot only. Positions are the non-quote balances; the venue does not report an average cost, so
:meth:`CcxtAdapter.get_positions` reports ``Decimal(0)`` and the live loop's local state store
carries the cost basis (D11). All amounts are :class:`~decimal.Decimal`; SDK floats are converted
once on the way in and once on the way out (:mod:`kestrel.execution.money`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, TypeVar

import pandas as pd

from kestrel.clock import Clock, RealClock, ensure_utc
from kestrel.data.calendar import CryptoCalendar
from kestrel.data.fetchers import CcxtSource
from kestrel.errors import AdapterError, ConfigError, raise_if_region_blocked
from kestrel.execution.money import to_decimal, to_float
from kestrel.execution.protocol import (
    Balance,
    Order,
    OrderRequest,
    OrderStatus,
    Position,
    Quote,
)
from kestrel.execution.safety import (
    assert_ccxt_sandbox,
    assert_sandbox_exchange,
    venue_client_order_id,
)
from kestrel.types import MarketMeta, default_meta

T = TypeVar("T")

# ccxt/base/decimal_to_precision.py lines 27-29; binance.py:1386 and bybit.py:1199 use TICK_SIZE.
DECIMAL_PLACES = 2
SIGNIFICANT_DIGITS = 3
TICK_SIZE = 4

RECENT_ORDERS_LIMIT = 100
"""How many recent closed or cancelled orders the idempotency lookup reads per symbol."""

_STATUS: Mapping[str, OrderStatus] = {
    "open": "open",
    "closed": "filled",
    "canceled": "cancelled",
    "cancelled": "cancelled",
    "rejected": "rejected",
    "expired": "expired",
}

_FETCH_ORDER_PARAMS: Mapping[str, dict[str, Any]] = {
    # ccxt/bybit.py lines 5076-5078: fetchOrder needs params["acknowledged"] on unified accounts.
    "bybit": {"acknowledged": True},
}


def _build_exchange(exchange_id: str, api_key: str, secret: str) -> Any:
    """Construct the CCXT client (no network) with spot defaults."""
    import ccxt

    cls = getattr(ccxt, exchange_id, None)
    if cls is None:
        raise ConfigError(f"ccxt has no exchange {exchange_id!r}")
    return cls(
        {
            "apiKey": api_key,
            "secret": secret,
            "enableRateLimit": True,
            "options": {
                # bybit defaults to swap (ccxt/bybit.py:1216); kestrel trades spot only.
                "defaultType": "spot",
                # binance raises on fetchOpenOrders without a symbol unless this is off
                # (ccxt/binance.py lines 7865-7868); one call per cycle is well inside limits.
                "warnOnFetchOpenOrdersWithoutSymbol": False,
            },
        }
    )


class CcxtAdapter:
    """Crypto paper trading on an exchange testnet through CCXT."""

    market: Literal["crypto", "equities"] = "crypto"

    def __init__(
        self,
        exchange_id: str,
        api_key: str,
        secret: str,
        *,
        exchange: Any | None = None,
        quote_currency: str = "USDT",
        clock: Clock | None = None,
    ) -> None:
        """Create the adapter and verify the sandbox before any network call.

        Args:
            exchange_id: ``binance`` or ``bybit``.
            api_key: Testnet API key (from the environment only).
            secret: Testnet secret.
            exchange: Injected CCXT-like object for tests; it goes through the same gate.
            quote_currency: Currency used for cash and equity.
            clock: Time source for order timestamps the venue omits; defaults to the wall clock.

        Raises:
            ConfigError: If the exchange is not on the sandbox allowlist, sandbox mode cannot be
                enabled, or any resulting API URL is not an allowlisted testnet host.
        """
        assert_sandbox_exchange(exchange_id)
        self.exchange_id = exchange_id
        self.name = f"ccxt:{exchange_id}:sandbox"
        self.quote_currency = quote_currency
        self.clock: Clock = clock or RealClock()
        if exchange is None:
            exchange = _build_exchange(exchange_id, api_key, secret)
        try:
            exchange.set_sandbox_mode(True)
        except Exception as exc:  # any failure here means there is no sandbox: refuse
            raise ConfigError(f"{exchange_id}: cannot enable sandbox mode ({exc})") from exc
        self.sandbox_urls = assert_ccxt_sandbox(exchange, exchange_id)
        self.exchange = exchange
        self.calendar = CryptoCalendar()
        self._markets: dict[str, Any] | None = None
        self._source = CcxtSource(exchange_id, exchange=exchange)
        self._cid_by_venue: dict[str, str] = {}
        self._symbol_by_order: dict[str, str] = {}

    # ------------------------------------------------------------------ gate and errors

    def check_gate(self) -> None:
        """Re-run the sandbox URL check (CCXT can rewrite URLs after construction).

        Raises:
            ConfigError: If any API URL is no longer an allowlisted testnet host.
        """
        self.sandbox_urls = assert_ccxt_sandbox(self.exchange, self.exchange_id)

    def _call(self, action: str, fn: Callable[..., T], *args: Any) -> T:
        """Gate, call the SDK, translate any error into a readable :class:`AdapterError`."""
        self.check_gate()
        try:
            return fn(*args)
        except (AdapterError, ConfigError):
            raise
        except Exception as exc:
            raise self._translate(exc, action) from exc

    def _translate(self, exc: BaseException, action: str) -> AdapterError:
        """Map a CCXT exception to an :class:`AdapterError` (region blocks raise directly)."""
        raise_if_region_blocked(exc, self.exchange_id)
        where = f"{self.exchange_id} testnet: {action}"
        kind = _ccxt_kind(exc)
        messages = {
            "funds": f"{where}: insufficient funds ({exc})",
            "duplicate": f"{where}: duplicate client order id ({exc})",
            "not_found": f"{where}: order not found ({exc})",
            "invalid": f"{where}: invalid order ({exc})",
            "timeout": f"{where}: network timeout; the request may or may not have reached the "
            f"exchange ({exc})",
            "network": f"{where}: network error ({exc})",
            "auth": f"{where}: authentication failed; check KESTREL_CCXT_API_KEY and "
            f"KESTREL_CCXT_SECRET are testnet keys ({exc})",
        }
        return AdapterError(messages.get(kind, f"{where}: {type(exc).__name__}: {exc}"))

    def _markets_loaded(self) -> dict[str, Any]:
        if self._markets is None:
            markets = self._call("load markets", self.exchange.load_markets)
            self.check_gate()  # CCXT may rewrite URLs while loading markets
            self._markets = dict(markets)
        return self._markets

    # ------------------------------------------------------------------ protocol

    def is_open(self, ts: datetime) -> bool:
        """Crypto is always open."""
        return self.calendar.is_open(ts)

    def next_open(self, ts: datetime) -> datetime:
        """Next bar boundary."""
        return self.calendar.next_open(ts)

    def get_bars(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Public OHLCV through the data fetcher, on the same gated testnet client."""
        self.check_gate()
        return self._source.fetch(symbol, timeframe, start, end)

    def get_quote(self, symbol: str) -> Quote:
        """Best bid and ask from the ticker, stamped with the venue's own UTC time (D11).

        Raises:
            AdapterError: If the ticker has no bid, ask or timestamp (a quote without a time
                cannot be checked for staleness).
        """
        t = self._call(f"fetch ticker {symbol}", self.exchange.fetch_ticker, symbol)
        bid, ask = t.get("bid"), t.get("ask")
        if bid is None or ask is None:
            raise AdapterError(f"{self.exchange_id} testnet: no bid/ask for {symbol}")
        return Quote(symbol, to_decimal(bid), to_decimal(ask), self._ticker_ts(t, symbol))

    def _ticker_ts(self, t: Mapping[str, Any], symbol: str) -> datetime:
        ms = t.get("timestamp")
        if isinstance(ms, int | float) and not isinstance(ms, bool) and ms > 0:
            return datetime.fromtimestamp(ms / 1000, tz=UTC)
        iso = t.get("datetime")
        if isinstance(iso, str) and iso:
            return ensure_utc(datetime.fromisoformat(iso.replace("Z", "+00:00")))
        raise AdapterError(f"{self.exchange_id} testnet: ticker for {symbol} has no timestamp")

    def _snapshot(self) -> tuple[Decimal, Decimal, list[Position]]:
        """One balance call: free quote cash, total quote, and the non-quote positions."""
        bal = self._call("fetch balance", self.exchange.fetch_balance)
        free = to_decimal((bal.get("free") or {}).get(self.quote_currency) or 0)
        total_quote = to_decimal((bal.get("total") or {}).get(self.quote_currency) or 0)
        markets = self._markets_loaded()
        held: list[tuple[str, Decimal]] = []
        for cur, amount in sorted((bal.get("total") or {}).items()):
            if cur == self.quote_currency or not amount:
                continue
            symbol = f"{cur}/{self.quote_currency}"
            qty = to_decimal(amount)
            if symbol in markets and qty > 0:
                held.append((symbol, qty))
        prices = self._last_prices([symbol for symbol, _ in held])
        positions = [Position(s, q, Decimal(0), q * prices[s]) for s, q in held]
        return free, total_quote, positions

    def _last_prices(self, symbols: list[str]) -> dict[str, Decimal]:
        """Last trade price per symbol: one ``fetch_tickers`` call when the venue has it."""
        if not symbols:
            return {}
        has = getattr(self.exchange, "has", {}) or {}
        if has.get("fetchTickers"):
            tickers = self._call("fetch tickers", self.exchange.fetch_tickers, symbols)
        else:
            tickers = {
                s: self._call(f"fetch ticker {s}", self.exchange.fetch_ticker, s) for s in symbols
            }
        out: dict[str, Decimal] = {}
        for symbol in symbols:
            ticker = tickers.get(symbol) or {}
            last = ticker.get("last") if ticker.get("last") is not None else ticker.get("close")
            if last is None:
                raise AdapterError(f"{self.exchange_id} testnet: no last price for {symbol}")
            out[symbol] = to_decimal(last)
        return out

    def get_positions(self) -> list[Position]:
        """Spot balances other than the quote currency, marked at the last price.

        ``avg_cost`` is always ``Decimal(0)``: a spot venue reports balances, not cost basis. The
        live loop's local state store carries the cost basis (D11).
        """
        return self._snapshot()[2]

    def get_balance(self) -> Balance:
        """Free quote cash; equity is total quote plus marked positions."""
        free, total_quote, positions = self._snapshot()
        mv = sum((p.market_value for p in positions), Decimal(0))
        return Balance(free, total_quote + mv, self.quote_currency)

    def place_order(self, req: OrderRequest) -> Order:
        """Market or limit order, idempotent on the client order id.

        The venue is asked first (open, then recent closed and cancelled orders) whether an order
        with this client id exists; if it does, that order is returned and nothing is sent. If
        the lookup itself fails, nothing is sent either (no double fill after a timeout).

        Raises:
            AdapterError: For a failed lookup or submission, with a readable reason.
        """
        venue_cid = venue_client_order_id(req.client_order_id, self.exchange_id)
        self._cid_by_venue[venue_cid] = req.client_order_id
        existing = self._find_by_client_id(venue_cid, req.symbol)
        if existing is not None:
            return self._to_order(existing, req)
        if req.qty <= 0:
            raise AdapterError(f"{self.exchange_id} testnet: order quantity must be positive")
        price: float | None = None
        if req.order_type == "limit":
            if req.limit_price is None or req.limit_price <= 0:
                raise AdapterError(f"{self.exchange_id} testnet: a limit order needs limit_price")
            price = to_float(req.limit_price)
        params = {"clientOrderId": venue_cid}
        self.check_gate()
        try:
            raw = self.exchange.create_order(
                req.symbol, req.order_type, req.side, to_float(req.qty), price, params
            )
        except Exception as exc:
            if _ccxt_kind(exc) == "duplicate":
                again = self._find_by_client_id(venue_cid, req.symbol)
                if again is not None:
                    return self._to_order(again, req)
            raise self._translate(exc, f"place {req.side} {req.symbol}") from exc
        return self._to_order(raw, req)

    def _find_by_client_id(self, venue_cid: str, symbol: str) -> dict[str, Any] | None:
        """Raw order with this client id among open and recent closed/cancelled orders."""
        has = getattr(self.exchange, "has", {}) or {}
        lookups: list[tuple[str, Callable[..., Any], tuple[Any, ...]]] = [
            ("fetch open orders", self.exchange.fetch_open_orders, (symbol,)),
        ]
        if has.get("fetchCanceledAndClosedOrders"):
            fn = self.exchange.fetch_canceled_and_closed_orders
            lookups.append(("fetch closed orders", fn, (symbol, None, RECENT_ORDERS_LIMIT)))
        else:
            if has.get("fetchClosedOrders"):
                fn = self.exchange.fetch_closed_orders
                lookups.append(("fetch closed orders", fn, (symbol, None, RECENT_ORDERS_LIMIT)))
            if has.get("fetchCanceledOrders"):
                fn = self.exchange.fetch_canceled_orders
                lookups.append(("fetch cancelled orders", fn, (symbol, None, RECENT_ORDERS_LIMIT)))
        if len(lookups) < 2:
            raise AdapterError(
                f"{self.exchange_id} testnet cannot list closed orders, so a retried order cannot "
                "be de-duplicated; refusing to submit"
            )
        for action, fn, args in lookups:
            for raw in self._call(f"{action} for {symbol}", fn, *args) or []:
                if raw.get("clientOrderId") == venue_cid:
                    return dict(raw)
        return None

    def _to_order(
        self, raw: Mapping[str, Any], req: OrderRequest | None = None, *, symbol: str = ""
    ) -> Order:
        """Venue order to :class:`Order`, reporting the canonical client id when known.

        Some venues answer ``create_order`` with little more than the ids (Bybit), so missing
        fields fall back to the request that was sent; the status then reads ``open`` until
        :meth:`get_order` says otherwise.
        """
        if raw.get("id") is None:
            raise AdapterError(f"{self.exchange_id} testnet returned an order without an id")
        oid = str(raw["id"])
        symbol = str(raw.get("symbol") or (req.symbol if req else symbol))
        side = raw.get("side") or (req.side if req else None)
        if side not in ("buy", "sell"):
            raise AdapterError(f"{self.exchange_id} testnet: order {oid} has side {side!r}")
        self._symbol_by_order[oid] = symbol
        status: OrderStatus = _STATUS.get(str(raw.get("status")), "open")
        filled = to_decimal(raw.get("filled") or 0)
        amount = to_decimal(raw.get("amount") or (req.qty if req else 0))
        if status == "open" and 0 < filled < amount:
            status = "partially_filled"
        submitted = self._ms_to_utc(raw.get("timestamp"))
        updated = self._ms_to_utc(raw.get("lastUpdateTimestamp") or raw.get("timestamp"))
        fee_cost = (raw.get("fee") or {}).get("cost")
        average = raw.get("average")
        venue_cid = str(raw.get("clientOrderId") or "")
        return Order(
            oid,
            self._cid_by_venue.get(venue_cid, venue_cid),
            symbol,
            side,
            amount,
            filled,
            to_decimal(average) if average else None,
            status,
            submitted,
            updated,
            to_decimal(fee_cost) if fee_cost else Decimal(0),
        )

    def _ms_to_utc(self, ms: object) -> datetime:
        if isinstance(ms, int | float) and not isinstance(ms, bool) and ms > 0:
            return datetime.fromtimestamp(ms / 1000, tz=UTC)
        return ensure_utc(self.clock.now())

    def _symbol_for(self, order_id: str) -> str | None:
        symbol = self._symbol_by_order.get(order_id)
        if symbol is None:
            for raw in self._call("fetch open orders", self.exchange.fetch_open_orders) or []:
                if str(raw.get("id")) == order_id:
                    symbol = str(raw.get("symbol"))
                    self._symbol_by_order[order_id] = symbol
        return symbol

    def cancel_order(self, order_id: str) -> None:
        """Cancel by exchange id if the order is still open.

        Raises:
            AdapterError: If the cancel fails; an order that is no longer open is not an error.
        """
        symbol = self._symbol_for(order_id)
        if symbol is None:
            return  # not open: nothing to cancel
        self.check_gate()
        try:
            self.exchange.cancel_order(order_id, symbol)
        except Exception as exc:
            if _ccxt_kind(exc) == "not_found":
                return  # filled or cancelled in the meantime
            raise self._translate(exc, f"cancel order {order_id}") from exc

    def get_order(self, order_id: str) -> Order:
        """Fetch one order (the symbol comes from earlier calls or the open orders)."""
        symbol = self._symbol_for(order_id)
        params = dict(_FETCH_ORDER_PARAMS.get(self.exchange_id, {}))
        raw = self._call(
            f"fetch order {order_id}", self.exchange.fetch_order, order_id, symbol, params
        )
        return self._to_order(raw, symbol=symbol or "")

    def get_open_orders(self) -> list[Order]:
        """All open orders on the account."""
        raws = self._call("fetch open orders", self.exchange.fetch_open_orders) or []
        return [self._to_order(r) for r in raws]

    def market_meta(self, symbol: str) -> MarketMeta:
        """Lot step, tick size, minimum notional and taker fee from ``load_markets``.

        CCXT reports precision either as a tick size or as a number of decimal places, depending
        on ``exchange.precisionMode``; both are handled. Missing values fall back to the
        conservative crypto defaults.

        Raises:
            ConfigError: If the symbol is not listed on the testnet.
            AdapterError: If the exchange uses significant-digit precision.
        """
        m = self._markets_loaded().get(symbol)
        if m is None:
            raise ConfigError(f"symbol {symbol!r} not listed on {self.exchange_id} sandbox")
        mode = getattr(self.exchange, "precisionMode", TICK_SIZE)
        precision = m.get("precision") or {}
        limits = m.get("limits") or {}
        default = default_meta(symbol, "crypto")
        lot = _step(precision.get("amount"), mode, self.exchange_id)
        tick = _step(precision.get("price"), mode, self.exchange_id)
        min_cost = (limits.get("cost") or {}).get("min")
        taker = m.get("taker")
        return MarketMeta(
            symbol=symbol,
            min_notional=to_float(to_decimal(min_cost)) if min_cost else default.min_notional,
            lot_step=to_float(lot) if lot is not None else default.lot_step,
            tick_size=to_float(tick) if tick is not None else default.tick_size,
            taker_fee=to_float(to_decimal(taker)) if taker is not None else default.taker_fee,
        )


def _step(value: object, mode: object, exchange_id: str) -> Decimal | None:
    """A CCXT precision value as a step size, whatever the precision mode."""
    if value is None:
        return None
    if not isinstance(value, int | float | str | Decimal) or isinstance(value, bool):
        raise AdapterError(f"{exchange_id}: precision {value!r} is not a number")
    if mode == TICK_SIZE:
        step = to_decimal(value)
        return step if step > 0 else None
    if mode == DECIMAL_PLACES:
        return Decimal(1).scaleb(-int(to_decimal(value)))
    raise AdapterError(
        f"{exchange_id}: precision mode {mode!r} (significant digits) cannot be expressed as a "
        "lot step"
    )


def _ccxt_kind(exc: BaseException) -> str:
    """Classify a CCXT exception by its class hierarchy (``ccxt/base/errors.py``)."""
    names = {cls.__name__ for cls in type(exc).__mro__}
    order = (
        ("DuplicateOrderId", "duplicate"),
        ("OrderNotFound", "not_found"),
        ("InsufficientFunds", "funds"),
        ("InvalidOrder", "invalid"),
        ("RequestTimeout", "timeout"),
        ("NetworkError", "network"),
        ("AuthenticationError", "auth"),
    )
    for name, kind in order:
        if name in names:
            return kind
    if isinstance(exc, TimeoutError):
        return "timeout"
    return "other"
