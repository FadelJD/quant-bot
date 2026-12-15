"""The paper-only safety gate (spec sections 1 and 12): the project's most important tests.

"There is no configuration path to a live endpoint. The check is a unit test that tries every
known live URL and asserts ``ConfigError``." Both real adapters are tried with every URL in
``KNOWN_LIVE_URLS`` (and the demo hosts, and look-alikes); each must refuse before its SDK client
exists or before any request, and only the paper endpoints may pass. The allowlist itself is
pinned here: loosening it makes ``test_paper_allowlist_is_pinned`` fail.
"""

from __future__ import annotations

import copy
import typing
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from typing import Any

import pytest

from kestrel.clock import SimClock
from kestrel.config import AdapterConfig, RunConfig, Secrets
from kestrel.errors import ConfigError
from kestrel.execution.alpaca_adapter import AlpacaAdapter
from kestrel.execution.ccxt_adapter import CcxtAdapter
from kestrel.execution.protocol import OrderRequest
from kestrel.execution.safety import (
    ALPACA_LIVE_URLS,
    ALPACA_PAPER_URL,
    BINANCE_LIVE_URLS,
    BITKUB_LIVE_URLS,
    BYBIT_LIVE_URLS,
    CCXT_SANDBOX_EXCHANGES,
    CCXT_SANDBOX_HOSTS,
    COINBASE_LIVE_URLS,
    KNOWN_DEMO_URLS,
    KNOWN_LIVE_URLS,
    KRAKEN_LIVE_URLS,
    OKX_LIVE_URLS,
    assert_paper_endpoint,
)
from tests.unit.execution._doubles import (
    BINANCE_TEST,
    PLACEHOLDER,
    FakeExchange,
    FakeTradingClient,
    LiveOnlyExchange,
    nyse_calendar,
)

NO_LIVE = "no live-money mode"
"""Every refusal says so (``kestrel.execution.safety``)."""

LOOK_ALIKES: tuple[str, ...] = (
    "https://paper-api.alpaca.markets/",
    "https://paper-api.alpaca.markets/v2",
    "http://paper-api.alpaca.markets",
    "https://PAPER-API.alpaca.markets",
    " https://paper-api.alpaca.markets",
    "https://paper-api.alpaca.markets.example.com",
    "https://api.binance.com/testnet",
    "https://testnet.binance.vision.example.com/api/v3",
    "https://user@testnet.binance.vision/api/v3",
    "https://" + ":".join(["user", "pw"]) + "@testnet.binance.vision/api/v3",
    "http://testnet.binance.vision/api/v3",
    "https://testnet.binance.vision:8443/api/v3",
    "https://api-testnet.{hostname}",
    "https://sandbox.example.com",
    "https://testnet.example.com",
    "https://api-public.sandbox.exchange.coinbase.com",
    "https://broker-api.sandbox.alpaca.markets",
    "wss://testnet.binance.vision/ws",
    "https://[::1",
    "",
)
"""Close to a paper endpoint but not one: each must be refused like a live URL."""


def _ccxt_shapes(url: str) -> list[object]:
    """``urls["test"]`` trees that hold ``url`` alone, beside a good URL, and nested deep."""
    good = BINANCE_TEST["public"]
    return [
        url,
        {"public": url},
        {"public": good, "private": url},
        {"public": good, "nested": {"deep": [good, url]}},
    ]


def _not_refused(attempt: Callable[[], object], *, why: str = NO_LIVE) -> str | None:
    """``None`` when ``attempt`` raised ``ConfigError`` saying ``why``; else what happened."""
    try:
        attempt()
    except ConfigError as exc:
        return None if why in str(exc) else f"ConfigError without {why!r}: {exc}"
    except Exception as exc:  # noqa: BLE001 - any other outcome is the failure being reported
        return f"{type(exc).__name__}: {exc}"
    return "accepted"


