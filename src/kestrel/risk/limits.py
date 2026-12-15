"""Hard limits and the targets-to-orders pipeline. Every function here is pure.

The order of operations is fixed and documented in :mod:`kestrel.risk`. :data:`PIPELINE_STEPS`
names the steps in that order, :func:`apply_limits` runs them in that order, and each step is a
function that returns its result together with what it changed.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TypedDict, cast, get_args

from kestrel.config import RiskConfig
from kestrel.risk.sizing import scale_to_gross, vol_target_weights
from kestrel.types import MarketMeta, OrderIntent, OrderReason, Side

_EPS = 1e-12

PIPELINE_STEPS: tuple[str, ...] = (
    "clamp_negatives",
    "size",
    "cap_per_symbol",
    "scale_gross",
    "no_trade_band",
    "delta_orders",
    "lot_rounding",
    "min_notional",
    "max_orders_per_bar",
)
"""The steps in the order :func:`apply_limits` runs them (matches the package docstring)."""

NO_PRICE = "no_price"
"""Rule recorded for a symbol that has a target or a position but no usable reference price."""


class LimitRow(TypedDict):
    """What the pipeline did to one symbol (plain JSON types, so reports serialise as they are)."""

    symbol: str
    raw: float
    """Strategy target as given (0.0 for a held symbol the strategy left out)."""
    sized: float
    """Weight after sizing (0.0 if clamped as a short)."""
    current: float
    """Weight before this bar's orders."""
    final: float
    """Weight implied after this bar's orders (the current weight when nothing trades)."""
    rules: list[str]
    """Steps that changed this symbol, in pipeline order (empty when nothing did)."""


@dataclass
class LimitReport:
    """What the limits changed, for the log, the events and the ``clamped_shorts`` metric.

    Every field is a plain JSON type, so ``report.__dict__`` can go straight into an event.
    """

    clamped_shorts: int = 0
    clamped_weights: int = 0
    scaled_gross: bool = False
    dropped_small: int = 0
    dropped_excess: int = 0
    notes: list[str] = field(default_factory=list)
    held_by_band: int = 0
    """Adjustments skipped by the no-trade band (I9)."""
    dust_left: int = 0
    """Positions worth less than the minimum notional, left in place (their exit cannot execute).
    Not counted in ``dropped_small``, which counts trading orders."""
    steps: list[str] = field(default_factory=list)
    """Pipeline steps in the order they ran (empty while halted)."""
    rows: list[LimitRow] = field(default_factory=list)
    """Per symbol: raw target, sized weight, final weight and the rules that changed it."""

    def row(self, symbol: str) -> LimitRow | None:
        """The row for ``symbol``, if the pipeline saw it."""
        return next((r for r in self.rows if r["symbol"] == symbol), None)

    def explain(self) -> str:
        """One line per symbol, for the live loop's log."""
        lines = [
            f"{r['symbol']}: raw {r['raw']:.4f} sized {r['sized']:.4f} "
            f"current {r['current']:.4f} final {r['final']:.4f}"
            + (f" ({', '.join(r['rules'])})" if r["rules"] else "")
            for r in self.rows
        ]
        return "\n".join([*lines, *self.notes])


# --------------------------------------------------------------------------- helpers


def _price(prices: Mapping[str, float], symbol: str) -> float | None:
    """A usable reference price, or None when missing, NaN or not positive."""
    p = prices.get(symbol)
    if p is None or not math.isfinite(p) or p <= 0:
        return None
    return float(p)


def _meta(meta: Mapping[str, MarketMeta], symbol: str) -> MarketMeta:
    return meta.get(symbol) or MarketMeta(symbol=symbol)


def _order_reason(reason: str) -> OrderReason:
    if reason not in get_args(OrderReason):
        raise ValueError(
            f"unknown order reason {reason!r}; expected one of {get_args(OrderReason)}"
        )
    return cast(OrderReason, reason)


def _ceil_qty(qty: float, lot_step: float) -> float:
    """Round a quantity up to the lot step."""
    if lot_step <= 0:
        return max(qty, 0.0)
    return max(math.ceil(qty / lot_step - 1e-9) * lot_step, 0.0)


