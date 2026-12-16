"""Risk layer: sizing, hard limits, and the halt state. Sits between strategy and execution.

One component with veto power, used identically by the backtester and the live loop (spec
section 11). Every limit is enforced before an order exists, and the engine never executes
anything: it returns orders, including the ``risk_exit`` sells that flatten the book on a halt.

Order of operations (``RiskEngine.targets_to_orders`` runs ``apply_limits`` unless halted; each
step is a pure function in :mod:`kestrel.risk.limits` that returns what it changed):

1. ``clamp_negatives``: long-only; negative weights become 0 and count as ``clamped_shorts``.
2. ``size``: ``fixed_fraction`` (weights as given) or ``vol_target``
   (``(target_vol / n) / vol_i`` on 20-bar realised vol, capped at ``max_weight_per_symbol``),
   then the gross is scaled pro rata to at most ``max_gross_exposure``.
3. ``cap_per_symbol``: clamp each weight to ``max_weight_per_symbol``.
4. ``scale_gross``: scale every weight pro rata so the gross is at most ``max_gross_exposure``.
5. ``no_trade_band``: skip an adjustment when ``|target_w - current_w| < rebalance_band``
   (default 0.02), unless the target is 0 (full exits always go) or the current weight is 0
   (entries always go). The gross limit still holds: top-ups are deferred first, then held
   positions above target are trimmed (I9, D02).
6. ``delta_orders``: target weight minus current position, at the reference price.
7. ``lot_rounding``: buys round down, partial sells round up within the held quantity, full
   exits keep the exact quantity.
8. ``min_notional``: drop orders below the market's minimum notional; a position worth less
   than the minimum cannot be sold, so it is reported as dust and left in place. When a sell
   dropped here would leave the gross above ``max_gross_exposure``, buys are scaled down pro rata.
9. ``max_orders_per_bar``: keep at most ``max_orders_per_bar``, dropping the smallest (buys
   before sells).

``LimitReport`` lists, per symbol, the raw target, the sized weight, the final weight and the
rules that changed it. Halts return a :class:`Breach` (``daily_loss``, ``drawdown``,
``adapter_errors``, ``manual``); halting twice returns one breach, so the caller flattens once.
``RiskEngine.state()`` and ``load_state()`` carry peak and start-of-day equity across a restart.
"""

from kestrel.risk.breach import BREACH_KINDS, Breach, BreachKind
from kestrel.risk.engine import (
    EQUITIES_SESSION_TZ,
    STATE_SCHEMA_VERSION,
    HaltState,
    RiskEngine,
    session_tz_for,
)
from kestrel.risk.limits import PIPELINE_STEPS, LimitReport, LimitRow, apply_limits
from kestrel.risk.sizing import size_fixed_fraction, size_vol_target

__all__ = [
    "BREACH_KINDS",
    "EQUITIES_SESSION_TZ",
    "PIPELINE_STEPS",
    "STATE_SCHEMA_VERSION",
    "Breach",
    "BreachKind",
    "HaltState",
    "LimitReport",
    "LimitRow",
    "RiskEngine",
    "apply_limits",
    "session_tz_for",
    "size_fixed_fraction",
    "size_vol_target",
]