@pytest.fixture
def no_trading_client(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace alpaca-py's ``TradingClient`` with one that fails if it is ever constructed."""
    import alpaca.trading.client as trading

    built: list[str] = []

    class Exploding:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            built.append(repr(kwargs))
            raise AssertionError("TradingClient constructed before the URL was refused")

    monkeypatch.setattr(trading, "TradingClient", Exploding)
    return built


# --------------------------------------------------------------------------- the live list


def test_known_live_urls_cover_every_venue() -> None:
    venues = {
        "alpaca": ALPACA_LIVE_URLS,
        "binance": BINANCE_LIVE_URLS,
        "bybit": BYBIT_LIVE_URLS,
        "okx": OKX_LIVE_URLS,
        "kraken": KRAKEN_LIVE_URLS,
        "coinbase": COINBASE_LIVE_URLS,
        "bitkub": BITKUB_LIVE_URLS,
    }
    for name, urls in venues.items():
        assert urls, f"no live URLs listed for {name}"
        assert set(urls) <= set(KNOWN_LIVE_URLS), f"{name} URLs missing from KNOWN_LIVE_URLS"
    required = [
        "https://api.alpaca.markets",
        "https://api.binance.com",
        "https://api1.binance.com",
        "https://api4.binance.com",
        "https://fapi.binance.com",
        "https://dapi.binance.com",
        "https://api.binance.us",
        "https://api.bybit.com",
        "https://www.okx.com",
        "https://api.kraken.com",
        "https://api.coinbase.com",
        "https://api.bitkub.com",
    ]
    assert [u for u in required if not any(k.startswith(u) for k in KNOWN_LIVE_URLS)] == []
    assert len(set(KNOWN_LIVE_URLS)) == len(KNOWN_LIVE_URLS) >= 36


def test_paper_allowlist_is_pinned() -> None:
    """Never loosen: any new paper host or exchange must be an owner decision and change this."""
    assert ALPACA_PAPER_URL == "https://paper-api.alpaca.markets"
    assert CCXT_SANDBOX_EXCHANGES == ("binance", "bybit")
    assert {k: set(v) for k, v in CCXT_SANDBOX_HOSTS.items()} == {
        "binance": {"testnet.binance.vision", "testnet.binancefuture.com"},
        "bybit": {"api-testnet.bybit.com"},
    }
    for host in set().union(*CCXT_SANDBOX_HOSTS.values()):
        assert "testnet" in host or "sandbox" in host


# --------------------------------------------------------------------------- the URL rule


def test_assert_paper_endpoint_refuses_every_known_live_url() -> None:
    offenders = [
        f"{url} ({provider}/{exchange}): {problem}"
        for url in KNOWN_LIVE_URLS
        for provider, exchange in (
            ("alpaca", None),
            ("ccxt", None),
            ("ccxt", "binance"),
            ("ccxt", "bybit"),
        )
        if (
            problem := _not_refused(
                partial(assert_paper_endpoint, url, provider=provider, exchange=exchange)
            )
        )
    ]
    assert offenders == []


def test_assert_paper_endpoint_accepts_only_the_paper_endpoints() -> None:
    assert assert_paper_endpoint(ALPACA_PAPER_URL, provider="alpaca") == ALPACA_PAPER_URL
    for exchange, hosts in CCXT_SANDBOX_HOSTS.items():
        for host in hosts:
            url = f"https://{host}/api/v3"
            assert assert_paper_endpoint(url, provider="ccxt", exchange=exchange) == url
            assert assert_paper_endpoint(url, provider="ccxt") == url
            assert assert_paper_endpoint(f"https://{host}:443/x", provider="ccxt") is not None
    # A sandbox host of one exchange is not a sandbox of the other.
    with pytest.raises(ConfigError, match="not on the bybit sandbox allowlist"):
        assert_paper_endpoint(
            "https://testnet.binance.vision/api/v3", provider="ccxt", exchange="bybit"
        )
    with pytest.raises(ConfigError, match="not on the binance sandbox allowlist"):
        assert_paper_endpoint("https://api-testnet.bybit.com", provider="ccxt", exchange="binance")
    # The Alpaca rule is exact: a CCXT sandbox host is no Alpaca paper endpoint.
    with pytest.raises(ConfigError, match=NO_LIVE):
        assert_paper_endpoint("https://testnet.binance.vision", provider="alpaca")


@pytest.mark.parametrize("provider", ["live", "paper", "", "ALPACA", "binance"])
def test_unknown_provider_is_refused(provider: str) -> None:
    with pytest.raises(ConfigError, match=f"unknown provider.*{NO_LIVE}"):
        assert_paper_endpoint(ALPACA_PAPER_URL, provider=provider)


@pytest.mark.parametrize("value", [None, 42, b"https://paper-api.alpaca.markets"])
def test_a_non_string_endpoint_is_refused(value: object) -> None:
    with pytest.raises(ConfigError, match="not a URL string"):
        assert_paper_endpoint(value, provider="alpaca")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- Alpaca adapter


def test_alpaca_adapter_refuses_every_known_live_url(no_trading_client: list[str]) -> None:
    offenders = [
        f"{url}: {problem}"
        for url in KNOWN_LIVE_URLS
        if (problem := _not_refused(partial(AlpacaAdapter, PLACEHOLDER, PLACEHOLDER, base_url=url)))
    ]
    assert offenders == []
    assert no_trading_client == [], "the SDK client was built before a refusal"


@pytest.mark.parametrize("url", ALPACA_LIVE_URLS)
def test_alpaca_adapter_refuses_a_trading_client_pointing_at_live(url: str) -> None:
    live = FakeTradingClient(url)
    with pytest.raises(ConfigError, match=NO_LIVE):
        AlpacaAdapter(PLACEHOLDER, PLACEHOLDER, trading_client=live)
    assert live.calls == []


def test_alpaca_adapter_refuses_a_client_not_in_paper_mode() -> None:
    client = FakeTradingClient()
    client._sandbox = False
    with pytest.raises(ConfigError, match="not in paper mode"):
        AlpacaAdapter(PLACEHOLDER, PLACEHOLDER, trading_client=client)


def test_alpaca_adapter_accepts_the_paper_endpoint() -> None:
    client = FakeTradingClient()
    adapter = AlpacaAdapter(PLACEHOLDER, PLACEHOLDER, trading_client=client)
    assert adapter.base_url == ALPACA_PAPER_URL
    assert adapter.name == "alpaca:paper"
    assert client.calls == []


# --------------------------------------------------------------------------- CCXT adapter


def test_ccxt_adapter_refuses_every_known_live_url() -> None:
    offenders: list[str] = []
    for url in KNOWN_LIVE_URLS:
        for exchange_id in CCXT_SANDBOX_EXCHANGES:
            for shape in _ccxt_shapes(url):
                fake = FakeExchange(exchange_id, test_urls=shape)
                problem = _not_refused(
                    partial(CcxtAdapter, exchange_id, PLACEHOLDER, PLACEHOLDER, exchange=fake)
                )
                if problem or fake.calls:
                    offenders.append(f"{url} {exchange_id} {shape!r}: {problem or fake.calls}")
        live_only = LiveOnlyExchange(url)  # any attribute beyond the URL table fails it
        problem = _not_refused(
            partial(CcxtAdapter, "binance", PLACEHOLDER, PLACEHOLDER, exchange=live_only)
        )
        if problem or live_only.touched:
            offenders.append(f"{url} (live-only double): {problem or live_only.touched}")
    assert offenders == []


def test_every_demo_and_look_alike_url_is_refused(no_trading_client: list[str]) -> None:
    """Demo hosts and near misses of a paper URL: refused by the rule and by both adapters."""
    offenders: list[str] = []
    for url in (*KNOWN_DEMO_URLS, *LOOK_ALIKES):
        attempts: list[tuple[str, Callable[[], object]]] = [
            (
                f"{provider}/{exchange}",
                partial(assert_paper_endpoint, url, provider=provider, exchange=exchange),
            )
            for provider, exchange in (("alpaca", None), ("ccxt", None), ("ccxt", "binance"))
        ]
        attempts.append(
            ("AlpacaAdapter", partial(AlpacaAdapter, PLACEHOLDER, PLACEHOLDER, base_url=url))
        )
        for label, attempt in attempts:
            if problem := _not_refused(attempt):
                offenders.append(f"{url!r} {label}: {problem}")
        for shape in _ccxt_shapes(url):
            fake = FakeExchange("binance", test_urls=shape)
            problem = _not_refused(
                partial(CcxtAdapter, "binance", PLACEHOLDER, PLACEHOLDER, exchange=fake), why=""
            )
            if problem or fake.calls:
                offenders.append(f"{url!r} CcxtAdapter {shape!r}: {problem or fake.calls}")
    assert offenders == []
    assert no_trading_client == []


@pytest.mark.parametrize("shape", [{}, [], {"public": 42}, {"public": None}, 42, {"a": {"b": 1.5}}])
def test_ccxt_adapter_refuses_url_trees_it_cannot_read(shape: object) -> None:
    fake = FakeExchange("binance", test_urls=shape)
    with pytest.raises(ConfigError):
        CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=fake)
    assert fake.calls == []


