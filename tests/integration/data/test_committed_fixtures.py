"""The committed fixtures (``tests/fixtures/``), spec section 6: tests never hit the network.

5 crypto pairs and 10 stocks, two years of daily bars, under 2 MB, equal to what
``kestrel.data.fixtures.synthetic_fixtures`` generates. Integration tier: it reads all 15 series.
"""

from __future__ import annotations

import pandas as pd

from kestrel.data.calendar import nyse
from kestrel.data.fixtures import (
    FIXTURE_CRYPTO,
    FIXTURE_END,
    FIXTURE_START,
    FIXTURE_STOCKS,
    MARKET_META_FILE,
    market_meta_json,
    read_fixture,
    read_market_meta,
    synthetic_fixtures,
    synthetic_market_meta,
)
from kestrel.data.schema import OHLCV_COLUMNS, validate_ohlcv
from kestrel.types import market_meta_from_entry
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
