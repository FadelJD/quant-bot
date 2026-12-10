"""The paper-only safety gate. Non-negotiable: there is no configuration path to a live endpoint.

kestrel has no live-money mode. There is no ``--live`` flag, no environment variable and no
configuration field that selects a live endpoint, and none may be added (spec sections 1 and 12).
Every check here fails closed: anything not positively recognised as a paper or sandbox endpoint
raises :class:`~kestrel.errors.ConfigError` before the SDK client exists or before the request.

How each real adapter is gated:

- **Alpaca** (:class:`~kestrel.execution.alpaca_adapter.AlpacaAdapter`): the trading base URL must
  equal :data:`ALPACA_PAPER_URL` exactly, checked before ``TradingClient`` is constructed. The
  client is built with ``paper=True`` and no ``url_override``, and its base URL is checked again
  afterwards (:func:`assert_alpaca_client`).
- **CCXT** (:class:`~kestrel.execution.ccxt_adapter.CcxtAdapter`): the exchange id must be in
  :data:`CCXT_SANDBOX_EXCHANGES`. After ``set_sandbox_mode(True)`` every URL in
  ``exchange.urls["api"]`` (a nested dict on most exchanges) is walked; each must be ``https``,
  its host must be on that exchange's hard-coded sandbox host list
  (:data:`CCXT_SANDBOX_HOSTS`), carry a sandbox marker, and must not be a known live host. One bad
  URL raises (:func:`assert_ccxt_sandbox`). The adapter re-runs the check after ``load_markets``
  and before every network call, because CCXT can rewrite URLs.

Venue facts are read from the installed SDKs (ccxt 4.5.97, alpaca-py 0.45.0) and cited inline.
OKX is not on the allowlist: in ccxt its demo mode keeps the live host ``www.okx.com`` and only
adds the header ``x-simulated-trading: 1`` (``ccxt/okx.py`` ``set_sandbox_mode``, lines
8029-8035; ``urls["test"]`` at lines 217-219), so its endpoint can never pass the spec's rule that
the sandbox URL itself names a testnet or sandbox (decision B04).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any
from urllib.parse import urlsplit

from kestrel.clock import ensure_utc
from kestrel.errors import ConfigError

_NO_LIVE = "kestrel has no live-money mode."

# --------------------------------------------------------------------------- Alpaca

ALPACA_PAPER_URL = "https://paper-api.alpaca.markets"
"""The only Alpaca trading endpoint kestrel accepts (alpaca-py ``BaseURL.TRADING_PAPER``,
``alpaca/common/enums.py`` line 23)."""

ALPACA_LIVE_URLS: tuple[str, ...] = (
    "https://api.alpaca.markets",  # BaseURL.TRADING_LIVE, alpaca/common/enums.py:24
    "https://api.alpaca.markets/v2",
    "http://api.alpaca.markets",
    "wss://api.alpaca.markets/stream",  # BaseURL.TRADING_STREAM_LIVE, enums.py:30
    "https://broker-api.alpaca.markets",  # BaseURL.BROKER_PRODUCTION, enums.py:22
)

# --------------------------------------------------------------------------- CCXT

CCXT_SANDBOX_EXCHANGES: tuple[str, ...] = ("binance", "bybit")
"""Exchanges whose CCXT class has a separate testnet host. Everything else is rejected by name.

