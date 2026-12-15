"""Position sizing (spec section 11): ``fixed_fraction`` and ``vol_target``, by hand.

``vol_target`` gives each of the ``n`` positive targets the weight whose volatility contribution
``w_i * vol_i`` is an equal share ``target_vol / n`` of the portfolio target, capped at
``max_weight_per_symbol``; the gross is then scaled pro rata to ``max_gross_exposure``.
"""

from __future__ import annotations

import math

import pytest

from kestrel.config import RiskConfig
from kestrel.risk import RiskEngine, apply_limits, size_fixed_fraction, size_vol_target
from kestrel.risk.limits import size_weights
from kestrel.risk.sizing import scale_to_gross, vol_target_weights
from tests.unit.risk.books import EQUITY, book

NAN, INF = float("nan"), float("inf")
SPEC = {"target_vol": 0.15, "max_weight": 0.25, "max_gross": 1.0}
"""The spec defaults: 15% portfolio volatility, 25% per symbol, 100% gross."""
SPEC_NO_GROSS = {"target_vol": 0.15, "max_weight": 0.25}


# --------------------------------------------------------------------------- fixed fraction


def test_fixed_fraction_uses_weights_as_given_within_the_gross_limit() -> None:
    assert size_fixed_fraction({"A": 0.3, "B": 0.2}, 1.0) == {"A": 0.3, "B": 0.2}


def test_fixed_fraction_scales_pro_rata_above_the_gross_limit() -> None:
    # 0.6 + 0.6 = 1.2 > 1.0: each is scaled by 1 / 1.2.
    assert size_fixed_fraction({"A": 0.6, "B": 0.6}, 1.0) == {"A": 0.5, "B": 0.5}
    sized = size_fixed_fraction({"A": 0.9, "B": 0.3}, 0.6)
    assert sized == pytest.approx({"A": 0.45, "B": 0.15})


def test_fixed_fraction_leaves_out_zero_and_negative_targets() -> None:
    assert size_fixed_fraction({"A": 0.5, "B": 0.0, "C": -0.1}, 1.0) == {"A": 0.5}


def test_scale_to_gross_leaves_weights_within_the_cap_alone() -> None:
    assert scale_to_gross({"A": 0.5, "B": 0.5}, 1.0) == {"A": 0.5, "B": 0.5}
    assert scale_to_gross({"A": 0.0}, 0.5) == {"A": 0.0}
    assert scale_to_gross({}, 1.0) == {}


# --------------------------------------------------------------------------- vol target


def test_vol_target_two_symbols_by_hand() -> None:
    # n = 2, so each symbol's share is 0.15 / 2 = 0.075 of annualised volatility:
    # A: 0.075 / 0.60 = 0.125; B: 0.075 / 0.30 = 0.25 (exactly the cap).
    sized = size_vol_target({"A": 0.5, "B": 0.5}, {"A": 0.6, "B": 0.3}, **SPEC)
    assert sized == pytest.approx({"A": 0.125, "B": 0.25})


def test_vol_target_three_symbols_each_contributes_an_equal_share() -> None:
    vols = {"A": 0.3, "B": 0.5, "C": 1.5}
    sized = size_vol_target({"A": 0.1, "B": 0.1, "C": 0.1}, vols, **SPEC)
    # 0.05 / 0.3, 0.05 / 0.5, 0.05 / 1.5
    assert sized == pytest.approx({"A": 1 / 6, "B": 0.1, "C": 1 / 30})
    for s, w in sized.items():
        assert w * vols[s] == pytest.approx(0.15 / 3)


def test_vol_target_ignores_the_size_of_the_raw_target() -> None:
    # Only membership matters when the volatility is known.
    small = size_vol_target({"A": 0.01, "B": 0.9}, {"A": 0.6, "B": 0.6}, **SPEC)
    assert small == pytest.approx({"A": 0.125, "B": 0.125})


def test_vol_target_caps_each_weight_at_max_weight_per_symbol() -> None:
    # 0.075 / 0.10 = 0.75 and 0.075 / 0.15 = 0.5, both above 0.25.
    sized = size_vol_target({"A": 0.5, "B": 0.5}, {"A": 0.1, "B": 0.15}, **SPEC)
    assert sized == {"A": 0.25, "B": 0.25}


def test_vol_target_scales_the_gross_pro_rata_after_the_cap() -> None:
    # Five symbols at 5% vol: 0.03 / 0.05 = 0.6, capped to 0.25, gross 1.25 scaled to 1.0.
    sized = size_vol_target(dict.fromkeys("ABCDE", 0.2), dict.fromkeys("ABCDE", 0.05), **SPEC)
    assert sized == pytest.approx(dict.fromkeys("ABCDE", 0.2))
    assert sum(sized.values()) == pytest.approx(1.0)


