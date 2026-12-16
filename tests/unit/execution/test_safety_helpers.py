"""The pieces of the gate: walking CCXT URL trees, checking an exchange object and an Alpaca client.

``assert_ccxt_sandbox`` and ``assert_alpaca_client`` fail closed: anything not positively
recognised as a sandbox or paper endpoint is a ``ConfigError``.
"""

from __future__ import annotations

import enum
from types import SimpleNamespace
from typing import Any

import pytest

from kestrel.errors import ConfigError
from kestrel.execution.safety import (
    ALPACA_PAPER_URL,
    assert_alpaca_client,
    assert_ccxt_sandbox,
    assert_sandbox_exchange,
    iter_api_urls,
)
from tests.unit.execution._doubles import BINANCE_TEST, FakeExchange


def _sandboxed(exchange_id: str = "binance", **kw: Any) -> FakeExchange:
    fake = FakeExchange(exchange_id, **kw)
    fake.set_sandbox_mode(True)
    return fake


def test_iter_api_urls_walks_nested_mappings_and_lists() -> None:
    tree = {"a": "u1", "b": {"c": ["u2", ("u3",)]}, "d": []}
    assert list(iter_api_urls(tree)) == [
        ("api.a", "u1"),
        ("api.b.c[0]", "u2"),
        ("api.b.c[1][0]", "u3"),
    ]
    assert list(iter_api_urls("u", "root")) == [("root", "u")]


@pytest.mark.parametrize("node", [None, 1, 1.5, b"https://x", object()])
def test_iter_api_urls_refuses_any_other_node(node: object) -> None:
    with pytest.raises(ConfigError, match=r"refusing CCXT endpoint at api\.x: unexpected"):
        list(iter_api_urls({"x": node}))


def test_assert_ccxt_sandbox_returns_every_checked_url() -> None:
    urls = assert_ccxt_sandbox(_sandboxed(), "binance")
    assert sorted(urls) == sorted(BINANCE_TEST.values())


def test_assert_ccxt_sandbox_resolves_the_hostname_placeholder() -> None:
    urls = assert_ccxt_sandbox(_sandboxed("bybit"), "bybit")
    assert set(urls) == {"https://api-testnet.bybit.com"}


@pytest.mark.parametrize("hostname", ["bybit.nl", "bytick.com", "bybit.com.hk", "bybit.eu"])
def test_bybit_on_another_hostname_is_refused(hostname: str) -> None:
    with pytest.raises(ConfigError, match="not on the bybit sandbox allowlist"):
        assert_ccxt_sandbox(_sandboxed("bybit", hostname=hostname), "bybit")


def test_assert_ccxt_sandbox_refuses_a_missing_or_empty_url_table() -> None:
    fake = _sandboxed()
    del fake.urls["api"]
    with pytest.raises(ConfigError, match="no API URLs to check"):
        assert_ccxt_sandbox(fake, "binance")
    fake.urls = None  # type: ignore[assignment]
    with pytest.raises(ConfigError, match="no API URLs to check"):
        assert_ccxt_sandbox(fake, "binance")
    empty = _sandboxed(test_urls={"public": []})
    with pytest.raises(ConfigError, match="no API URLs to check"):
        assert_ccxt_sandbox(empty, "binance")


def test_assert_ccxt_sandbox_names_the_path_of_the_bad_url() -> None:
    fake = _sandboxed(
        test_urls={"public": BINANCE_TEST["public"], "sapi": "https://api.binance.com"}
    )
    with pytest.raises(ConfigError, match=r"binance api\.sapi: refusing CCXT endpoint"):
        assert_ccxt_sandbox(fake, "binance")


def test_assert_ccxt_sandbox_requires_the_flag_to_be_exactly_true() -> None:
    fake = _sandboxed()
    fake.isSandboxModeEnabled = 1  # type: ignore[assignment]
    with pytest.raises(ConfigError, match="sandbox mode is not enabled"):
        assert_ccxt_sandbox(fake, "binance")


def test_assert_ccxt_sandbox_refuses_an_exchange_off_the_allowlist() -> None:
    with pytest.raises(ConfigError, match="has no supported sandbox"):
        assert_ccxt_sandbox(_sandboxed("okx"), "okx")


@pytest.mark.parametrize("exchange_id", ["binance", "bybit"])
def test_assert_sandbox_exchange_returns_allowlisted_ids(exchange_id: str) -> None:
    assert assert_sandbox_exchange(exchange_id) == exchange_id


class _Base(enum.Enum):
    PAPER = "https://paper-api.alpaca.markets"
    LIVE = "https://api.alpaca.markets"


def test_assert_alpaca_client_reads_an_enum_base_url() -> None:
    assert_alpaca_client(SimpleNamespace(_base_url=_Base.PAPER, _sandbox=True))
    with pytest.raises(ConfigError, match="refusing non-paper Alpaca endpoint"):
        assert_alpaca_client(SimpleNamespace(_base_url=_Base.LIVE, _sandbox=True))


def test_assert_alpaca_client_requires_paper_mode() -> None:
    with pytest.raises(ConfigError, match="not in paper mode"):
        assert_alpaca_client(SimpleNamespace(_base_url=ALPACA_PAPER_URL, _sandbox=False))
    with pytest.raises(ConfigError, match="not in paper mode"):
        assert_alpaca_client(SimpleNamespace(_base_url=ALPACA_PAPER_URL, _sandbox="yes"))


def test_assert_alpaca_client_accepts_a_double_without_sdk_attributes() -> None:
    assert_alpaca_client(SimpleNamespace())


def test_an_allowlisted_host_must_still_name_a_testnet_or_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defence in depth: a host added to the allowlist by mistake is still refused."""
    from kestrel.execution import safety

    monkeypatch.setattr(
        safety, "CCXT_SANDBOX_HOSTS", {"binance": frozenset({"api-paper.example.com"})}
    )
    with pytest.raises(ConfigError, match="does not name a testnet or sandbox"):
        safety.assert_paper_endpoint(
            "https://api-paper.example.com/api/v3", provider="ccxt", exchange="binance"
        )
