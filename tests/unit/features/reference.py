"""Pure-Python reference formulas for the feature families, written from ``docs/SPEC.md`` section 7
and the formulas in each family's docstring. No pandas, no numpy: the tests compare
``kestrel.features`` against these, so an error in the vectorised code cannot hide in both.

``NAN`` marks a row with no value yet (inside the lookback).
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable, Sequence

NAN = float("nan")


def ret(c: Sequence[float], n: int) -> list[float]:
    """``c_t / c_{t-n} - 1``."""
    return [NAN if t < n else c[t] / c[t - n] - 1.0 for t in range(len(c))]


def ret_log(c: Sequence[float], n: int) -> list[float]:
    """``ln(c_t / c_{t-n})``."""
    return [NAN if t < n else math.log(c[t] / c[t - n]) for t in range(len(c))]


def log_returns(c: Sequence[float]) -> list[float]:
    """One-bar log returns, NaN on the first row."""
    return [NAN] + [math.log(c[t] / c[t - 1]) for t in range(1, len(c))]


def vol(c: Sequence[float], n: int, per_year: float) -> list[float]:
    """Sample standard deviation of the last ``n`` one-bar log returns, times ``sqrt(per_year)``."""
    r = log_returns(c)
    return [
        NAN if t < n else statistics.stdev(r[t - n + 1 : t + 1]) * math.sqrt(per_year)
        for t in range(len(c))
    ]


def sma(x: Sequence[float], n: int) -> list[float]:
    """Mean of the last ``n`` values."""
    return [NAN if t < n - 1 else math.fsum(x[t - n + 1 : t + 1]) / n for t in range(len(x))]


def ema(x: Sequence[float], n: int) -> list[float]:
    """Span-``n`` EMA seeded with the first valid value, reported from ``n - 1`` valid rows on."""
    alpha = 2.0 / (n + 1)
    out: list[float] = []
    prev: float | None = None
    seen = 0
    for v in x:
        if v != v:  # leading NaN (the MACD line before the slow EMA exists)
            out.append(NAN)
            continue
        prev = v if prev is None else alpha * v + (1.0 - alpha) * prev
        seen += 1
        out.append(prev if seen >= n else NAN)
    return out


def macd(c: Sequence[float], fast: int, slow: int, signal: int) -> tuple[list[float], ...]:
    """MACD line, signal line and histogram."""
    line = [a - b for a, b in zip(ema(c, fast), ema(c, slow), strict=True)]
    sig = ema(line, signal)
    return line, sig, [a - b for a, b in zip(line, sig, strict=True)]


def wilder(x: Sequence[float], n: int) -> list[float]:
    """Seed with the mean of the first ``n`` valid values, then ``s += (x - s) / n``."""
    out = [NAN] * len(x)
    valid = [i for i, v in enumerate(x) if v == v]
    if len(valid) < n:
        return out
    first = valid[0]
    s = math.fsum(x[first : first + n]) / n
    out[first + n - 1] = s
    for t in range(first + n, len(x)):
        s += (x[t] - s) / n
        out[t] = s
    return out


def adx(h: Sequence[float], lo: Sequence[float], c: Sequence[float], n: int) -> list[float]:
    """Wilder's ADX: +DM, -DM and true range smoothed, DX, then ADX = Wilder(DX)."""
    tr, plus, minus = [NAN], [NAN], [NAN]
    for t in range(1, len(c)):
        up, down = h[t] - h[t - 1], lo[t - 1] - lo[t]
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
        tr.append(max(h[t] - lo[t], abs(h[t] - c[t - 1]), abs(lo[t] - c[t - 1])))
    dx: list[float] = []
    for a, p, m in zip(wilder(tr, n), wilder(plus, n), wilder(minus, n), strict=True):
        if a != a:
            dx.append(NAN)
            continue
        pdi = 100.0 * p / a if a > 0 else 0.0
        mdi = 100.0 * m / a if a > 0 else 0.0
        dx.append(100.0 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi > 0 else 0.0)
    return wilder(dx, n)


def rsi(c: Sequence[float], n: int) -> list[float]:
    """Wilder's RSI; 100 when there are gains and no losses, 50 when neither."""
    gain = [NAN] + [max(c[t] - c[t - 1], 0.0) for t in range(1, len(c))]
    loss = [NAN] + [max(c[t - 1] - c[t], 0.0) for t in range(1, len(c))]
    out: list[float] = []
    for g, lo in zip(wilder(gain, n), wilder(loss, n), strict=True):
        if g != g:
            out.append(NAN)
        elif lo > 0:
            out.append(100.0 - 100.0 / (1.0 + g / lo))
        else:
            out.append(100.0 if g > 0 else 50.0)
    return out