def _sorted_orders(orders: Iterable[OrderIntent]) -> list[OrderIntent]:
    """Largest notional first, then by symbol: the deterministic output order."""
    return sorted(orders, key=lambda o: (-o.notional, o.symbol))


def current_weights(
    positions: Mapping[str, float], prices: Mapping[str, float], equity: float
) -> dict[str, float]:
    """Weight of each open long position at its reference price (empty when equity is not positive).

    Args:
        positions: Symbol -> current quantity.
        prices: Symbol -> reference price.
        equity: Current equity.

    Returns:
        Symbol -> weight, for positions with a usable price.
    """
    if not equity > 0:
        return {}
    out: dict[str, float] = {}
    for s, q in positions.items():
        p = _price(prices, s)
        if q > 0 and p is not None:
            out[s] = q * p / equity
    return out


# --------------------------------------------------------------------------- weight steps


def clamp_negatives(targets: Mapping[str, float]) -> tuple[dict[str, float], list[str]]:
    """Step 1: long-only. Drop negative weights and count them as clamped shorts.

    Zero weights and weights that are not finite numbers are left out without being counted.

    Args:
        targets: Strategy target weights.

    Returns:
        The positive weights, and the symbols whose negative weight was clamped.
    """
    kept: dict[str, float] = {}
    clamped: list[str] = []
    for s in sorted(targets):
        w = float(targets[s])
        if w < 0:
            clamped.append(s)
        elif w > 0 and math.isfinite(w):
            kept[s] = w
    return kept, clamped


def size_weights(
    weights: Mapping[str, float], cfg: RiskConfig, vols: Mapping[str, float] | None = None
) -> tuple[dict[str, float], list[str], bool]:
    """Step 2: size with ``cfg.sizing``, then cap the gross at ``cfg.max_gross_exposure``.

    ``fixed_fraction`` uses the weights as given; ``vol_target`` uses
    ``(target_vol / n) / vol_i`` capped at ``max_weight_per_symbol`` (see
    :func:`kestrel.risk.sizing.vol_target_weights`). Either way the gross is then scaled down pro
    rata to at most ``max_gross_exposure``.

    Args:
        weights: Positive weights from step 1.
        cfg: Risk config.
        vols: Annualised realised volatility per symbol, for ``vol_target``.

    Returns:
        The sized weights, the symbols whose weight changed, and whether the gross cap scaled.
    """
    if cfg.sizing == "vol_target":
        pre = vol_target_weights(
            weights,
            vols or {},
            target_vol=cfg.target_vol,
            max_weight=cfg.max_weight_per_symbol,
        )
    else:
        pre = dict(weights)
    sized = scale_to_gross(pre, cfg.max_gross_exposure)
    gross_scaled = sum(pre.values()) > cfg.max_gross_exposure + _EPS
    changed = [s for s in sorted(sized) if sized[s] != weights.get(s)]
    return sized, changed, gross_scaled


def cap_per_symbol(
    weights: Mapping[str, float], max_weight: float
) -> tuple[dict[str, float], list[str]]:
    """Step 3: clamp each weight to ``max_weight``.

    Args:
        weights: Sized weights.
        max_weight: ``max_weight_per_symbol``.

    Returns:
        The capped weights and the symbols that were capped.
    """
    out: dict[str, float] = {}
    changed: list[str] = []
    for s in sorted(weights):
        w = weights[s]
        if w > max_weight:
            out[s] = max_weight
            changed.append(s)
        else:
            out[s] = w
    return out, changed


def scale_gross(
    weights: Mapping[str, float], max_gross: float
) -> tuple[dict[str, float], list[str]]:
    """Step 4: scale every weight down pro rata so the gross is at most ``max_gross``.

    Args:
        weights: Capped weights.
        max_gross: ``max_gross_exposure``.

    Returns:
        The scaled weights and the symbols whose weight changed (all of them, or none).
    """
    out = scale_to_gross(weights, max_gross)
    return out, [s for s in sorted(out) if out[s] != weights[s]]


