"""Offline doubles for the execution lane: a CCXT-shaped exchange, Alpaca clients, error types.

Every method that would reach a venue records its name in ``calls``, so a test can prove that a
refused endpoint never got as far as a request. Credentials are placeholders assembled at run time
(``tests/README.md``): constructors only store them and nothing is ever sent.
"""

from __future__ import annotations

import copy
import functools
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pandas as pd

from kestrel.data.calendar import NyseCalendar

PLACEHOLDER = "-".join(["not", "a", "key"])
"""Stands in for every key and secret."""

BINANCE_TEST: dict[str, str] = {
    # ccxt/binance.py urls["test"] (a subset): spot and futures testnet hosts
    "public": "https://testnet.binance.vision/api/v3",
    "private": "https://testnet.binance.vision/api/v3",
    "fapiPublic": "https://testnet.binancefuture.com/fapi/v1",
}
BYBIT_TEST: dict[str, str] = {
    # ccxt/bybit.py urls["test"]: every section is https://api-testnet.{hostname}
    "spot": "https://api-testnet.{hostname}",
    "public": "https://api-testnet.{hostname}",
    "private": "https://api-testnet.{hostname}",
}
LIVE_API = {"public": "https://api.binance.com/api/v3"}
"""What a CCXT exchange holds in ``urls["api"]`` before ``set_sandbox_mode(True)``."""

MONDAY_OPEN = datetime(2025, 6, 2, 15, 0, tzinfo=UTC)
"""11:00 in New York on a Monday: a regular NYSE session."""
SATURDAY = datetime(2025, 6, 7, 15, 0, tzinfo=UTC)
TICKER_MS = 1_700_000_000_123
"""2023-11-14 22:13:20.123 UTC, as a venue's millisecond timestamp."""


@functools.cache
def nyse_calendar() -> NyseCalendar:
    """One NYSE calendar for the lane: it caches each year's schedule (0.1 s to build)."""
    return NyseCalendar()


# --------------------------------------------------------------------------- ccxt-like errors
# Named like ccxt's own classes (ccxt/base/errors.py), with the same parents, so the adapter's
# classification by class name is exercised without importing ccxt (1.5 s) in the unit tier. The
# integration tier repeats the mapping with the real ccxt classes.


class BaseError(Exception):
    pass


class ExchangeError(BaseError):
    pass


class OperationFailed(BaseError):  # noqa: N818 - named like ccxt's class
    pass


class InvalidOrder(ExchangeError):  # noqa: N818 - named like ccxt's class
    pass


class DuplicateOrderId(InvalidOrder):
    pass


class OrderNotFound(InvalidOrder):
    pass


class InsufficientFunds(ExchangeError):  # noqa: N818 - named like ccxt's class
    pass


class AuthenticationError(ExchangeError):
    pass


class NetworkError(OperationFailed):
    pass


class RequestTimeout(NetworkError):  # noqa: N818 - named like ccxt's class
    pass


# --------------------------------------------------------------------------- CCXT exchange


