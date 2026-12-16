"""Shared pieces for the backtest and metrics tests (lane 05c).

- :class:`Scripted`: a strategy whose targets come from a function of the context; it records
  what it saw, so a test can assert what the engine showed it.
- :func:`bt_config`: a validated ``RunConfig`` whose risk limits are wide open (weight cap,
  gross cap, loss and drawdown limits all 1.0, no-trade band 0), so a test sees the engine's own
  arithmetic and not the risk layer's limits, unless it asks for them.
- :func:`flat_frame` / :func:`series_frame`: hand-written bars.
- :func:`hold_or`: targets on scheduled bars, otherwise hold what is held.
- :func:`assert_equity_identity`: replays the trade log and checks cash and equity on every bar.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

import pandas as pd
import pytest

from kestrel.config import RunConfig
from kestrel.strategies.base import BarContext, Fill, Strategy, StrategyParams
from tests.helpers import make_run_config, ohlcv_frame

D0 = pd.Timestamp("2024-01-01", tz="UTC")
"""Open time of the first hand-written bar."""

OPEN_RISK: dict[str, Any] = {
    "max_weight_per_symbol": 1.0,
    "max_gross_exposure": 1.0,
    "max_daily_loss": 1.0,
    "max_drawdown": 1.0,
    "rebalance_band": 0.0,
}
"""Risk limits that never bind on the scenarios here."""


def day(k: int) -> pd.Timestamp:
    """Open time of daily bar ``k`` (bar 0 is 2024-01-01 UTC)."""
    return D0 + pd.Timedelta(days=k)


def bt_config(
    *,
    backtest: Mapping[str, Any] | None = None,
    risk: Mapping[str, Any] | None = None,
    market: str = "crypto",
    **overrides: Any,
) -> RunConfig:
    """A crypto daily config for 2024 with wide-open risk limits.

    Args:
        backtest: Overrides for the ``backtest`` section (merged into the 2024 window).
        risk: Overrides for the ``risk`` section (merged into :data:`OPEN_RISK`).
        market: ``crypto`` or ``equities``.
        **overrides: Any other top-level section.
    """
    return make_run_config(
        "synthetic",
        market=market,
        backtest={"start": "2024-01-01", "end": "2024-12-31", **dict(backtest or {})},
        risk={**OPEN_RISK, **dict(risk or {})},
        **overrides,
    )


def series_frame(
    closes: Sequence[float],
    *,
    opens: Sequence[float] | None = None,
    volumes: Sequence[float] | None = None,
    symbol: str = "AAA/USDT",
    start: str | pd.Timestamp = "2024-01-01",
) -> pd.DataFrame:
    """Daily bars with the given closes (opens default to the closes, volume to 1e9)."""
    o = list(opens) if opens is not None else list(closes)
    v = list(volumes) if volumes is not None else [1e9] * len(closes)
    rows = [
        (op, max(op, c) * 1.001, min(op, c) * 0.999, c, vol)
        for op, c, vol in zip(o, closes, v, strict=True)
    ]
    first = start if isinstance(start, str) else start.isoformat()
    return ohlcv_frame(rows, start=first, symbol=symbol)


def flat_frame(
    n: int,
    price: float = 100.0,
    *,
    volume: float = 1e9,
    symbol: str = "AAA/USDT",
    start: str | pd.Timestamp = "2024-01-01",
) -> pd.DataFrame:
    """``n`` daily bars at a constant price."""
    return series_frame([price] * n, volumes=[volume] * n, symbol=symbol, start=start)


class Scripted(Strategy):
    """A strategy driven by ``plan(ctx)``; records every context it was given and every fill."""

    name = "scripted_05c"

    def __init__(
        self,
        plan: Callable[[BarContext], dict[str, float]],
        *,
        requires: Sequence[str] = (),
        warmup: int = 0,
    ) -> None:
        self._req = list(requires)
        self._warm = warmup
        self._plan = plan
        self.seen: list[BarContext] = []
        self.fills: list[Fill] = []
        super().__init__(StrategyParams())

    @property
    def requires(self) -> list[str]:
        """Features named at construction."""
        return list(self._req)

    def warmup_bars(self) -> int:
        """Warm-up named at construction."""
        return self._warm

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        """Record the context, then return ``plan(ctx)``."""
        self.seen.append(ctx)
        return self._plan(ctx)

    def on_fill(self, fill: Fill) -> None:
        """Record the fill."""
        self.fills.append(fill)

    def first_seen(self) -> dict[str, datetime]:
        """Symbol -> the first bar at which it appeared in ``ctx.features``."""
        out: dict[str, datetime] = {}
        for ctx in self.seen:
            for sym in ctx.features:
                out.setdefault(sym, ctx.ts)
        return out


def schedule(plan: Mapping[int, Mapping[str, float]]) -> Callable[[BarContext], dict[str, float]]:
    """Targets ``plan[bar_index]`` on the scheduled bars and an empty dict otherwise.

    An empty dict means "everything to zero": held symbols are sold.
    """

    def run(ctx: BarContext) -> dict[str, float]:
        return dict(plan.get(ctx.bar_index, {}))

    return run


def hold_or(plan: Mapping[int, Mapping[str, float]]) -> Callable[[BarContext], dict[str, float]]:
    """Targets ``plan[bar_index]`` on the scheduled bars; otherwise the current weights.

    Pair it with a no-trade band (or a coarse lot) so holding sends no dust orders.
    """

    def run(ctx: BarContext) -> dict[str, float]:
        if ctx.bar_index in plan:
            return dict(plan[ctx.bar_index])
        return {s: ctx.weight(s) for s in ctx.positions if ctx.weight(s) > 0}

    return run


def events_of(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    """The events of one ``type``, in order."""
    return [e for e in events if e.get("type") == kind]


def assert_equity_identity(
    curve: pd.DataFrame,
    trades: pd.DataFrame,
    frames: Mapping[str, pd.DataFrame],
    initial_cash: float,
    *,
    rel: float = 1e-9,
) -> int:
    """Replay the trade log bar by bar and check the curve against it on every bar.

    Independently of the engine: cash is ``initial - sum(buy qty * price + fee) + sum(sell qty *
    price - fee)`` over the fills up to the bar, positions are the summed fill quantities, and
    equity must equal ``cash + sum(qty * last close)`` (spec section 9: cash + positions =
    equity, on every bar). Also checks that cash never goes below zero, no position goes negative,
    and ``n_positions`` and ``exposure`` agree with the replayed book.

    Returns:
        The number of bars checked.
    """
    closes = {s: f["close"].astype(float) for s, f in frames.items()}
    by_bar = {ts: grp for ts, grp in trades.groupby("ts_fill", sort=True)}
    cash = float(initial_cash)
    qty: dict[str, float] = {}
    last: dict[str, float] = {}
    for ts, row in curve.iterrows():
        fills = by_bar.get(ts)
        if fills is not None:
            for f in fills.itertuples():
                notional = float(f.qty) * float(f.price)
                if f.side == "buy":
                    cash -= notional + float(f.fee)
                    qty[f.symbol] = qty.get(f.symbol, 0.0) + float(f.qty)
                else:
                    cash += notional - float(f.fee)
                    qty[f.symbol] = qty.get(f.symbol, 0.0) - float(f.qty)
                assert qty[f.symbol] >= -1e-9, f"negative position {f.symbol} at {ts}"
        for sym, series in closes.items():
            if ts in series.index:
                last[sym] = float(series.loc[ts])
        held = {s: q for s, q in qty.items() if q > 1e-12}
        mv = math.fsum(q * last[s] for s, q in held.items())
        scale = max(1.0, abs(float(row["equity"])))
        assert abs(float(row["cash"]) - cash) <= rel * scale, (
            f"cash at {ts}: {row['cash']} != {cash}"
        )
        assert abs(float(row["equity"]) - (cash + mv)) <= rel * scale, f"equity identity at {ts}"
        assert cash >= -1e-6, f"cash below zero at {ts}: {cash}"
        assert int(row["n_positions"]) == len(held), f"n_positions at {ts}"
        if cash + mv > 0:
            assert float(row["exposure"]) == pytest.approx(mv / (cash + mv), rel=1e-9, abs=1e-12)
    return len(curve)
