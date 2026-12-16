"""The no-trade band (I9, which closes D02): weight drift inside the band is not re-traded.

``|target_w - current_w| < risk.rebalance_band`` (0.02 by default, decision B08) skips the
adjustment, unless the target is 0 (full exits always go) or the current weight is 0 (entries
always go). The gross limit still holds: top-ups are deferred first, then held positions above
target are traded back to it.

D02 was ``sma_cross`` making 3 617 trades on 5 symbols in 4 years because every bar re-traded the
drift of every held weight. The two ``test_d02_*`` tests fail if that comes back.
"""

from __future__ import annotations

import random

import pytest

from kestrel.config import RiskConfig
from kestrel.risk import LimitReport, apply_limits
from kestrel.risk.limits import no_trade_band
from kestrel.types import OrderIntent
from tests.unit.risk.books import EQUITY, book, by_symbol, post_quantities, post_weights, row

BAND = RiskConfig()


def _orders(
    held: dict[str, float], targets: dict[str, float], cfg: RiskConfig = BAND
) -> tuple[list[OrderIntent], LimitReport, dict[str, float], dict[str, float]]:
    positions, prices, meta = book({**dict.fromkeys(targets, 0.0), **held})
    orders, report = apply_limits(
        targets, equity=EQUITY, positions=positions, prices=prices, meta=meta, cfg=cfg
    )
    return orders, report, positions, prices


# --------------------------------------------------------------------------- D02


def test_d02_drift_inside_the_band_is_not_retraded() -> None:
    assert RiskConfig().rebalance_band == 0.02  # decision B08
    targets = {"A": 0.25, "B": 0.25, "C": 0.20}
    held = {"A": 0.24, "B": 0.26, "C": 0.20}  # one point of drift each way
    orders, report, _, _ = _orders(held, targets)
    assert orders == []
    assert report.held_by_band == 3
    assert row(report, "A")["rules"] == ["no_trade_band"]
    # The same book with the band off re-trades both drifts: the D02 behaviour.
    off, _, _, _ = _orders(held, targets, RiskConfig(rebalance_band=0.0))
    assert {o.symbol for o in off} == {"A", "B"}


def test_d02_constant_targets_on_drifting_prices_trade_rarely() -> None:
    """Four symbols held at a constant 0.25 while prices random-walk (2% a bar) for 250 bars.

    Without the band every symbol drifts and is re-traded on almost every bar (D02); with the
    default band a symbol trades only when its weight has drifted 2 points from target.
    """

    def simulate(band: float) -> int:
        rng = random.Random(2026_12_15)
        cfg = RiskConfig(rebalance_band=band)
        symbols = ["A", "B", "C", "D"]
        prices = dict.fromkeys(symbols, 100.0)
        positions: dict[str, float] = {}
        cash, n_orders = EQUITY, 0
        meta = book(dict.fromkeys(symbols, 0.0))[2]
        for _ in range(250):
            prices = {s: p * (1.0 + rng.gauss(0.0, 0.02)) for s, p in prices.items()}
            equity = cash + sum(q * prices[s] for s, q in positions.items())
            orders, _ = apply_limits(
                dict.fromkeys(symbols, 0.25),
                equity=equity,
                positions=positions,
                prices=prices,
                meta=meta,
                cfg=cfg,
            )
            for o in orders:
                cash += -o.notional if o.side == "buy" else o.notional
            positions = post_quantities(orders, positions)
            n_orders += len(orders)
        return n_orders

    without_band, with_band = simulate(0.0), simulate(0.02)
    assert without_band >= 4 * 240  # every symbol, (nearly) every bar
    assert with_band * 10 <= without_band, (without_band, with_band)


# --------------------------------------------------------------------------- the band rule


def test_drift_beyond_the_band_trades_back_to_target() -> None:
    orders, _, positions, prices = _orders({"A": 0.20, "B": 0.25}, {"A": 0.25, "B": 0.25})
    assert [(o.symbol, o.side) for o in orders] == [("A", "buy")]
    after = post_weights(orders, positions, prices, EQUITY)
    assert after["A"] == pytest.approx(0.25)


@pytest.mark.parametrize(("current", "trades"), [(0.231, False), (0.229, True)])
def test_band_edge(current: float, trades: bool) -> None:
    orders, _, _, _ = _orders({"A": current}, {"A": 0.25})
    assert bool(orders) is trades