class FakeExchange:
    """A CCXT exchange double: sandbox switch, markets, tickers, balances and an order book."""

    def __init__(
        self,
        exchange_id: str = "binance",
        test_urls: object = None,
        *,
        hostname: str | None = None,
    ) -> None:
        self.id = exchange_id
        self.hostname = (
            hostname if hostname is not None else ("bybit.com" if exchange_id == "bybit" else None)
        )
        default = BYBIT_TEST if exchange_id == "bybit" else BINANCE_TEST
        self.urls: dict[str, Any] = {
            "api": copy.deepcopy(LIVE_API),
            "test": copy.deepcopy(default if test_urls is None else test_urls),
        }
        self.isSandboxModeEnabled = False
        self.precisionMode: object = 4  # TICK_SIZE
        self.has: dict[str, Any] = {
            "fetchOpenOrders": True,
            "fetchCanceledAndClosedOrders": True,
            "fetchTickers": True,
        }
        self.calls: list[str] = []
        self.raise_on: dict[str, BaseException] = {}
        self.markets: dict[str, Any] = {
            "BTC/USDT": {
                "precision": {"amount": 0.0001, "price": 0.01},
                "limits": {"cost": {"min": 5}},
                "taker": 0.001,
            },
            "ETH/USDT": {"precision": {}, "limits": {}},
        }
        self.tickers: dict[str, dict[str, Any]] = {
            "BTC/USDT": {"bid": 99.5, "ask": 100.5, "last": 100.0, "timestamp": TICKER_MS},
            "ETH/USDT": {"bid": 9.9, "ask": 10.1, "close": 10.0, "timestamp": TICKER_MS},
        }
        self.balance: dict[str, Any] = {
            "free": {"USDT": 900.0},
            "total": {"USDT": 1000.0, "BTC": 0.5, "XYZ": 3.0, "ETH": 0},
        }
        self.ohlcv: list[list[float]] = []
        self.orders: dict[str, dict[str, Any]] = {}
        self.created: list[dict[str, Any]] = []
        self.cancelled: list[tuple[str, str | None]] = []
        self.fetch_order_params: list[dict[str, Any] | None] = []
        self.resting = False
        self.duplicate_after_create = False
        self.sparse_create = False
        self.on_load_markets: Callable[[FakeExchange], None] | None = None

    def set_sandbox_mode(self, enabled: bool) -> None:
        """As ccxt does: copy ``urls["test"]`` over ``urls["api"]`` and set the flag."""
        if enabled:
            self.urls["api"] = copy.deepcopy(self.urls["test"])
            self.isSandboxModeEnabled = True
        else:
            self.urls["api"] = copy.deepcopy(LIVE_API)
            self.isSandboxModeEnabled = False

    def _net(self, name: str) -> None:
        self.calls.append(name)
        exc = self.raise_on.get(name)
        if exc is not None:
            raise exc

    def load_markets(self) -> dict[str, Any]:
        self._net("load_markets")
        if self.on_load_markets is not None:
            self.on_load_markets(self)
        return self.markets

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        self._net("fetch_ticker")
        return dict(self.tickers[symbol])

    def fetch_tickers(self, symbols: list[str]) -> dict[str, Any]:
        self._net("fetch_tickers")
        return {s: dict(self.tickers[s]) for s in symbols if s in self.tickers}

    def fetch_balance(self) -> dict[str, Any]:
        self._net("fetch_balance")
        return copy.deepcopy(self.balance)

    def fetch_ohlcv(
        self, symbol: str, timeframe: str, since: int | None = None, limit: int | None = None
    ) -> list[list[float]]:
        self._net("fetch_ohlcv")
        rows = [r for r in self.ohlcv if since is None or r[0] >= since]
        return [list(r) for r in rows[: limit or len(rows)]]

    def _listed(self, statuses: tuple[str, ...], symbol: str | None) -> list[dict[str, Any]]:
        return [
            dict(o)
            for o in self.orders.values()
            if o["status"] in statuses and (symbol is None or o["symbol"] == symbol)
        ]

    def fetch_open_orders(
        self, symbol: str | None = None, since: int | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        self._net("fetch_open_orders")
        return self._listed(("open",), symbol)

    def fetch_canceled_and_closed_orders(
        self, symbol: str | None = None, since: int | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        self._net("fetch_canceled_and_closed_orders")
        return self._listed(("closed", "canceled"), symbol)

    def fetch_closed_orders(
        self, symbol: str | None = None, since: int | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        self._net("fetch_closed_orders")
        return self._listed(("closed",), symbol)

    def fetch_canceled_orders(
        self, symbol: str | None = None, since: int | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        self._net("fetch_canceled_orders")
        return self._listed(("canceled",), symbol)

    def create_order(
        self,
        symbol: str,
        type: str,
        side: str,
        amount: float,
        price: float | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._net("create_order")
        cid = (params or {}).get("clientOrderId", "")
        oid = str(len(self.orders) + 1)
        resting = self.resting or type == "limit"
        order = {
            "id": oid,
            "clientOrderId": cid,
            "symbol": symbol,
            "side": side,
            "type": type,
            "amount": amount,
            "price": price,
            "filled": 0.0 if resting else amount,
            "average": None if resting else 100.0,
            "status": "open" if resting else "closed",
            "timestamp": 1_700_000_000_000,
            "fee": {"cost": 0.0 if resting else 0.01},
        }
        self.orders[oid] = order
        self.created.append({"cid": cid, "amount": amount, "price": price, "type": type})
        if self.duplicate_after_create:
            raise DuplicateOrderId("duplicate clientOrderId")
        if self.sparse_create:  # Bybit answers create_order with the ids only
            return {"id": oid, "clientOrderId": cid, "side": None, "amount": None, "status": None}
        return dict(order)

    def cancel_order(self, order_id: str, symbol: str | None = None) -> dict[str, Any]:
        self._net("cancel_order")
        self.cancelled.append((order_id, symbol))
        self.orders[order_id]["status"] = "canceled"
        return dict(self.orders[order_id])

    def fetch_order(
        self, order_id: str, symbol: str | None = None, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self._net("fetch_order")
        self.fetch_order_params.append(params)
        return dict(self.orders[order_id])


class LiveOnlyExchange:
    """A CCXT double whose sandbox URLs are live; touching anything else is a failure."""

    def __init__(self, url: str, exchange_id: str = "binance") -> None:
        self.id = exchange_id
        self.hostname = None
        self.urls: dict[str, Any] = {"api": {"public": url}, "test": {"public": url}}
        self.isSandboxModeEnabled = False
        self.touched: list[str] = []

    def set_sandbox_mode(self, enabled: bool) -> None:
        self.urls["api"] = dict(self.urls["test"])
        self.isSandboxModeEnabled = enabled

    def __getattr__(self, name: str) -> Any:
        self.touched.append(name)
        raise AssertionError(f"the adapter reached {name}() before refusing a live URL")


# --------------------------------------------------------------------------- Alpaca


class FakeApiError(Exception):
    """alpaca-py ``APIError`` stand-in with ``status_code``."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status


class FakeTradingClient:
    """alpaca-py ``TradingClient`` double pointing at the paper URL; records every call."""

    def __init__(self, base_url: str = "https://paper-api.alpaca.markets") -> None:
        self._base_url: object = base_url
        self._sandbox: object = True
        self.calls: list[str] = []
        self.orders: dict[str, SimpleNamespace] = {}
        self.submitted: list[Any] = []
        self.submit_error: BaseException | None = None
        self.lookup_error: BaseException | None = None
        self.error: BaseException | None = None
        self.raw_dict = False
        self.positions: list[SimpleNamespace] = [
            SimpleNamespace(symbol="BTCUSD", qty="0.5", avg_entry_price="90", market_value="50"),
            SimpleNamespace(symbol="AAPL", qty="2", avg_entry_price="150", market_value=None),
        ]
        self.account = SimpleNamespace(cash="1000.25", equity="1050.25")
        self.asset = SimpleNamespace(
            fractionable=True, min_trade_increment=None, price_increment=None
        )
        self.asset_lookups: list[str] = []

    def _call(self, name: str) -> None:
        self.calls.append(name)
        if self.error is not None:
            raise self.error

    def get_order_by_client_id(self, cid: str) -> Any:
        self.calls.append("get_order_by_client_id")
        if self.lookup_error is not None:
            raise self.lookup_error
        for o in self.orders.values():
            if o.client_order_id == cid:
                return {"raw": True} if self.raw_dict else o
        raise FakeApiError(404, '{"code":40410000,"message":"order not found"}')

    def submit_order(self, req: Any) -> Any:
        self.calls.append("submit_order")
        self.submitted.append(req)
        oid = f"00000000-0000-0000-0000-{len(self.orders) + 1:012d}"
        order = SimpleNamespace(
            id=oid,
            client_order_id=req.client_order_id,
            symbol=req.symbol,
            side=req.side,
            qty=str(req.qty),
            filled_qty="0",
            filled_avg_price=None,
            status="accepted",
            submitted_at=MONDAY_OPEN,
            updated_at=None,
        )
        self.orders[oid] = order
        if self.submit_error is not None:
            raise self.submit_error
        return {"raw": True} if self.raw_dict else order

    def get_order_by_id(self, oid: str) -> Any:
        self._call("get_order_by_id")
        return self.orders[oid]

    def cancel_order_by_id(self, oid: str) -> None:
        self._call("cancel_order_by_id")
        self.orders[oid].status = "canceled"

    def get_orders(self, request: Any) -> list[SimpleNamespace]:
        self._call("get_orders")
        return [o for o in self.orders.values() if o.status in ("accepted", "new")]

    def get_all_positions(self) -> Any:
        self._call("get_all_positions")
        return {"raw": True} if self.raw_dict else list(self.positions)

    def get_account(self) -> SimpleNamespace:
        self._call("get_account")
        return self.account

    def get_asset(self, symbol: str) -> SimpleNamespace:
        self._call("get_asset")
        self.asset_lookups.append(symbol)
        return self.asset


class FakeDataClient:
    """alpaca-py market data client double: latest quotes and bars."""

    def __init__(self, bars: pd.DataFrame | None = None) -> None:
        self.requests: list[Any] = []
        self.bars = bars
        self.error: BaseException | None = None
        self.quote = SimpleNamespace(bid_price=189.5, ask_price=189.75, timestamp=MONDAY_OPEN)

    def _record(self, request: Any) -> None:
        self.requests.append(request)
        if self.error is not None:
            raise self.error

    def get_stock_latest_quote(self, request: Any) -> dict[str, Any]:
        self._record(request)
        return {request.symbol_or_symbols: self.quote}

    def get_crypto_latest_quote(self, request: Any) -> dict[str, Any]:
        self._record(request)
        return {request.symbol_or_symbols: self.quote}

    def get_stock_bars(self, request: Any) -> SimpleNamespace:
        self._record(request)
        return SimpleNamespace(df=self.bars)

    def get_crypto_bars(self, request: Any) -> SimpleNamespace:
        self._record(request)
        return SimpleNamespace(df=self.bars)


def ohlcv_rows(start: datetime, n: int, *, step_ms: int = 86_400_000) -> list[list[float]]:
    """``n`` CCXT OHLCV rows ``[ms, open, high, low, close, volume]`` from ``start``."""
    t0 = int(start.timestamp() * 1000)
    return [
        [float(t0 + i * step_ms), 100.0 + i, 101.0 + i, 99.0 + i, 100.5 + i, 10.0] for i in range(n)
    ]