@pytest.mark.parametrize(
    "exchange_id",
    [
        "okx",
        "kraken",
        "krakenfutures",
        "coinbase",
        "bitkub",
        "binanceus",
        "binanceusdm",
        "bybiteu",
        "Binance",
        "binance ",
        "",
    ],
)
def test_ccxt_exchanges_off_the_allowlist_are_refused_by_name(exchange_id: str) -> None:
    fake = FakeExchange("binance")
    with pytest.raises(ConfigError, match="allowed: binance, bybit"):
        CcxtAdapter(exchange_id, PLACEHOLDER, PLACEHOLDER, exchange=fake)
    assert fake.calls == []
    assert fake.isSandboxModeEnabled is False


def test_okx_refusal_explains_its_demo_mode() -> None:
    with pytest.raises(ConfigError, match="OKX demo trading uses the live host"):
        CcxtAdapter("okx", PLACEHOLDER, PLACEHOLDER, exchange=FakeExchange("okx"))


def test_ccxt_adapter_refuses_when_sandbox_mode_fails() -> None:
    fake = FakeExchange("binance")

    def broken(enabled: bool) -> None:
        raise RuntimeError("binance does not have a sandbox URL")

    fake.set_sandbox_mode = broken  # type: ignore[method-assign]
    with pytest.raises(ConfigError, match="cannot enable sandbox mode"):
        CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=fake)


