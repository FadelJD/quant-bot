"""Deterministic synthetic bars (``kestrel.data.synthetic``): seeded walks and anchored series."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from kestrel.data.calendar import nyse
from kestrel.data.schema import validate_ohlcv
from kestrel.data.synthetic import (
    SYNTHETIC_BLOCK,
    SYNTHETIC_EPOCH,
    anchored_synthetic_ohlcv,
    make_synthetic_ohlcv,
    resample_path,
    symbol_seed,
)


def d(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def test_same_seed_same_frame_and_valid_bars() -> None:
    a = make_synthetic_ohlcv(7, 0.1, 0.4, 250)
    b = make_synthetic_ohlcv(7, 0.1, 0.4, 250)
    pd.testing.assert_frame_equal(a, b)
    assert not a.equals(make_synthetic_ohlcv(8, 0.1, 0.4, 250))
    assert a.index[0] == pd.Timestamp("2022-01-01", tz="UTC") and len(a) == 250
    assert a["open"].iloc[0] == 100.0
    validate_ohlcv(a, timeframe="1d", market="crypto")
    hourly = make_synthetic_ohlcv(
        1,
        0.0,
        0.5,
        48,
        start=d("2024-03-01"),
        timeframe="1h",
        symbol="X/USDT",
        start_price=10.0,
        volume=5.0,
    )
    assert hourly.index[1] - hourly.index[0] == pd.Timedelta(hours=1)
    assert set(hourly["symbol"]) == {"X/USDT"} and hourly["open"].iloc[0] == 10.0
    validate_ohlcv(hourly, timeframe="1h", market="crypto")


def test_regimes_flip_the_drift() -> None:
    up_down = make_synthetic_ohlcv(3, 2.0, 0.01, 200, regime_length=100)
    close = up_down["close"].to_numpy()
    assert close[99] > close[0] and close[199] < close[100]


def test_anchored_series_is_the_same_whatever_the_window() -> None:
    whole = anchored_synthetic_ohlcv("SYN1/USDT", "1d", d("2023-06-01"), d("2024-06-30"))
    head = anchored_synthetic_ohlcv("SYN1/USDT", "1d", d("2023-06-01"), d("2023-12-31"))
    tail = anchored_synthetic_ohlcv("SYN1/USDT", "1d", d("2024-01-01"), d("2024-06-30"))
    pd.testing.assert_frame_equal(pd.concat([head, tail]), whole, check_freq=False)
    other = anchored_synthetic_ohlcv("SYN2/USDT", "1d", d("2023-06-01"), d("2024-06-30"))
    assert not np.allclose(other["close"].to_numpy(), whole["close"].to_numpy())
    assert symbol_seed("SYN1/USDT") != symbol_seed("SYN2/USDT")


def test_block_zero_is_the_plain_walk_and_blocks_chain_without_a_jump() -> None:
    block0 = anchored_synthetic_ohlcv(
        "SYN1/USDT", "1d", SYNTHETIC_EPOCH, SYNTHETIC_EPOCH + timedelta(days=SYNTHETIC_BLOCK - 1)
    )
    plain = make_synthetic_ohlcv(
        symbol_seed("SYN1/USDT"), 0.05, 0.6, SYNTHETIC_BLOCK, symbol="SYN1/USDT"
    )
    np.testing.assert_array_equal(block0["close"].to_numpy(), plain["close"].to_numpy())
    boundary = SYNTHETIC_EPOCH + timedelta(days=SYNTHETIC_BLOCK)
    around = anchored_synthetic_ohlcv("SYN1/USDT", "1d", boundary - timedelta(days=1), boundary)
    assert around["open"].iloc[1] == pytest.approx(around["close"].iloc[0])  # next block opens
    before = anchored_synthetic_ohlcv("SYN1/USDT", "1d", d("2021-12-30"), d("2022-01-02"))
    assert len(before) == 4  # the series also runs before the epoch
    assert before.loc[pd.Timestamp("2022-01-01", tz="UTC"), "open"] == pytest.approx(100.0)
    assert before["open"].iloc[2] == pytest.approx(before["close"].iloc[1])
    validate_ohlcv(before, timeframe="1d", market="crypto")


def test_anchored_equities_sit_on_sessions_and_empty_windows() -> None:
    eq = anchored_synthetic_ohlcv("AAPL", "1d", d("2021-12-28"), d("2022-01-07"), market="equities")
    sessions = nyse().session_dates(d("2021-12-28"), d("2022-01-07"))
    assert pd.DatetimeIndex(eq.index).equals(sessions)
    validate_ohlcv(eq, timeframe="1d", market="equities")
    later = anchored_synthetic_ohlcv(
        "AAPL", "1d", d("2022-01-03"), d("2022-01-07"), market="equities"
    )
    pd.testing.assert_frame_equal(eq.loc[later.index], later, check_freq=False)
    assert anchored_synthetic_ohlcv(
        "AAPL", "1d", d("2022-01-01"), d("2022-01-02"), market="equities"
    ).empty  # a weekend
    assert anchored_synthetic_ohlcv(
        "X/USDT", "1d", d("2024-01-01T01:00:00"), d("2024-01-01T23:00:00")
    ).empty


def test_resample_path_keeps_shape_and_scrambles_the_calendar() -> None:
    frame = make_synthetic_ohlcv(11, 0.3, 0.5, 300)
    out = resample_path(frame, seed=4, block=20)
    assert out.index.equals(frame.index) and out["close"].iloc[0] == frame["close"].iloc[0]
    assert not np.allclose(out["close"].to_numpy(), frame["close"].to_numpy())
    pd.testing.assert_frame_equal(out, resample_path(frame, seed=4, block=20))
    validate_ohlcv(out, timeframe="1d", market="crypto")
    ret_in = np.diff(np.log(frame["close"].to_numpy()))
    ret_out = np.diff(np.log(out["close"].to_numpy()))
    assert ret_out.std() == pytest.approx(ret_in.std(), rel=0.25)
    one = frame.iloc[:1]
    pd.testing.assert_frame_equal(resample_path(one, seed=1), one)