def no_trade_band(
    weights: Mapping[str, float],
    current: Mapping[str, float],
    *,
    band: float,
    max_gross: float,
) -> tuple[dict[str, float], list[str]]:
    """Step 5 (I9, fixes D02): skip adjustments smaller than ``band``.

    An adjustment is skipped when ``|target_w - current_w| < band``, unless the target is 0 (full
    exits always go) or the current weight is 0 (entries always go). A skipped symbol keeps its
    current weight, so price drift can leave it up to ``band`` away from its target (and so up to
    ``band`` above ``max_weight_per_symbol``); no order ever takes a weight above its target.

    The gross limit always holds. If keeping drifted positions would put the post-trade gross
    above ``max_gross`` (because other symbols are bought up to target), top-ups of positions
    already held are deferred first (smallest first; the position stays below target, the safe
    side), then held positions furthest above their target are traded back to it. Entries always
    go. Once every top-up is deferred and every position above target is traded back, each
    weight is at most its step 4 target, whose gross is within the limit, so this always fits.

    Args:
        weights: Target weights after step 4.
        current: Current weights (see :func:`current_weights`).
        band: ``rebalance_band``; 0 turns the band off.
        max_gross: ``max_gross_exposure``.

    Returns:
        The weights to trade to (current weight for held symbols) and the held symbols.
    """
    out = dict(weights)
    if band <= 0:
        return out, []
    held: list[str] = []
    for s in sorted(weights):
        target, now = weights[s], current.get(s, 0.0)
        if target > 0 and now > 0 and abs(target - now) < band:
            out[s] = now
            held.append(s)
    gross = sum(out.values())
    # Over the limit: first defer top-ups (buys on a position already held), smallest first ...
    if gross > max_gross + _EPS:
        ups = sorted(
            (out[s] - current[s], s)
            for s in out
            if s not in held and current.get(s, 0.0) > 0 and out[s] > current[s]
        )
        for add, s in ups:
            if gross <= max_gross + _EPS:
                break
            out[s] = current[s]
            gross -= add
            held.append(s)
    # ... then trade held positions above their target back to it, largest excess first.
    if gross > max_gross + _EPS:
        for s in sorted(held, key=lambda x: (-(out[x] - weights[x]), x)):
            if gross <= max_gross + _EPS:
                break
            excess = out[s] - weights[s]
            if excess > 0:
                gross -= excess
                out[s] = weights[s]
                held.remove(s)
    return out, sorted(held)


# --------------------------------------------------------------------------- order steps


def delta_orders(
    weights: Mapping[str, float],
    *,
    held: Iterable[str],
    equity: float,
    positions: Mapping[str, float],
    prices: Mapping[str, float],
    reason: str = "signal",
) -> tuple[list[OrderIntent], frozenset[str]]:
    """Step 6: turn target weights into delta orders at the reference price (quantities unrounded).

    A symbol with a position and no target (or a zero target) is a full exit for its whole
    quantity. With ``reason="signal"``, an adjustment of an existing position is labelled
    ``rebalance``; entries and exits keep ``signal``. Symbols in ``held`` and symbols without a
    usable price get no order. Never sells more than is held.

    Args:
        weights: Weights to trade to (step 5 output).
        held: Symbols the band skipped.
        equity: Current equity.
        positions: Symbol -> current quantity.
        prices: Symbol -> reference price (last close).
        reason: Order reason label.

    Returns:
        The orders, and the symbols being fully exited.
    """
    label = _order_reason(reason)
    skip = set(held)
    orders: list[OrderIntent] = []
    exits: set[str] = set()
    symbols = set(weights) | {s for s, q in positions.items() if q > 0}
    for s in sorted(symbols - skip):
        price = _price(prices, s)
        if price is None:
            continue
        held_qty = max(positions.get(s, 0.0), 0.0)
        target_qty = max(weights.get(s, 0.0) * equity / price, 0.0)
        if target_qty <= 0:
            if held_qty > 0:
                orders.append(OrderIntent(s, "sell", held_qty, price, label))
                exits.add(s)
            continue
        delta = target_qty - held_qty  # >= -held_qty because target_qty >= 0
        if delta == 0:
            continue
        side: Side = "buy" if delta > 0 else "sell"
        r: OrderReason = "rebalance" if label == "signal" and held_qty > 0 else label
        orders.append(OrderIntent(s, side, abs(delta), price, r))
    return orders, frozenset(exits)


