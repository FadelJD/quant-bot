"""Client order ids (spec section 12): ``kst-{strategy}-{symbol}-{bar_ts}-{n}``, fitted per venue.

The canonical id is deterministic for a bar, so a retried request after a timeout cannot
double-fill. Venues limit length and characters (Binance and Bybit 36, Alpaca 128); the adapter
shortens an id that does not fit to ``kst-<readable prefix>-<16 hex>``, deterministically, and
:func:`client_order_id_matches` recognises either form after a restart.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone

import pytest

from kestrel.errors import ConfigError
from kestrel.execution.safety import (
    CLIENT_ID_PREFIX,
    CLIENT_ID_RULES,
    client_order_id,
    client_order_id_matches,
    venue_client_order_id,
)

BAR = datetime(2025, 6, 2, tzinfo=UTC)
SAFE = re.compile(r"[A-Za-z0-9_-]+")


def test_canonical_id_format() -> None:
    assert client_order_id("sma_cross", "BTC/USDT", BAR, 0) == (
        "kst-sma_cross-BTC-USDT-20250602T000000-0"
    )
    assert client_order_id("boll_revert", "AAPL", BAR + timedelta(hours=14, minutes=30), 7) == (
        "kst-boll_revert-AAPL-20250602T143000-7"
    )


def test_canonical_id_uses_the_utc_instant_of_the_bar() -> None:
    bangkok = timezone(timedelta(hours=7))
    local = datetime(2025, 6, 2, 7, 0, tzinfo=bangkok)  # the same instant as BAR
    assert client_order_id("s", "BTC/USDT", local, 1) == client_order_id("s", "BTC/USDT", BAR, 1)


def test_canonical_id_replaces_symbol_separators() -> None:
    cid = client_order_id("s", "BTC/USDT:USDT", BAR, 0)
    assert cid == "kst-s-BTC-USDT-USDT-20250602T000000-0"
    assert "/" not in cid and ":" not in cid


def test_canonical_id_refuses_a_naive_bar_time() -> None:
    with pytest.raises(ConfigError, match="naive datetime"):
        client_order_id("s", "BTC/USDT", datetime(2025, 6, 2), 0)


def test_canonical_id_is_deterministic_and_distinct() -> None:
    a = client_order_id("sma_cross", "BTC/USDT", BAR, 0)
    assert a == client_order_id("sma_cross", "BTC/USDT", BAR, 0)
    others = {
        client_order_id("sma_cross", "BTC/USDT", BAR, 1),
        client_order_id("sma_cross", "ETH/USDT", BAR, 0),
        client_order_id("sma_cross", "BTC/USDT", BAR + timedelta(days=1), 0),
        client_order_id("xs_rank", "BTC/USDT", BAR, 0),
    }
    assert a not in others and len(others) == 4


def test_venue_limits_are_the_documented_ones() -> None:
    assert {venue: rule.max_len for venue, rule in CLIENT_ID_RULES.items()} == {
        "alpaca": 128,
        "binance": 36,
        "bybit": 36,
    }
    assert CLIENT_ID_PREFIX == "kst-"


def _canonical_ids() -> list[str]:
    return [
        client_order_id(strategy, symbol, BAR + timedelta(hours=h), n)
        for strategy in ("sma_cross", "boll_revert", "xs_rank", "a_very_long_strategy_name_v2")
        for symbol in ("BTC/USDT", "DOGE/USDT", "BRK.B", "AAPL", "1000PEPE/USDT:USDT")
        for h in range(3)
        for n in (0, 1, 9000)
    ]


@pytest.mark.parametrize("venue", sorted(CLIENT_ID_RULES))
def test_venue_ids_fit_the_venue_limits(venue: str) -> None:
    rule = CLIENT_ID_RULES[venue]
    ids = _canonical_ids()
    out = [venue_client_order_id(c, venue) for c in ids]
    assert len(set(out)) == len(ids), "two canonical ids map to one venue id"
    for canonical, sent in zip(ids, out, strict=True):
        assert len(sent) <= rule.max_len
        assert SAFE.fullmatch(sent), sent
        assert sent.startswith(CLIENT_ID_PREFIX)
        assert sent == venue_client_order_id(canonical, venue), "not deterministic"
        assert client_order_id_matches(canonical, sent)
        assert not client_order_id_matches(canonical + "x", sent)


def test_an_id_that_fits_is_sent_unchanged() -> None:
    cid = client_order_id("sma_cross", "BTC/USDT", BAR, 0)
    assert len(cid) == 40
    assert venue_client_order_id(cid, "alpaca") == cid
    short = "kst-s-BTC-20250602T000000-0"
    assert venue_client_order_id(short, "binance") == short
    assert venue_client_order_id(short, "bybit") == short


def test_a_long_id_takes_the_hashed_form() -> None:
    cid = client_order_id("sma_cross", "BTC/USDT", BAR, 0)
    sent = venue_client_order_id(cid, "binance")
    assert len(sent) == 36
    assert re.fullmatch(r"kst-[A-Za-z0-9_-]+-[0-9a-f]{16}", sent), sent
    assert sent.startswith("kst-sma_cross-BTC")


def test_an_id_with_unsafe_characters_takes_the_hashed_form() -> None:
    cid = client_order_id("s", "BRK.B", BAR, 0)
    assert "." in cid
    sent = venue_client_order_id(cid, "alpaca")
    assert sent != cid
    assert SAFE.fullmatch(sent) and len(sent) <= 128
    assert client_order_id_matches(cid, sent)


def test_unknown_venue_is_refused() -> None:
    with pytest.raises(ConfigError, match="no client order id rule for venue 'okx'"):
        venue_client_order_id("kst-x", "okx")


def test_matching_accepts_the_canonical_form_and_refuses_strangers() -> None:
    cid = client_order_id("sma_cross", "BTC/USDT", BAR, 0)
    assert client_order_id_matches(cid, cid)
    assert not client_order_id_matches(cid, "")
    assert not client_order_id_matches(cid, client_order_id("sma_cross", "BTC/USDT", BAR, 1))
    other = venue_client_order_id(client_order_id("sma_cross", "ETH/USDT", BAR, 0), "bybit")
    assert not client_order_id_matches(cid, other)
