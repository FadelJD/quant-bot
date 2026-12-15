"""Re-run every "Done when" check of plan 02e (execution adapters and the paper-only safety gate).

Standard library plus kestrel (and its installed dependencies) only. No network: real CCXT and
alpaca-py clients are constructed offline (their constructors make no request) and every call that
would reach a venue goes to a recording test double. Credentials are placeholders, never keys.
One line per check; exit 1 if any check fails. Run from the repo root:

    uv run python scripts/checks/02e.py            # everything (about 20 s, mypy is most of it)
    uv run python scripts/checks/02e.py --fast     # skip ruff, mypy and import-linter

Done-when lines of plan 02e and the checks that prove them:

- live URLs refused before a network call: ``live-urls-complete``, ``endpoint-refusals``,
  ``alpaca-refuses-live``, ``ccxt-refuses-live``, ``ccxt-allowlist``, ``ccxt-regate``,
  ``no-live-path``, ``smoke-safety``;
- every mock scenario type runs: ``mock-scenarios``, ``bar-price-feed``;
- no float money arithmetic in ``execution/``: ``decimal-types``, ``to-decimal``,
  ``no-float-money``;
- D11 closed: ``d11-quote-utc``, ``ccxt-positions-meta``; D22 adapter half: the decimal checks;
- idempotency: ``client-ids``, ``ccxt-idempotency``, ``alpaca-rules``;
- the rest of the plan: ``ccxt-errors``, ``factory``, ``bitkub-stub``, ``contract-harness``,
  ``handoff``; static checks ``ruff``, ``mypy``, ``lint-imports``.
"""

from __future__ import annotations

import argparse
import ast
import copy
import dataclasses
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import time
import tokenize
import traceback
import typing
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
EXECUTION = ROOT / "src" / "kestrel" / "execution"
OWNED = [
    "src/kestrel/execution",
    "scripts/contract_check.py",
    "scripts/checks/02e.py",
]
PLACEHOLDER = "placeholder-not-a-credential"
"""Stands in for every key: constructors only store it, and no request is ever sent."""

BINANCE_TEST = {
    "public": "https://testnet.binance.vision/api/v3",
    "private": "https://testnet.binance.vision/api/v3",
    "fapiPublic": "https://testnet.binancefuture.com/fapi/v1",
}
MONDAY_OPEN = datetime(2025, 6, 2, 15, 0, tzinfo=UTC)  # 11:00 New York, a regular session
SATURDAY = datetime(2025, 6, 7, 15, 0, tzinfo=UTC)


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def ensure(condition: object, message: str) -> None:
    """Raise CheckError with ``message`` unless ``condition`` holds."""
    if not condition:
        raise CheckError(message)


def expect_raises(exc_type: type[BaseException], fn: Callable[[], object], label: str) -> str:
    """Run ``fn`` and require ``exc_type``; return the message."""
    try:
        fn()
    except exc_type as exc:
        return str(exc)
    except Exception as exc:  # any other outcome is the failure being reported
        got = f"{type(exc).__name__}: {exc}"
        raise CheckError(f"{label}: expected {exc_type.__name__}, got {got}") from exc
    raise CheckError(f"{label}: expected {exc_type.__name__}, nothing was raised")


def run(cmd: list[str]) -> str:
    """Run a command from the repo root; raise CheckError with the output tail on failure."""
    env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
        check=False,
    )
    if proc.returncode != 0:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-4:])
        raise CheckError(f"`{' '.join(cmd[:4])}` exited {proc.returncode}: {tail}")
    return proc.stdout


def uv_run(*args: str) -> str:
    return run(["uv", "run", *args])


# --------------------------------------------------------------------------- test doubles


