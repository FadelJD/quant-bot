"""Indicator families. Every function is causal: row ``t`` uses rows ``<= t`` only.

Column naming matches the canonical feature name, e.g. ``sma_20`` adds a column ``sma_20``.
Families with several outputs add suffixed columns (``macd_12_26_9`` adds ``macd_12_26_9``,
``macd_12_26_9_signal`` and ``macd_12_26_9_hist``); :func:`kestrel.features.registry.outputs_of`
lists them.

Each family's docstring gives its formula and a worked example on :func:`worked_frame`, a fixed
10-row frame. The numbers were computed by hand from the formula (an independent pure-Python
reference in ``scripts/checks/02b.py``), not by this module; the check asserts that this module,
the reference and the docstring agree to 1e-6.

Conventions used in the formulas: ``c`` close, ``h`` high, ``l`` low, ``v`` volume, ``t`` the row,
``r_t = ln(c_t / c_{t-1})`` the one-bar log return, ``P`` bars per year (``per_year``, passed by
the builder from ``RunConfig.annualisation``: 365 for daily crypto, 252 for daily equities).
"""

from __future__ import annotations

from collections.abc import Callable

import numpy as np
import pandas as pd

from kestrel.features.registry import Params, feature_name, register

_EPS = 1e-12


def worked_frame() -> pd.DataFrame:
    """The fixed 10-row OHLCV frame (daily, UTC) used by every worked example."""
    index = pd.date_range("2024-01-01", periods=10, freq="D", tz="UTC", name="ts")
    return pd.DataFrame(
        {
            "open": [9.9, 10.0, 10.5, 10.2, 10.8, 11.4, 11.1, 10.6, 10.9, 11.6],
            "high": [10.3, 10.8, 10.6, 11.0, 11.6, 11.5, 11.2, 11.1, 11.8, 11.7],
            "low": [9.8, 10.0, 9.9, 10.1, 10.7, 10.8, 10.4, 10.5, 10.8, 11.0],
            "close": [10.0, 10.5, 10.2, 10.8, 11.4, 11.1, 10.6, 10.9, 11.6, 11.3],
            "volume": [
                1000.0,
                1200.0,
                900.0,
                1500.0,
                1100.0,
                1300.0,
                950.0,
                1400.0,
                1600.0,
                1050.0,
            ],
        },
        index=index,
    )


def _log_return(close: pd.Series) -> pd.Series:
    """One-bar log return ``ln(c_t / c_{t-1})`` on the same index (NaN on the first row)."""
    ratio = close / close.shift(1)
    return pd.Series(np.log(ratio.to_numpy(dtype=float)), index=ratio.index, name=ratio.name)


def _wilder(x: pd.Series, n: int) -> pd.Series:
    """Wilder smoothing: seed with the mean of the first ``n`` valid values, then recurse.

    ``s = mean(x_{i0..i0+n-1})`` at row ``i0 + n - 1`` (``i0`` the first valid row), then
    ``s_t = s_{t-1} + (x_t - s_{t-1}) / n``, i.e. an exponential average with ``alpha = 1 / n``.
    """
    seed = x.rolling(n, min_periods=n).mean()
    seeded = seed.to_numpy(dtype=float)
    valid = np.flatnonzero(~np.isnan(seeded))
    if len(valid) == 0:
        return pd.Series(np.nan, index=x.index, dtype=float)
    first = int(valid[0])
    y = x.to_numpy(dtype=float, copy=True)
    y[:first] = np.nan
    y[first] = seeded[first]
    return pd.Series(y, index=x.index).ewm(alpha=1.0 / n, adjust=False).mean()


def _window_at_least(k: int, label: str) -> Callable[[Params], str | None]:
    def check(p: Params) -> str | None:
        return f"{label} must be at least {k}, got {int(p[0])}" if p[0] < k else None

    return check


def _vol_check(p: Params) -> str | None:
    return f"n must be at least 2 for a sample std, got {int(p[0])}" if p[0] < 2 else None


def _macd_check(p: Params) -> str | None:
    return f"fast ({int(p[0])}) must be less than slow ({int(p[1])})" if p[0] >= p[1] else None


def _vol_regime_check(p: Params) -> str | None:
    if p[0] < 2:
        return f"n must be at least 2 for a sample std, got {int(p[0])}"
    if p[1] < 3:
        return f"m must be at least 3 for terciles, got {int(p[1])}"
    return None


