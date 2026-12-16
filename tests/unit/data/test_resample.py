"""Resampling to a coarser timeframe (``kestrel.data.resample``): pure, UTC-aligned buckets."""

from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd
import pytest

from kestrel.data.fetchers import SyntheticSource
from kestrel.data.resample import resample_ohlcv
from kestrel.data.schema import FILLED_COLUMN, OHLCV_COLUMNS, empty_ohlcv, validate_ohlcv
from kestrel.errors import DataError
from tests.helpers import ohlcv_frame


def d(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


@pytest.fixture
def hourly() -> pd.DataFrame:
    return SyntheticSource().fetch("SYN1/USDT", "1h", d("2024-01-01"), d("2024-01-03T23:00:00"))


def test_hourly_to_4h_and_daily(hourly: pd.DataFrame) -> None:
    before = hourly.copy()
    four = resample_ohlcv(hourly, "4h")
    daily = resample_ohlcv(hourly, "1d")
    pd.testing.assert_frame_equal(hourly, before)  # pure
    assert (len(four), len(daily)) == (18, 3)
    chunk, row = hourly.iloc[4:8], four.iloc[1]
    assert four.index[1] == hourly.index[4] == pd.Timestamp("2024-01-01 04:00", tz="UTC")
    assert row["open"] == chunk["open"].iloc[0]
    assert row["high"] == chunk["high"].max() and row["low"] == chunk["low"].min()
    assert row["close"] == chunk["close"].iloc[-1]
    assert row["volume"] == pytest.approx(chunk["volume"].sum())
    assert set(four["timeframe"]) == {"4h"} and set(four["symbol"]) == {"SYN1/USDT"}
    assert set(daily["market"]) == {"crypto"} and daily.index.name == "ts"
    validate_ohlcv(four, timeframe="4h", market="crypto")
    validate_ohlcv(daily, timeframe="1d", market="crypto")


def test_partial_crypto_buckets_are_dropped_unless_asked(hourly: pd.DataFrame) -> None:
    holed = hourly.drop(hourly.index[5])
    four = resample_ohlcv(holed, "4h")
    assert len(four) == 17 and hourly.index[4] not in four.index
    kept = resample_ohlcv(holed, "4h", drop_partial=False)
    assert len(kept) == 18


def test_filled_flag_marks_a_bucket_with_any_filled_bar(hourly: pd.DataFrame) -> None:
    flagged = hourly.assign(**{FILLED_COLUMN: False})
    flagged.loc[flagged.index[6], FILLED_COLUMN] = True
    four = resample_ohlcv(flagged, "4h")
    assert four[FILLED_COLUMN].dtype == bool
    assert list(four.index[four[FILLED_COLUMN]]) == [pd.Timestamp("2024-01-01 04:00", tz="UTC")]


def test_equities_daily_buckets_use_the_new_york_session_date() -> None:
    stamps = pd.DatetimeIndex(
        [
            d("2024-06-03T14:00:00"),
            d("2024-06-03T19:00:00"),
            d("2024-06-04T15:00:00"),
            d("2024-06-05T00:30:00"),
        ],  # 20:30 on the 4th in New York
    )
    rows = [
        (10.0, 11.0, 9.0, 10.5, 1.0),
        (10.5, 12.0, 10.0, 11.0, 2.0),
        (11.0, 11.5, 10.5, 11.2, 3.0),
        (11.2, 11.4, 11.0, 11.3, 4.0),
    ]
    frame = ohlcv_frame(rows, index=stamps, market="equities", symbol="AAPL", timeframe="1h")
    daily = resample_ohlcv(frame, "1d")
    assert [str(t) for t in daily.index] == [
        "2024-06-03 00:00:00+00:00",
        "2024-06-04 00:00:00+00:00",
    ]
    first, second = daily.iloc[0], daily.iloc[1]
    assert (first["open"], first["high"], first["low"], first["close"], first["volume"]) == (
        10.0,
        12.0,
        9.0,
        11.0,
        3.0,
    )
    assert second["close"] == 11.3 and second["volume"] == 7.0  # equities buckets keep partials


def test_source_timeframe_and_market_are_inferred_or_given() -> None:
    rows = [(10.0, 11.0, 9.0, 10.5, 1.0)] * 8
    frame = ohlcv_frame(rows, start="2024-01-01", timeframe="1h")
    no_meta = frame[list(OHLCV_COLUMNS)]
    out = resample_ohlcv(no_meta, "4h")  # timeframe from the index step, market crypto
    assert len(out) == 2 and set(out["symbol"]) == {""} and set(out["market"]) == {"crypto"}
    given = resample_ohlcv(no_meta, "4h", from_timeframe="1h", market="crypto")
    pd.testing.assert_frame_equal(out, given)
    single = no_meta.iloc[:1]
    with pytest.raises(DataError, match="cannot tell the source timeframe"):
        resample_ohlcv(single, "4h")
    odd = ohlcv_frame(rows[:2], index=["2024-01-01T00:00:00+00:00", "2024-01-01T00:07:00+00:00"])
    with pytest.raises(DataError, match="cannot tell the source timeframe"):
        resample_ohlcv(odd[list(OHLCV_COLUMNS)], "4h")


def test_bad_targets(hourly: pd.DataFrame) -> None:
    daily = resample_ohlcv(hourly, "1d")
    with pytest.raises(DataError, match="cannot resample 1d to 4h"):
        resample_ohlcv(daily, "4h")
    with pytest.raises(DataError, match="cannot resample 1h to 1h"):
        resample_ohlcv(hourly, "1h")
    with pytest.raises(DataError, match="unknown timeframe '2h'"):
        resample_ohlcv(hourly, "2h")
    assert resample_ohlcv(empty_ohlcv(), "1d").empty
