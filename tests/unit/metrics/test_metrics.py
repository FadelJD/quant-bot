"""Return, risk and cost metrics in ``kestrel.reporting.metrics`` (spec section 9, "Metrics"),
each against a hand calculation.

The worked example is the module docstring's: ``A = 365``, ``C_0 = E_0 = 100``,
``E = [100, 110, 99, 108.9]``, so ``r = [0.1, -0.1, 0.1]``, mean ``1/30``,
``std(ddof=1) = sqrt(((1/15)^2 + (2/15)^2 + (1/15)^2) / 2) = 0.115470``, downside deviation
``sqrt(0.01 / 3) = 0.057735``, max drawdown ``99 / 110 - 1 = -0.1`` over 2 bars, CAGR
``1.089 ** (365 / 3) - 1``.
"""

from __future__ import annotations

import json
import math
import warnings
from collections.abc import Callable

import numpy as np
import pandas as pd
import pytest

from kestrel.config import annualisation_factor
from kestrel.reporting import metrics as mx

A = 365.0
E = [100.0, 110.0, 99.0, 108.9]
IDX = pd.date_range("2024-01-01", periods=4, freq="1D", tz="UTC", name="ts")
R = [0.1, -0.1, 0.1]
SD = math.sqrt(((0.1 - 1 / 30) ** 2 + (-0.1 - 1 / 30) ** 2 + (0.1 - 1 / 30) ** 2) / 2)
DOWNSIDE = math.sqrt(0.01 / 3)
CAGR = 1.089 ** (365 / 3) - 1


def curve(equity: list[float] = E, exposure: list[float] | None = None) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(equity), freq="1D", tz="UTC", name="ts")
    data: dict[str, list[float]] = {"equity": equity}
    if exposure is not None:
        data["exposure"] = exposure
    return pd.DataFrame(data, index=idx)


def test_annualisation_factors_by_market_and_timeframe() -> None:
    # Spec: 365 crypto daily, 252 equities daily, 8 760 crypto hourly, 1 638 equities hourly.
    assert annualisation_factor("crypto", "1d") == 365.0
    assert annualisation_factor("equities", "1d") == 252.0
    assert annualisation_factor("crypto", "1h") == 8_760.0
    assert annualisation_factor("equities", "1h") == 1_638.0


def test_bar_returns_drop_the_first_bar() -> None:
    r = mx.bar_returns(pd.Series(E, index=IDX))
    assert list(r.index) == list(IDX[1:])
    assert list(r) == pytest.approx(R, rel=1e-12)


def test_volatility_sharpe_sortino_of_the_worked_example() -> None:
    assert pytest.approx(0.1154700538, rel=1e-9) == SD
    assert mx.volatility(R, A) == pytest.approx(SD * math.sqrt(A), rel=1e-12)
    assert mx.volatility(R, A) == pytest.approx(2.2060523, rel=1e-7)
    assert mx.sharpe(R, A) == pytest.approx((1 / 30) / SD * math.sqrt(A), rel=1e-12)
    assert mx.sharpe(R, A) == pytest.approx(5.5151307, rel=1e-7)
    assert mx.sortino(R, A) == pytest.approx((1 / 30) / DOWNSIDE * math.sqrt(A), rel=1e-12)
    assert mx.sortino(R, A) == pytest.approx(11.0302614, rel=1e-7)


def test_ratios_ignore_nans_and_accept_series() -> None:
    series = pd.Series([np.nan, *R])
    assert mx.sharpe(series, A) == pytest.approx(mx.sharpe(R, A), rel=1e-15)
    assert mx.volatility(np.array([*R, np.nan]), A) == pytest.approx(mx.volatility(R, A))


@pytest.mark.parametrize("fn", [mx.volatility, mx.sharpe, mx.sortino])
def test_return_ratios_are_zero_when_undefined(fn: Callable[[list[float], float], float]) -> None:
    assert fn([0.1], A) == 0.0
    assert fn([], A) == 0.0
    assert fn(R, 0.0) == 0.0
    assert fn(R, -1.0) == 0.0


def test_sharpe_without_variance_and_sortino_without_losses_are_zero() -> None:
    assert mx.sharpe([0.01, 0.01, 0.01], A) == 0.0
    assert mx.volatility([0.01, 0.01, 0.01], A) == 0.0
    assert mx.sortino([0.01, 0.02, 0.0], A) == 0.0
    # Sortino uses every bar in the downside mean: one loss of -0.02 in four bars, mean 0.005.
    r = [0.01, -0.02, 0.03, 0.0]
    assert mx.sortino(r, A) == pytest.approx(0.005 / math.sqrt(0.0004 / 4) * math.sqrt(A))