def round_lots(
    orders: Iterable[OrderIntent],
    *,
    meta: Mapping[str, MarketMeta],
    positions: Mapping[str, float],
    exits: frozenset[str] = frozenset(),
) -> tuple[list[OrderIntent], list[str]]:
    """Step 7: round quantities to the lot step so no order overshoots its target.

    Buys round down. Partial sells round up, never above the held quantity, so the weight left
    is at most the target; one that rounds up to the whole position is relabelled from
    ``rebalance`` to ``signal`` (it closes the position). Full exits keep the exact held quantity
    (rounding never leaves dust behind).

    Args:
        orders: Step 6 orders.
        meta: Symbol -> market metadata (defaults when missing).
        positions: Symbol -> current quantity.
        exits: Symbols being fully exited.

    Returns:
        The rounded orders, and the symbols whose order rounded to zero and was dropped.
    """
    out: list[OrderIntent] = []
    dropped: list[str] = []
    for o in orders:
        m = _meta(meta, o.symbol)
        reason = o.reason
        if o.symbol in exits:
            qty = o.qty
        elif o.side == "buy":
            qty = m.round_qty(o.qty)
        else:
            held_qty = max(positions.get(o.symbol, 0.0), 0.0)
            qty = min(_ceil_qty(o.qty, m.lot_step), held_qty)
            if reason == "rebalance" and qty >= held_qty:
                reason = "signal"  # rounding up closed the position: it is an exit now
        if qty <= 0:
            dropped.append(o.symbol)
            continue
        out.append(OrderIntent(o.symbol, o.side, qty, o.est_price, reason))
    return out, dropped


def drop_below_min_notional(
    orders: Iterable[OrderIntent], *, meta: Mapping[str, MarketMeta]
) -> tuple[list[OrderIntent], list[str]]:
    """Step 8: drop orders below the market's minimum notional.

    This includes a full exit of a position worth less than the minimum: no venue accepts that
    order, so sending it every bar would only fail (and, live, could count toward the adapter
    error streak). The pipeline reports such a position as dust left in place.

    Args:
        orders: Step 7 orders.
        meta: Symbol -> market metadata (defaults when missing).

    Returns:
        The kept orders and the symbols whose order was dropped.
    """
    kept: list[OrderIntent] = []
    dropped: list[str] = []
    for o in orders:
        if o.notional < _meta(meta, o.symbol).min_notional:
            dropped.append(o.symbol)
        else:
            kept.append(o)
    return kept, dropped


def _fit_buys_to_gross(
    orders: Iterable[OrderIntent],
    *,
    positions: Mapping[str, float],
    prices: Mapping[str, float],
    equity: float,
    max_gross: float,
    meta: Mapping[str, MarketMeta],
) -> tuple[list[OrderIntent], list[str]]:
    """Step 8, continued: scale buys down pro rata so the orders keep the gross within the limit.

    Steps 5 to 7 keep the weights traded to within ``max_gross``, but a sell dropped below the
    minimum notional (dust above all, which cannot be sold) leaves its position in place, and
    buys elsewhere would then take the gross above the limit. Buys are scaled down pro rata by
    that excess, rounded down to the lot step, and dropped below the minimum notional.

    Args:
        orders: Orders kept by :func:`drop_below_min_notional`.
        positions: Symbol -> current quantity.
        prices: Symbol -> reference price (positions without a usable one cannot be valued).
        equity: Current equity.
        max_gross: ``max_gross_exposure``.
        meta: Symbol -> market metadata (defaults when missing).

    Returns:
        The orders, and the symbols whose buy was scaled down or dropped.
    """
    orders = list(orders)
    buys = sum(o.notional for o in orders if o.side == "buy")
    if buys <= 0:  # no buys (a buy exists only when equity > 0)
        return orders, []
    after = {s: max(q, 0.0) for s, q in positions.items()}
    for o in orders:
        after[o.symbol] = after.get(o.symbol, 0.0) + (o.qty if o.side == "buy" else -o.qty)
    priced = ((q, _price(prices, s)) for s, q in after.items())
    excess = sum(q * p for q, p in priced if p is not None and q > 0) / equity - max_gross
    if excess <= _EPS:
        return orders, []
    keep = max(1.0 - excess * equity / buys, 0.0)
    out: list[OrderIntent] = []
    cut: list[str] = []
    for o in orders:
        if o.side == "buy":
            m = _meta(meta, o.symbol)
            cut.append(o.symbol)
            qty = m.round_qty(o.qty * keep)
            if qty <= 0 or qty * o.est_price < m.min_notional:
                continue
            o = OrderIntent(o.symbol, "buy", qty, o.est_price, o.reason)
        out.append(o)
    return out, cut