class FakeExchange:
    """CCXT-shaped double. Every method that would reach the venue is recorded in ``calls``."""

    def __init__(self, exchange_id: str = "binance", test_urls: object = None) -> None:
        self.id = exchange_id
        self.hostname: str | None = None
        self.urls: dict[str, Any] = {
            "api": {"public": "https://api.binance.com/api/v3"},
            "test": copy.deepcopy(BINANCE_TEST if test_urls is None else test_urls),
        }
        self.isSandboxModeEnabled = False
        self.precisionMode = 4
        self.has: dict[str, Any] = {"fetchOpenOrders": True, "fetchCanceledAndClosedOrders": True}
        self.calls: list[str] = []
        self.raise_on: dict[str, BaseException] = {}
        self.markets: dict[str, Any] = {
            "BTC/USDT": {
                "precision": {"amount": 0.0001, "price": 0.01},
                "limits": {"cost": {"min": 5}},
                "taker": 0.001,
            }
        }
        self.tickers: dict[str, dict[str, Any]] = {
            "BTC/USDT": {"bid": 99.5, "ask": 100.5, "last": 100.0, "timestamp": 1_700_000_000_123}
        }
        self.balance: dict[str, Any] = {
            "free": {"USDT": 900.0},
            "total": {"USDT": 1000.0, "BTC": 0.5, "XYZ": 3.0},
        }
        self.orders: dict[str, dict[str, Any]] = {}
        self.created: list[dict[str, Any]] = []
        self.resting = False
        self.duplicate_after_create = False
        self.sparse_create = False
        self.on_load_markets: Callable[[FakeExchange], None] | None = None

    def set_sandbox_mode(self, enabled: bool) -> None:
        if enabled:
            self.urls["api"] = copy.deepcopy(self.urls["test"])
            self.isSandboxModeEnabled = True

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

    def fetch_balance(self) -> dict[str, Any]:
        self._net("fetch_balance")
        return copy.deepcopy(self.balance)

    def fetch_ohlcv(self, *args: Any, **kwargs: Any) -> list[list[float]]:
        self._net("fetch_ohlcv")
        return []

    def fetch_open_orders(
        self, symbol: str | None = None, since: int | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        self._net("fetch_open_orders")
        return [
            dict(o)
            for o in self.orders.values()
            if o["status"] == "open" and (symbol is None or o["symbol"] == symbol)
        ]

    def fetch_canceled_and_closed_orders(
        self, symbol: str | None = None, since: int | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        self._net("fetch_canceled_and_closed_orders")
        return [
            dict(o)
            for o in self.orders.values()
            if o["status"] in ("closed", "canceled") and (symbol is None or o["symbol"] == symbol)
        ]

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
        ensure(isinstance(amount, float), "create_order amount must be the SDK's float")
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
        self.created.append({"cid": cid, "amount": amount, "price": price})
        if self.duplicate_after_create:
            import ccxt

            raise ccxt.DuplicateOrderId("duplicate clientOrderId")
        if self.sparse_create:  # Bybit answers create_order with the ids only
            return {"id": oid, "clientOrderId": cid, "side": None, "amount": None, "status": None}
        return dict(order)

    def cancel_order(self, order_id: str, symbol: str | None = None) -> dict[str, Any]:
        self._net("cancel_order")
        self.orders[order_id]["status"] = "canceled"
        return dict(self.orders[order_id])

    def fetch_order(
        self, order_id: str, symbol: str | None = None, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self._net("fetch_order")
        return dict(self.orders[order_id])


class FakeApiError(Exception):
    """alpaca-py ``APIError`` stand-in with ``status_code``."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status


class FakeTradingClient:
    """alpaca-py ``TradingClient`` double pointing at the paper URL; records every call."""

    def __init__(self, base_url: str = "https://paper-api.alpaca.markets") -> None:
        self._base_url = base_url
        self._sandbox = True
        self.calls: list[str] = []
        self.orders: dict[str, SimpleNamespace] = {}
        self.submitted: list[Any] = []
        self.submit_error: BaseException | None = None
        self.lookup_error: BaseException | None = None

    def get_order_by_client_id(self, cid: str) -> SimpleNamespace:
        self.calls.append("get_order_by_client_id")
        if self.lookup_error is not None:
            raise self.lookup_error
        for o in self.orders.values():
            if o.client_order_id == cid:
                return o
        raise FakeApiError(404, '{"code":40410000,"message":"order not found"}')

    def submit_order(self, req: Any) -> SimpleNamespace:
        self.calls.append("submit_order")
        self.submitted.append(req)
        if self.submit_error is not None:
            raise self.submit_error
        oid = f"00000000-0000-0000-0000-{len(self.orders) + 1:012d}"
        o = SimpleNamespace(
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
        self.orders[oid] = o
        return o

    def get_order_by_id(self, oid: str) -> SimpleNamespace:
        self.calls.append("get_order_by_id")
        return self.orders[oid]

    def cancel_order_by_id(self, oid: str) -> None:
        self.calls.append("cancel_order_by_id")
        self.orders[oid].status = "canceled"

    def get_orders(self, request: Any) -> list[SimpleNamespace]:
        self.calls.append("get_orders")
        return [o for o in self.orders.values() if o.status in ("accepted", "new")]

    def get_all_positions(self) -> list[SimpleNamespace]:
        self.calls.append("get_all_positions")
        return [
            SimpleNamespace(symbol="BTCUSD", qty="0.5", avg_entry_price="90", market_value="50")
        ]

    def get_account(self) -> SimpleNamespace:
        self.calls.append("get_account")
        return SimpleNamespace(cash="1000.25", equity="1050.25")

    def get_asset(self, symbol: str) -> SimpleNamespace:
        self.calls.append("get_asset")
        return SimpleNamespace(fractionable=True, min_trade_increment=None, price_increment=None)


@contextmanager
def tz_env(name: str) -> Iterator[None]:
    """Temporarily run with a different local time zone (POSIX only; a no-op on Windows)."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = name
    if hasattr(time, "tzset"):
        time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        if hasattr(time, "tzset"):
            time.tzset()


def ccxt_adapter(fake: FakeExchange | None = None, exchange_id: str = "binance") -> Any:
    from kestrel.clock import SimClock
    from kestrel.execution.ccxt_adapter import CcxtAdapter

    return CcxtAdapter(
        exchange_id,
        PLACEHOLDER,
        PLACEHOLDER,
        exchange=fake or FakeExchange(exchange_id),
        clock=SimClock(MONDAY_OPEN),
    )


def no_floats(obj: Any, label: str) -> None:
    """Every field of a value type must be Decimal (or not a number at all), never float."""
    for f in dataclasses.fields(obj):
        value = getattr(obj, f.name)
        ensure(not isinstance(value, float), f"{label}.{f.name} is a float ({value!r})")


def daily_frames(
    symbols: tuple[str, ...], n: int = 30, freq: str = "1d"
) -> dict[str, pd.DataFrame]:
    idx = pd.date_range(
        "2025-01-01", periods=n, freq={"1d": "1D", "1h": "1h"}[freq], tz="UTC", name="ts"
    )
    out = {}
    for k, s in enumerate(symbols):
        close = [100.0 + 10 * k + i for i in range(n)]
        out[s] = pd.DataFrame(
            {
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "volume": [1e6] * n,
                "timeframe": [freq] * n,
            },
            index=idx,
        )
    return out


# --------------------------------------------------------------------------- static checks


def check_ruff() -> str:
    uv_run("ruff", "check", *OWNED)
    uv_run("ruff", "format", "--check", *OWNED)
    return "ruff check and ruff format --check clean on the 02e files"


def check_mypy() -> str:
    uv_run("mypy", "--strict")
    return "mypy --strict clean on the whole tree"


def check_lint_imports() -> str:
    out = uv_run("lint-imports")
    ensure("0 broken" in out, "import-linter reports broken contracts")
    return "import-linter: 0 broken"


# --------------------------------------------------------------------------- safety gate


def check_live_urls_complete() -> str:
    from kestrel.execution.safety import KNOWN_LIVE_URLS

    required = [
        "https://api.alpaca.markets",
        "https://api.binance.com",
        "https://api1.binance.com",
        "https://api2.binance.com",
        "https://api3.binance.com",
        "https://api4.binance.com",
        "https://fapi.binance.com",
        "https://dapi.binance.com",
        "https://api.bybit.com",
        "https://www.okx.com",
        "https://api.kraken.com",
        "https://api.coinbase.com",
        "https://api.bitkub.com",
    ]
    missing = [u for u in required if not any(k.startswith(u) for k in KNOWN_LIVE_URLS)]
    ensure(not missing, f"KNOWN_LIVE_URLS lacks {missing}")
    ensure(len(set(KNOWN_LIVE_URLS)) == len(KNOWN_LIVE_URLS), "KNOWN_LIVE_URLS has duplicates")
    venues = "Alpaca, Binance, Bybit, OKX, Kraken, Coinbase, Bitkub"
    return f"{len(KNOWN_LIVE_URLS)} live URLs cover {venues}"


def _tricky_urls() -> list[str]:
    return [
        "https://paper-api.alpaca.markets/",
        "https://paper-api.alpaca.markets/v2",
        "http://paper-api.alpaca.markets",
        "https://PAPER-API.alpaca.markets",
        " https://paper-api.alpaca.markets",
        "https://api.binance.com/testnet",
        "https://testnet.binance.vision.example.com/api/v3",
        "https://user@testnet.binance.vision/api/v3",
        "http://testnet.binance.vision/api/v3",
        "https://testnet.binance.vision:8443/api/v3",
        "https://api-testnet.{hostname}",
        "https://sandbox.example.com",
        "https://api-public.sandbox.exchange.coinbase.com",
        "https://broker-api.sandbox.alpaca.markets",
        "wss://testnet.binance.vision/ws",
        "",
    ]


def check_endpoint_refusals() -> str:
    from kestrel.errors import ConfigError
    from kestrel.execution.safety import (
        ALPACA_PAPER_URL,
        KNOWN_DEMO_URLS,
        KNOWN_LIVE_URLS,
        assert_paper_endpoint,
    )

    refused = 0
    for url in (*KNOWN_LIVE_URLS, *KNOWN_DEMO_URLS, *_tricky_urls()):
        for provider in ("alpaca", "ccxt"):
            for exchange in (None, "binance", "bybit"):
                if provider == "alpaca" and exchange is not None:
                    continue
                if provider == "alpaca" and url == ALPACA_PAPER_URL:
                    continue

                def call(u: str = url, p: str = provider, e: str | None = exchange) -> None:
                    assert_paper_endpoint(u, provider=p, exchange=e)

                msg = expect_raises(ConfigError, call, f"{provider}/{exchange} accepted {url!r}")
                ensure("no live-money mode" in msg, f"message for {url!r} does not say so: {msg}")
                refused += 1
    expect_raises(
        ConfigError,
        lambda: assert_paper_endpoint(ALPACA_PAPER_URL, provider="live"),
        "unknown provider",
    )
    return f"{refused} live, demo and look-alike endpoint checks refused (alpaca and ccxt)"


def check_endpoint_accepts() -> str:
    import ccxt

    from kestrel.execution.safety import (
        ALPACA_PAPER_URL,
        CCXT_SANDBOX_EXCHANGES,
        assert_ccxt_sandbox,
        assert_paper_endpoint,
    )

    assert_paper_endpoint(ALPACA_PAPER_URL, provider="alpaca")
    counts = []
    for exchange_id in CCXT_SANDBOX_EXCHANGES:
        ex = getattr(ccxt, exchange_id)({"apiKey": PLACEHOLDER, "secret": PLACEHOLDER})
        ex.set_sandbox_mode(True)
        urls = assert_ccxt_sandbox(ex, exchange_id)
        counts.append(f"{exchange_id} {len(urls)}")
    ensure(CCXT_SANDBOX_EXCHANGES == ("binance", "bybit"), "sandbox allowlist changed")
    return "paper URL and every real ccxt sandbox URL accepted (" + ", ".join(counts) + ")"


def check_alpaca_refuses_live() -> str:
    import alpaca.trading.client as tc

    from kestrel.errors import ConfigError
    from kestrel.execution.alpaca_adapter import AlpacaAdapter
    from kestrel.execution.safety import KNOWN_DEMO_URLS, KNOWN_LIVE_URLS

    built: list[str] = []

    class Exploding:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            built.append("TradingClient")
            raise AssertionError("TradingClient constructed for a refused URL")

    original = tc.TradingClient
    tc.TradingClient = Exploding  # type: ignore[misc]
    try:
        urls = [*KNOWN_LIVE_URLS, *KNOWN_DEMO_URLS, *_tricky_urls()]
        for url in urls:
            expect_raises(
                ConfigError,
                lambda u=url: AlpacaAdapter(PLACEHOLDER, PLACEHOLDER, base_url=u),
                f"AlpacaAdapter base_url={url!r}",
            )
    finally:
        tc.TradingClient = original  # type: ignore[misc]
    ensure(not built, "the SDK client was constructed before the URL check")
    live = FakeTradingClient("https://api.alpaca.markets")
    expect_raises(
        ConfigError,
        lambda: AlpacaAdapter(PLACEHOLDER, PLACEHOLDER, trading_client=live),
        "injected live trading client",
    )
    ensure(not live.calls, "the live client was called")
    real = AlpacaAdapter(PLACEHOLDER, PLACEHOLDER)
    base = real.client._base_url
    ensure(getattr(base, "value", base) == "https://paper-api.alpaca.markets", f"base {base}")
    ensure(real.client._sandbox is True, "TradingClient not in paper mode")
    return (
        f"{len(urls)} URLs refused before TradingClient exists; real client built with paper=True "
        "points at paper-api.alpaca.markets"
    )


def check_ccxt_refuses_live() -> str:
    from kestrel.errors import ConfigError
    from kestrel.execution.ccxt_adapter import CcxtAdapter
    from kestrel.execution.safety import KNOWN_DEMO_URLS, KNOWN_LIVE_URLS

    n = 0
    for url in (*KNOWN_LIVE_URLS, *KNOWN_DEMO_URLS, *_tricky_urls()):
        shapes: list[object] = [
            url,
            {"public": url},
            {"public": BINANCE_TEST["public"], "private": url},
            {"public": BINANCE_TEST["public"], "nested": {"deep": [BINANCE_TEST["public"], url]}},
        ]
        for shape in shapes:
            fake = FakeExchange("binance", test_urls=shape)
            expect_raises(
                ConfigError,
                lambda f=fake: CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=f),
                f"CcxtAdapter with {shape!r}",
            )
            ensure(not fake.calls, f"network call before refusal: {fake.calls}")
            n += 1
    odd: list[object] = [{}, {"public": 42}, {"public": None}, 42]
    for shape in odd:
        fake = FakeExchange("binance", test_urls=shape)
        expect_raises(
            ConfigError,
            lambda f=fake: CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=f),
            f"CcxtAdapter with {shape!r}",
        )
    no_sandbox = FakeExchange("binance")
    no_sandbox.set_sandbox_mode = lambda enabled: None  # type: ignore[method-assign]
    no_sandbox.urls["api"] = copy.deepcopy(BINANCE_TEST)
    expect_raises(
        ConfigError,
        lambda: CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=no_sandbox),
        "sandbox flag never set",
    )
    wrong_id = FakeExchange("bybit")
    expect_raises(
        ConfigError,
        lambda: CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=wrong_id),
        "bybit object passed as binance",
    )
    return f"{n} live/demo URL shapes (str, dict, nested) refused with no network call"