def test_max_drawdown_and_its_duration() -> None:
    assert mx.max_drawdown(E) == (pytest.approx(-0.1, abs=1e-12), 2)
    # Two drawdowns: 2 bars (110 -> 105 -> 100), then 3 bars and still open at the end.
    e = [100.0, 110.0, 105.0, 100.0, 120.0, 90.0, 95.0, 100.0]
    mdd, dur = mx.max_drawdown(e)
    assert mdd == pytest.approx(90 / 120 - 1, abs=1e-12)
    assert dur == 3
    assert mx.max_drawdown([100.0, 101.0, 102.0]) == (0.0, 0)
    assert mx.max_drawdown([]) == (0.0, 0)


def test_drawdown_without_a_positive_peak_is_zero() -> None:
    assert mx.max_drawdown([0.0, 0.0, -5.0]) == (0.0, 0)
    assert mx.max_drawdown([-5.0, -10.0]) == (0.0, 0)


def test_cagr_of_the_worked_example_and_its_edges() -> None:
    assert mx.cagr(E, A) == pytest.approx(CAGR, rel=1e-12)
    assert mx.cagr(E, A) == pytest.approx(31992.28, rel=1e-6)
    # 2 bars a year apart at 252 bars a year: (121 / 100) ** (252 / 252) - 1
    assert mx.cagr(np.linspace(100.0, 121.0, 253), 252.0) == pytest.approx(0.21, rel=1e-12)
    assert mx.cagr([100.0], A) == 0.0
    assert mx.cagr([0.0, 100.0], A) == 0.0
    assert mx.cagr([100.0, -1.0], A) == 0.0
    assert mx.cagr(E, 0.0) == 0.0


def test_cagr_that_overflows_is_still_a_finite_number() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        got = mx.cagr([1.0, 1e10], A)
    assert math.isfinite(got)


def test_calmar_is_cagr_over_the_drawdown() -> None:
    assert mx.calmar(CAGR, -0.1) == pytest.approx(CAGR / 0.1, rel=1e-12)
    assert mx.calmar(0.2, 0.0) == 0.0


def test_skew_and_kurtosis_by_hand() -> None:
    r = [0.01, 0.02, -0.03, 0.04, 0.0]
    mean = sum(r) / 5  # 0.008
    sd = math.sqrt(sum((x - mean) ** 2 for x in r) / 5)  # ddof 0: sqrt(0.000536)
    z = [(x - mean) / sd for x in r]
    sk, ku = mx.skew_kurt(r)
    assert sk == pytest.approx(sum(v**3 for v in z) / 5, rel=1e-12)
    assert ku == pytest.approx(sum(v**4 for v in z) / 5, rel=1e-12)
    assert (sk, ku) == (pytest.approx(-0.336522, abs=1e-6), pytest.approx(2.198819, abs=1e-6))
    assert mx.skew_kurt([0.1, 0.2, 0.3]) == (0.0, 3.0)  # fewer than 4 returns
    assert mx.skew_kurt([0.01] * 6) == (0.0, 3.0)  # no variance


def geometric_returns(rate: float = 0.01, n: int = 30) -> np.ndarray:
    """Returns of equity growing by exactly ``rate`` a bar: equal up to float rounding."""
    e = 100.0 * (1.0 + rate) ** np.arange(n)
    return np.diff(e) / e[:-1]


def test_constant_returns_have_no_variance_despite_float_noise() -> None:
    # Docstring: Sharpe is 0, skew 0 and kurtosis 3 when there is no variance. In floats the
    # mean of [0.1] * 6 is 0.10000000000000002, so std is 1.4e-17 instead of 0, and returns of a
    # curve growing exactly 1% a bar differ in the last bits; neither is variance.
    for r in ([0.1] * 6, geometric_returns(), geometric_returns(-0.02, 40)):
        assert mx.sharpe(r, A) == 0.0
        assert mx.skew_kurt(r) == (0.0, 3.0)
        assert mx.volatility(r, A) == pytest.approx(0.0, abs=1e-12)


def test_compute_metrics_on_a_curve_growing_exactly_1_percent_a_bar() -> None:
    e = list(100.0 * 1.01 ** np.arange(30))
    m = mx.compute_metrics(curve(e), pd.DataFrame(), per_year=A, initial_cash=100.0)
    assert m["total_return"] == pytest.approx(1.01**29 - 1, rel=1e-12)
    assert m["cagr"] == pytest.approx(1.01**365 - 1, rel=1e-9)
    assert (m["sharpe"], m["skew"], m["kurtosis"]) == (0.0, 0.0, 3.0)


