"""The safety gate against the real, installed SDK classes (ccxt 4.5, alpaca-py 0.45), offline.

Their constructors make no request (the socket guard fails the test if one tries); only the URL
tables and flags they set up are inspected. This is the integration half of
``tests/unit/execution/test_safety_gate.py``: the doubles there mirror what these objects do.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import ccxt
import pytest

from kestrel.clock import SimClock
from kestrel.config import RunConfig, Secrets
from kestrel.errors import AdapterError, ConfigError
from kestrel.execution import build_adapter
from kestrel.execution.alpaca_adapter import AlpacaAdapter
from kestrel.execution.ccxt_adapter import CcxtAdapter
from kestrel.execution.protocol import OrderRequest
from kestrel.execution.safety import (
    ALPACA_PAPER_URL,
    CCXT_SANDBOX_EXCHANGES,
    CCXT_SANDBOX_HOSTS,
    KNOWN_LIVE_URLS,
    assert_alpaca_client,
    assert_ccxt_sandbox,
    assert_paper_endpoint,
    iter_api_urls,
)
from tests.helpers import SIM_START
from tests.unit.execution._doubles import PLACEHOLDER, FakeExchange

MakeConfig = Callable[..., RunConfig]


def _resolved(exchange: Any) -> list[str]:
    hostname = getattr(exchange, "hostname", None)
    return [
        url.replace("{hostname}", hostname) if isinstance(hostname, str) else url
        for _, url in iter_api_urls(exchange.urls["api"])
    ]


@pytest.mark.parametrize("exchange_id", CCXT_SANDBOX_EXCHANGES)
def test_real_ccxt_sandbox_urls_pass_the_gate(exchange_id: str) -> None:
    adapter = CcxtAdapter(exchange_id, PLACEHOLDER, PLACEHOLDER, clock=SimClock(SIM_START))
    assert isinstance(adapter.exchange, getattr(ccxt, exchange_id))
    assert adapter.exchange.isSandboxModeEnabled is True
    hosts = {url.split("/")[2] for url in adapter.sandbox_urls}
    assert hosts and hosts <= set(CCXT_SANDBOX_HOSTS[exchange_id])
    assert adapter.exchange.options["defaultType"] == "spot"
    assert adapter.exchange.options["warnOnFetchOpenOrdersWithoutSymbol"] is False
    assert adapter.exchange.apiKey == PLACEHOLDER


@pytest.mark.parametrize("exchange_id", CCXT_SANDBOX_EXCHANGES)
def test_real_ccxt_live_urls_are_refused(exchange_id: str) -> None:
    live = getattr(ccxt, exchange_id)({"apiKey": PLACEHOLDER, "secret": PLACEHOLDER})
    with pytest.raises(ConfigError, match="sandbox mode is not enabled"):
        assert_ccxt_sandbox(live, exchange_id)
    live.isSandboxModeEnabled = True  # lie about the flag: the URLs still give it away
    with pytest.raises(ConfigError, match="no live-money mode"):
        assert_ccxt_sandbox(live, exchange_id)
    refused = 0
    for url in _resolved(live):
        with pytest.raises(ConfigError):
            assert_paper_endpoint(url, provider="ccxt", exchange=exchange_id)
        refused += 1
    assert refused >= 5


def test_real_ccxt_sandbox_switched_off_is_refused_before_the_next_request() -> None:
    adapter = CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, clock=SimClock(SIM_START))
    adapter.exchange.set_sandbox_mode(False)
    with pytest.raises(ConfigError, match="sandbox mode is not enabled"):
        adapter.check_gate()
    with pytest.raises(ConfigError):
        adapter.get_quote("BTC/USDT")


@pytest.mark.parametrize("exchange_id", ["okx", "kraken", "coinbase", "binanceus", "bybit "])
def test_real_ccxt_exchanges_off_the_allowlist_are_refused(exchange_id: str) -> None:
    with pytest.raises(ConfigError, match="allowed: binance, bybit"):
        CcxtAdapter(exchange_id, PLACEHOLDER, PLACEHOLDER)


def test_okx_demo_mode_keeps_its_live_host_so_its_urls_never_pass() -> None:
    """Decision B04: OKX's demo is a header on the live host, not a separate sandbox URL."""
    okx = ccxt.okx({"apiKey": PLACEHOLDER, "secret": PLACEHOLDER, "password": PLACEHOLDER})
    okx.set_sandbox_mode(True)
    urls = _resolved(okx)
    assert urls
    for url in urls:
        with pytest.raises(ConfigError):
            assert_paper_endpoint(url, provider="ccxt")