def check_ccxt_allowlist() -> str:
    from kestrel.errors import ConfigError
    from kestrel.execution.ccxt_adapter import CcxtAdapter

    names = ["okx", "kraken", "coinbase", "bitkub", "binanceus", "binanceusdm", "bybiteu", ""]
    for name in names:
        msg = expect_raises(
            ConfigError,
            lambda n=name: CcxtAdapter(n, PLACEHOLDER, PLACEHOLDER),
            f"exchange {name!r}",
        )
        ensure("allowed: binance, bybit" in msg, f"message for {name!r}: {msg}")
    real = {}
    for exchange_id in ("binance", "bybit"):
        adapter = CcxtAdapter(exchange_id, PLACEHOLDER, PLACEHOLDER)
        real[exchange_id] = sorted({u.split("/")[2] for u in adapter.sandbox_urls})
        ensure(adapter.exchange.options.get("defaultType") == "spot", "not spot")
    return f"{len(names)} exchanges refused by name (OKX dropped, B04); real clients gated: {real}"


def check_ccxt_regate() -> str:
    from kestrel.errors import ConfigError

    fake = FakeExchange()
    fake.on_load_markets = lambda ex: ex.urls["api"].update(public="https://api.binance.com/api/v3")
    adapter = ccxt_adapter(fake)
    expect_raises(ConfigError, lambda: adapter.market_meta("BTC/USDT"), "rewrite during load")
    fake2 = FakeExchange()
    adapter2 = ccxt_adapter(fake2)
    adapter2.get_quote("BTC/USDT")
    fake2.urls["api"]["private"] = "https://api1.binance.com/api/v3"
    before = list(fake2.calls)
    for label, fn in (
        ("get_quote", lambda: adapter2.get_quote("BTC/USDT")),
        ("get_balance", adapter2.get_balance),
        ("get_open_orders", adapter2.get_open_orders),
        ("cancel_order", lambda: adapter2.cancel_order("1")),
        ("get_bars", lambda: adapter2.get_bars("BTC/USDT", "1d", SATURDAY, SATURDAY)),
    ):
        expect_raises(ConfigError, fn, f"{label} after URL rewrite")
    ensure(fake2.calls == before, f"network calls after the rewrite: {fake2.calls[len(before) :]}")
    import ccxt

    real = ccxt_adapter(None, "binance")
    real.exchange = ccxt.binance({"apiKey": PLACEHOLDER, "secret": PLACEHOLDER})
    real.exchange.set_sandbox_mode(True)
    real.exchange.set_sandbox_mode(False)
    expect_raises(ConfigError, real.check_gate, "sandbox switched off on a real client")
    return "URL rewrites after construction or load_markets refused before the next request"


def _code_tokens(path: Path) -> str:
    out = []
    with path.open("rb") as fh:
        for tok in tokenize.tokenize(fh.readline):
            if tok.type not in (tokenize.STRING, tokenize.COMMENT, tokenize.ENCODING):
                out.append(tok.string)
    return " ".join(out)


