"""The overfit pattern: implausible numbers and memorised dates (plan 03a item 8)."""

from __future__ import annotations

import pytest

from kestrel.config import ValidationConfig
from kestrel.validation.overfit import (
    IMPLAUSIBLE_MIN_ROUND_TRIPS,
    MEMORISATION_MIN_SHARPE,
    implausibility,
    memorisation,
    memorisation_block,
)

V = ValidationConfig()


def test_thresholds() -> None:
    assert V.max_plausible_sharpe == 5.0
    assert V.max_plausible_hit_rate == 0.90
    assert V.memorisation_retention == 0.25
    assert IMPLAUSIBLE_MIN_ROUND_TRIPS == 30
    assert MEMORISATION_MIN_SHARPE == 1.0


def test_sharpe_above_the_ceiling_is_implausible() -> None:
    flagged, reason = implausibility(13.0124, 0.6, 3082, V)
    assert flagged is True
    assert reason == (
        "annualised Sharpe 13.01 is above the plausibility ceiling of 5.00; lookahead or "
        "memorised dates are the usual cause"
    )
    assert implausibility(5.0, 0.6, 100, V) == (False, "")  # at the ceiling is plausible
    assert implausibility(5.01, 0.6, 3, V)[0] is True  # the Sharpe test needs no trade count


def test_hit_rate_above_the_ceiling_over_enough_round_trips_is_implausible() -> None:
    flagged, reason = implausibility(1.2, 0.95, 30, V)
    assert flagged is True
    assert reason == (
        "hit rate 95% over 30 round trips is above the plausibility ceiling of 90%; lookahead "
        "or memorised dates are the usual cause"
    )
    assert implausibility(1.2, 0.95, 29, V) == (False, "")  # too few round trips to judge
    assert implausibility(1.2, 0.90, 500, V) == (False, "")  # at the ceiling is plausible


def test_thresholds_come_from_the_config() -> None:
    strict = ValidationConfig(max_plausible_sharpe=2.0, max_plausible_hit_rate=0.6)
    assert implausibility(2.5, 0.5, 10, strict)[1].startswith("annualised Sharpe 2.50")
    assert "ceiling of 60%" in implausibility(1.0, 0.7, 40, strict)[1]


def test_memorised_edge_is_flagged() -> None:
    m = memorisation(13.0, [-0.9, -1.5, -1.7, -0.93, -0.8], V)
    assert m["flagged"] is True
    assert m["original_sharpe"] == 13.0
    assert m["resampled_sharpes"] == [-0.9, -1.5, -1.7, -0.93, -0.8]
    assert m["retained"] == pytest.approx(-0.93 / 13.0)
    assert m["reason"] == (
        "Sharpe falls from 13.00 to a median of -0.93 on block-resampled price paths (-7% kept, "
        "minimum 25%); the edge is tied to the calendar, not to price behaviour"
    )


def test_an_edge_that_survives_resampling_is_not_flagged() -> None:
    m = memorisation(2.0, [1.9, 2.1, None, 1.8], V)
    assert m["flagged"] is False
    assert m["retained"] == pytest.approx(1.9 / 2.0)  # median of the valid runs
    assert m["reason"] == ""
    assert m["resampled_sharpes"] == [1.9, 2.1, None, 1.8]


@pytest.mark.parametrize(
    ("original", "resampled", "retained", "flagged"),
    [
        (2.0, [0.5], 0.25, False),  # keeps exactly the minimum
        (2.0, [0.49], 0.245, True),
        (1.0, [0.0], 0.0, False),  # needs an original Sharpe above 1.0
        (1.01, [0.0], 0.0, True),
        (0.0, [-1.0], None, False),  # nothing to keep
        (-0.5, [-1.0], None, False),
        (3.0, [], None, False),  # no resampled run
        (3.0, [None, None], None, False),  # every resampled run failed
    ],
)
def test_memorisation_rules(
    original: float,
    resampled: list[float | None],
    retained: float | None,
    flagged: bool,
) -> None:
    m = memorisation(original, resampled, V)
    assert m["flagged"] is flagged
    if retained is None:
        assert m["retained"] is None
    else:
        assert m["retained"] == pytest.approx(retained)
    assert (m["reason"] != "") is flagged


@pytest.mark.parametrize(
    ("bars", "block", "expected"), [(1461, 20, 365), (60, 20, 20), (0, 20, 20), (3, 0, 1)]
)
def test_memorisation_block_is_a_quarter_of_the_bars_at_least_the_bootstrap_block(
    bars: int, block: int, expected: int
) -> None:
    assert memorisation_block(bars, ValidationConfig(bootstrap_block=block)) == expected
