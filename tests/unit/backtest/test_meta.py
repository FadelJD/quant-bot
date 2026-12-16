"""``load_market_meta``: lot step and minimum notional per symbol, frozen into the fixtures.

Spec section 9: "Minimum notional and lot size rounding per symbol, read from the adapter's market
metadata ... and frozen into the fixtures." A missing file never stops a backtest (per-market
defaults); a malformed one is a ``ConfigError`` that names the file and the field.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from kestrel.backtest import load_market_meta
from kestrel.backtest.meta import META_FILE_NAME
from kestrel.errors import ConfigError
from kestrel.types import MARKET_META_SCHEMA_VERSION, MarketMeta, default_meta
from tests.helpers import FIXTURE_CRYPTO, FIXTURE_STOCKS, FIXTURES_DIR

ENTRY: dict[str, Any] = {
    "market": "crypto",
    "min_notional": 5,
    "lot_step": 0.0001,
    "tick_size": 0.01,
    "taker_fee": 0.001,
}


def write_meta(path: Path, symbols: Any, *, version: Any = MARKET_META_SCHEMA_VERSION) -> Path:
    doc = {"schema_version": version, "as_of": "2026-12-10", "source": "test", "symbols": symbols}
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def test_no_path_gives_per_market_defaults_in_sorted_order() -> None:
    got = load_market_meta(None, symbols=["ZZZ/USDT", "AAA/USDT", "AAA/USDT"], market="crypto")
    assert list(got) == ["AAA/USDT", "ZZZ/USDT"]
    assert got["AAA/USDT"] == default_meta("AAA/USDT", "crypto")
    assert got["AAA/USDT"].min_notional == 10.0
    assert got["AAA/USDT"].lot_step == 1e-5


def test_missing_file_means_defaults(tmp_path: Path) -> None:
    got = load_market_meta(tmp_path / "nope.json", symbols=["MSFT"], market="equities")
    assert got == {"MSFT": default_meta("MSFT", "equities")}
    assert got["MSFT"].min_notional == 1.0
    assert got["MSFT"].taker_fee == 0.0


def test_folder_without_the_file_means_defaults(tmp_path: Path) -> None:
    assert load_market_meta(tmp_path, symbols=["A"]) == {"A": default_meta("A", "crypto")}


def test_file_entries_win_and_unlisted_symbols_get_defaults(tmp_path: Path) -> None:
    path = write_meta(tmp_path / "m.json", {"BBB/USDT": ENTRY})
    got = load_market_meta(str(path), symbols=["BBB/USDT", "AAA/USDT"])
    assert list(got) == ["AAA/USDT", "BBB/USDT"]
    assert got["BBB/USDT"] == MarketMeta(
        "BBB/USDT", min_notional=5.0, lot_step=0.0001, tick_size=0.01, taker_fee=0.001
    )
    assert isinstance(got["BBB/USDT"].min_notional, float)
    assert got["AAA/USDT"] == default_meta("AAA/USDT", "crypto")


def test_folder_form_reads_market_meta_json(tmp_path: Path) -> None:
    write_meta(tmp_path / META_FILE_NAME, {"BBB/USDT": ENTRY})
    assert load_market_meta(tmp_path)["BBB/USDT"].lot_step == 0.0001


def test_committed_fixture_meta_covers_every_fixture_symbol() -> None:
    crypto = load_market_meta(FIXTURES_DIR)
    for sym in (*FIXTURE_CRYPTO, *FIXTURE_STOCKS):
        assert sym in crypto, sym
        assert crypto[sym].lot_step > 0
        assert crypto[sym].min_notional > 0


def test_unreadable_json_names_the_file(tmp_path: Path) -> None:
    bad = tmp_path / "m.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"m\.json: not readable as JSON"):
        load_market_meta(bad)


def test_top_level_must_be_an_object(tmp_path: Path) -> None:
    bad = tmp_path / "m.json"
    bad.write_text("[]", encoding="utf-8")
    with pytest.raises(ConfigError, match="top level must be an object"):
        load_market_meta(bad)


@pytest.mark.parametrize("version", [99, None, "1"])
def test_other_schema_version_is_refused(tmp_path: Path, version: Any) -> None:
    path = write_meta(tmp_path / "m.json", {}, version=version)
    with pytest.raises(ConfigError, match="schema_version"):
        load_market_meta(path)


def test_symbols_must_be_an_object(tmp_path: Path) -> None:
    path = write_meta(tmp_path / "m.json", ["BTC/USDT"])
    with pytest.raises(ConfigError, match="symbols must be an object"):
        load_market_meta(path)


def test_entry_must_be_an_object(tmp_path: Path) -> None:
    path = write_meta(tmp_path / "m.json", {"BTC/USDT": 5})
    with pytest.raises(ConfigError, match=r"symbols\.BTC/USDT must be an object"):
        load_market_meta(path)


@pytest.mark.parametrize("market", ["forex", None])
def test_entry_market_is_checked(tmp_path: Path, market: Any) -> None:
    path = write_meta(tmp_path / "m.json", {"BTC/USDT": {**ENTRY, "market": market}})
    with pytest.raises(ConfigError, match=r"symbols\.BTC/USDT\.market"):
        load_market_meta(path)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("lot_step", True, "must be a number"),
        ("lot_step", "0.001", "must be a number"),
        ("min_notional", None, "must be a number"),
        ("tick_size", -0.01, "must be finite and >= 0"),
        ("taker_fee", math.inf, "must be finite and >= 0"),
    ],
)
def test_entry_fields_are_checked_by_name(
    tmp_path: Path, field: str, value: Any, message: str
) -> None:
    entry = {**ENTRY, field: value}
    if value is None:
        entry.pop(field)
    path = tmp_path / "m.json"
    doc = {"schema_version": 1, "symbols": {"BTC/USDT": entry}}
    path.write_text(json.dumps(doc, allow_nan=True), encoding="utf-8")
    with pytest.raises(ConfigError, match=rf"symbols\.BTC/USDT\.{field} {message}"):
        load_market_meta(path)