def test_turnover_per_year_of_the_curve() -> None:
    # (1 000 + 500) / 2 / mean(E) / (3 / 365)
    want = 750.0 / (sum(E) / 4) / (3 / 365)
    assert mx.turnover_annual(1_000.0, 500.0, E, A) == pytest.approx(want, rel=1e-12)
    assert mx.turnover_annual(1_000.0, 500.0, [100.0], A) == 0.0
    assert mx.turnover_annual(1_000.0, 500.0, E, 0.0) == 0.0
    assert mx.turnover_annual(1_000.0, 500.0, [0.0, 0.0], A) == 0.0


def test_fees_share_of_gross_pnl() -> None:
    # Gross PnL = 108.9 - 100 + 2 + 1 = 11.9; fees 2.
    assert mx.fees_share_of_gross_pnl(108.9, 100.0, 2.0, 1.0) == pytest.approx(2 / 11.9)
    # Loss before costs: |90 - 100 + 3| = 7.
    assert mx.fees_share_of_gross_pnl(90.0, 100.0, 2.0, 1.0) == pytest.approx(2 / 7)
    assert mx.fees_share_of_gross_pnl(97.0, 100.0, 2.0, 1.0) == 0.0


def test_compute_metrics_on_the_worked_example() -> None:
    m = mx.compute_metrics(
        curve(exposure=[0.0, 0.5, 0.5, 1.0]),
        pd.DataFrame(),
        per_year=A,
        initial_cash=100.0,
        gross_buys=1_000.0,
        gross_sells=500.0,
        fees_paid=2.0,
        slippage_paid=1.0,
        clamped_shorts=3,
    )
    assert m["n_bars"] == 4
    assert (m["start"], m["end"]) == (IDX[0].isoformat(), IDX[-1].isoformat())
    assert (m["initial_equity"], m["final_equity"]) == (100.0, 108.9)
    assert m["total_return"] == pytest.approx(0.089, rel=1e-12)
    assert m["cagr"] == pytest.approx(CAGR, rel=1e-12)
    assert m["volatility"] == pytest.approx(SD * math.sqrt(A), rel=1e-12)
    assert m["sharpe"] == pytest.approx(5.5151307, rel=1e-7)
    assert m["sortino"] == pytest.approx(11.0302614, rel=1e-7)
    assert m["max_drawdown"] == pytest.approx(-0.1, abs=1e-12)
    assert m["max_drawdown_duration_bars"] == 2
    assert m["calmar"] == pytest.approx(CAGR / 0.1, rel=1e-12)
    assert (m["skew"], m["kurtosis"]) == (0.0, 3.0)  # only 3 returns
    assert m["turnover_annual"] == pytest.approx(750.0 / (sum(E) / 4) / (3 / 365), rel=1e-12)
    assert m["exposure"] == pytest.approx(0.5, abs=1e-12)
    assert (m["fees_paid"], m["slippage_paid"]) == (2.0, 1.0)
    assert m["fees_pct_of_gross_pnl"] == pytest.approx(2 / 11.9, rel=1e-12)
    assert m["clamped_shorts"] == 3
    assert (m["n_trades"], m["n_round_trips"], m["hit_rate"]) == (0, 0, 0.0)
    assert (m["avg_win"], m["avg_loss"], m["profit_factor"], m["avg_bars_held"]) == (0, 0, 0, 0)
    assert m["by_regime"] == {}
    json.dumps(m, allow_nan=False)


@pytest.mark.parametrize(
    "frame",
    [
        pd.DataFrame({"equity": pd.Series([], dtype=float)}),
        pd.DataFrame(),
        curve([100.0]),
        curve([100.0] * 5),
        curve([100.0, 0.0, 50.0]),
    ],
    ids=["empty", "no-equity-column", "one-bar", "flat", "through-zero"],
)
def test_degenerate_curves_give_finite_json_ready_metrics(frame: pd.DataFrame) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        m = mx.compute_metrics(frame, pd.DataFrame(), per_year=A, initial_cash=100.0)
    json.dumps(m, allow_nan=False)
    assert all(math.isfinite(v) for v in m.values() if isinstance(v, float))


def test_empty_curve_reports_the_initial_cash() -> None:
    m = mx.compute_metrics(pd.DataFrame(), pd.DataFrame(), per_year=A, initial_cash=100.0)
    assert (m["n_bars"], m["start"], m["end"]) == (0, None, None)
    assert (m["final_equity"], m["total_return"], m["exposure"]) == (100.0, 0.0, 0.0)


def test_zero_initial_cash_has_no_total_return() -> None:
    m = mx.compute_metrics(curve([0.0, 0.0]), pd.DataFrame(), per_year=A, initial_cash=0.0)
    assert m["total_return"] == 0.0


