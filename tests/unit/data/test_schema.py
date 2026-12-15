"""The canonical OHLCV frame and its validation (``kestrel.data.schema``), spec section 6.

Validation on every load: monotonic timestamps, no duplicates, no negative prices,
``low <= open,close <= high``, gaps flagged. Gap policy itself is in ``test_gaps.py``.
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
import pandas as pd
import pytest
import structlog

from kestrel.data.schema import (
    FILLED_COLUMN,
    INTERNAL_COLUMNS,
    META_COLUMNS,
    OHLCV_COLUMNS,
    GapReport,
    attach_meta,
    check_ohlcv,
    strip_internal,
    validate_ohlcv,
)
from kestrel.errors import DataError
from tests.helpers import ohlcv_frame

ROWS: list[tuple[float, ...]] = [
    (100.0, 102.0, 99.0, 101.0, 10.0),
    (101.0, 103.0, 100.0, 102.0, 11.0),
    (102.0, 104.0, 101.0, 103.0, 12.0),
    (103.0, 105.0, 102.0, 104.0, 13.0),
]


def frame(rows: Sequence[Sequence[float]] | None = None, **kw: object) -> pd.DataFrame:
    return ohlcv_frame(rows or ROWS, **kw)  # type: ignore[arg-type]


def test_clean_frame_passes_and_is_canonical() -> None:
    raw = frame()
    raw["volume"] = raw["volume"].astype("int64")
    out = validate_ohlcv(raw, timeframe="1d", market="crypto")
    assert list(out.columns) == [*OHLCV_COLUMNS, *META_COLUMNS]
    assert all(out[c].dtype == np.float64 for c in OHLCV_COLUMNS)
    index = pd.DatetimeIndex(out.index)
    assert str(index.tz) == "UTC" and index.name == "ts"
    assert out is not raw and raw["volume"].dtype == np.int64  # input untouched
    assert FILLED_COLUMN not in out.columns  # only with allow_gaps


def test_other_timezones_are_converted_to_utc() -> None:
    raw = frame()
    raw.index = pd.DatetimeIndex(raw.index).tz_convert("Asia/Bangkok")
    out = check_ohlcv(raw)
    assert str(pd.DatetimeIndex(out.index).tz) == "UTC"
    assert out.index[0] == pd.Timestamp("2024-01-01", tz="UTC")


def test_validation_rejects_a_non_monotonic_index() -> None:
    raw = frame()
    shuffled = raw.iloc[[0, 2, 1, 3]]
    with pytest.raises(DataError, match="2024-01-02"):
        validate_ohlcv(shuffled, timeframe="1d", market="crypto")
    with pytest.raises(DataError, match="not in time order"):
        check_ohlcv(shuffled)


def test_validation_rejects_duplicates() -> None:
    raw = frame()
    dup = pd.concat([raw.iloc[:2], raw.iloc[[1]], raw.iloc[2:]])
    with pytest.raises(DataError, match="duplicate timestamp at 2024-01-02"):
        validate_ohlcv(dup, timeframe="1d", market="crypto")


@pytest.mark.parametrize(
    ("row", "message"),
    [
        ((101.0, 103.0, 100.0, -102.0, 11.0), "non-positive price at 2024-01-02"),
        ((0.0, 103.0, 0.0, 102.0, 11.0), "non-positive price at 2024-01-02"),
        ((101.0, 103.0, 100.0, float("nan"), 11.0), "NaN price at 2024-01-02"),
        ((101.0, 103.0, 100.0, 102.0, -1.0), "negative volume at 2024-01-02"),
        ((101.0, 101.5, 100.0, 102.0, 11.0), "OHLC inconsistency .* at 2024-01-02"),
        ((101.0, 103.0, 101.5, 102.0, 11.0), "OHLC inconsistency .* at 2024-01-02"),
        ((101.0, 99.0, 100.0, 100.5, 11.0), "OHLC inconsistency .* at 2024-01-02"),
    ],
)
def test_validation_rejects_bad_bars_naming_the_first(row: tuple[float, ...], message: str) -> None:
    rows = list(ROWS)
    rows[1] = row
    with pytest.raises(DataError, match=message):
        validate_ohlcv(frame(rows), timeframe="1d", market="crypto")


def test_zero_volume_and_flat_candles_are_valid() -> None:
    rows = [(100.0, 100.0, 100.0, 100.0, 0.0), (100.0, 100.0, 100.0, 100.0, 0.0)]
    out = validate_ohlcv(frame(rows), timeframe="1d", market="crypto")
    assert len(out) == 2


def test_structural_problems() -> None:
    with pytest.raises(DataError, match=r"missing OHLCV columns: \['volume'\]"):
        check_ohlcv(frame().drop(columns="volume"))
    no_dates = frame().reset_index(drop=True)
    with pytest.raises(DataError, match="DatetimeIndex"):
        check_ohlcv(no_dates)
    naive = frame()
    naive.index = pd.DatetimeIndex(naive.index).tz_localize(None)
    with pytest.raises(DataError, match="timezone-aware UTC"):
        check_ohlcv(naive)


def test_alignment_crypto_grid_and_equities_session_dates() -> None:
    off_grid = frame(start="2024-01-01T00:07:00+00:00", timeframe="1h")
    with pytest.raises(DataError, match="not aligned to the 1h UTC grid"):
        validate_ohlcv(off_grid, timeframe="1h", market="crypto")
    four_hour = frame(start="2024-01-01T02:00:00+00:00", timeframe="1h")
    with pytest.raises(DataError, match="4h UTC grid"):
        validate_ohlcv(four_hour, timeframe="4h", market="crypto")
    at_open = frame(
        index=[pd.Timestamp(f"2024-06-0{d} 13:30", tz="UTC") for d in (3, 4, 5, 6)],
        market="equities",
        symbol="AAPL",
    )
    with pytest.raises(DataError, match="session date at 00:00 UTC"):
        validate_ohlcv(at_open, timeframe="1d", market="equities")
    # Intraday equities: providers align differently around the open, so no grid check.
    intraday = frame(
        index=[pd.Timestamp(f"2024-06-03 {h}:30", tz="UTC") for h in (13, 14, 15, 16)],
        market="equities",
        symbol="AAPL",
        timeframe="1h",
    )
    assert len(validate_ohlcv(intraday, timeframe="1h", market="equities")) == 4
    empty = frame()[:0]
    assert check_ohlcv(empty).empty


def test_strip_internal_and_attach_meta() -> None:
    raw = frame()
    assert strip_internal(raw) is raw  # nothing to drop: the same object
    flagged = raw.assign(**{FILLED_COLUMN: False})
    stripped = strip_internal(flagged)
    assert FILLED_COLUMN not in stripped.columns and FILLED_COLUMN in flagged.columns
    assert INTERNAL_COLUMNS == (FILLED_COLUMN,)
    meta = attach_meta(raw[list(OHLCV_COLUMNS)], "ETH/USDT", "crypto", "4h")
    assert set(meta["symbol"]) == {"ETH/USDT"} and set(meta["timeframe"]) == {"4h"}
    assert "symbol" not in raw[list(OHLCV_COLUMNS)].columns


def test_gap_report_defaults() -> None:
    report = GapReport(0, 0, [])
    assert not report.has_gaps and report.n_missing == 0
    assert len(report.missing) == 0 and len(report.unexpected) == 0
    assert str(pd.DatetimeIndex(report.missing).tz) == "UTC"


def test_label_falls_back_when_symbol_is_missing() -> None:
    raw = frame(start="2024-01-01", timeframe="1d")[list(OHLCV_COLUMNS)].drop(
        index=pd.Timestamp("2024-01-02", tz="UTC")
    )
    with structlog.testing.capture_logs(), pytest.raises(DataError, match=r"^\? 1d: 1 gap"):
        validate_ohlcv(raw, timeframe="1d", market="crypto")