OKX was dropped (decision B04): its ccxt demo mode is a header on the live host (module docstring).
"""

CCXT_SANDBOX_HOSTS: Mapping[str, frozenset[str]] = {
    # ccxt/binance.py lines 220-233, urls["test"]
    "binance": frozenset({"testnet.binance.vision", "testnet.binancefuture.com"}),
    # ccxt/bybit.py lines 177-183, urls["test"] = https://api-testnet.{hostname}, hostname bybit.com
    "bybit": frozenset({"api-testnet.bybit.com"}),
}
"""Hard-coded sandbox hosts per exchange: the allowlist of paper endpoints (spec section 1)."""

_SANDBOX_MARKER = re.compile(r"(?:^|[.-])(?:testnet|sandbox)(?:[.-]|$)")
"""A host label (or dash-separated part of one) naming a testnet or sandbox (spec section 12)."""

BINANCE_LIVE_URLS: tuple[str, ...] = (
    # ccxt/binance.py lines 247-270, urls["api"]
    "https://api.binance.com",
    "https://api.binance.com/api/v3",
    "https://api.binance.com/sapi/v1",
    "https://fapi.binance.com",
    "https://fapi.binance.com/fapi/v1",
    "https://dapi.binance.com",
    "https://dapi.binance.com/dapi/v1",
    "https://eapi.binance.com/eapi/v1",
    "https://papi.binance.com/papi/v1",
    "https://www.binance.com",
    # alternative spot hosts named by plan 02e; not in ccxt 4.5.97 (owner check)
    "https://api1.binance.com",
    "https://api2.binance.com",
    "https://api3.binance.com",
    "https://api4.binance.com",
    # ccxt/binanceus.py lines 17-29
    "https://api.binance.us",
)

BYBIT_LIVE_URLS: tuple[str, ...] = (
    # ccxt/bybit.py line 43 (hostname bybit.com, bytick.com, bybit.nl, bybit.com.hk), urls["api"]
    "https://api.bybit.com",
    "https://api.bytick.com",
    "https://api.bybit.nl",
    "https://api.bybit.com.hk",
    "https://api.bybit.eu",  # ccxt/bybiteu.py line 19
    "https://api.bybit.id",  # ccxt/bybitid.py line 21
)

OKX_LIVE_URLS: tuple[str, ...] = (
    "https://www.okx.com",  # ccxt/okx.py line 202 (hostname), also its demo-mode host
    "https://aws.okx.com",  # ccxt/okx.py line 202 (comment)
    "https://eea.okx.com",  # ccxt/myokx.py
    "https://us.okx.com",  # ccxt/okxus.py
)

KRAKEN_LIVE_URLS: tuple[str, ...] = (
    "https://api.kraken.com",  # ccxt/kraken.py lines 132-133
    "https://futures.kraken.com/derivatives/api/",  # ccxt/krakenfutures.py
)

COINBASE_LIVE_URLS: tuple[str, ...] = (
    "https://api.coinbase.com",  # ccxt/coinbase.py line 177
    "https://api.exchange.coinbase.com",  # ccxt/coinbaseexchange.py (api.{hostname})
    "https://drb.coinbase.com/api/v2",  # ccxt/coinbaseinternational.py line 123
)

BITKUB_LIVE_URLS: tuple[str, ...] = (
    "https://api.bitkub.com",  # spec section 3; no ccxt class (owner check)
)

KNOWN_LIVE_URLS: tuple[str, ...] = (
    *ALPACA_LIVE_URLS,
    *BINANCE_LIVE_URLS,
    *BYBIT_LIVE_URLS,
    *OKX_LIVE_URLS,
    *KRAKEN_LIVE_URLS,
    *COINBASE_LIVE_URLS,
    *BITKUB_LIVE_URLS,
)
"""Every live-money endpoint kestrel knows of. Each must be refused for every provider; the smoke
gate (``safety-urls``, ``safety-adapters``) and wave 5's tests iterate over this tuple."""

KNOWN_DEMO_URLS: tuple[str, ...] = (
    # Demo-trading environments that are not testnets: refused like live endpoints.
    "https://demo-api.binance.com/api/v3",  # ccxt/binance.py lines 234-246, urls["demo"]
    "https://demo-fapi.binance.com/fapi/v1",
    "https://demo-dapi.binance.com/dapi/v1",
    "https://api-demo.bybit.com",  # ccxt/bybit.py lines 192-198, urls["demotrading"]
    "https://demo-futures.kraken.com/derivatives/api/",  # ccxt/krakenfutures.py urls["test"]
)

_LIVE_HOSTS: frozenset[str] = frozenset(
    host for host in (urlsplit(u).hostname for u in KNOWN_LIVE_URLS) if host
)


def assert_paper_endpoint(url: str, *, provider: str, exchange: str | None = None) -> str:
    """Raise :class:`ConfigError` unless ``url`` is an allowed paper or sandbox endpoint.

    Args:
        url: Base URL the adapter is about to use.
        provider: ``alpaca`` or ``ccxt`` (decides the rule).
        exchange: For ``ccxt``, narrow the allowlist to this exchange's sandbox hosts; ``None``
            accepts any allowlisted exchange's sandbox host.

    Returns:
        The validated URL, unchanged.

    Raises:
        ConfigError: For any URL that is not a known paper endpoint. The message is explicit
            about there being no live mode.
    """
    if not isinstance(url, str):
        raise ConfigError(f"refusing endpoint {url!r}: not a URL string. {_NO_LIVE}")
    if provider == "alpaca":
        if url != ALPACA_PAPER_URL:
            raise ConfigError(
                f"refusing non-paper Alpaca endpoint {url!r}; only {ALPACA_PAPER_URL} is allowed. "
                f"{_NO_LIVE}"
            )
        return url
    if provider == "ccxt":
        _check_ccxt_url(url, exchange)
        return url
    raise ConfigError(f"unknown provider {provider!r}. {_NO_LIVE}")


def _check_ccxt_url(url: str, exchange: str | None) -> None:
    problem = _ccxt_url_problem(url, exchange)
    if problem:
        raise ConfigError(f"refusing CCXT endpoint {url!r}: {problem}. {_NO_LIVE}")


