"""Gap detection and the ``allow_gaps`` fill (``kestrel.data.schema``), spec section 6 and D20.

Crypto: every UTC grid bar between the first and the last must be there. Daily equities: the
expected index is the NYSE session dates, so weekends and holidays are never gaps (D20).
Intraday equities: a step over one bar inside one New York session date is a gap.
"""

from __future__ import annotations

import pandas as pd
import pytest
import structlog

from kestrel.data.calendar import nyse, utc_grid
from kestrel.data.schema import FILLED_COLUMN, fill_gaps, find_gaps, validate_ohlcv
from kestrel.errors import DataError
from tests.helpers import ohlcv_frame, to_utc


def bars_on(
    index: pd.DatetimeIndex,
    *,
    market: str = "crypto",
    timeframe: str = "1d",
    symbol: str = "X/USDT",
) -> pd.DataFrame:
    """A valid frame on ``index``: a gentle uptrend, wicks one percent each side."""
    rows = [
        (100.0 + i * 0.5, 101.0 + i * 0.5 + 0.5, 99.0 + i * 0.5, 100.5 + i * 0.5, 1_000.0 + i)
        for i in range(len(index))
    ]
    return ohlcv_frame(rows, index=index, market=market, timeframe=timeframe, symbol=symbol)


def sessions(start: str, end: str) -> pd.DatetimeIndex:
    return nyse().session_dates(to_utc(start).to_pydatetime(), to_utc(end).to_pydatetime())


# --------------------------------------------------------------------------- D20


def test_d20_equities_gaps_follow_the_nyse_calendar() -> None:
    year = sessions("2024-01-01", "2024-12-31")
    assert len(year) == 252
    # Weekends and the 2024 holidays are not gaps: none is expected, none is missing.
    clean = find_gaps(year, "1d", "equities")
    assert not clean.has_gaps and len(clean.unexpected) == 0
    for holiday in (
        "2024-01-01",
        "2024-01-15",
        "2024-03-29",
        "2024-07-04",
        "2024-11-28",
        "2024-12-25",
    ):
        assert to_utc(holiday) not in year
    assert to_utc("2024-07-05") in year and to_utc("2024-07-06") not in year
    # A missing Monday is a gap, found by the calendar (a weekend heuristic misses it after a
    # Friday holiday: Good Friday 2024-03-29, then Monday 2024-04-01 missing is 4 days apart).
    for missing in ("2024-06-10", "2024-04-01", "2024-07-05"):
        gaps = find_gaps(year.drop([to_utc(missing)]), "1d", "equities")
        assert gaps.n_gaps == 1 and gaps.locations == [to_utc(missing)], missing
        assert gaps.largest_bars == 1 and gaps.n_missing == 1
    mid = [to_utc(x) for x in ("2024-09-10", "2024-09-11", "2024-09-12")]
    three = find_gaps(year.drop(mid), "1d", "equities")
    assert (three.n_gaps, three.largest_bars) == (1, 3)
    assert three.spans == [(mid[0], mid[-1], 3)]
    # Over a holiday: the Wednesday before and Friday after 2024-07-04 missing is ONE gap of 2.
    around = find_gaps(year.drop([to_utc("2024-07-03"), to_utc("2024-07-05")]), "1d", "equities")
    assert (around.n_gaps, around.largest_bars) == (1, 2)
    with pytest.raises(DataError, match=r"AAPL 1d: 1 gap.*first missing 2024-06-10"):
        validate_ohlcv(
            bars_on(year.drop([to_utc("2024-06-10")]), market="equities", symbol="AAPL"),
            timeframe="1d",
            market="equities",
        )
    # A complete year on the calendar validates as is.
    assert (
        len(validate_ohlcv(bars_on(year, market="equities"), timeframe="1d", market="equities"))
        == 252
    )


def test_d20_bar_on_a_closed_day_is_reported_not_an_error() -> None:
    days = sessions("2024-07-01", "2024-07-12").union(pd.DatetimeIndex([to_utc("2024-07-04")]))
    with structlog.testing.capture_logs() as logs:
        out = validate_ohlcv(
            bars_on(days, market="equities", symbol="AAPL"), timeframe="1d", market="equities"
        )
    assert len(out) == len(days)
    (event,) = [e for e in logs if e["event"] == "bars_on_closed_days"]
    assert event["count"] == 1 and event["first"] == "2024-07-04T00:00:00+00:00"
    assert event["symbol"] == "AAPL" and event["log_level"] == "warning"
    report = find_gaps(pd.DatetimeIndex(days), "1d", "equities")
    assert list(report.unexpected) == [to_utc("2024-07-04")] and not report.has_gaps


# --------------------------------------------------------------------------- crypto and intraday


def test_crypto_every_grid_bar_is_expected() -> None:
    hourly = utc_grid(to_utc("2024-01-01"), to_utc("2024-01-03"), "1h")
    assert len(hourly) == 49
    assert not find_gaps(hourly, "1h", "crypto").has_gaps
    gaps = find_gaps(hourly.drop(hourly[[5, 20, 21, 22]]), "1h", "crypto")
    assert gaps.n_gaps == 2 and gaps.largest_bars == 3 and gaps.n_missing == 4
    assert gaps.locations == [hourly[5], hourly[20]]
    assert gaps.spans == [(hourly[5], hourly[5], 1), (hourly[20], hourly[22], 3)]
    assert list(gaps.missing) == list(hourly[[5, 20, 21, 22]])
    # Weekends are trading days for crypto.
    daily = utc_grid(to_utc("2024-01-01"), to_utc("2024-01-14"), "1d")
    weekend = find_gaps(daily.drop([to_utc("2024-01-06"), to_utc("2024-01-07")]), "1d", "crypto")
    assert weekend.n_gaps == 1 and weekend.largest_bars == 2


