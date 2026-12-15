"""Cost stress (I2): re-run at 2x fees and slippage; flag when the edge disappears."""

from __future__ import annotations

import pytest

from kestrel.validation.cost_stress import cost_stress, cost_stress_flag, stressed_config
from tests.helpers import make_run_config


def test_stressed_config_multiplies_fees_and_the_whole_slippage_curve() -> None:
    cfg = make_run_config(
        backtest={
            "fees": {"rate_bps": 10.0},
            "slippage": {"base_bps": 2.0, "impact_k": 0.5, "cap_bps": 50.0},
        }
    )
    before = cfg.model_dump()
    out = stressed_config(cfg, 2.0)
    assert out.backtest.fees.rate_bps == 20.0
    assert out.backtest.slippage.base_bps == 4.0
    assert out.backtest.slippage.impact_k == 1.0
    assert out.backtest.slippage.cap_bps == 100.0
    assert cfg.model_dump() == before  # the original is not changed
    # Nothing else moves.
    a, b = cfg.model_dump(), out.model_dump()
    for section in (a, b):
        section["backtest"].pop("fees")
        section["backtest"].pop("slippage")
    assert a == b
    assert out.backtest.max_participation == cfg.backtest.max_participation


def test_multiplier_of_three() -> None:
    cfg = make_run_config()
    out = stressed_config(cfg, 3.0)
    assert out.backtest.fees.rate_bps == pytest.approx(3 * cfg.backtest.fees.rate_bps)
    assert out.backtest.slippage.cap_bps == pytest.approx(3 * cfg.backtest.slippage.cap_bps)


@pytest.mark.parametrize(
    ("base", "stressed", "flag"),
    [
        (0.8, 0.5, "ok"),
        (0.8, 0.4, "ok"),  # exactly half the base is not below half
        (0.8, 0.39, "caution"),
        (0.8, 0.0, "caution"),
        (0.8, -0.1, "fail"),  # a positive Sharpe turned negative: the edge is gone
        (0.8, None, "caution"),  # the stressed run could not run
        (0.8, 1.2, "ok"),
        (0.0, -0.5, "ok"),  # no positive edge for costs to remove (it fails elsewhere)
        (-0.2, -0.9, "ok"),
        (None, -0.9, "ok"),
        (None, None, "ok"),
    ],
)
def test_flag_rules(base: float | None, stressed: float | None, flag: str) -> None:
    assert cost_stress_flag(base, stressed) == flag


def test_report_section() -> None:
    assert cost_stress(2, 0.8, -0.1) == {
        "multiplier": 2.0,
        "sharpe_base": 0.8,
        "sharpe_stressed": -0.1,
        "flag": "fail",
    }
    section = cost_stress(2.0, 1.0, None)
    assert section["flag"] == "caution"
    assert isinstance(section["multiplier"], float)