def check_no_live_path() -> str:
    import typer.main

    from kestrel.cli import app
    from kestrel.config import AdapterConfig, RunConfig, Secrets

    forbidden = [
        r"paper\s*=\s*False",
        r"set_sandbox_mode \( False",
        r"\burl_override\b",
        r"\bTRADING_LIVE\b",
        r"\benable_demo_trading\b",
        r"\bapiBackup\b",
        r"\blive_mode\b",
        r"\bKESTREL_LIVE\b",
    ]
    hits = []
    files = sorted((ROOT / "src" / "kestrel").rglob("*.py"))
    for path in files:
        code = _code_tokens(path)
        for pattern in forbidden:
            if re.search(pattern, code):
                hits.append(f"{path.relative_to(ROOT).as_posix()}: {pattern}")
    ensure(not hits, f"live-mode code found: {hits}")
    options: list[str] = []

    def walk(cmd: Any) -> None:
        for param in getattr(cmd, "params", []):
            options.extend(getattr(param, "opts", []))
        for sub in (getattr(cmd, "commands", None) or {}).values():
            walk(sub)

    walk(typer.main.get_command(app))
    mode_words = {"live", "endpoint", "url", "sandbox", "testnet", "paper"}
    live_opts = sorted({o for o in options if mode_words & set(o.lstrip("-").lower().split("-"))})
    ensure(not live_opts, f"CLI options naming live or endpoints: {live_opts}")
    ensure(
        set(AdapterConfig.model_fields) == {"kind", "exchange", "mock_scenario"},
        f"AdapterConfig fields changed: {sorted(AdapterConfig.model_fields)}",
    )
    kinds = typing.get_args(AdapterConfig.model_fields["kind"].annotation)
    ensure(set(kinds) == {"mock", "ccxt", "alpaca"}, f"adapter kinds {kinds}")
    bad_parts = {"url", "urls", "endpoint", "host", "hostname", "sandbox", "testnet", "paper"}
    names: list[str] = []

    def fields_of(model: Any, prefix: str) -> None:
        for name, info in model.model_fields.items():
            names.append(f"{prefix}{name}")
            ann = info.annotation
            if isinstance(ann, type) and hasattr(ann, "model_fields"):
                fields_of(ann, f"{prefix}{name}.")

    fields_of(RunConfig, "")
    fields_of(Secrets, "env:")
    suspicious = [
        n
        for n in names
        if bad_parts & set(n.split(".")[-1].removeprefix("env:").lower().split("_"))
        or "live_mode" in n.lower()
    ]
    ensure(not suspicious, f"config or env fields that could select an endpoint: {suspicious}")
    return (
        f"no live-mode code in {len(files)} files; no CLI option, config field or env var "
        f"selects an endpoint ({len(options)} options, {len(names)} fields)"
    )


def check_smoke_safety() -> str:
    out = run(
        [
            sys.executable,
            "scripts/smoke.py",
            "--only",
            "safety-urls",
            "--only",
            "safety-adapters",
        ]
    )
    for step in ("safety-urls", "safety-adapters"):
        ensure(re.search(rf"^PASS .*{step}:", out, re.MULTILINE), f"smoke {step} did not pass")
    return "smoke steps safety-urls and safety-adapters pass"


# --------------------------------------------------------------------------- decimal boundary


def check_decimal_types() -> str:
    from kestrel.execution import protocol

    money = {
        "Quote": ("bid", "ask"),
        "Position": ("qty", "avg_cost", "market_value"),
        "Balance": ("cash", "equity"),
        "OrderRequest": ("qty", "limit_price"),
        "Order": ("qty", "filled_qty", "avg_fill_price", "fee"),
    }
    n = 0
    for cls_name, names in money.items():
        hints = typing.get_type_hints(getattr(protocol, cls_name))
        for name in names:
            args = set(typing.get_args(hints[name])) or {hints[name]}
            ensure(Decimal in args, f"{cls_name}.{name} is {hints[name]}, not Decimal")
            ensure(float not in args, f"{cls_name}.{name} admits float")
            n += 1
    return f"{n} money fields on the 5 value types are Decimal"


def check_to_decimal() -> str:
    from kestrel.errors import AdapterError
    from kestrel.execution.money import to_decimal, to_float

    cases = [
        ((0.1,), Decimal("0.1")),
        ((0.123456789, 1e-6), Decimal("0.123456")),
        ((0.9999999, 1e-6), Decimal("0.999999")),
        ((1.23, 0.5), Decimal("1.0")),
        ((5, 1), Decimal("5")),
        (("2.5",), Decimal("2.5")),
        ((Decimal("0.30000000000000004"), Decimal("0.00001")), Decimal("0.3")),
        ((-0.0000001, 1e-6), Decimal(0)),
        ((7.0, 0), Decimal("7.0")),
    ]
    for args, want in cases:
        got = to_decimal(*args)  # type: ignore[arg-type]
        ensure(got == want, f"to_decimal{args} = {got!r}, want {want!r}")
    for bad in (float("nan"), float("inf"), None, True, "abc"):
        expect_raises(AdapterError, lambda b=bad: to_decimal(b), f"to_decimal({bad!r})")
    expect_raises(AdapterError, lambda: to_decimal(1, -1), "negative step")
    expect_raises(AdapterError, lambda: to_float(Decimal("NaN")), "to_float(NaN)")
    ensure(to_float(Decimal("0.1")) == 0.1, "to_float")
    return f"to_decimal quantises toward zero on {len(cases)} cases; NaN, inf, None refused"


def check_no_float_money() -> str:
    problems = []
    files = sorted(EXECUTION.glob("*.py"))
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(ROOT).as_posix()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "float"
                and path.name != "money.py"
            ):
                problems.append(f"{rel}:{node.lineno} float() outside money.py")
            operands: list[ast.expr] = []
            if isinstance(node, ast.BinOp):
                operands = [node.left, node.right]
            elif isinstance(node, ast.AugAssign):
                operands = [node.value]
            for op in operands:
                if isinstance(op, ast.Constant) and isinstance(op.value, float):
                    problems.append(f"{rel}:{node.lineno} float literal in arithmetic")
                if (
                    isinstance(op, ast.Call)
                    and isinstance(op.func, ast.Name)
                    and op.func.id == "float"
                ):
                    problems.append(f"{rel}:{node.lineno} float() in arithmetic")
            if isinstance(node, ast.Import | ast.ImportFrom):
                mods = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
                if "math" in mods:
                    problems.append(f"{rel}:{node.lineno} imports math")
    ensure(not problems, "; ".join(problems))
    # And at run time: nothing an adapter returns carries a float.
    from kestrel.clock import SimClock
    from kestrel.execution.mock_adapter import MockAdapter
    from kestrel.execution.protocol import OrderRequest

    mock = MockAdapter(clock=SimClock(MONDAY_OPEN), price_feed=lambda s, t: 101.37)
    objs: list[Any] = [
        mock.place_order(OrderRequest("BTC/USDT", "buy", Decimal("0.3"), "kst-a")),
        mock.get_quote("BTC/USDT"),
        mock.get_balance(),
        *mock.get_positions(),
    ]
    ccxt = ccxt_adapter()
    objs += [
        ccxt.get_quote("BTC/USDT"),
        ccxt.get_balance(),
        *ccxt.get_positions(),
        ccxt.place_order(OrderRequest("BTC/USDT", "buy", Decimal("0.01"), "kst-b")),
    ]
    for obj in objs:
        no_floats(obj, type(obj).__name__)
    return (
        f"no float() outside money.py and no float literal in arithmetic in {len(files)} files; "
        f"{len(objs)} returned values carry Decimal only"
    )


# --------------------------------------------------------------------------- idempotency


def check_client_ids() -> str:
    from kestrel.execution.safety import (
        CLIENT_ID_RULES,
        client_order_id,
        client_order_id_matches,
        venue_client_order_id,
    )

    ts = datetime(2025, 6, 2, tzinfo=UTC)
    cid = client_order_id("sma_cross", "BTC/USDT", ts, 0)
    ensure(cid == "kst-sma_cross-BTC-USDT-20250602T000000-0", f"canonical id {cid}")
    ids = [
        client_order_id(s, sym, ts + timedelta(hours=h), n)
        for s in ("sma_cross", "boll_revert", "xs_rank")
        for sym in ("BTC/USDT", "DOGE/USDT", "BRK.B", "AAPL")
        for h in range(3)
        for n in (0, 1, 9000)
    ]
    for venue, rule in CLIENT_ID_RULES.items():
        out = [venue_client_order_id(c, venue) for c in ids]
        ensure(len(set(out)) == len(ids), f"{venue}: two canonical ids map to one venue id")
        for c, v in zip(ids, out, strict=True):
            ensure(len(v) <= rule.max_len, f"{venue}: {v} longer than {rule.max_len}")
            ensure(re.fullmatch(r"[A-Za-z0-9_-]+", v), f"{venue}: {v} has unsafe characters")
            ensure(v.startswith("kst-"), f"{venue}: {v} lost the kst- prefix")
            ensure(v == venue_client_order_id(c, venue), f"{venue}: not deterministic")
            ensure(client_order_id_matches(c, v), f"{venue}: {v} does not match {c}")
            ensure(not client_order_id_matches(c + "x", v), "matches a different id")
    ensure(venue_client_order_id(cid, "alpaca") == cid, "an id that fits must pass unchanged")
    ensure(len(venue_client_order_id(cid, "binance")) <= 36, "binance id too long")
    return f"{len(ids)} canonical ids fit binance/bybit (36) and alpaca (128), kst- kept, unique"