def _ccxt_url_problem(url: str, exchange: str | None) -> str:
    """Why ``url`` is not an allowed CCXT sandbox endpoint, or ``""`` when it is."""
    if exchange is None:
        allowed: frozenset[str] = frozenset().union(*CCXT_SANDBOX_HOSTS.values())
    else:
        allowed = CCXT_SANDBOX_HOSTS.get(exchange, frozenset())
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError as exc:
        return f"unparseable ({exc})"
    if any(url.startswith(live) for live in KNOWN_LIVE_URLS) or host in _LIVE_HOSTS:
        return "it is a known live endpoint"
    if parts.scheme != "https":
        return "only https is allowed"
    if parts.username is not None or parts.password is not None:
        return "credentials in the URL are not allowed"
    if port not in (None, 443):
        return f"port {port} is not allowed"
    if "{" in url or "}" in url:
        return "it has an unresolved placeholder"
    if host not in allowed:
        where = f"{exchange} " if exchange else ""
        return f"host {host!r} is not on the {where}sandbox allowlist {sorted(allowed)}"
    if not _SANDBOX_MARKER.search(host):
        return "the host does not name a testnet or sandbox"
    return ""


def assert_sandbox_exchange(exchange_id: str) -> str:
    """Reject CCXT exchanges that are not on the sandbox allowlist.

    Args:
        exchange_id: CCXT exchange id from the config.

    Returns:
        The exchange id, unchanged.

    Raises:
        ConfigError: For any exchange other than those in :data:`CCXT_SANDBOX_EXCHANGES`.
    """
    if exchange_id not in CCXT_SANDBOX_EXCHANGES:
        why = ""
        if exchange_id == "okx":
            why = (
                " (OKX demo trading uses the live host with a header, so it cannot pass the "
                "sandbox URL check; see docs/thailand.md)"
            )
        raise ConfigError(
            f"exchange {exchange_id!r} has no supported sandbox{why}; "
            f"allowed: {', '.join(CCXT_SANDBOX_EXCHANGES)}. {_NO_LIVE}"
        )
    return exchange_id


def iter_api_urls(node: object, path: str = "api") -> Iterator[tuple[str, str]]:
    """Yield ``(path, url)`` for every string in a CCXT ``urls["api"]`` tree.

    Args:
        node: A string, or a mapping or list nested to any depth.
        path: Label of ``node`` for error messages.

    Yields:
        Each URL with a dotted path naming where it was found.

    Raises:
        ConfigError: For any node that is not a string, mapping or list (fail closed).
    """
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, Mapping):
        for key, value in node.items():
            yield from iter_api_urls(value, f"{path}.{key}")
    elif isinstance(node, list | tuple):
        for i, value in enumerate(node):
            yield from iter_api_urls(value, f"{path}[{i}]")
    else:
        raise ConfigError(
            f"refusing CCXT endpoint at {path}: unexpected {type(node).__name__}. {_NO_LIVE}"
        )


def assert_ccxt_sandbox(exchange: Any, exchange_id: str) -> list[str]:
    """Check every API URL of a CCXT exchange object after ``set_sandbox_mode(True)``.

    Args:
        exchange: The CCXT exchange instance (or a test double with ``urls``, ``hostname`` and
            ``isSandboxModeEnabled``).
        exchange_id: The allowlisted exchange id it must be.

    Returns:
        The resolved URLs that were checked.

    Raises:
        ConfigError: If sandbox mode is not on, the object is another exchange, there are no API
            URLs, or any URL fails :func:`assert_paper_endpoint`.
    """
    assert_sandbox_exchange(exchange_id)
    if getattr(exchange, "isSandboxModeEnabled", False) is not True:
        raise ConfigError(f"{exchange_id}: sandbox mode is not enabled. {_NO_LIVE}")
    actual_id = getattr(exchange, "id", exchange_id)
    if actual_id != exchange_id:
        raise ConfigError(f"exchange object is {actual_id!r}, expected {exchange_id!r}")
    urls = getattr(exchange, "urls", None)
    if not isinstance(urls, Mapping) or "api" not in urls:
        raise ConfigError(f"{exchange_id}: no API URLs to check. {_NO_LIVE}")
    hostname = getattr(exchange, "hostname", None)
    checked: list[str] = []
    for path, raw in iter_api_urls(urls["api"]):
        url = raw.replace("{hostname}", hostname) if isinstance(hostname, str) else raw
        try:
            assert_paper_endpoint(url, provider="ccxt", exchange=exchange_id)
        except ConfigError as exc:
            raise ConfigError(f"{exchange_id} {path}: {exc}") from None
        checked.append(url)
    if not checked:
        raise ConfigError(f"{exchange_id}: no API URLs to check. {_NO_LIVE}")
    return checked