def cap_order_count(
    orders: Iterable[OrderIntent], max_orders: int
) -> tuple[list[OrderIntent], list[str]]:
    """Step 9: keep at most ``max_orders`` orders, dropping the smallest.

    Buys are dropped before sells (smallest notional first within each side): a dropped buy can
    only lower exposure, while a dropped sell could leave a weight or the gross above its limit.

    Args:
        orders: Step 8 orders.
        max_orders: ``max_orders_per_bar``.

    Returns:
        The kept orders, largest notional first, and the symbols whose order was dropped.
    """
    ranked = sorted(orders, key=lambda o: (o.side == "buy", -o.notional, o.symbol))
    kept, dropped = ranked[: max(max_orders, 0)], ranked[max(max_orders, 0) :]
    return _sorted_orders(kept), sorted(o.symbol for o in dropped)


# --------------------------------------------------------------------------- the pipeline


def apply_limits(
    targets: Mapping[str, float],
    *,
    equity: float,
    positions: Mapping[str, float],
    prices: Mapping[str, float],
    meta: Mapping[str, MarketMeta],
    cfg: RiskConfig,
    reason: str = "signal",
    vols: Mapping[str, float] | None = None,
) -> tuple[list[OrderIntent], LimitReport]:
    """Run the whole pipeline (:data:`PIPELINE_STEPS`, in order) on one bar's targets.

    Pure: the same inputs give the same orders and report. ``RiskEngine.targets_to_orders`` calls
    this unless the engine is halted.

    Args:
        targets: Strategy target weights (negative values are clamped and counted).
        equity: Current equity.
        positions: Symbol -> current quantity.
        prices: Symbol -> reference price (last close).
        meta: Symbol -> market metadata (defaults when missing).
        cfg: Risk config.
        reason: Order reason label.
        vols: Annualised realised volatility per symbol, for ``vol_target`` sizing.

    Returns:
        Orders sorted largest notional first, at most ``cfg.max_orders_per_bar``, and the report.
    """
    report = LimitReport()
    rules: dict[str, list[str]] = {}

    def done(step: str, symbols: Iterable[str] = ()) -> None:
        report.steps.append(step)
        for s in symbols:
            rules.setdefault(s, []).append(step)

    weights, clamped = clamp_negatives(targets)
    report.clamped_shorts = len(clamped)
    done("clamp_negatives", clamped)

    sized, resized, gross_scaled = size_weights(weights, cfg, vols)
    report.scaled_gross = gross_scaled
    done("size", resized)

    weights, capped = cap_per_symbol(sized, cfg.max_weight_per_symbol)
    report.clamped_weights = len(capped)
    done("cap_per_symbol", capped)

    weights, scaled = scale_gross(weights, cfg.max_gross_exposure)
    report.scaled_gross = report.scaled_gross or bool(scaled)
    done("scale_gross", scaled)

    current = current_weights(positions, prices, equity)
    weights, held = no_trade_band(
        weights, current, band=cfg.rebalance_band, max_gross=cfg.max_gross_exposure
    )
    report.held_by_band = len(held)
    done("no_trade_band", held)

    orders, exits = delta_orders(
        weights, held=held, equity=equity, positions=positions, prices=prices, reason=reason
    )
    done("delta_orders")

    orders, zeroed = round_lots(orders, meta=meta, positions=positions, exits=exits)
    done("lot_rounding", zeroed)

    orders, small = drop_below_min_notional(orders, meta=meta)
    dust = [s for s in small if s in exits]
    report.dropped_small = len(small) - len(dust)
    report.dust_left = len(dust)
    if dust:
        report.notes.append(f"dust below the minimum notional left in place: {', '.join(dust)}")
    orders, cut = _fit_buys_to_gross(
        orders,
        positions=positions,
        prices=prices,
        equity=equity,
        max_gross=cfg.max_gross_exposure,
        meta=meta,
    )
    if cut:
        report.scaled_gross = True
        report.notes.append(
            f"buys scaled down to keep the gross within the limit: {', '.join(cut)}"
        )
    done("min_notional", sorted({*small, *cut}))

    orders, excess = cap_order_count(orders, cfg.max_orders_per_bar)
    report.dropped_excess = len(excess)
    done("max_orders_per_bar", excess)

    no_price = sorted(
        s
        for s in set(weights) | {s for s, q in positions.items() if q > 0}
        if _price(prices, s) is None
    )
    for s in no_price:
        rules.setdefault(s, []).append(NO_PRICE)
    if no_price:
        report.notes.append(f"no usable price, not traded: {', '.join(no_price)}")

    report.rows = _rows(targets, sized, current, orders, positions, prices, equity, rules)
    return orders, report