def check_ccxt_idempotency() -> str:
    import ccxt

    from kestrel.errors import AdapterError
    from kestrel.execution.protocol import OrderRequest
    from kestrel.execution.safety import client_order_id

    cid = client_order_id("boll_revert", "BTC/USDT", MONDAY_OPEN, 3)
    req = OrderRequest("BTC/USDT", "buy", Decimal("0.01"), cid)
    fake = FakeExchange()
    adapter = ccxt_adapter(fake)
    first = adapter.place_order(req)
    second = adapter.place_order(req)
    ensure(len(fake.created) == 1, f"{len(fake.created)} create_order calls for one client id")
    ensure(first.order_id == second.order_id, "a retry returned a different order")
    ensure(first.client_order_id == cid, f"reported id {first.client_order_id}, want {cid}")
    sent = fake.created[0]["cid"]
    ensure(len(sent) <= 36 and sent.startswith("kst-"), f"venue id {sent!r}")
    ensure(first.status == "filled" and first.filled_qty == Decimal("0.01"), f"{first}")
    # a fresh adapter (after a restart) still finds the filled order among closed orders
    restarted = ccxt_adapter(fake)
    again = restarted.place_order(req)
    ensure(len(fake.created) == 1 and again.order_id == first.order_id, "restart re-submitted")
    # an open order is found too
    fake_open = FakeExchange()
    fake_open.resting = True
    a2 = ccxt_adapter(fake_open)
    o1 = a2.place_order(req)
    o2 = ccxt_adapter(fake_open).place_order(req)
    ensure(len(fake_open.created) == 1 and o1.order_id == o2.order_id, "open order re-submitted")
    ensure(o1.status == "open" and o1 in a2.get_open_orders(), "open order not listed")
    # a failed lookup never submits
    fake_err = FakeExchange()
    fake_err.raise_on["fetch_open_orders"] = ccxt.RequestTimeout("timed out")
    msg = expect_raises(AdapterError, lambda: ccxt_adapter(fake_err).place_order(req), "lookup")
    ensure(not fake_err.created and "timeout" in msg, f"submitted after a failed lookup: {msg}")
    # a duplicate-id error from the venue returns the order that exists
    fake_dup = FakeExchange()
    fake_dup.duplicate_after_create = True
    dup = ccxt_adapter(fake_dup).place_order(req)
    ensure(dup.order_id == "1", "duplicate-id error did not resolve to the existing order")
    # a reply with the ids only (Bybit) still yields a usable order, never an error
    fake_sparse = FakeExchange()
    fake_sparse.sparse_create = True
    sparse = ccxt_adapter(fake_sparse).place_order(req)
    ensure(sparse.side == "buy" and sparse.qty == Decimal("0.01"), f"sparse reply {sparse}")
    ensure(sparse.status == "open" and sparse.symbol == "BTC/USDT", f"sparse reply {sparse}")
    # no closed-order lookup: refuse rather than risk a double fill
    fake_blind = FakeExchange()
    fake_blind.has = {"fetchOpenOrders": True}
    expect_raises(AdapterError, lambda: ccxt_adapter(fake_blind).place_order(req), "blind")
    ensure(not fake_blind.created, "submitted without a closed-order lookup")
    # limit orders need a price; cancel works and is idempotent
    lim = OrderRequest("BTC/USDT", "buy", Decimal("0.01"), "kst-lim", order_type="limit")
    expect_raises(AdapterError, lambda: ccxt_adapter(FakeExchange()).place_order(lim), "no price")
    a2.cancel_order(o1.order_id)
    ensure(a2.get_order(o1.order_id).status == "cancelled", "cancel did not cancel")
    a2.cancel_order(o1.order_id)
    return "retries, restarts, open and closed orders, duplicate-id errors: one submission each"


def check_alpaca_rules() -> str:
    from kestrel.clock import SimClock
    from kestrel.errors import AdapterError, ConfigError
    from kestrel.execution.alpaca_adapter import AlpacaAdapter
    from kestrel.execution.protocol import OrderRequest
    from kestrel.execution.safety import client_order_id

    def make(market: str, at: datetime) -> tuple[Any, FakeTradingClient]:
        client = FakeTradingClient()
        adapter = AlpacaAdapter(
            PLACEHOLDER,
            PLACEHOLDER,
            market=market,  # type: ignore[arg-type]
            trading_client=client,
            clock=SimClock(at),
        )
        return adapter, client

    cid = client_order_id("sma_cross", "AAPL", MONDAY_OPEN, 0)
    req = OrderRequest("AAPL", "buy", Decimal("0.123456"), cid)
    closed, client = make("equities", SATURDAY)
    msg = expect_raises(AdapterError, lambda: closed.place_order(req), "Saturday order")
    ensure(msg == "market closed", f"message {msg!r}")
    ensure("submit_order" not in client.calls, "submitted while the market was closed")
    adapter, client = make("equities", MONDAY_OPEN)
    o1 = adapter.place_order(req)
    o2 = adapter.place_order(req)
    ensure(client.calls.count("submit_order") == 1, "a retry submitted twice")
    ensure(o1.order_id == o2.order_id and o1.client_order_id == cid, "idempotency")
    sent = client.submitted[0]
    ensure(str(sent.time_in_force.value) == "day", f"equities tif {sent.time_in_force}")
    ensure(str(sent.side.value) == "buy" and sent.qty == 0.123456, f"sent {sent}")
    no_floats(o1, "Order")
    lim = OrderRequest("AAPL", "buy", Decimal(1), "kst-l", order_type="limit")
    expect_raises(AdapterError, lambda: adapter.place_order(lim), "limit order on equities")
    gtc = OrderRequest("AAPL", "buy", Decimal(1), "kst-g", time_in_force="gtc")
    expect_raises(AdapterError, lambda: adapter.place_order(gtc), "gtc on equities")
    crypto, cclient = make("crypto", SATURDAY)
    crypto.place_order(OrderRequest("BTC/USD", "buy", Decimal("0.001"), "kst-c"))
    sent_c = cclient.submitted[0]
    ensure(str(sent_c.time_in_force.value) == "gtc" and sent_c.symbol == "BTC/USD", "crypto tif")
    pos = crypto.get_positions()
    ensure(pos[0].symbol == "BTC/USD" and pos[0].qty == Decimal("0.5"), f"positions {pos}")
    bal = crypto.get_balance()
    ensure(bal.cash == Decimal("1000.25") and bal.equity == Decimal("1050.25"), f"{bal}")
    pdt, pclient = make("equities", MONDAY_OPEN)
    pclient.submit_error = FakeApiError(
        403, '{"code":40310100,"message":"trade denied due to pattern day trading protection"}'
    )
    msg = expect_raises(AdapterError, lambda: pdt.place_order(req), "PDT rejection")
    ensure("pattern-day-trader" in msg, f"PDT message not clear: {msg}")
    broken, bclient = make("equities", MONDAY_OPEN)
    bclient.lookup_error = FakeApiError(500, "internal error")
    expect_raises(AdapterError, lambda: broken.place_order(req), "lookup failure")
    ensure("submit_order" not in bclient.calls, "submitted after a failed lookup")
    tampered, tclient = make("equities", MONDAY_OPEN)
    tclient._base_url = "https://api.alpaca.markets"
    expect_raises(ConfigError, lambda: tampered.place_order(req), "client re-pointed at live")
    ensure("submit_order" not in tclient.calls, "submitted to a re-pointed client")
    meta = adapter.market_meta("AAPL")
    ensure(meta.lot_step == 1e-6 and meta.min_notional == 1.0, f"equities meta {meta}")
    return (
        "market closed refused, day/gtc, market-only, fractional qty, one submission per id, "
        "PDT readable, re-pointed client refused"
    )