def test_exposure_is_the_mean_of_the_exposure_column_ignoring_gaps() -> None:
    m = mx.compute_metrics(
        curve([100.0, 100.0, 100.0], [0.2, np.nan, 0.4]),
        pd.DataFrame(),
        per_year=A,
        initial_cash=100.0,
    )
    assert m["exposure"] == pytest.approx(0.3, abs=1e-12)


def test_compute_metrics_uses_the_round_trips_it_is_given() -> None:
    trips = pd.DataFrame({"pnl": [5.0, -1.0, 3.0], "bars_held": [2, 4, -1]})
    m = mx.compute_metrics(
        curve(),
        pd.DataFrame({"qty": [1.0] * 6}),
        per_year=A,
        initial_cash=100.0,
        round_trips=trips,
    )
    assert (m["n_trades"], m["n_round_trips"]) == (6, 3)
    assert m["hit_rate"] == pytest.approx(2 / 3)
    assert m["profit_factor"] == pytest.approx(8.0)
    assert m["avg_bars_held"] == 3.0  # -1 (off the calendar) is left out


def test_performance_by_regime_by_hand() -> None:
    returns = pd.Series([0.1, -0.1, 0.1, 0.05], index=IDX)
    regimes = pd.DataFrame(
        {"trend_regime_200": [1.0, 1.0, 0.0, 1.0], "vol_regime_20_250": [0.5, 0.5, np.nan, 2.0]},
        index=IDX,
    )
    by = mx.performance_by_regime(returns, regimes, A)
    # trend=1: [0.1, -0.1, 0.05]; trend=0 has one bar (left out); vol=0.5: [0.1, -0.1];
    # vol=2 has one bar and NaN carries no label.
    assert list(by) == ["trend_regime_200=1", "vol_regime_20_250=0.5"]
    up = by["trend_regime_200=1"]
    assert up["total_return"] == pytest.approx(1.1 * 0.9 * 1.05 - 1, rel=1e-12)
    assert up["sharpe"] == pytest.approx(mx.sharpe([0.1, -0.1, 0.05], A), rel=1e-12)
    assert up["n_bars"] == 3.0
    half = by["vol_regime_20_250=0.5"]
    assert half["total_return"] == pytest.approx(1.1 * 0.9 - 1, rel=1e-12)
    assert half["sharpe"] == pytest.approx(0.0, abs=1e-12)  # mean of [0.1, -0.1] is 0


def test_performance_by_regime_aligns_on_the_returns_index() -> None:
    returns = pd.Series([0.01, 0.02, 0.03], index=IDX[1:])
    regimes = pd.DataFrame({"r": ["high", "high", "high", "low"]}, index=IDX)
    assert list(mx.performance_by_regime(returns, regimes, A)) == ["r=high"]
    assert mx.performance_by_regime(returns, regimes, A)["r=high"]["n_bars"] == 2.0


def test_performance_by_regime_without_inputs_is_empty() -> None:
    returns = pd.Series(R, index=IDX[1:])
    assert mx.performance_by_regime(returns, None, A) == {}
    assert mx.performance_by_regime(returns, pd.DataFrame(), A) == {}
    empty = pd.Series([], dtype=float, index=pd.DatetimeIndex([], tz="UTC"))
    assert mx.performance_by_regime(empty, pd.DataFrame({"r": [1.0]}, index=IDX[:1]), A) == {}


def test_regime_labels_are_written_without_spurious_decimals() -> None:
    label = mx._regime_label
    assert (label(1.0), label(np.float64(0.0)), label(np.int64(2)), label(3)) == (
        "1",
        "0",
        "2",
        "3",
    )
    assert (label(0.5), label("high")) == ("0.5", "high")


def test_monthly_returns_table_by_hand() -> None:
    days = pd.date_range("2024-01-01", "2024-03-31", freq="1D", tz="UTC")
    values = np.where(days.month == 1, 100.0, np.where(days.month == 2, 110.0, 99.0))
    table = mx.monthly_returns(pd.Series(values, index=days))
    assert list(table.index) == [2024]
    assert list(table.columns) == [2, 3]
    assert table.loc[2024, 2] == pytest.approx(0.1, rel=1e-12)
    assert table.loc[2024, 3] == pytest.approx(-0.1, rel=1e-12)


def test_monthly_returns_need_two_months() -> None:
    days = pd.date_range("2024-01-01", periods=20, freq="1D", tz="UTC")
    assert mx.monthly_returns(pd.Series(100.0, index=days)).empty
    assert mx.monthly_returns(pd.Series([], dtype=float, index=days[:0])).empty