def test_short_series_have_no_gaps() -> None:
    one = pd.DatetimeIndex([to_utc("2024-01-01")])
    for report in (find_gaps(one, "1d", "crypto"), find_gaps(one[:0], "1d", "equities")):
        assert (report.n_gaps, report.largest_bars, report.locations) == (0, 0, [])
    assert not find_gaps(one, "1h", "equities").has_gaps


def test_intraday_equities_gaps_within_a_session_only() -> None:
    day1 = [pd.Timestamp(f"2024-06-03 {h}:00", tz="UTC") for h in (14, 15, 16, 17, 18, 19)]
    day2 = [pd.Timestamp(f"2024-06-04 {h}:00", tz="UTC") for h in (14, 15, 16, 17, 18, 19)]
    full = pd.DatetimeIndex(day1 + day2)
    assert not find_gaps(full, "1h", "equities").has_gaps  # overnight is not a gap
    holed = full.drop([day1[2], day1[3], day2[4]])
    gaps = find_gaps(holed, "1h", "equities")
    assert gaps.n_gaps == 2 and gaps.largest_bars == 2
    assert list(gaps.missing) == [day1[2], day1[3], day2[4]]
    assert len(gaps.unexpected) == 0
    # A session date is taken in New York: 00:30 UTC on the 4th is still the 3rd there.
    late = pd.DatetimeIndex(
        [pd.Timestamp("2024-06-03 23:30", tz="UTC"), pd.Timestamp("2024-06-04 01:30", tz="UTC")]
    )
    assert find_gaps(late, "1h", "equities").n_missing == 1


# --------------------------------------------------------------------------- allow_gaps


def test_allow_gaps_fills_flat_candles_and_logs_each_gap() -> None:
    hourly = utc_grid(to_utc("2024-01-01"), to_utc("2024-01-02T23:00:00+00:00"), "1h")
    holes = hourly[[5, 20, 21, 22]]
    raw = bars_on(hourly.drop(holes), timeframe="1h")
    with structlog.testing.capture_logs() as logs:
        out = validate_ohlcv(raw, timeframe="1h", market="crypto", allow_gaps=True)
    assert pd.DatetimeIndex(out.index).equals(hourly)
    assert out[FILLED_COLUMN].dtype == bool and int(out[FILLED_COLUMN].sum()) == 4
    assert list(out.index[out[FILLED_COLUMN]]) == list(holes)
    prev_close = out.loc[hourly[4], "close"]
    filled = out.loc[hourly[5]]
    assert filled["open"] == filled["high"] == filled["low"] == filled["close"] == prev_close
    assert filled["volume"] == 0.0
    assert filled["symbol"] == "X/USDT" and filled["timeframe"] == "1h"
    assert out.loc[hourly[22], "close"] == out.loc[hourly[19], "close"]  # a run carries forward
    lines = [e for e in logs if e["event"] == "gap_filled"]
    assert [(e["first"], e["last"], e["bars"]) for e in lines] == [
        (hourly[5].isoformat(), hourly[5].isoformat(), 1),
        (hourly[20].isoformat(), hourly[22].isoformat(), 3),
    ]
    assert all(e["log_level"] == "warning" for e in lines)


def test_allow_gaps_without_gaps_still_has_the_column() -> None:
    hourly = utc_grid(to_utc("2024-01-01"), to_utc("2024-01-01T05:00:00+00:00"), "1h")
    out = validate_ohlcv(
        bars_on(hourly, timeframe="1h"), timeframe="1h", market="crypto", allow_gaps=True
    )
    assert FILLED_COLUMN in out.columns and not out[FILLED_COLUMN].any()
    strict = validate_ohlcv(bars_on(hourly, timeframe="1h"), timeframe="1h", market="crypto")
    assert FILLED_COLUMN not in strict.columns


def test_equities_fill_lands_on_session_dates() -> None:
    june = sessions("2024-06-03", "2024-06-28")
    with structlog.testing.capture_logs():
        out = validate_ohlcv(
            bars_on(june.drop([june[5]]), market="equities"),
            timeframe="1d",
            market="equities",
            allow_gaps=True,
        )
    assert pd.DatetimeIndex(out.index).equals(june)
    assert list(out.index[out[FILLED_COLUMN]]) == [june[5]]


def test_fill_gaps_keeps_earlier_flags_and_computes_its_own_report() -> None:
    daily = utc_grid(to_utc("2024-01-01"), to_utc("2024-01-10"), "1d")
    raw = bars_on(daily.drop(daily[[2, 6]]))
    raw[FILLED_COLUMN] = False
    raw.loc[daily[0], FILLED_COLUMN] = True  # filled in an earlier pass
    out = fill_gaps(raw, "1d")  # market defaults to crypto, report computed here
    assert pd.DatetimeIndex(out.index).equals(daily)
    assert out[FILLED_COLUMN].dtype == bool
    assert list(out.index[out[FILLED_COLUMN]]) == [daily[0], daily[2], daily[6]]
    assert len(raw) == 8  # input untouched