def test_entries_and_exits_always_go_however_small() -> None:
    orders, _, positions, _ = _orders({"A": 0.25, "E": 0.01}, {"A": 0.25, "D": 0.01})
    assert by_symbol(orders) == {
        "D": ("buy", pytest.approx(10.0), "signal"),  # entry of 0.01 * 100 000 / 100
        "E": ("sell", positions["E"], "signal"),  # exit of the whole position
    }


def test_a_zero_target_exits_even_inside_the_band() -> None:
    orders, _, positions, _ = _orders({"A": 0.01}, {"A": 0.0})
    assert by_symbol(orders) == {"A": ("sell", positions["A"], "signal")}


def test_band_off_retrades_every_drift() -> None:
    orders, report, _, _ = _orders({"A": 0.249}, {"A": 0.25}, RiskConfig(rebalance_band=0.0))
    assert [o.symbol for o in orders] == ["A"]
    assert report.held_by_band == 0
    assert no_trade_band({"A": 0.25}, {"A": 0.249}, band=0.0, max_gross=1.0) == ({"A": 0.25}, [])


def test_drift_above_the_cap_inside_the_band_is_left_but_never_bought() -> None:
    # A drifted to 0.26 against a 0.25 cap and target: inside the band, so it is left alone
    # (decision 2 of 02d); no order ever takes a weight above its target.
    orders, report, _, _ = _orders({"A": 0.26}, {"A": 0.40})
    assert orders == []
    assert row(report, "A")["rules"] == ["cap_per_symbol", "no_trade_band"]


# --------------------------------------------------------------------------- gross limit


def test_gross_pressure_defers_a_top_up() -> None:
    # A, B and C drifted to 0.26 (held by the band); D's top-up from 0.20 to 0.25 would take
    # the gross to 1.03, so it is deferred and nothing trades.
    targets = dict.fromkeys("ABCD", 0.25)
    orders, report, _, _ = _orders({"A": 0.26, "B": 0.26, "C": 0.26, "D": 0.20}, targets)
    assert orders == []
    assert report.held_by_band == 4


def test_gross_pressure_from_an_entry_trims_held_positions_above_target() -> None:
    targets = dict.fromkeys("ABCD", 0.25)
    orders, _, positions, prices = _orders({"A": 0.26, "B": 0.26, "C": 0.26}, targets)
    after = post_weights(orders, positions, prices, EQUITY)
    assert by_symbol(orders)["D"][:1] == ("buy",)
    assert sum(after.values()) <= 1.0 + 1e-9


def test_top_ups_are_deferred_smallest_first_until_the_gross_fits() -> None:
    # A is held by the band at 0.44 (target 0.40). Top-ups: B +0.06 and D +0.15. Deferring B
    # alone brings the gross from 1.04 to 0.98, so D still buys and nothing is trimmed.
    weights = {"A": 0.40, "B": 0.25, "D": 0.35}
    current = {"A": 0.44, "B": 0.19, "D": 0.20}
    out, held = no_trade_band(weights, current, band=0.05, max_gross=1.0)
    assert out == pytest.approx({"A": 0.44, "B": 0.19, "D": 0.35})
    assert held == ["A", "B"]


def test_when_deferring_is_not_enough_the_largest_excess_is_trimmed_first() -> None:
    # Held by the band: A 0.345 (+0.045) and B 0.34 (+0.04). C's top-up is deferred (gross 1.085
    # -> 1.025), still over, so A, the largest excess, goes back to target (0.98) and B stays.
    weights = {"A": 0.30, "B": 0.30, "C": 0.20, "E": 0.20}
    current = {"A": 0.345, "B": 0.34, "C": 0.14}
    out, held = no_trade_band(weights, current, band=0.05, max_gross=1.0)
    assert out == pytest.approx({"A": 0.30, "B": 0.34, "C": 0.14, "E": 0.20})
    assert held == ["B", "C"]
    assert sum(out.values()) <= 1.0


def test_a_single_trim_that_fits_ends_the_search() -> None:
    out, held = no_trade_band({"A": 0.5, "E": 0.5}, {"A": 0.53}, band=0.05, max_gross=1.0)
    assert (out, held) == ({"A": 0.5, "E": 0.5}, [])


def test_band_trims_only_positions_above_their_target() -> None:
    # Called directly with targets over the limit (step 4 never passes these): B sits below its
    # target, so trimming stops after A and the band never sells B below target to make room.
    out, held = no_trade_band({"A": 0.6, "B": 0.6}, {"A": 0.61, "B": 0.5}, band=0.2, max_gross=1.0)
    assert out == {"A": 0.6, "B": 0.5}
    assert held == ["B"]