def test_ccxt_adapter_refuses_when_the_sandbox_flag_never_turns_on() -> None:
    fake = FakeExchange("binance")
    fake.set_sandbox_mode = lambda enabled: None  # type: ignore[method-assign]
    fake.urls["api"] = copy.deepcopy(BINANCE_TEST)  # testnet URLs, but no flag
    with pytest.raises(ConfigError, match="sandbox mode is not enabled"):
        CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=fake)


def test_ccxt_adapter_refuses_another_exchange_object() -> None:
    with pytest.raises(ConfigError, match="expected 'binance'"):
        CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=FakeExchange("bybit"))


@pytest.mark.parametrize("exchange_id", CCXT_SANDBOX_EXCHANGES)
def test_ccxt_adapter_accepts_the_sandbox_endpoints(exchange_id: str) -> None:
    fake = FakeExchange(exchange_id)
    adapter = CcxtAdapter(exchange_id, PLACEHOLDER, PLACEHOLDER, exchange=fake)
    assert adapter.name == f"ccxt:{exchange_id}:sandbox"
    assert adapter.sandbox_urls
    hosts = {u.split("/")[2] for u in adapter.sandbox_urls}
    assert hosts <= set(CCXT_SANDBOX_HOSTS[exchange_id])
    assert fake.calls == []