def test_every_known_live_url_is_refused_with_a_real_ccxt_object_holding_it() -> None:
    for url in KNOWN_LIVE_URLS:
        exchange = ccxt.binance({"apiKey": PLACEHOLDER, "secret": PLACEHOLDER})
        exchange.urls["test"] = {"public": url, "private": url}
        with pytest.raises(ConfigError, match="no live-money mode"):
            CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=exchange)


def test_real_alpaca_trading_client_is_built_for_paper() -> None:
    adapter = AlpacaAdapter(PLACEHOLDER, PLACEHOLDER)
    base = adapter.client._base_url
    assert getattr(base, "value", base) == ALPACA_PAPER_URL
    assert adapter.client._sandbox is True
    assert_alpaca_client(adapter.client)


def test_a_real_live_alpaca_client_is_refused() -> None:
    from alpaca.trading.client import TradingClient

    live = TradingClient(PLACEHOLDER, PLACEHOLDER, paper=False)
    with pytest.raises(ConfigError, match="refusing non-paper Alpaca endpoint"):
        AlpacaAdapter(PLACEHOLDER, PLACEHOLDER, trading_client=live)


def _keys() -> Secrets:
    return Secrets(
        _env_file=None,
        APCA_API_KEY_ID=PLACEHOLDER,
        APCA_API_SECRET_KEY=PLACEHOLDER,
        KESTREL_CCXT_API_KEY=PLACEHOLDER,
        KESTREL_CCXT_SECRET=PLACEHOLDER,
    )


@pytest.mark.parametrize("exchange", CCXT_SANDBOX_EXCHANGES)
def test_build_adapter_gives_a_gated_ccxt_adapter(
    make_run_config: MakeConfig, exchange: str
) -> None:
    cfg = make_run_config("synthetic", adapter={"kind": "ccxt", "exchange": exchange})
    adapter = build_adapter(cfg, _keys(), SimClock(SIM_START))
    assert isinstance(adapter, CcxtAdapter)
    assert adapter.name == f"ccxt:{exchange}:sandbox"
    assert adapter.clock.now() == SIM_START


def test_build_adapter_gives_a_paper_alpaca_adapter(make_run_config: MakeConfig) -> None:
    cfg = make_run_config("fixtures_equities", adapter={"kind": "alpaca"})
    adapter = build_adapter(cfg, _keys(), SimClock(SIM_START))
    assert isinstance(adapter, AlpacaAdapter)
    assert adapter.market == "equities" and adapter.name == "alpaca:paper"
    assert_alpaca_client(adapter.client)


# --------------------------------------------------------------------------- real ccxt errors


@pytest.mark.parametrize(
    ("name", "match"),
    [
        ("InsufficientFunds", "insufficient funds"),
        ("DuplicateOrderId", "duplicate client order id"),
        ("OrderNotFound", "order not found"),
        ("InvalidOrder", "invalid order"),
        ("RequestTimeout", "network timeout"),
        ("NetworkError", "network error"),
        ("ExchangeNotAvailable", "network error"),
        ("DDoSProtection", "network error"),
        ("AuthenticationError", "authentication failed"),
        ("PermissionDenied", "authentication failed"),
        ("BadRequest", "BadRequest"),
    ],
)
def test_real_ccxt_errors_map_to_readable_messages(name: str, match: str) -> None:
    fake = FakeExchange()
    fake.raise_on["fetch_ticker"] = getattr(ccxt, name)("venue said no")
    adapter = CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=fake)
    with pytest.raises(AdapterError, match=match):
        adapter.get_quote("BTC/USDT")


def test_a_real_duplicate_order_id_resolves_to_the_existing_order() -> None:
    fake = FakeExchange()

    def create(*args: Any, **kwargs: Any) -> dict[str, Any]:
        FakeExchange.create_order(fake, *args, **kwargs)
        raise ccxt.DuplicateOrderId("binance {'code': -2010, 'msg': 'Duplicate order sent.'}")

    fake.create_order = create  # type: ignore[method-assign]
    adapter = CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=fake)
    order = adapter.place_order(OrderRequest("BTC/USDT", "buy", Decimal("0.01"), "kst-dup"))
    assert order.order_id == "1" and len(fake.created) == 1