def _rows(
    targets: Mapping[str, float],
    sized: Mapping[str, float],
    current: Mapping[str, float],
    orders: list[OrderIntent],
    positions: Mapping[str, float],
    prices: Mapping[str, float],
    equity: float,
    rules: Mapping[str, list[str]],
) -> list[LimitRow]:
    by_symbol = {o.symbol: o for o in orders}
    symbols = set(targets) | set(sized) | {s for s, q in positions.items() if q > 0}
    rows: list[LimitRow] = []
    for s in sorted(symbols):
        price = _price(prices, s)
        now = current.get(s, 0.0)
        final = now
        o = by_symbol.get(s)
        if o is not None and price is not None and equity > 0:
            held_qty = max(positions.get(s, 0.0), 0.0)
            post = held_qty + o.qty if o.side == "buy" else held_qty - o.qty
            final = max(post, 0.0) * price / equity
        rows.append(
            {
                "symbol": s,
                "raw": float(targets.get(s, 0.0)),
                "sized": float(sized.get(s, 0.0)),
                "current": float(now),
                "final": float(final),
                "rules": list(rules.get(s, [])),
            }
        )
    return rows


# --------------------------------------------------------------------------- older entry points


def clamp_weights(
    targets: Mapping[str, float], cfg: RiskConfig, report: LimitReport
) -> dict[str, float]:
    """Clamp negatives to 0, cap per symbol, and scale gross exposure pro rata (steps 1, 3, 4).

    Kept for callers of the pre-pipeline API; :func:`apply_limits` is the full pipeline.
    """
    weights, clamped = clamp_negatives(targets)
    report.clamped_shorts += len(clamped)
    weights, capped = cap_per_symbol(weights, cfg.max_weight_per_symbol)
    report.clamped_weights += len(capped)
    weights, scaled = scale_gross(weights, cfg.max_gross_exposure)
    report.scaled_gross = report.scaled_gross or bool(scaled)
    return weights


def weights_to_orders(
    weights: Mapping[str, float],
    *,
    equity: float,
    positions: Mapping[str, float],
    prices: Mapping[str, float],
    meta: Mapping[str, MarketMeta],
    cfg: RiskConfig,
    report: LimitReport,
    reason: str = "signal",
) -> list[OrderIntent]:
    """Turn target weights into orders: steps 6 to 9, without the no-trade band.

    Kept for callers of the pre-pipeline API; :func:`apply_limits` is the full pipeline.

    Args:
        weights: Post-clamp target weights.
        equity: Current equity.
        positions: Symbol -> current quantity.
        prices: Symbol -> reference price (last close).
        meta: Symbol -> market metadata.
        cfg: Risk config.
        report: Mutated with what was dropped.
        reason: Order reason label.

    Returns:
        Orders sorted largest-notional first, at most ``cfg.max_orders_per_bar``.
    """
    orders, exits = delta_orders(
        weights, held=(), equity=equity, positions=positions, prices=prices, reason=reason
    )
    orders, _ = round_lots(orders, meta=meta, positions=positions, exits=exits)
    orders, small = drop_below_min_notional(orders, meta=meta)
    report.dropped_small += len(small)
    orders, excess = cap_order_count(orders, cfg.max_orders_per_bar)
    report.dropped_excess += len(excess)
    return orders
