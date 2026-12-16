"""Performance metrics as pure functions over an equity curve, a trade log and round trips.

Notation: ``E_i`` is equity marked at bar ``i``'s close (``i = 0 .. n-1``), ``r_i = E_i / E_{i-1}
- 1`` the ``n - 1`` per-bar simple returns, ``C_0`` the initial cash and ``A`` the bars per year
(:func:`kestrel.config.annualisation_factor`: 365 crypto daily, 252 equities daily, 8 760 crypto
hourly, 1 638 equities hourly). Every function normalises its input to ``np.ndarray`` once and
guards every division; an undefined ratio is 0 unless stated otherwise.

- Total return ``= E_{n-1} / C_0 - 1``.
- CAGR ``= (E_{n-1} / E_0) ** (A / (n - 1)) - 1``; 0 when ``n < 2`` or either end is not positive.
- Volatility ``= std(r, ddof=1) * sqrt(A)``.
- Sharpe ``= mean(r) / std(r, ddof=1) * sqrt(A)`` with ``rf = 0``.
- Sortino ``= mean(r) / sqrt(mean(min(r, 0) ** 2)) * sqrt(A)`` (downside deviation over all bars,
  target 0).
- Drawdown ``d_i = E_i / max(E_0 .. E_i) - 1``; max drawdown ``= min(d)`` (``<= 0``); its duration
  is the longest run of consecutive bars with ``d_i < 0``.
- Calmar ``= CAGR / |max drawdown|``.
- Turnover (annual) ``= (gross buys + gross sells) / 2 / mean(E) / ((n - 1) / A)``.
- Exposure ``= mean_i(market value_i / E_i)`` (the curve's ``exposure`` column).
- Fees share of gross PnL ``= fees / |E_{n-1} - C_0 + fees + slippage|`` (gross PnL is the PnL
  before trading costs).
- Skew ``= mean(z ** 3)``, kurtosis ``= mean(z ** 4)`` (not excess: 3 for a normal), with
  ``z = (r - mean(r)) / std(r, ddof=0)``; 0 and 3 when fewer than 4 returns or no variance.
- Round trips are FIFO matches of buys to sells (:func:`match_round_trips`, D03). Hit rate
  ``= wins / round trips``; average win and loss are the mean PnL of winning and losing round
  trips (the loss is negative); profit factor ``= sum(win PnL) / |sum(loss PnL)|``, ``None`` when
  there are wins and no losses (infinite), 0 when there are no wins.
- ``n_trades`` is the number of fills; ``n_round_trips`` the number of FIFO matches.
- Performance by regime: Sharpe and compounded return of the returns whose bar carries each
  regime label.

Worked example (``A = 365``, ``C_0 = E_0 = 100``, ``E = [100, 110, 99, 108.9]``):
``r = [0.1, -0.1, 0.1]``; mean ``0.0333...``, ``std(ddof=1) = 0.11547``, volatility ``2.20605``,
Sharpe ``= 0.0333 / 0.11547 * sqrt(365) = 5.51513``; downside deviation ``sqrt(0.01 / 3) =
0.057735``, Sortino ``= 11.03026``; max drawdown ``99 / 110 - 1 = -0.1`` lasting 2 bars; CAGR
``= 1.089 ** (365 / 3) - 1 = 31992.28`` (a 3-bar sample annualises absurdly; that is the formula).
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

ROUND_TRIP_COLUMNS: tuple[str, ...] = (
    "symbol",
    "entry_ts",
    "exit_ts",
    "qty",
    "entry_price",
    "exit_price",
    "entry_fee",
    "exit_fee",
    "pnl",
    "return",
    "bars_held",
)
"""Round-trip table columns, in order."""

_QTY_EPS = 1e-12
_NOISE = 1e-12
"""A standard deviation at or below this fraction of ``|mean|`` is float rounding, not variance."""


def _no_variance(sd: float, mean: float) -> bool:
    """Whether ``sd`` is zero or only the rounding left by averaging equal returns."""
    return not sd > _NOISE * abs(mean)


def _arr(values: pd.Series | np.ndarray | list[float]) -> np.ndarray:
    """Float array without NaNs."""
    a = np.asarray(values, dtype=float)
    # Annotated: numpy 2.4 stubs (Python 3.11) type a boolean-mask index as Any.
    out: np.ndarray = a[~np.isnan(a)]
    return out


def _finite(x: float, default: float = 0.0) -> float:
    """``float(x)`` when finite, else ``default``."""
    v = float(x)
    return v if math.isfinite(v) else default


# --------------------------------------------------------------------------- return metrics


def bar_returns(equity: pd.Series) -> pd.Series:
    """Simple per-bar returns of an equity series (first bar dropped)."""
    return equity.pct_change().dropna()


def volatility(returns: pd.Series | np.ndarray, per_year: float) -> float:
    """Annualised volatility ``std(r, ddof=1) * sqrt(A)``; 0 with fewer than 2 returns."""
    r = _arr(returns)
    if len(r) < 2 or per_year <= 0:
        return 0.0
    return _finite(r.std(ddof=1) * math.sqrt(per_year))


def sharpe(returns: pd.Series | np.ndarray, per_year: float) -> float:
    """Annualised Sharpe ratio with ``rf = 0``; 0 when there is no variance."""
    r = _arr(returns)
    if len(r) < 2 or per_year <= 0:
        return 0.0
    sd = float(r.std(ddof=1))
    if _no_variance(sd, float(r.mean())):
        return 0.0
    return _finite(r.mean() / sd * math.sqrt(per_year))


def sortino(returns: pd.Series | np.ndarray, per_year: float) -> float:
    """Annualised Sortino ratio (downside deviation over all bars, target 0)."""
    r = _arr(returns)
    if len(r) < 2 or per_year <= 0:
        return 0.0
    downside = math.sqrt(float(np.mean(np.minimum(r, 0.0) ** 2)))
    if not downside > 0:
        return 0.0
    return _finite(r.mean() / downside * math.sqrt(per_year))


def max_drawdown(equity: pd.Series | np.ndarray) -> tuple[float, int]:
    """Return ``(max drawdown as a non-positive fraction, longest drawdown duration in bars)``."""
    e = _arr(equity)
    if len(e) == 0:
        return 0.0, 0
    peak = np.maximum.accumulate(e)
    with np.errstate(divide="ignore", invalid="ignore"):
        dd = np.where(peak > 0, e / peak - 1.0, 0.0)
    under = np.concatenate([[0], (dd < 0).astype(np.int8), [0]])
    edges = np.flatnonzero(np.diff(under))
    longest = int(np.max(edges[1::2] - edges[::2])) if len(edges) else 0
    return _finite(float(dd.min())), longest


def cagr(equity: pd.Series | np.ndarray, per_year: float) -> float:
    """Compound annual growth rate from the first to the last mark."""
    e = _arr(equity)
    if len(e) < 2 or e[0] <= 0 or e[-1] <= 0 or per_year <= 0:
        return 0.0
    years = (len(e) - 1) / per_year
    return _finite((e[-1] / e[0]) ** (1.0 / years) - 1.0)


def calmar(growth: float, mdd: float) -> float:
    """``CAGR / |max drawdown|``; 0 without a drawdown."""
    return _finite(growth / abs(mdd)) if mdd < 0 else 0.0


def skew_kurt(returns: pd.Series | np.ndarray) -> tuple[float, float]:
    """Sample skewness and (non-excess) kurtosis of returns."""
    r = _arr(returns)
    if len(r) < 4:
        return 0.0, 3.0
    sd = float(r.std(ddof=0))
    if _no_variance(sd, float(r.mean())):
        return 0.0, 3.0
    z = (r - r.mean()) / sd
    return _finite(float(np.mean(z**3))), _finite(float(np.mean(z**4)), 3.0)


def turnover_annual(
    gross_buys: float, gross_sells: float, equity: pd.Series | np.ndarray, per_year: float
) -> float:
    """``(gross buys + gross sells) / 2 / mean equity`` per year of the curve."""
    e = _arr(equity)
    if len(e) < 2 or per_year <= 0:
        return 0.0
    mean_eq = float(e.mean())
    years = (len(e) - 1) / per_year
    if not mean_eq > 0:
        return 0.0
    return _finite((gross_buys + gross_sells) / 2.0 / mean_eq / years)


def fees_share_of_gross_pnl(
    final_equity: float, initial_cash: float, fees_paid: float, slippage_paid: float
) -> float:
    """Fees over the absolute PnL before trading costs; 0 when that PnL is 0."""
    gross = final_equity - initial_cash + fees_paid + slippage_paid
    return _finite(fees_paid / abs(gross)) if gross != 0 else 0.0


# --------------------------------------------------------------------------- round trips


def _utc_index(values: object) -> pd.DatetimeIndex:
    idx = pd.DatetimeIndex(pd.to_datetime(values, utc=True))  # type: ignore[call-overload]
    return idx.as_unit("ns")


def normalise_round_trips(frame: pd.DataFrame) -> pd.DataFrame:
    """Give a round-trip table the canonical columns and dtypes (the same after a save)."""
    out = frame.reindex(columns=list(ROUND_TRIP_COLUMNS))
    out["symbol"] = out["symbol"].astype(str)
    for col in ("entry_ts", "exit_ts"):
        out[col] = _utc_index(out[col])
    for col in ("qty", "entry_price", "exit_price", "entry_fee", "exit_fee", "pnl", "return"):
        out[col] = out[col].astype("float64")
    out["bars_held"] = out["bars_held"].fillna(-1).astype("int64")
    return out.reset_index(drop=True)


@dataclass
class _Lot:
    qty: float
    price: float
    fee: float
    """Entry fee still attached to the unmatched part of the lot."""
    ts: pd.Timestamp


def match_round_trips(
    trades: pd.DataFrame, calendar: pd.DatetimeIndex | None = None
) -> pd.DataFrame:
    """Match buys to sells FIFO per symbol (D03).

    Each buy fill opens a lot. Each sell consumes the oldest lots first; every (partial) match is
    one round trip with ``pnl = qty * (exit_price - entry_price) - entry_fee - exit_fee``, each fee
    being the matched share of its fill's fee. Prices are fill prices, so slippage is already in
    them. ``return = pnl / (qty * entry_price + entry_fee)``. Lots still open at the end are not
    round trips.

    Example: buy 10 @ 100 (fee 1), buy 10 @ 110 (fee 1.1), sell 15 @ 120 (fee 1.8) gives two
    round trips: 10 units with ``pnl = 10 * 20 - 1 - 1.2 = 197.8`` and 5 units with
    ``pnl = 5 * 10 - 0.55 - 0.6 = 48.85``; the other 5 units stay open.

    Args:
        trades: A trade log with at least ``ts_fill, symbol, side, qty, price, fee``, in
            execution order (the backtester's log is).
        calendar: Bar timestamps of the run; ``bars_held`` is the number of calendar bars from
            the entry fill to the exit fill. Without it (or for a fill off the calendar)
            ``bars_held`` is -1.

    Returns:
        One row per match with the columns of :data:`ROUND_TRIP_COLUMNS`, in exit order.
    """
    needed = {"ts_fill", "symbol", "side", "qty", "price", "fee"}
    if trades.empty or not needed.issubset(trades.columns):
        return normalise_round_trips(pd.DataFrame(columns=list(ROUND_TRIP_COLUMNS)))
    ts = _utc_index(trades["ts_fill"])
    symbols = trades["symbol"].astype(str).tolist()
    sides = trades["side"].astype(str).tolist()
    qtys = trades["qty"].to_numpy(dtype=float)
    prices = trades["price"].to_numpy(dtype=float)
    fees = trades["fee"].to_numpy(dtype=float)
    books: dict[str, deque[_Lot]] = {}
    rows: list[tuple[object, ...]] = []
    for i, sym in enumerate(symbols):
        qty, price, fee = float(qtys[i]), float(prices[i]), float(fees[i])
        if not qty > 0:
            continue
        book = books.setdefault(sym, deque())
        if sides[i] == "buy":
            book.append(_Lot(qty, price, fee, ts[i]))
            continue
        remaining = qty
        while remaining > _QTY_EPS and book:
            lot = book[0]
            matched = min(lot.qty, remaining)
            entry_fee = lot.fee * (matched / lot.qty)
            exit_fee = fee * (matched / qty)
            pnl = matched * (price - lot.price) - entry_fee - exit_fee
            cost = matched * lot.price + entry_fee
            ret = pnl / cost if cost > 0 else 0.0
            rows.append(
                (sym, lot.ts, ts[i], matched, lot.price, price, entry_fee, exit_fee, pnl, ret, -1)
            )
            lot.fee -= entry_fee
            lot.qty -= matched
            remaining -= matched
            if lot.qty <= _QTY_EPS * max(1.0, matched):
                book.popleft()
    frame = pd.DataFrame(rows, columns=list(ROUND_TRIP_COLUMNS))
    if calendar is not None and not frame.empty:
        cal = _utc_index(calendar)
        entry = cal.get_indexer(_utc_index(frame["entry_ts"]))
        exit_ = cal.get_indexer(_utc_index(frame["exit_ts"]))
        frame["bars_held"] = np.where((entry >= 0) & (exit_ >= 0), exit_ - entry, -1)
    return normalise_round_trips(frame)


def trade_stats(trades: pd.DataFrame, round_trips: pd.DataFrame | None = None) -> dict[str, Any]:
    """Fill count plus hit rate, average win and loss and profit factor over round trips.

    Args:
        trades: The trade log (one row per fill).
        round_trips: Its FIFO round trips; matched from ``trades`` when omitted.

    Returns:
        ``n_trades, n_round_trips, hit_rate, avg_win, avg_loss, profit_factor, avg_bars_held``.
    """
    rt = match_round_trips(trades) if round_trips is None else round_trips
    pnl = _arr(rt["pnl"]) if "pnl" in rt.columns else np.empty(0)
    wins = pnl[pnl > 0]
    losses = pnl[pnl < 0]
    loss_sum = float(losses.sum())
    profit_factor: float | None
    if loss_sum < 0:
        profit_factor = _finite(float(wins.sum()) / abs(loss_sum))
    else:
        profit_factor = None if len(wins) else 0.0
    held = rt["bars_held"].to_numpy(dtype=float) if "bars_held" in rt.columns else np.empty(0)
    held = held[held >= 0]
    return {
        "n_trades": len(trades),
        "n_round_trips": len(pnl),
        "hit_rate": float(len(wins) / len(pnl)) if len(pnl) else 0.0,
        "avg_win": _finite(float(wins.mean())) if len(wins) else 0.0,
        "avg_loss": _finite(float(losses.mean())) if len(losses) else 0.0,
        "profit_factor": profit_factor,
        "avg_bars_held": _finite(float(held.mean())) if len(held) else 0.0,
    }


# --------------------------------------------------------------------------- regimes, tables


def performance_by_regime(
    returns: pd.Series, regimes: pd.DataFrame | None, per_year: float
) -> dict[str, dict[str, float]]:
    """Sharpe and total return of the portfolio inside each regime label.

    Args:
        returns: Per-bar portfolio returns.
        regimes: Frame indexed like ``returns`` with one column per regime flag
            (e.g. ``vol_regime_20_250``).
        per_year: Bars per year.

    Returns:
        ``{"<column>=<value>": {"sharpe": .., "total_return": .., "n_bars": ..}}`` for every label
        with at least 2 bars, in sorted order.
    """
    out: dict[str, dict[str, float]] = {}
    if regimes is None or regimes.empty or returns.empty:
        return out
    aligned = regimes.reindex(returns.index)
    for col in sorted(aligned.columns):
        for val, group in returns.groupby(aligned[col], sort=True):
            g = _arr(group.to_numpy(dtype=float))
            if len(g) < 2:
                continue
            out[f"{col}={_regime_label(val)}"] = {
                "sharpe": sharpe(g, per_year),
                "total_return": _finite(float(np.prod(1.0 + g)) - 1.0),
                "n_bars": float(len(g)),
            }
    return out


def _regime_label(val: object) -> str:
    """Render a regime value as text: whole numbers without a decimal point (``1`` not ``1.0``)."""
    if isinstance(val, int | float | np.integer | np.floating) and float(val).is_integer():
        return str(int(val))
    return str(val)


def monthly_returns(equity: pd.Series) -> pd.DataFrame:
    """Year x month table of compounded returns."""
    if equity.empty:
        return pd.DataFrame()
    r = equity.resample("ME").last().pct_change().dropna()
    if r.empty:
        return pd.DataFrame()
    idx = pd.DatetimeIndex(r.index)
    table = pd.DataFrame({"year": idx.year, "month": idx.month, "ret": r.to_numpy()})
    return table.pivot(index="year", columns="month", values="ret")


# --------------------------------------------------------------------------- the dictionary


def compute_metrics(
    curve: pd.DataFrame,
    trades: pd.DataFrame,
    *,
    per_year: float,
    initial_cash: float,
    gross_buys: float = 0.0,
    gross_sells: float = 0.0,
    fees_paid: float = 0.0,
    slippage_paid: float = 0.0,
    clamped_shorts: int = 0,
    regimes: pd.DataFrame | None = None,
    round_trips: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Compute the metrics dictionary used by reports and the validation layer.

    Args:
        curve: Equity curve with at least an ``equity`` column (``exposure`` optional).
        trades: Trade log, one row per fill.
        per_year: Bars per year.
        initial_cash: Starting cash ``C_0``.
        gross_buys: Total buy notional.
        gross_sells: Total sell notional.
        fees_paid: Total fees.
        slippage_paid: Total slippage cost.
        clamped_shorts: Negative target weights the strategy asked for (clamped to 0).
        regimes: Regime labels per bar for :func:`performance_by_regime`.
        round_trips: FIFO round trips; matched from ``trades`` when omitted.

    Returns:
        A JSON-ready dict (finite floats, ints, strings, ``None``); see the module docstring for
        every formula.
    """
    equity = curve["equity"].astype(float) if "equity" in curve.columns else pd.Series(dtype=float)
    e = equity.to_numpy(dtype=float)
    n_bars = len(e)
    r = bar_returns(equity)
    mdd, mdd_dur = max_drawdown(e)
    growth = cagr(e, per_year)
    sk, ku = skew_kurt(r)
    final = float(e[-1]) if n_bars else float(initial_cash)
    exposure = (
        _finite(float(np.nanmean(curve["exposure"].to_numpy(dtype=float))))
        if "exposure" in curve.columns and n_bars
        else 0.0
    )
    return {
        "n_bars": n_bars,
        "start": pd.Timestamp(equity.index[0]).isoformat() if n_bars else None,
        "end": pd.Timestamp(equity.index[-1]).isoformat() if n_bars else None,
        "initial_equity": float(initial_cash),
        "final_equity": final,
        "total_return": _finite(final / initial_cash - 1.0) if initial_cash > 0 else 0.0,
        "cagr": growth,
        "volatility": volatility(r, per_year),
        "sharpe": sharpe(r, per_year),
        "sortino": sortino(r, per_year),
        "max_drawdown": mdd,
        "max_drawdown_duration_bars": mdd_dur,
        "calmar": calmar(growth, mdd),
        "skew": sk,
        "kurtosis": ku,
        **trade_stats(trades, round_trips),
        "turnover_annual": turnover_annual(gross_buys, gross_sells, e, per_year),
        "exposure": exposure,
        "fees_paid": float(fees_paid),
        "slippage_paid": float(slippage_paid),
        "fees_pct_of_gross_pnl": fees_share_of_gross_pnl(
            final, initial_cash, fees_paid, slippage_paid
        ),
        "clamped_shorts": int(clamped_shorts),
        "by_regime": performance_by_regime(r, regimes, per_year),
    }