# --------------------------------------------------------------------------- mock


def check_mock_scenarios() -> str:
    from kestrel.clock import SimClock
    from kestrel.errors import AdapterError, ConfigError
    from kestrel.execution.mock_adapter import MockAdapter, Scenario
    from kestrel.execution.protocol import OrderRequest

    def make(**kw: Any) -> tuple[MockAdapter, SimClock]:
        clock = SimClock(MONDAY_OPEN)
        feed = lambda s, t: 100.0 + (t - MONDAY_OPEN).total_seconds() / 60  # noqa: E731
        return MockAdapter(clock=clock, price_feed=feed, scenario=Scenario(**kw)), clock

    def buy(m: MockAdapter, cid: str, sym: str = "BTC/USDT", qty: str = "1") -> Any:
        return m.place_order(OrderRequest(sym, "buy", Decimal(qty), cid))

    done = []
    m, _ = make(reject_symbols=["ETH/USDT"])
    ensure(buy(m, "a", "ETH/USDT").status == "rejected" and buy(m, "b").status == "filled", "sym")
    done.append("reject by symbol")
    m, _ = make(reject_every_nth=2)
    statuses = [buy(m, f"n{i}").status for i in range(4)]
    ensure(statuses == ["filled", "rejected", "filled", "rejected"], f"every nth: {statuses}")
    done.append("reject every nth")
    m, _ = make(partial_fill_fraction=0.25)
    o = buy(m, "p")
    ensure(o.status == "partially_filled" and o.filled_qty == Decimal("0.25"), f"partial {o}")
    done.append("partial fill")
    m, _ = make(timeout_symbols=["BTC/USDT"])
    o = buy(m, "t")
    ensure(o.status == "open" and m.get_open_orders() == [o], "timeout order not open")
    m.settle_open()
    ensure(m.get_order(o.order_id).status == "filled", "settle_open did not fill")
    done.append("timeout + settle_open")
    m, clock = make(latency_seconds=30)
    o = buy(m, "l")
    clock.advance(timedelta(seconds=10))
    ensure(m.get_order(o.order_id).status == "open", "filled before the latency passed")
    clock.advance(timedelta(seconds=25))
    f = m.get_order(o.order_id)
    ensure(f.status == "filled" and f.avg_fill_price == Decimal("100.5"), f"latency fill {f}")
    ensure(f.submitted_at == MONDAY_OPEN, "latency fill lost its submission time")
    m2, clock2 = make(latency_seconds=30)
    o = buy(m2, "lc")
    m2.cancel_order(o.order_id)
    clock2.advance(timedelta(seconds=60))
    ensure(m2.get_order(o.order_id).status == "cancelled", "cancelled latency order filled")
    done.append("latency")
    m, clock = make(stale_quote_seconds=120)
    q = m.get_quote("BTC/USDT")
    ensure(q.ts == MONDAY_OPEN - timedelta(seconds=120), f"stale quote ts {q.ts}")
    done.append("stale quote")
    m, _ = make(fail_calls=["get_balance", "place_order"])
    expect_raises(AdapterError, m.get_balance, "scripted get_balance failure")
    m.get_balance()
    expect_raises(AdapterError, lambda: buy(m, "f"), "scripted place_order failure")
    ensure(buy(m, "f").status == "filled", "second place_order should succeed")
    done.append("scripted failure per method")
    m, _ = make(fee_rate=0.002)
    o = buy(m, "fee", qty="2")
    ensure(o.fee == Decimal("2") * Decimal("100") * Decimal("0.002"), f"fee {o.fee}")
    ensure(m.cash == Decimal(100_000) - Decimal(200) - o.fee, f"cash {m.cash}")
    done.append("fee rate")
    m, _ = make()
    buy(m, "d")
    cash = m.cash
    ensure(m.drift("BTC/USDT", "0.5") == Decimal("1.5") and m.cash == cash, "drift")
    ensure(m.drift("BTC/USDT", -5) == 0 and not m.get_positions(), "drift floor")
    done.append("drift")
    o1, o2 = buy(m, "same"), buy(m, "same")
    ensure(o1 == o2 and m.calls.count("place_order") >= 2, "idempotency")
    ensure(m.place_order(OrderRequest("X", "sell", Decimal(1), "s")).status == "rejected", "sell")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "scenario.yaml"
        path.write_text(
            "reject_symbols: [ETH/USDT]\nreject_every_nth: 3\npartial_fill_fraction: 0.5\n"
            "timeout_symbols: [SOL/USDT]\nlatency_seconds: 2.5\nstale_quote_seconds: 60\n"
            "fail_calls: [get_quote]\nfee_rate: 0.0005\n",
            encoding="utf-8",
        )
        sc = Scenario.from_yaml(path)
        ensure(sc.latency_seconds == 2.5 and sc.fail_calls == ["get_quote"], f"yaml {sc}")
        path.write_text("reject_symbol: [ETH/USDT]\n", encoding="utf-8")
        msg = expect_raises(ConfigError, lambda: Scenario.from_yaml(path), "unknown key")
        ensure("reject_symbol" in msg, f"unknown key not named: {msg}")
        path.write_text("reject_every_nth: two\n", encoding="utf-8")
        expect_raises(ConfigError, lambda: Scenario.from_yaml(path), "wrong type")
        path.write_text("partial_fill_fraction: 0\n", encoding="utf-8")
        expect_raises(ConfigError, lambda: Scenario.from_yaml(path), "zero fill fraction")
    done.append("YAML load")
    return f"{len(done)} scenario types: " + ", ".join(done)


def check_bar_price_feed() -> str:
    from kestrel.errors import AdapterError, ConfigError
    from kestrel.execution import mock_adapter
    from kestrel.execution.mock_adapter import BarPriceFeed

    frames = daily_frames(("BTC/USDT", "ETH/USDT"), n=5)
    feed = BarPriceFeed(frames)
    t0 = datetime(2025, 1, 1, tzinfo=UTC)
    ensure(feed("BTC/USDT", t0 + timedelta(days=1)) == 100.0, "first close at its close time")
    ensure(feed("BTC/USDT", t0 + timedelta(days=2, hours=5)) == 101.0, "no lookahead")
    ensure(feed("ETH/USDT", t0 + timedelta(days=30)) == 114.0, "last close after the end")
    expect_raises(AdapterError, lambda: feed("BTC/USDT", t0 + timedelta(hours=23)), "pre-close")
    expect_raises(AdapterError, lambda: feed("SOL/USDT", t0 + timedelta(days=2)), "unknown")
    bare = {s: f.drop(columns="timeframe") for s, f in frames.items()}
    expect_raises(ConfigError, lambda: BarPriceFeed(bare), "unknown bar length")
    ensure(BarPriceFeed(bare, bar_seconds=0)("BTC/USDT", t0) == 100.0, "close-time index")
    ensure("bisect_right" in Path(mock_adapter.__file__).read_text(), "not a binary search")
    big = daily_frames(("BTC/USDT",), n=100_000, freq="1h")
    started = time.perf_counter()
    big_feed = BarPriceFeed(big)
    built = time.perf_counter() - started
    started = time.perf_counter()
    for i in range(20_000):
        big_feed("BTC/USDT", t0 + timedelta(hours=1 + (i * 37) % 99_999))
    took = time.perf_counter() - started
    ensure(took < 2.0, f"20 000 lookups on 100 000 bars took {took:.2f}s")
    return (
        f"last closed bar, no lookahead; 20 000 lookups on 100 000 bars in {took:.2f}s "
        f"(index built in {built:.2f}s)"
    )