def test_vol_target_counts_only_positive_targets_in_n() -> None:
    sized = size_vol_target(
        {"A": 0.5, "B": 0.0, "C": -0.3},
        {"A": 0.3, "B": 0.3, "C": 0.3},
        target_vol=0.15,
        max_weight=1.0,
        max_gross=1.0,
    )
    assert sized == pytest.approx({"A": 0.5})  # n = 1: 0.15 / 0.3


@pytest.mark.parametrize("vol", [None, NAN, 0.0, -0.2])
def test_vol_target_unknown_volatility_keeps_the_raw_weight_capped(vol: float | None) -> None:
    vols = {"B": 0.3} if vol is None else {"A": vol, "B": 0.3}
    sized = vol_target_weights({"A": 0.1, "B": 0.5}, vols, target_vol=0.15, max_weight=0.25)
    assert sized == pytest.approx({"A": 0.1, "B": 0.25})
    capped = vol_target_weights({"A": 0.9}, {} if vol is None else {"A": vol}, **SPEC_NO_GROSS)
    assert capped == {"A": 0.25}


def test_vol_target_infinite_volatility_sizes_to_zero() -> None:
    assert vol_target_weights({"A": 0.5}, {"A": INF}, **SPEC_NO_GROSS) == {"A": 0.0}


def test_size_weights_reports_what_it_changed() -> None:
    fixed = RiskConfig()
    sized, changed, gross_scaled = size_weights({"A": 0.2, "B": 0.3}, fixed)
    assert (sized, changed, gross_scaled) == ({"A": 0.2, "B": 0.3}, [], False)
    sized, changed, gross_scaled = size_weights({"A": 0.7, "B": 0.7}, fixed)
    assert sized == {"A": 0.5, "B": 0.5}
    assert (changed, gross_scaled) == (["A", "B"], True)
    vt = RiskConfig(sizing="vol_target")
    sized, changed, gross_scaled = size_weights({"A": 0.5, "B": 0.25}, vt, {"A": 0.6, "B": 0.3})
    assert sized == pytest.approx({"A": 0.125, "B": 0.25})
    assert (changed, gross_scaled) == (["A"], False)


def test_size_weights_without_vols_falls_back_to_capped_raw_weights() -> None:
    sized, changed, _ = size_weights({"A": 0.5, "B": 0.1}, RiskConfig(sizing="vol_target"))
    assert sized == {"A": 0.25, "B": 0.1}
    assert changed == ["A"]


def test_pipeline_uses_vol_target_sizing_and_reports_it() -> None:
    positions, prices, meta = book({"A": 0.0, "B": 0.0})
    orders, report = apply_limits(
        {"A": 0.5, "B": 0.5},
        equity=EQUITY,
        positions=positions,
        prices=prices,
        meta=meta,
        cfg=RiskConfig(sizing="vol_target"),
        vols={"A": 0.6, "B": 0.3},
    )
    sized = {r["symbol"]: r["sized"] for r in report.rows}
    assert sized == pytest.approx({"A": 0.125, "B": 0.25})
    # 0.125 and 0.25 of 100 000 at 100: 125 and 250 units.
    assert sorted((o.symbol, o.side, round(o.qty, 6)) for o in orders) == [
        ("A", "buy", 125.0),
        ("B", "buy", 250.0),
    ]
    assert report.row("A") is not None and report.row("A")["rules"] == ["size"]  # type: ignore[index]


@pytest.mark.parametrize(("lookback", "expected"), [(20, ["vol_20"]), (30, ["vol_30"])])
def test_vol_target_requires_the_realised_vol_feature(lookback: int, expected: list[str]) -> None:
    engine = RiskEngine(RiskConfig(sizing="vol_target", vol_lookback=lookback), initial_equity=1.0)
    assert engine.required_features() == expected
    assert RiskEngine(RiskConfig(), initial_equity=1.0).required_features() == []


def test_vol_target_contribution_identity_holds_below_the_cap() -> None:
    vols = {"A": 0.45, "B": 0.9, "C": 0.6, "D": 1.2}
    sized = size_vol_target(dict.fromkeys(vols, 0.25), vols, **SPEC)
    contributions = {s: sized[s] * vols[s] for s in vols}
    assert all(math.isclose(c, 0.15 / 4) for c in contributions.values()), contributions