# --------------------------------------------------------------------------- re-checked later


def _rewrite(fake: FakeExchange, url: str) -> None:
    fake.urls["api"]["private"] = url


@pytest.mark.parametrize("url", [BINANCE_LIVE_URLS[0], BINANCE_LIVE_URLS[10], OKX_LIVE_URLS[0]])
def test_ccxt_url_rewrite_after_construction_is_refused_before_the_next_request(url: str) -> None:
    fake = FakeExchange("binance")
    adapter = CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=fake)
    adapter.get_quote("BTC/USDT")
    _rewrite(fake, url)
    before = list(fake.calls)
    when = datetime(2025, 6, 2, tzinfo=UTC)
    requests: list[Callable[[], object]] = [
        lambda: adapter.get_quote("BTC/USDT"),
        adapter.get_balance,
        adapter.get_positions,
        adapter.get_open_orders,
        lambda: adapter.get_order("1"),
        lambda: adapter.cancel_order("1"),
        lambda: adapter.get_bars("BTC/USDT", "1d", when, when),
        lambda: adapter.market_meta("BTC/USDT"),
        lambda: adapter.place_order(OrderRequest("BTC/USDT", "buy", Decimal(1), "kst-x")),
        adapter.check_gate,
    ]
    for request in requests:
        with pytest.raises(ConfigError, match=NO_LIVE):
            request()
    assert fake.calls == before, f"requests after the rewrite: {fake.calls[len(before) :]}"


def test_ccxt_url_rewrite_during_load_markets_is_refused() -> None:
    fake = FakeExchange("binance")
    fake.on_load_markets = lambda ex: _rewrite(ex, "https://api.binance.com/api/v3")
    adapter = CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=fake)
    with pytest.raises(ConfigError, match=NO_LIVE):
        adapter.market_meta("BTC/USDT")
    assert fake.calls == ["load_markets"]


def test_ccxt_sandbox_switched_off_after_construction_is_refused() -> None:
    fake = FakeExchange("binance")
    adapter = CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=fake)
    fake.set_sandbox_mode(False)
    with pytest.raises(ConfigError, match="sandbox mode is not enabled"):
        adapter.get_balance()
    assert fake.calls == []


def test_alpaca_client_repointed_at_live_is_refused_before_submitting() -> None:
    client = FakeTradingClient()
    adapter = AlpacaAdapter(
        PLACEHOLDER,
        PLACEHOLDER,
        trading_client=client,
        clock=SimClock(datetime(2025, 6, 2, 15, tzinfo=UTC)),
        calendar=nyse_calendar(),
    )
    client._base_url = ALPACA_LIVE_URLS[0]
    with pytest.raises(ConfigError, match=NO_LIVE):
        adapter.place_order(OrderRequest("AAPL", "buy", Decimal(1), "kst-a"))
    assert "submit_order" not in client.calls


# --------------------------------------------------------------------------- no path to live


def test_no_configuration_or_environment_field_selects_an_endpoint() -> None:
    assert set(AdapterConfig.model_fields) == {"kind", "exchange", "mock_scenario"}
    kinds = typing.get_args(AdapterConfig.model_fields["kind"].annotation)
    assert set(kinds) == {"mock", "ccxt", "alpaca"}
    bad = {"url", "urls", "endpoint", "host", "hostname", "sandbox", "testnet", "paper"}
    names: list[str] = []

    def walk(model: Any, prefix: str) -> None:
        for name, info in model.model_fields.items():
            names.append(prefix + name)
            ann = info.annotation
            if isinstance(ann, type) and hasattr(ann, "model_fields"):
                walk(ann, f"{prefix}{name}.")

    walk(RunConfig, "")
    walk(Secrets, "")
    suspicious = [
        n for n in names if bad & set(n.split(".")[-1].lower().split("_")) or "live_" in n.lower()
    ]
    assert suspicious == []