# --------------------------------------------------------------------------- CCXT specifics


def check_d11_quote_utc() -> str:
    from kestrel.errors import AdapterError

    want = datetime(2023, 11, 14, 22, 13, 20, 123000, tzinfo=UTC)
    for zone in ("Asia/Bangkok", "America/New_York", "UTC"):
        with tz_env(zone):
            q = ccxt_adapter().get_quote("BTC/USDT")
        ensure(q.ts == want and q.ts.utcoffset() == timedelta(0), f"{zone}: quote ts {q.ts!r}")
        ensure(q.bid == Decimal("99.5") and q.ask == Decimal("100.5"), f"bid/ask {q}")
    fake = FakeExchange()
    fake.tickers["BTC/USDT"] = {"bid": 1, "ask": 2, "datetime": "2023-11-14T22:13:20.123Z"}
    ensure(ccxt_adapter(fake).get_quote("BTC/USDT").ts == want, "ISO fallback")
    fake.tickers["BTC/USDT"] = {"bid": 1, "ask": 2}
    expect_raises(AdapterError, lambda: ccxt_adapter(fake).get_quote("BTC/USDT"), "no time")
    fake.tickers["BTC/USDT"] = {"bid": None, "ask": 2, "timestamp": 1}
    expect_raises(AdapterError, lambda: ccxt_adapter(fake).get_quote("BTC/USDT"), "no bid")
    src = (EXECUTION / "ccxt_adapter.py").read_text(encoding="utf-8")
    ensure("datetime.fromtimestamp(ms / 1000, tz=UTC)" in src, "D11 construction changed")
    return "quote ts is the venue's UTC instant under Bangkok, New York and UTC local zones (D11)"


def check_ccxt_positions_meta() -> str:
    from kestrel.errors import AdapterError, ConfigError
    from kestrel.execution import ccxt_adapter as mod

    fake = FakeExchange()
    adapter = ccxt_adapter(fake)
    pos = adapter.get_positions()
    ensure(len(pos) == 1 and pos[0].symbol == "BTC/USDT", f"positions {pos}")
    ensure(pos[0].avg_cost == Decimal(0), "spot avg_cost must be Decimal(0)")
    ensure(pos[0].market_value == Decimal("50.0"), f"market value {pos[0].market_value}")
    doc = mod.CcxtAdapter.get_positions.__doc__ or ""
    ensure("state store carries the cost basis" in doc, "avg_cost=0 not documented")
    bal = adapter.get_balance()
    ensure(bal.cash == Decimal("900.0") and bal.equity == Decimal("1050.0"), f"balance {bal}")
    ensure(bal.currency == "USDT", "balance currency")
    m = adapter.market_meta("BTC/USDT")
    want = (5.0, 0.0001, 0.01, 0.001)
    ensure((m.min_notional, m.lot_step, m.tick_size, m.taker_fee) == want, f"tick-size meta {m}")
    dp = FakeExchange()
    dp.precisionMode = 2
    dp.markets["BTC/USDT"]["precision"] = {"amount": 4, "price": 2}
    m2 = ccxt_adapter(dp).market_meta("BTC/USDT")
    ensure((m2.lot_step, m2.tick_size) == (0.0001, 0.01), f"decimal-places meta {m2}")
    sd = FakeExchange()
    sd.precisionMode = 3
    expect_raises(AdapterError, lambda: ccxt_adapter(sd).market_meta("BTC/USDT"), "sig digits")
    expect_raises(ConfigError, lambda: adapter.market_meta("DOGE/USDT"), "unlisted symbol")
    bare = FakeExchange()
    bare.markets["BTC/USDT"] = {}
    m3 = ccxt_adapter(bare).market_meta("BTC/USDT")
    ensure(m3.lot_step == 1e-5 and m3.min_notional == 10.0, f"defaults {m3}")
    return "positions avg_cost 0 (documented), equity marked; precision as tick size and decimals"


def check_ccxt_errors() -> str:
    import ccxt

    from kestrel.errors import AdapterError, RegionBlockedError

    cases: list[tuple[BaseException, str]] = [
        (ccxt.InsufficientFunds("binance Account has insufficient balance"), "insufficient funds"),
        (ccxt.InvalidOrder("binance Filter failure: LOT_SIZE"), "invalid order"),
        (ccxt.RequestTimeout("binance GET timed out"), "network timeout"),
        (ccxt.NetworkError("binance connection reset"), "network error"),
        (ccxt.AuthenticationError("binance Invalid API-key"), "authentication failed"),
        (ccxt.ExchangeError("binance something odd"), "ExchangeError"),
    ]
    for exc, phrase in cases:
        fake = FakeExchange()
        fake.raise_on["fetch_balance"] = exc
        msg = expect_raises(AdapterError, ccxt_adapter(fake).get_balance, type(exc).__name__)
        ensure(phrase in msg and "binance testnet" in msg, f"{type(exc).__name__}: {msg}")
    fake = FakeExchange()
    fake.raise_on["fetch_ticker"] = ccxt.ExchangeNotAvailable(
        'binance GET https://testnet.binance.vision 451 {"msg":"Service unavailable from a '
        'restricted location"}'
    )
    msg = expect_raises(RegionBlockedError, lambda: ccxt_adapter(fake).get_quote("BTC/USDT"), "451")
    ensure("blocked from this region" in msg, f"region message: {msg}")
    return f"{len(cases)} CCXT error kinds and a region block become readable AdapterErrors"


# --------------------------------------------------------------------------- factory and rest


def check_factory() -> str:
    from kestrel.clock import SimClock
    from kestrel.config import Secrets, load_run_config, template_dir
    from kestrel.errors import ConfigError
    from kestrel.execution.alpaca_adapter import AlpacaAdapter
    from kestrel.execution.ccxt_adapter import CcxtAdapter
    from kestrel.execution.factory import build_adapter
    from kestrel.execution.mock_adapter import MockAdapter

    clock = SimClock(MONDAY_OPEN)
    empty = Secrets.model_validate({})
    keys = Secrets.model_validate(
        {
            "KESTREL_CCXT_API_KEY": PLACEHOLDER,
            "KESTREL_CCXT_SECRET": PLACEHOLDER,
            "APCA_API_KEY_ID": PLACEHOLDER,
            "APCA_API_SECRET_KEY": PLACEHOLDER,
        }
    )
    crypto = load_run_config(template_dir() / "paper_crypto.yaml")
    msg = expect_raises(ConfigError, lambda: build_adapter(crypto, empty, clock), "ccxt no keys")
    ensure("KESTREL_CCXT_API_KEY" in msg and "KESTREL_CCXT_SECRET" in msg, f"message: {msg}")
    ccxt_ad = build_adapter(crypto, keys, clock)
    ensure(isinstance(ccxt_ad, CcxtAdapter) and ccxt_ad.name == "ccxt:binance:sandbox", "ccxt")
    ensure(ccxt_ad.clock is clock, "factory did not pass the clock")
    okx = crypto.model_copy(deep=True)
    okx.adapter.exchange = "okx"
    expect_raises(ConfigError, lambda: build_adapter(okx, keys, clock), "okx via factory")
    mismatch = Secrets.model_validate(
        {
            "KESTREL_CCXT_API_KEY": PLACEHOLDER,
            "KESTREL_CCXT_SECRET": PLACEHOLDER,
            "KESTREL_CCXT_EXCHANGE": "bybit",
        }
    )
    expect_raises(ConfigError, lambda: build_adapter(crypto, mismatch, clock), "env mismatch")
    equities = load_run_config(template_dir() / "paper_equities.yaml")
    msg = expect_raises(ConfigError, lambda: build_adapter(equities, empty, clock), "alpaca")
    ensure("APCA_API_KEY_ID" in msg, f"message: {msg}")
    alp = build_adapter(equities, keys, clock)
    ensure(isinstance(alp, AlpacaAdapter) and alp.market == "equities", "alpaca adapter")
    mock_cfg = load_run_config(template_dir() / "quickstart_synthetic.yaml")
    ensure(mock_cfg.adapter.kind == "mock", "quickstart is not mock")
    expect_raises(ConfigError, lambda: build_adapter(mock_cfg, empty, clock), "mock no prices")
    frames = daily_frames(("BTC/USDT",), n=10)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "s.yaml"
        path.write_text("reject_every_nth: 7\n", encoding="utf-8")
        mock_cfg.adapter.mock_scenario = path
        mock = build_adapter(mock_cfg, empty, clock, frames=frames)
    ensure(isinstance(mock, MockAdapter), "mock adapter")
    assert isinstance(mock, MockAdapter)
    ensure(mock.scenario.reject_every_nth == 7, "scenario YAML not loaded")
    ensure(mock.cash == Decimal(str(mock_cfg.backtest.initial_cash)), "initial cash")
    q = mock.get_quote("BTC/USDT")
    ensure(q.bid > 0 and isinstance(q.bid, Decimal), "mock quote from frames")
    return "mock (frames, YAML scenario), ccxt and alpaca built; missing keys name the variables"