def boll(c: Sequence[float], n: int, k: float) -> tuple[list[float], ...]:
    """Mid (SMA), upper and lower bands at ``k`` population standard deviations."""
    mid, upper, lower = [], [], []
    for t in range(len(c)):
        if t < n - 1:
            mid.append(NAN)
            upper.append(NAN)
            lower.append(NAN)
            continue
        window = c[t - n + 1 : t + 1]
        m, sd = math.fsum(window) / n, statistics.pstdev(window)
        mid.append(m)
        upper.append(m + k * sd)
        lower.append(m - k * sd)
    return mid, upper, lower


def zscore(x: Sequence[float], n: int) -> list[float]:
    """``(x_t - mean) / pstdev`` over the last ``n`` values; NaN when the deviation is 0."""
    out: list[float] = []
    for t in range(len(x)):
        if t < n - 1:
            out.append(NAN)
            continue
        window = x[t - n + 1 : t + 1]
        sd = statistics.pstdev(window)
        out.append((x[t] - math.fsum(window) / n) / sd if sd > 0 else NAN)
    return out


def pct_rank(window: Sequence[float], x: float) -> float:
    """``(#below + (#equal + 1) / 2) / len(window)``: ties averaged, in ``(0, 1]``."""
    below = sum(1 for v in window if v < x)
    equal = sum(1 for v in window if v == x)
    return (below + (equal + 1) / 2) / len(window)


def vol_regime(c: Sequence[float], n: int, m: int, per_year: float) -> list[float]:
    """Tercile (0, 1, 2) of ``vol_n`` within its trailing ``m`` values."""
    v = vol(c, n, per_year)
    out: list[float] = []
    for t in range(len(c)):
        if t < n + m - 1:
            out.append(NAN)
            continue
        q = pct_rank(v[t - m + 1 : t + 1], v[t])
        out.append(0.0 if q <= 1 / 3 + 1e-12 else 1.0 if q <= 2 / 3 + 1e-12 else 2.0)
    return out


def trend_regime(c: Sequence[float], n: int) -> list[float]:
    """1 when the close is above its ``n``-bar SMA, 0 at or below it."""
    return [NAN if s != s else float(x > s) for x, s in zip(c, sma(c, n), strict=True)]


def dollar_volume(c: Sequence[float], v: Sequence[float]) -> list[float]:
    """``c_t * v_t``."""
    return [a * b for a, b in zip(c, v, strict=True)]


def reference_columns(
    name: str, ohlcv: dict[str, list[float]], per_year: float
) -> dict[str, list[float]]:
    """Reference values of every output column of the feature ``name``.

    Args:
        name: A canonical feature name whose family is in this module.
        ohlcv: ``open``, ``high``, ``low``, ``close`` and ``volume`` as lists.
        per_year: Bars per year for the annualised families.
    """
    c, h, lo, v = ohlcv["close"], ohlcv["high"], ohlcv["low"], ohlcv["volume"]
    family, _, rest = _split(name)
    p = [float(x) for x in rest]
    table: dict[str, Callable[[], dict[str, list[float]]]] = {
        "ret": lambda: {name: ret(c, int(p[0]))},
        "ret_log": lambda: {name: ret_log(c, int(p[0]))},
        "vol": lambda: {name: vol(c, int(p[0]), per_year)},
        "sma": lambda: {name: sma(c, int(p[0]))},
        "ema": lambda: {name: ema(c, int(p[0]))},
        "macd": lambda: dict(
            zip(
                (name, f"{name}_signal", f"{name}_hist"),
                macd(c, int(p[0]), int(p[1]), int(p[2])),
                strict=True,
            )
        ),
        "adx": lambda: {name: adx(h, lo, c, int(p[0]))},
        "rsi": lambda: {name: rsi(c, int(p[0]))},
        "boll": lambda: dict(
            zip(
                (f"{name}_mid", f"{name}_upper", f"{name}_lower"),
                boll(c, int(p[0]), p[1]),
                strict=True,
            )
        ),
        "zscore": lambda: {name: zscore(c, int(p[0]))},
        "volz": lambda: {name: zscore(v, int(p[0]))},
        "dollar_volume": lambda: {name: dollar_volume(c, v)},
        "vol_regime": lambda: {name: vol_regime(c, int(p[0]), int(p[1]), per_year)},
        "trend_regime": lambda: {name: trend_regime(c, int(p[0]))},
    }
    return table[family]()


FAMILIES = (
    "ret_log",
    "ret",
    "vol_regime",
    "vol",
    "sma",
    "ema",
    "macd",
    "adx",
    "rsi",
    "boll",
    "zscore",
    "volz",
    "dollar_volume",
    "trend_regime",
)
"""The 14 families of spec section 7, longest prefix first (``ret_log`` before ``ret``)."""


def _split(name: str) -> tuple[str, str, list[str]]:
    for family in FAMILIES:
        if name == family:
            return family, "", []
        if name.startswith(family + "_") and name[len(family) + 1 : len(family) + 2].isdigit():
            return family, "_", name[len(family) + 1 :].split("_")
    raise KeyError(name)