# --------------------------------------------------------------------------- returns


@register(
    "ret",
    n_params=1,
    param_names=("n",),
    example=(20,),
    lookback=lambda p: int(p[0]) + 1,
    description="Simple return over n bars",
)
def ret(df: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
    """Simple return over ``n`` bars.

    Formula: ``ret_n_t = c_t / c_{t-n} - 1``; NaN for ``t < n``. Lookback ``n + 1``.

    Worked example: ``ret_2`` on :func:`worked_frame`::

        row         close         ret_2
          0     10.000000           nan
          1     10.500000           nan
          2     10.200000      0.020000
          3     10.800000      0.028571
          4     11.400000      0.117647
          5     11.100000      0.027778
          6     10.600000     -0.070175
          7     10.900000     -0.018018
          8     11.600000      0.094340
          9     11.300000      0.036697
    """
    n = int(p[0])
    df[feature_name("ret", p)] = df["close"] / df["close"].shift(n) - 1.0
    return df


@register(
    "ret_log",
    n_params=1,
    param_names=("n",),
    example=(20,),
    lookback=lambda p: int(p[0]) + 1,
    description="Log return over n bars",
)
def ret_log(df: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
    """Log return over ``n`` bars.

    Formula: ``ret_log_n_t = ln(c_t / c_{t-n})``; NaN for ``t < n``. Lookback ``n + 1``.

    Worked example: ``ret_log_2`` on :func:`worked_frame`::

        row         close     ret_log_2
          0     10.000000           nan
          1     10.500000           nan
          2     10.200000      0.019803
          3     10.800000      0.028171
          4     11.400000      0.111226
          5     11.100000      0.027399
          6     10.600000     -0.072759
          7     10.900000     -0.018182
          8     11.600000      0.090151
          9     11.300000      0.036040
    """
    n = int(p[0])
    ratio = df["close"] / df["close"].shift(n)
    df[feature_name("ret_log", p)] = np.log(ratio.to_numpy(dtype=float))
    return df


@register(
    "vol",
    n_params=1,
    param_names=("n",),
    example=(20,),
    lookback=lambda p: int(p[0]) + 1,
    check=_vol_check,
    description="Rolling volatility of 1-bar log returns, annualised by bars per year",
)
def vol(df: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
    """Rolling annualised volatility of one-bar log returns.

    Formula: ``vol_n_t = stdev(r_{t-n+1}, ..., r_t) * sqrt(P)`` with the sample standard deviation
    (``ddof=1``) and ``P = per_year`` from the builder (never a hard-coded 365); NaN for
    ``t < n``. Lookback ``n + 1``; ``n >= 2``.

    Worked example: ``vol_3`` on :func:`worked_frame`, per_year=365::

        row         close         vol_3
          0     10.000000           nan
          1     10.500000           nan
          2     10.200000           nan
          3     10.800000      0.907588
          4     11.400000      0.933631
          5     11.100000      0.908062
          6     10.600000      1.014759
          7     10.900000      0.732989
          8     11.600000      1.057724
          9     11.300000      0.851879
    """
    n = int(p[0])
    r = _log_return(df["close"])
    df[feature_name("vol", p)] = r.rolling(n, min_periods=n).std(ddof=1) * np.sqrt(per_year)
    return df


# --------------------------------------------------------------------------- trend


@register(
    "sma",
    n_params=1,
    param_names=("n",),
    example=(20,),
    lookback=lambda p: int(p[0]),
    description="Simple moving average of close",
)
def sma(df: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
    """Simple moving average of the close.

    Formula: ``sma_n_t = (c_{t-n+1} + ... + c_t) / n``; NaN for ``t < n - 1``. Lookback ``n``.

    Worked example: ``sma_3`` on :func:`worked_frame`::

        row         close         sma_3
          0     10.000000           nan
          1     10.500000           nan
          2     10.200000     10.233333
          3     10.800000     10.500000
          4     11.400000     10.800000
          5     11.100000     11.100000
          6     10.600000     11.033333
          7     10.900000     10.866667
          8     11.600000     11.033333
          9     11.300000     11.266667
    """
    n = int(p[0])
    df[feature_name("sma", p)] = df["close"].rolling(n, min_periods=n).mean()
    return df


@register(
    "ema",
    n_params=1,
    param_names=("n",),
    example=(20,),
    lookback=lambda p: int(p[0]) * 3,
    recursive=True,
    description="Exponential moving average of close (span n, adjust=False)",
)
def ema(df: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
    """Exponential moving average of the close with span ``n`` (``adjust=False``).

    Formula: ``alpha = 2 / (n + 1)``; ``e_0 = c_0``; ``e_t = alpha * c_t + (1 - alpha) * e_{t-1}``;
    reported from ``t = n - 1`` (NaN before). Lookback ``3n``: ``n`` rows to the first value plus a
    ``2n``-bar settling allowance, after which the seed's weight ``(1 - alpha)^{2n}`` is below 2%.

    Worked example: ``ema_3`` on :func:`worked_frame`::

        row         close         ema_3
          0     10.000000           nan
          1     10.500000           nan
          2     10.200000     10.225000
          3     10.800000     10.512500
          4     11.400000     10.956250
          5     11.100000     11.028125
          6     10.600000     10.814062
          7     10.900000     10.857031
          8     11.600000     11.228516
          9     11.300000     11.264258
    """
    n = int(p[0])
    df[feature_name("ema", p)] = df["close"].ewm(span=n, adjust=False, min_periods=n).mean()
    return df


@register(
    "macd",
    n_params=3,
    param_names=("fast", "slow", "signal"),
    defaults=(12, 26, 9),
    lookback=lambda p: 3 * int(p[1]) + 3 * int(p[2]),
    outputs=lambda p: (
        feature_name("macd", p),
        feature_name("macd", p) + "_signal",
        feature_name("macd", p) + "_hist",
    ),
    recursive=True,
    check=_macd_check,
    description="MACD line, signal and histogram",
)
def macd(df: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
    """MACD line, signal line and histogram.

    Formula: ``line_t = ema_fast_t - ema_slow_t`` (each as :func:`ema`, so the line starts at
    ``t = slow - 1``); ``signal_t`` = EMA with span ``signal`` of the line, seeded with its first
    value and reported from ``t = slow + signal - 2``; ``hist_t = line_t - signal_t``. Lookback
    ``3 * slow + 3 * signal`` (first values plus settling); ``fast < slow``.

    Worked example: ``macd_2_4_2`` on :func:`worked_frame`::

        row         close    macd_2_4_2  macd_2_4_2_signal  macd_2_4_2_hist
          0     10.000000           nan                nan              nan
          1     10.500000           nan                nan              nan
          2     10.200000           nan                nan              nan
          3     10.800000      0.174815                nan              nan
          4     11.400000      0.314272           0.267786         0.046486
          5     11.100000      0.178357           0.208167        -0.029810
          6     10.600000     -0.029721           0.049575        -0.079296
          7     10.900000      0.016589           0.027584        -0.010995
          8     11.600000      0.208094           0.147924         0.060170
          9     11.300000      0.110903           0.123243        -0.012340
    """
    fast, slow, sig = (int(x) for x in p)
    base = feature_name("macd", p)
    ema_fast = df["close"].ewm(span=fast, adjust=False, min_periods=fast).mean()
    ema_slow = df["close"].ewm(span=slow, adjust=False, min_periods=slow).mean()
    line = ema_fast - ema_slow
    signal = line.ewm(span=sig, adjust=False, min_periods=sig).mean()
    df[base] = line
    df[f"{base}_signal"] = signal
    df[f"{base}_hist"] = line - signal
    return df


@register(
    "adx",
    n_params=1,
    param_names=("n",),
    defaults=(14,),
    lookback=lambda p: int(p[0]) * 5,
    inputs=("high", "low", "close"),
    recursive=True,
    description="Average directional index (Wilder)",
)
def adx(df: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
    """Wilder's average directional index.

    Formula, for ``t >= 1``: ``up_t = h_t - h_{t-1}``, ``down_t = l_{t-1} - l_t``;
    ``+DM_t = up_t`` if ``up_t > down_t`` and ``up_t > 0`` else 0; ``-DM_t = down_t`` if
    ``down_t > up_t`` and ``down_t > 0`` else 0;
    ``TR_t = max(h_t - l_t, |h_t - c_{t-1}|, |l_t - c_{t-1}|)``. ``W`` is Wilder smoothing (seed
    with the mean of the first ``n`` values, then ``s_t = s_{t-1} + (x_t - s_{t-1}) / n``).
    ``+DI = 100 * W(+DM) / W(TR)``, ``-DI = 100 * W(-DM) / W(TR)`` (0 when ``W(TR) = 0``);
    ``DX = 100 * |+DI - -DI| / (+DI + -DI)`` (0 when both are 0); ``ADX = W(DX)``, first reported at
    ``t = 2n - 1``. Lookback ``5n``: ``2n`` rows to the first value plus a ``3n``-bar settling
    allowance (seed weight ``(1 - 1/n)^{3n}`` below 5%).

    Worked example: ``adx_3`` on :func:`worked_frame`::

        row          high           low         close         adx_3
          0     10.300000      9.800000     10.000000           nan
          1     10.800000     10.000000     10.500000           nan
          2     10.600000      9.900000     10.200000           nan
          3     11.000000     10.100000     10.800000           nan
          4     11.600000     10.700000     11.400000           nan
          5     11.500000     10.800000     11.100000     86.315789
          6     11.200000     10.400000     10.600000     61.133603
          7     11.100000     10.500000     10.900000     44.345479
          8     11.800000     10.800000     11.600000     51.611567
          9     11.700000     11.000000     11.300000     56.455626
    """
    n = int(p[0])
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    up = high.diff()
    down = -low.diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=df.index).where(up.notna())
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=df.index).where(
        down.notna()
    )
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(
        axis=1, skipna=False
    )
    atr = _wilder(tr, n)
    safe_atr = atr.where(atr > 0)
    plus_di = (100 * _wilder(plus_dm, n) / safe_atr).where(atr > 0, 0.0).where(atr.notna())
    minus_di = (100 * _wilder(minus_dm, n) / safe_atr).where(atr > 0, 0.0).where(atr.notna())
    total = plus_di + minus_di
    dx = (100 * (plus_di - minus_di).abs() / total.where(total > 0)).where(total > 0, 0.0)
    dx = dx.where(atr.notna())
    df[feature_name("adx", p)] = _wilder(dx, n)
    return df


# --------------------------------------------------------------------------- mean reversion


@register(
    "boll",
    n_params=2,
    param_names=("n", "k"),
    defaults=(20, 2),
    float_params=(1,),
    lookback=lambda p: int(p[0]),
    outputs=lambda p: (
        feature_name("boll", p) + "_mid",
        feature_name("boll", p) + "_upper",
        feature_name("boll", p) + "_lower",
    ),
    check=_window_at_least(2, "n"),
    description="Bollinger bands: mid, upper, lower (population std)",
)
def boll(df: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
    """Bollinger bands around an SMA with ``k`` population standard deviations.

    Formula: ``mid_t = sma_n_t``; ``sd_t = pstdev(c_{t-n+1}, ..., c_t)`` (``ddof=0``);
    ``upper_t = mid_t + k * sd_t``; ``lower_t = mid_t - k * sd_t``; NaN for ``t < n - 1``.
    Lookback ``n``; ``k > 0`` may be fractional (``boll_20_2.5``).

    Worked example: ``boll_3_2`` on :func:`worked_frame`::

        row         close  boll_3_2_mid  boll_3_2_upper  boll_3_2_lower
          0     10.000000           nan             nan             nan
          1     10.500000           nan             nan             nan
          2     10.200000     10.233333       10.644294        9.822372
          3     10.800000     10.500000       10.989898       10.010102
          4     11.400000     10.800000       11.779796        9.820204
          5     11.100000     11.100000       11.589898       10.610102
          6     10.600000     11.033333       11.693300       10.373367
          7     10.900000     10.866667       11.277628       10.455706
          8     11.600000     11.033333       11.871320       10.195346
          9     11.300000     11.266667       11.840155       10.693178
    """
    n, k = int(p[0]), float(p[1])
    base = feature_name("boll", p)
    mid = df["close"].rolling(n, min_periods=n).mean()
    sd = df["close"].rolling(n, min_periods=n).std(ddof=0)
    df[f"{base}_mid"] = mid
    df[f"{base}_upper"] = mid + k * sd
    df[f"{base}_lower"] = mid - k * sd
    return df


@register(
    "zscore",
    n_params=1,
    param_names=("n",),
    example=(20,),
    lookback=lambda p: int(p[0]),
    check=_window_at_least(2, "n"),
    description="Z-score of close against its rolling mean (population std)",
)
def zscore(df: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
    """Z-score of the close against its rolling mean.

    Formula: ``zscore_n_t = (c_t - sma_n_t) / pstdev(c_{t-n+1}, ..., c_t)``; NaN for
    ``t < n - 1`` and where the standard deviation is 0. Lookback ``n``.

    Worked example: ``zscore_3`` on :func:`worked_frame`::

        row         close      zscore_3
          0     10.000000           nan
          1     10.500000           nan
          2     10.200000     -0.162221
          3     10.800000      1.224745
          4     11.400000      1.224745
          5     11.100000      0.000000
          6     10.600000     -1.313198
          7     10.900000      0.162221
          8     11.600000      1.352447
          9     11.300000      0.116248
    """
    n = int(p[0])
    mean = df["close"].rolling(n, min_periods=n).mean()
    sd = df["close"].rolling(n, min_periods=n).std(ddof=0)
    df[feature_name("zscore", p)] = (df["close"] - mean) / sd.where(sd > _EPS)
    return df


@register(
    "rsi",
    n_params=1,
    param_names=("n",),
    defaults=(14,),
    lookback=lambda p: 4 * int(p[0]) + 1,
    recursive=True,
    description="Relative strength index (Wilder)",
)
def rsi(df: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
    """Wilder's relative strength index.

    Formula, for ``t >= 1``: ``d_t = c_t - c_{t-1}``, ``gain_t = max(d_t, 0)``,
    ``loss_t = max(-d_t, 0)``; ``G = W(gain)``, ``L = W(loss)`` with Wilder smoothing ``W`` (seed
    with the mean of the first ``n`` values at ``t = n``, then ``s_t = s_{t-1} + (x_t - s_{t-1}) /
    n``); ``RSI = 100 - 100 / (1 + G / L)``; 100 when ``L = 0 < G``; 50 when both are 0. First
    reported at ``t = n``. Lookback ``4n + 1``: ``n + 1`` rows to the first value plus a
    ``3n``-bar settling allowance (seed weight ``(1 - 1/n)^{3n}`` below 5%).

    Worked example: ``rsi_3`` on :func:`worked_frame`::

        row         close         rsi_3
          0     10.000000           nan
          1     10.500000           nan
          2     10.200000           nan
          3     10.800000     78.571429
          4     11.400000     86.956522
          5     11.100000     67.226891
          6     10.600000     42.895442
          7     10.900000     56.926188
          8     11.600000     76.841533
          9     11.300000     59.235202
    """
    n = int(p[0])
    close = df["close"].to_numpy(dtype=float)
    delta = np.empty(len(close))
    delta[:1] = np.nan
    delta[1:] = close[1:] - close[:-1]
    with np.errstate(invalid="ignore"):
        gain = np.where(np.isnan(delta), np.nan, np.maximum(delta, 0.0))
        loss = np.where(np.isnan(delta), np.nan, np.maximum(-delta, 0.0))
    g = _wilder(pd.Series(gain, index=df.index), n).to_numpy()
    lo = _wilder(pd.Series(loss, index=df.index), n).to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        out = np.where(lo > 0, 100.0 - 100.0 / (1.0 + g / lo), np.where(g > 0, 100.0, 50.0))
    out[np.isnan(g) | np.isnan(lo)] = np.nan
    df[feature_name("rsi", p)] = out
    return df


# --------------------------------------------------------------------------- volume


@register(
    "volz",
    n_params=1,
    inputs=("volume",),
    param_names=("n",),
    example=(20,),
    lookback=lambda p: int(p[0]),
    check=_window_at_least(2, "n"),
    description="Z-score of volume against its rolling mean (population std)",
)
def volz(df: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
    """Volume z-score.

    Formula: ``volz_n_t = (v_t - mean(v_{t-n+1..t})) / pstdev(v_{t-n+1..t})``; NaN for
    ``t < n - 1`` and where the standard deviation is 0. Lookback ``n``.

    Worked example: ``volz_3`` on :func:`worked_frame`::

        row        volume        volz_3
          0   1000.000000           nan
          1   1200.000000           nan
          2    900.000000     -1.069045
          3   1500.000000      1.224745
          4   1100.000000     -0.267261
          5   1300.000000      0.000000
          6    950.000000     -1.162476
          7   1400.000000      0.950255
          8   1600.000000      1.042337
          9   1050.000000     -1.319824
    """
    n = int(p[0])
    mean = df["volume"].rolling(n, min_periods=n).mean()
    sd = df["volume"].rolling(n, min_periods=n).std(ddof=0)
    df[feature_name("volz", p)] = (df["volume"] - mean) / sd.where(sd > _EPS)
    return df


@register(
    "dollar_volume",
    n_params=0,
    inputs=("close", "volume"),
    lookback=lambda p: 1,
    description="Bar notional traded: close * volume",
)
def dollar_volume(df: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
    """Bar notional traded.

    Formula: ``dollar_volume_t = c_t * v_t``. Lookback 1.

    Worked example: ``dollar_volume`` on :func:`worked_frame`::

        row         close        volume  dollar_volume
          0     10.000000   1000.000000   10000.000000
          1     10.500000   1200.000000   12600.000000
          2     10.200000    900.000000    9180.000000
          3     10.800000   1500.000000   16200.000000
          4     11.400000   1100.000000   12540.000000
          5     11.100000   1300.000000   14430.000000
          6     10.600000    950.000000   10070.000000
          7     10.900000   1400.000000   15260.000000
          8     11.600000   1600.000000   18560.000000
          9     11.300000   1050.000000   11865.000000
    """
    df["dollar_volume"] = df["close"] * df["volume"]
    return df


# --------------------------------------------------------------------------- regimes


@register(
    "vol_regime",
    n_params=2,
    param_names=("n", "m"),
    defaults=(20, 250),
    lookback=lambda p: int(p[0]) + int(p[1]),
    check=_vol_regime_check,
    description="Volatility tercile (0 low, 1 mid, 2 high) of vol_n within its trailing m bars",
)
def vol_regime(df: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
    """Tercile of the current ``vol_n`` within its own trailing ``m``-bar distribution.

    Formula: ``x_t = vol_n_t`` (as :func:`vol`); ``q_t`` = percentile rank of ``x_t`` among
    ``x_{t-m+1}, ..., x_t`` (``(#below + (#equal + 1) / 2) / m``, ties averaged, so ``q`` is in
    ``(0, 1]``); regime ``0`` if ``q_t <= 1/3``, ``1`` if ``q_t <= 2/3``, else ``2``. Needs the full
    ``m`` values: NaN for ``t < n + m - 1``. Lookback ``n + m``.

    Worked example: ``vol_regime_2_4`` on :func:`worked_frame`, per_year=365::

        row         close         vol_2  vol_regime_2_4
          0     10.000000           nan             nan
          1     10.500000           nan             nan
          2     10.200000      1.050719             nan
          3     10.800000      1.163768             nan
          4     11.400000      0.041760             nan
          5     11.100000      1.090676        2.000000
          6     10.600000      0.262388        1.000000
          7     10.900000      0.999684        2.000000
          8     11.600000      0.463820        1.000000
          9     11.300000      1.194822        2.000000
    """
    n, m = int(p[0]), int(p[1])
    r = _log_return(df["close"])
    v = r.rolling(n, min_periods=n).std(ddof=1) * np.sqrt(per_year)
    rank = v.rolling(m, min_periods=m).rank(pct=True)
    tercile = pd.Series(
        np.select([rank <= 1 / 3 + _EPS, rank <= 2 / 3 + _EPS], [0.0, 1.0], default=2.0),
        index=df.index,
    )
    df[feature_name("vol_regime", p)] = tercile.where(rank.notna())
    return df


@register(
    "trend_regime",
    n_params=1,
    param_names=("n",),
    defaults=(200,),
    lookback=lambda p: int(p[0]),
    description="1 when close is above its n-bar SMA, else 0",
)
def trend_regime(df: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
    """Price above (1) or at/below (0) its long simple moving average.

    Formula: ``trend_regime_n_t = 1`` if ``c_t > sma_n_t`` else ``0``; NaN for ``t < n - 1``.
    Lookback ``n``.

    Worked example: ``trend_regime_3`` on :func:`worked_frame`::

        row         close         sma_3  trend_regime_3
          0     10.000000           nan             nan
          1     10.500000           nan             nan
          2     10.200000     10.233333        0.000000
          3     10.800000     10.500000        1.000000
          4     11.400000     10.800000        1.000000
          5     11.100000     11.100000        0.000000
          6     10.600000     11.033333        0.000000
          7     10.900000     10.866667        1.000000
          8     11.600000     11.033333        1.000000
          9     11.300000     11.266667        1.000000
    """
    n = int(p[0])
    s = df["close"].rolling(n, min_periods=n).mean()
    df[feature_name("trend_regime", p)] = (df["close"] > s).astype(float).where(s.notna())
    return df