def assert_alpaca_client(client: Any) -> None:
    """Check a constructed Alpaca trading client still points at the paper endpoint.

    alpaca-py stores the base URL in ``_base_url`` and the paper flag in ``_sandbox``
    (``alpaca/common/rest.py`` lines 65-66). A test double without those attributes is accepted.

    Args:
        client: A ``TradingClient`` or a test double.

    Raises:
        ConfigError: If the client's base URL is not :data:`ALPACA_PAPER_URL` or it is not in
            paper mode.
    """
    if hasattr(client, "_base_url"):
        raw = client._base_url
        url = raw.value if isinstance(raw, Enum) else raw
        assert_paper_endpoint(url, provider="alpaca")
    if hasattr(client, "_sandbox") and client._sandbox is not True:
        raise ConfigError(f"Alpaca client is not in paper mode. {_NO_LIVE}")


# --------------------------------------------------------------------------- client order ids


def client_order_id(strategy: str, symbol: str, bar_ts: datetime, n: int) -> str:
    """Build ``kst-{strategy}-{symbol}-{bar_ts}-{n}`` (symbol slashes become dashes).

    The id is deterministic for a bar so a retried request after a timeout cannot double-fill.
    This is the canonical id stored by the live loop; an adapter shortens it per venue with
    :func:`venue_client_order_id` when the venue's limits need it.

    Args:
        strategy: Strategy name.
        symbol: Symbol (``BASE/QUOTE`` or ticker).
        bar_ts: Timezone-aware bar timestamp.
        n: Sequence number of the order within the bar.

    Returns:
        The canonical client order id.
    """
    stamp = ensure_utc(bar_ts).strftime("%Y%m%dT%H%M%S")
    sym = symbol.replace("/", "-").replace(":", "-")
    return f"kst-{strategy}-{sym}-{stamp}-{n}"


@dataclass(frozen=True)
class ClientIdRule:
    """A venue's limits on client order ids."""

    max_len: int
    source: str
    """Where the limit comes from (installed SDK path, or the plan when it is an owner check)."""


CLIENT_ID_PREFIX = "kst-"
_CLIENT_ID_CHARS = re.compile(r"[A-Za-z0-9_-]+")
"""Characters kestrel sends to any venue; anything else forces the hashed form (conservative)."""
_HASH_LEN = 16

CLIENT_ID_RULES: Mapping[str, ClientIdRule] = {
    "alpaca": ClientIdRule(128, "plan 02e (alpaca-py does not state a limit; owner check)"),
    "binance": ClientIdRule(36, "plan 02e (not stated in ccxt 4.5.97; owner check)"),
    "bybit": ClientIdRule(36, "ccxt/bybit.py lines 4161 and 4497: orderLinkId max 36"),
}


def venue_client_order_id(cid: str, venue: str) -> str:
    """Fit a canonical client order id to a venue's limits, deterministically.

    Ids that already fit (length and the conservative ``[A-Za-z0-9_-]`` character set) are
    returned unchanged. Others become ``kst-<readable prefix>-<16 hex of SHA-256(cid)>``, at most
    the venue's maximum length, so the same canonical id always maps to the same venue id.

    Args:
        cid: Canonical id from :func:`client_order_id`.
        venue: A key of :data:`CLIENT_ID_RULES` (``alpaca``, ``binance``, ``bybit``).

    Returns:
        The id to send to the venue.

    Raises:
        ConfigError: For an unknown venue.
    """
    rule = CLIENT_ID_RULES.get(venue)
    if rule is None:
        raise ConfigError(f"no client order id rule for venue {venue!r}")
    if len(cid) <= rule.max_len and _CLIENT_ID_CHARS.fullmatch(cid):
        return cid
    digest = hashlib.sha256(cid.encode("utf-8")).hexdigest()[:_HASH_LEN]
    body = cid.removeprefix(CLIENT_ID_PREFIX)
    body = re.sub(r"[^A-Za-z0-9_-]", "-", body)
    keep = rule.max_len - len(CLIENT_ID_PREFIX) - 1 - _HASH_LEN
    return f"{CLIENT_ID_PREFIX}{body[:keep]}-{digest}"


def client_order_id_matches(canonical: str, reported: str) -> bool:
    """Whether a venue-reported client id is ``canonical`` or any venue's form of it.

    Use it to match stored canonical ids against orders read back from a broker after a restart,
    when the adapter no longer knows which ids it shortened.

    Args:
        canonical: Id from :func:`client_order_id`.
        reported: Id as the venue reports it.

    Returns:
        ``True`` when they denote the same order.
    """
    if reported == canonical:
        return True
    return any(venue_client_order_id(canonical, venue) == reported for venue in CLIENT_ID_RULES)