def check_bitkub() -> str:
    from kestrel.execution.bitkub_adapter import BitkubAdapter

    msg = expect_raises(NotImplementedError, BitkubAdapter, "BitkubAdapter()")
    ensure("no sandbox" in msg, f"message: {msg}")
    return "BitkubAdapter() raises NotImplementedError (no sandbox, interface documented)"


def _load_contract_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "contract_check", ROOT / "scripts/contract_check.py"
    )
    ensure(spec is not None and spec.loader is not None, "cannot load contract_check.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["contract_check"] = module
    spec.loader.exec_module(module)
    return module


def check_contract_harness() -> str:
    from kestrel.clock import SimClock
    from kestrel.config import Secrets
    from kestrel.execution.mock_adapter import MockAdapter

    cc = _load_contract_module()
    empty = Secrets.model_validate({})
    keys = Secrets.model_validate(
        {"KESTREL_CCXT_API_KEY": PLACEHOLDER, "KESTREL_CCXT_SECRET": PLACEHOLDER}
    )
    ok, why = cc.enabled("ccxt", {}, keys)
    ensure(not ok and "KESTREL_INTEGRATION" in why, f"ran without KESTREL_INTEGRATION: {why}")
    ok, why = cc.enabled("ccxt", {"KESTREL_INTEGRATION": "1"}, empty)
    ensure(not ok and "KESTREL_CCXT_API_KEY" in why, f"ran without keys: {why}")
    ok, _ = cc.enabled("ccxt", {"KESTREL_INTEGRATION": "1"}, keys)
    ensure(ok, "would not run with the flag and keys")
    ok, why = cc.enabled("alpaca", {"KESTREL_INTEGRATION": "1"}, keys)
    ensure(not ok and "APCA_API_KEY_ID" in why, "alpaca ran with ccxt keys only")
    # The harness logic, against doubles only (never a real endpoint).
    fake = FakeExchange()
    fake.tickers["BTC/USDT"]["timestamp"] = int(time.time() * 1000)
    results = cc.run_contract(ccxt_adapter(fake), "BTC/USDT")
    failed = [f"{r.name}: {r.detail}" for r in results if r.status == "FAIL"]
    ensure(not failed, f"contract harness against a CCXT double: {failed}")
    ensure(any(r.name == "cancel_order" for r in results), "no order round trip")
    frames = daily_frames(("BTC/USDT",), n=10)
    from kestrel.execution.mock_adapter import BarPriceFeed

    mock = MockAdapter(clock=SimClock(MONDAY_OPEN), price_feed=BarPriceFeed(frames), bars=frames)
    read_only = cc.run_contract(mock, "BTC/USDT", place_order=False)
    ensure(all(r.status != "FAIL" for r in read_only), f"read-only harness: {read_only}")
    return (
        f"gated on KESTREL_INTEGRATION=1 and keys; {len(results)} contract calls pass against a "
        "CCXT double (never run against an endpoint here)"
    )


def check_handoff() -> str:
    path = ROOT / "docs" / "handoff" / "02e.md"
    ensure(path.is_file(), "docs/handoff/02e.md missing")
    text = path.read_text(encoding="utf-8")
    for needle in (
        "Summary line",
        "Defects closed",
        "Contract changes",
        "Requests for other owners",
        "Decisions",
        "Provider facts",
        "ccxt/okx.py",
        "alpaca/common/enums.py",
        "safety-adapters",
    ):
        ensure(needle in text, f"handoff note lacks {needle!r}")
    return "handoff note has the template sections, provider facts and the smoke flip request"


# --------------------------------------------------------------------------- runner

CHECKS: list[tuple[str, Callable[[], str], bool]] = [
    ("ruff", check_ruff, True),
    ("mypy", check_mypy, True),
    ("lint-imports", check_lint_imports, True),
    ("live-urls-complete", check_live_urls_complete, False),
    ("endpoint-refusals", check_endpoint_refusals, False),
    ("endpoint-accepts", check_endpoint_accepts, False),
    ("alpaca-refuses-live", check_alpaca_refuses_live, False),
    ("ccxt-refuses-live", check_ccxt_refuses_live, False),
    ("ccxt-allowlist", check_ccxt_allowlist, False),
    ("ccxt-regate", check_ccxt_regate, False),
    ("no-live-path", check_no_live_path, False),
    ("smoke-safety", check_smoke_safety, False),
    ("decimal-types", check_decimal_types, False),
    ("to-decimal", check_to_decimal, False),
    ("no-float-money", check_no_float_money, False),
    ("client-ids", check_client_ids, False),
    ("ccxt-idempotency", check_ccxt_idempotency, False),
    ("alpaca-rules", check_alpaca_rules, False),
    ("mock-scenarios", check_mock_scenarios, False),
    ("bar-price-feed", check_bar_price_feed, False),
    ("d11-quote-utc", check_d11_quote_utc, False),
    ("ccxt-positions-meta", check_ccxt_positions_meta, False),
    ("ccxt-errors", check_ccxt_errors, False),
    ("factory", check_factory, False),
    ("bitkub-stub", check_bitkub, False),
    ("contract-harness", check_contract_harness, False),
    ("handoff", check_handoff, False),
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="plan 02e done-when checks")
    parser.add_argument("--fast", action="store_true", help="skip ruff, mypy and import-linter")
    parser.add_argument("--only", action="append", help="run only the named check (repeatable)")
    args = parser.parse_args(argv)
    sys.path.insert(0, str(ROOT / "src"))
    failed = []
    started = time.perf_counter()
    for name, fn, slow in CHECKS:
        if args.only and name not in args.only:
            continue
        if args.fast and slow:
            print(f"SKIP  {name} (--fast)")
            continue
        t0 = time.perf_counter()
        try:
            detail, ok = fn(), True
        except CheckError as exc:
            detail, ok = str(exc), False
        except Exception as exc:  # noqa: BLE001 - any crash is a failed check
            detail, ok = f"{type(exc).__name__}: {exc}", False
            if os.environ.get("KESTREL_CHECK_DEBUG"):
                traceback.print_exc()
        print(f"{'PASS' if ok else 'FAIL':5} {name}: {detail} [{time.perf_counter() - t0:.1f}s]")
        if not ok:
            failed.append(name)
    total = time.perf_counter() - started
    if failed:
        print(f"checks/02e: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/02e: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
