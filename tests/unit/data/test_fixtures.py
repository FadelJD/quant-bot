"""Fixture layout and ``market_meta.json`` (``kestrel.data.fixtures``), spec section 6.

Tests never hit the network: the committed fixtures are 5 crypto pairs and 10 stocks, two years of
daily bars, under 2 MB.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from kestrel.config import template_dir
from kestrel.data.calendar import nyse
from kestrel.data.fixtures import (
    FIXTURE_CRYPTO,
    FIXTURE_END,
    FIXTURE_START,
    FIXTURE_STOCKS,
    MARKET_META_FILE,
    check_market_meta,
    fixture_path,
    market_meta_json,
    read_fixture,
    read_market_meta,
    synthetic_fixtures,
    synthetic_market_meta,
    write_fixture,
    write_market_meta,
)
from kestrel.data.schema import OHLCV_COLUMNS, validate_ohlcv
from kestrel.errors import DataError
from kestrel.types import MARKET_META_SCHEMA_VERSION, market_meta_from_entry
from tests.helpers import FIXTURES_DIR


def test_committed_fixtures_are_small_complete_and_valid() -> None:
    crypto = sorted((FIXTURES_DIR / "crypto").glob("*_1d.parquet"))
    stocks = sorted((FIXTURES_DIR / "equities").glob("*_1d.parquet"))
    assert (len(crypto), len(stocks)) == (5, 10)
    total = sum(p.stat().st_size for p in [*crypto, *stocks, FIXTURES_DIR / MARKET_META_FILE])
    assert total < 2_000_000
    for path in [*crypto, *stocks]:
        raw = pd.read_parquet(path)
        assert all(str(raw[c].dtype) == "float32" for c in OHLCV_COLUMNS), path.name
    sessions = nyse().session_dates(FIXTURE_START, FIXTURE_END)
    for sym in FIXTURE_CRYPTO:
        frame = read_fixture(FIXTURES_DIR, "crypto", sym, "1d")
        assert len(frame) == 731 and frame["close"].dtype == "float64"
        validate_ohlcv(frame, timeframe="1d", market="crypto")
    for sym in FIXTURE_STOCKS:
        frame = read_fixture(FIXTURES_DIR, "equities", sym, "1d")
        assert pd.DatetimeIndex(frame.index).equals(sessions), sym  # the 502 NYSE sessions
        validate_ohlcv(frame, timeframe="1d", market="equities")
    meta = read_market_meta(FIXTURES_DIR / MARKET_META_FILE)
    assert set(meta["symbols"]) == {*FIXTURE_CRYPTO, *FIXTURE_STOCKS}
    for sym, entry in meta["symbols"].items():
        assert market_meta_from_entry(sym, entry).lot_step > 0


def test_committed_fixtures_match_the_generator() -> None:
    fresh = synthetic_fixtures()
    assert set(fresh) == {("crypto", s) for s in FIXTURE_CRYPTO} | {
        ("equities", s) for s in FIXTURE_STOCKS
    }
    for (market, sym), frame in fresh.items():
        stored = read_fixture(FIXTURES_DIR, market, sym, "1d")
        expected = frame[list(OHLCV_COLUMNS)].astype("float32").astype("float64")
        pd.testing.assert_frame_equal(stored[list(OHLCV_COLUMNS)], expected, check_freq=False)
    committed = (FIXTURES_DIR / MARKET_META_FILE).read_text(encoding="utf-8")
    assert committed == market_meta_json(synthetic_market_meta())


def test_write_and_read_round_trip(tmp_path: Path) -> None:
    frame = synthetic_fixtures()[("crypto", "BTC/USDT")].iloc[:10]
    path = write_fixture(frame, tmp_path, "crypto", "BTC/USDT", "1d")
    assert path == fixture_path(tmp_path, "crypto", "BTC/USDT", "1d")
    assert path == tmp_path / "crypto" / "BTC_USDT_1d.parquet"
    assert (
        fixture_path(tmp_path, "crypto", "BTC/USDT:USDT", "1h").name == "BTC_USDT_USDT_1h.parquet"
    )
    back = read_fixture(tmp_path, "crypto", "BTC/USDT", "1d")
    assert list(back.columns) == [*OHLCV_COLUMNS, "symbol", "market", "timeframe"]
    assert (back["close"] - frame["close"]).abs().max() < 1e-2  # stored as float32
    with pytest.raises(DataError, match="fixture not found"):
        read_fixture(tmp_path, "crypto", "ETH/USDT", "1d")


def test_market_meta_write_read_and_example(tmp_path: Path) -> None:
    meta = synthetic_market_meta()
    assert meta["schema_version"] == MARKET_META_SCHEMA_VERSION and meta["source"] == "synthetic"
    assert list(meta["symbols"]) == sorted(meta["symbols"])
    path = write_market_meta(tmp_path, meta)
    assert path == tmp_path / MARKET_META_FILE
    assert read_market_meta(path) == json.loads(market_meta_json(meta))
    assert path.read_text(encoding="utf-8").endswith("}\n")
    example = template_dir() / "examples" / "market_meta_example.json"
    assert check_market_meta(read_market_meta(example)) == []
    with pytest.raises(DataError, match="market meta not found"):
        read_market_meta(tmp_path / "nope.json")
    broken = copy.deepcopy(dict(meta))
    broken["schema_version"] = 99
    with pytest.raises(DataError, match="schema_version is not 1"):
        write_market_meta(tmp_path, broken)  # type: ignore[arg-type]
    (tmp_path / "bad.json").write_text(json.dumps(broken), encoding="utf-8")
    with pytest.raises(DataError, match="schema_version"):
        read_market_meta(tmp_path / "bad.json")


def _entry(**changes: Any) -> dict[str, Any]:
    base = {
        "market": "crypto",
        "min_notional": 5.0,
        "lot_step": 0.001,
        "tick_size": 0.01,
        "taker_fee": 0.001,
    }
    return {**base, **changes}


def _doc(**changes: Any) -> dict[str, Any]:
    base = {
        "schema_version": 1,
        "as_of": "2026-12-10",
        "source": "synthetic",
        "symbols": {"BTC/USDT": _entry()},
    }
    return {**base, **changes}


@pytest.mark.parametrize(
    ("doc", "problem"),
    [
        ([], "not an object"),
        (_doc(extra=1), "keys ["),
        (_doc(as_of=""), "as_of must be a non-empty string"),
        (_doc(source=3), "source must be a non-empty string"),
        (_doc(symbols={}), "symbols must be a non-empty object"),
        (_doc(symbols={"X": {"market": "crypto"}}), "X: keys must be"),
        (_doc(symbols={"X": _entry(market="forex")}), "X: market must be crypto or equities"),
        (_doc(symbols={"X": _entry(min_notional=-1)}), "X: min_notional must be a non-negative"),
        (_doc(symbols={"X": _entry(tick_size="0.01")}), "X: tick_size must be a non-negative"),
        (_doc(symbols={"X": _entry(taker_fee=True)}), "X: taker_fee must be a non-negative"),
        (_doc(symbols={"X": _entry(lot_step=0)}), "X: lot_step must be positive"),
    ],
)
def test_check_market_meta_names_each_problem(doc: object, problem: str) -> None:
    problems = check_market_meta(doc)
    assert any(p.startswith(problem) for p in problems), problems


def test_check_market_meta_accepts_the_frozen_shape() -> None:
    assert check_market_meta(_doc()) == []
    assert check_market_meta(_doc(symbols={"AAPL": _entry(market="equities", lot_step=1)})) == []
