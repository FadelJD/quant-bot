"""Property tests of the risk layer (spec section 11 "Tests"; plan 05 lane D).

- ``test_no_post_risk_order_breaches_any_limit``: for any target weights on any long-only book,
  the orders the risk layer approves never break a limit. 500 examples, as the plan asks.
- ``test_halts_fire_on_the_breaching_mark_and_only_then``: for any equity path, the engine halts
  on the very mark that breaches the daily-loss or drawdown limit, never halts otherwise, and
  returns one breach per halt (so the caller flattens once).

Both are in the integration tier and labelled ``slow``, so the unit set keeps its 10 s budget
(``tests/README.md``); CI's ``-m "unit or integration"`` runs them.

The limits, as the spec states them (section 11) and the pipeline documents them
(:mod:`kestrel.risk`), checked with the orders filled at their reference prices:

1. at most ``max_orders_per_bar`` orders, one per symbol, none below the market's minimum notional;
2. long only: a sell never exceeds the held quantity, a buy only follows a positive target;
3. no buy leaves a symbol above ``max_weight_per_symbol``, and no order of either side leaves a
   symbol above its sized target (``fixed_fraction`` or ``(target_vol / n) / vol_i``, capped, with
   the gross scaled pro rata to ``max_gross_exposure``);
4. gross exposure: with any buy, the book after the orders is within ``max_gross_exposure``;
   with sells only, it is never above where it started;
5. no order for a symbol without a usable price; a held symbol the strategy dropped is sold in
   full or not at all;
6. pure: the same inputs give the same orders.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from kestrel.config import RiskConfig
from kestrel.risk import Breach, RiskEngine, apply_limits
from kestrel.types import MarketMeta
from tests.unit.risk.books import T0, post_quantities, usable, weights_of

pytestmark = [pytest.mark.integration, pytest.mark.slow]

TOL = 1e-9
"""Relative float tolerance on weights (the arithmetic is exact up to a few ulps)."""

NAN, INF = float("nan"), float("inf")


# --------------------------------------------------------------------------- inputs


def _sometimes(draw: st.DrawFn, one_in: int) -> bool:
    return draw(st.integers(0, one_in - 1)) == 0


@st.composite
def risk_configs(draw: st.DrawFn) -> RiskConfig:
    return RiskConfig(
        sizing=draw(st.sampled_from(["fixed_fraction", "vol_target"])),
        target_vol=draw(st.floats(0.01, 1.0)),
        max_weight_per_symbol=draw(st.sampled_from([0.05, 0.25, 1.0]) | st.floats(0.01, 1.0)),
        max_gross_exposure=draw(st.sampled_from([0.5, 1.0]) | st.floats(0.05, 1.0)),
        rebalance_band=draw(st.sampled_from([0.0, 0.02]) | st.floats(0.0, 0.3)),
        max_orders_per_bar=draw(st.sampled_from([20]) | st.integers(0, 12)),
    )


TARGET_VALUES = st.one_of(
    st.floats(0.0, 1.0),
    st.floats(-1.5, 1.5),
    st.sampled_from([0.0, -0.0, NAN, INF, -INF, 1e300, 5e-324]),
)
VOL_VALUES = st.one_of(st.floats(1e-4, 5.0), st.sampled_from([NAN, 0.0, -0.2, INF]))
BAD_PRICES = st.sampled_from([NAN, INF, 0.0, -5.0])


@st.composite
def books(draw: st.DrawFn) -> dict[str, Any]:
    """A long-only book with targets: the inputs of one ``apply_limits`` call."""
    cfg = draw(risk_configs())
    equity = draw(st.sampled_from([1_000.0, 10_000.0, 100_000.0]) | st.floats(1.0, 1e9))
    n = draw(st.integers(1, 10))
    symbols = [f"S{i}" for i in range(n)]
    prices: dict[str, float] = {}
    positions: dict[str, float] = {}
    meta: dict[str, MarketMeta] = {}
    targets: dict[str, float] = {}
    vols: dict[str, float] = {}
    for s in symbols:
        if _sometimes(draw, 8):
            pass  # no price at all
        elif _sometimes(draw, 8):
            prices[s] = draw(BAD_PRICES)
        else:
            prices[s] = draw(st.sampled_from([1.0, 100.0]) | st.floats(1e-3, 1e6))
        # Mostly flat; otherwise anything up to 1.2 (drifted past every limit) or a sliver
        # (dust worth less than the minimum notional, which no venue lets the book sell).
        held_w = draw(st.sampled_from([0.0, 0.0]) | st.floats(0.0, 1.2) | st.floats(0.0, 0.01))
        if held_w > 0:
            p = prices.get(s)
            positions[s] = (
                held_w * equity / p if p is not None and usable(p) else draw(st.floats(0, 1e4))
            )
        if not _sometimes(draw, 6):
            meta[s] = MarketMeta(
                s,
                min_notional=draw(st.sampled_from([0.0, 1.0, 10.0, 100.0, 1000.0])),
                lot_step=draw(st.sampled_from([0.0, 1e-8, 1e-6, 1e-3, 0.1, 1.0])),
            )
        if not _sometimes(draw, 4):
            targets[s] = draw(TARGET_VALUES)
        if not _sometimes(draw, 5):
            vols[s] = draw(VOL_VALUES)
    if _sometimes(draw, 6):
        targets["UNPRICED"] = draw(st.floats(0.0, 1.0))  # a target for a symbol nobody prices
    return {
        "cfg": cfg,
        "targets": targets,
        "equity": equity,
        "positions": positions,
        "prices": prices,
        "meta": meta,
        "vols": None if _sometimes(draw, 5) else vols,
    }


# --------------------------------------------------------------------------- reference model


def spec_targets(
    targets: Mapping[str, float], cfg: RiskConfig, vols: Mapping[str, float] | None
) -> dict[str, float]:
    """Sized and capped target weights, written from the spec and the package docstring.

    Long only (negative, zero and non-finite targets are out). ``fixed_fraction``: the weights as
    given. ``vol_target``: ``(target_vol / n) / vol_i`` over the ``n`` positive targets, or the
    raw weight when the vol is unknown (missing, NaN, zero or negative). Then the gross is scaled
    pro rata to ``max_gross_exposure`` and each weight capped at ``max_weight_per_symbol``.
    """
    positive = {s: float(w) for s, w in targets.items() if math.isfinite(w) and w > 0}
    cap, n = cfg.max_weight_per_symbol, len(positive)
    pre: dict[str, float] = {}
    for s, w in positive.items():
        v = (vols or {}).get(s)
        known = v is not None and not math.isnan(v) and v > 0
        pre[s] = min((cfg.target_vol / n) / v if known and v is not None else w, cap)
        if cfg.sizing == "fixed_fraction":
            pre[s] = w
    total = sum(pre.values())
    if total > cfg.max_gross_exposure:
        pre = {s: w * cfg.max_gross_exposure / total for s, w in pre.items()}
    return {s: min(w, cap) for s, w in pre.items()}


def _le(a: float, b: float) -> bool:
    """``a <= b`` up to the float tolerance."""
    return a <= b + TOL * max(1.0, abs(b))


# --------------------------------------------------------------------------- limits property


DUST_THEN_BUY = {
    "cfg": RiskConfig(max_weight_per_symbol=0.05, max_gross_exposure=0.5, rebalance_band=0.0),
    "targets": {"S9": 1.0},
    "equity": 1.0,
    "positions": {"S6": 1.0},
    "prices": {"S6": 1.0, "S9": 1.0},
    "meta": {"S9": MarketMeta("S9", min_notional=0.0, lot_step=0.0)},
    "vols": None,
}
"""The first counterexample Hypothesis found: S6 (the whole equity) is dust that cannot be sold,
and the buy of S9 took the gross to 1.05 against 0.5. Fixed by scaling buys to fit the gross."""


@settings(max_examples=500, suppress_health_check=[HealthCheck.too_slow])
@example(case=DUST_THEN_BUY)
@given(case=books())
def test_no_post_risk_order_breaches_any_limit(case: dict[str, Any]) -> None:
    cfg: RiskConfig = case["cfg"]
    equity: float = case["equity"]
    positions: dict[str, float] = case["positions"]
    prices: dict[str, float] = case["prices"]
    meta: dict[str, MarketMeta] = case["meta"]
    kwargs = {k: case[k] for k in ("equity", "positions", "prices", "meta", "cfg", "vols")}

    orders, report = apply_limits(case["targets"], **kwargs)

    # 6. Pure: the same inputs give the same orders and report.
    again, report_again = apply_limits(case["targets"], **kwargs)
    assert again == orders
    assert json.dumps(report_again.__dict__, sort_keys=True, default=str) == json.dumps(
        report.__dict__, sort_keys=True, default=str
    )

    # 1. Order count, one order per symbol, minimum notional.
    assert len(orders) <= max(cfg.max_orders_per_bar, 0)
    assert len({o.symbol for o in orders}) == len(orders)
    for o in orders:
        m = meta.get(o.symbol) or MarketMeta(o.symbol)
        assert math.isfinite(o.qty) and o.qty > 0, o
        assert o.notional >= m.min_notional, o
        assert o.reason in ("signal", "rebalance"), o

    # 5. Only symbols with a usable price trade, at that price.
    for o in orders:
        assert usable(prices.get(o.symbol)), o
        assert o.est_price == prices[o.symbol], o

    targets_spec = spec_targets(case["targets"], cfg, case["vols"])
    before = weights_of(positions, prices, equity)
    after_qty = post_quantities(orders, positions)
    after = weights_of(after_qty, prices, equity)
    cap = cfg.max_weight_per_symbol
    for o in orders:
        held = max(positions.get(o.symbol, 0.0), 0.0)
        target = targets_spec.get(o.symbol, 0.0)
        post = after.get(o.symbol, 0.0)
        if o.side == "sell":
            # 2. Never sells more than is held (long only).
            assert o.qty <= held, o
            # 5. A dropped symbol is sold in full.
            if target == 0.0:
                assert o.qty == held, o
        else:
            # 2. Buys only follow a positive target.
            assert target > 0, o
            # 3. No buy leaves a symbol above the per-symbol cap.
            assert _le(post, cap), (o, post, cap)
            assert post >= before.get(o.symbol, 0.0), o
        # 3. No order leaves a symbol above its sized target.
        assert _le(post, target), (o, post, target)

    # 4. Gross exposure.
    gross_before, gross_after = sum(before.values()), sum(after.values())
    if any(o.side == "buy" for o in orders):
        assert _le(gross_after, cfg.max_gross_exposure), (gross_after, orders, report)
    else:
        assert _le(gross_after, gross_before), (gross_before, gross_after)

    # The halted engine approves nothing; the running engine approves exactly these orders.
    engine = RiskEngine(cfg, initial_equity=equity)
    assert engine.targets_to_orders(case["targets"], **_engine_kwargs(case))[0] == orders
    engine.manual_halt("property test", T0)
    assert engine.targets_to_orders(case["targets"], **_engine_kwargs(case))[0] == []


def _engine_kwargs(case: Mapping[str, Any]) -> dict[str, Any]:
    return {k: case[k] for k in ("equity", "positions", "prices", "meta", "vols")}


# --------------------------------------------------------------------------- monitoring property


@st.composite
def equity_paths(draw: st.DrawFn) -> dict[str, Any]:
    """A risk config, a starting equity, a trading-day zone and up to 80 marks over a few weeks."""
    cfg = RiskConfig(
        max_daily_loss=draw(st.sampled_from([0.03]) | st.floats(0.005, 0.5)),
        max_drawdown=draw(st.sampled_from([0.15]) | st.floats(0.01, 0.9)),
    )
    initial = draw(st.sampled_from([100_000.0]) | st.floats(100.0, 1e7))
    tz = draw(st.sampled_from([None, "America/New_York", "Asia/Bangkok"]))
    steps = draw(
        st.lists(
            st.tuples(st.integers(1, 30), st.floats(-0.12, 0.1)),
            min_size=1,
            max_size=80,
        )
    )
    return {"cfg": cfg, "initial": initial, "tz": tz, "steps": steps}


@settings(max_examples=300, suppress_health_check=[HealthCheck.too_slow])
@given(path=equity_paths())
def test_halts_fire_on_the_breaching_mark_and_only_then(path: dict[str, Any]) -> None:
    cfg: RiskConfig = path["cfg"]
    tz = path["tz"]
    zone = ZoneInfo(tz) if tz else None
    engine = RiskEngine(cfg, initial_equity=path["initial"], session_tz=tz)

    # Reference values, from the spec's definitions: the peak is the highest equity seen; the
    # start-of-day equity is the last equity seen before the trading day began (the initial
    # equity on the first day).
    peak = last = path["initial"]
    day = sod = None
    ts, eq = T0, path["initial"]
    episodes = 0
    for hours, ret in path["steps"]:
        ts += timedelta(hours=hours)
        eq = eq * (1.0 + ret)
        mark_day = (ts.astimezone(zone) if zone else ts).date()
        was = engine.halt
        if mark_day != day:
            day, sod = mark_day, last
            if was.halted and was.until_next_day:
                was = type(was)(False)  # a daily-loss halt lifts at the rollover
        peak = max(peak, eq)
        last = eq
        assert sod is not None
        dd_hit = eq / peak - 1.0 <= -cfg.max_drawdown
        daily_hit = eq / sod - 1.0 <= -cfg.max_daily_loss

        breach = engine.on_equity(ts, eq)

        assert engine.peak_equity == peak
        assert engine.sod_equity == sod
        now = engine.halt
        if dd_hit:
            # Same mark: a drawdown halts at once and needs a resume.
            assert now.halted and now.kind == "drawdown" and not now.until_next_day
        elif daily_hit:
            assert now.halted, "the daily-loss limit did not halt on the breaching mark"
        else:
            # No limit breached on this mark: the state is what it was (after any rollover).
            assert breach is None
            assert now.halted == was.halted
        if not was.halted:
            assert (breach is not None) == now.halted
        elif was.until_next_day and dd_hit:
            assert isinstance(breach, Breach) and breach.kind == "drawdown"  # escalation, once
        else:
            assert breach is None, "a second breach while halted (would flatten twice)"
        if breach is not None:
            assert isinstance(breach, Breach) and breach.ts == ts and breach.flattens
            episodes += 1
        if was.halted and was.kind == "drawdown":
            assert now == was, "a drawdown halt lifted without a resume"
    assert len(engine.breach_log) == episodes
