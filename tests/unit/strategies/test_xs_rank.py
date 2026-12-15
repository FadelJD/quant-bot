"""``xs_rank`` checks that never construct the strategy, so the unit tier never imports LightGBM
(spec 8, plan 05 lane B): the embargo arithmetic, the rank IC, the missing-extra message and the
parameter schema.

Everything that builds a training set or fits a model is in
``tests/integration/strategies/test_xs_rank_training.py`` (tiny universes, 10 boosting rounds).
"""

from __future__ import annotations

import importlib.util
import sys
from typing import Any

import numpy as np
import pytest

from kestrel.errors import ConfigError
from kestrel.features import cross_sectional_outputs, outputs_of
from kestrel.strategies import STRATEGIES
from kestrel.strategies.base import build_strategy
from kestrel.strategies.xs_rank import (
    BASE_FEATURES,
    CROSS_SECTIONAL,
    FEATURE_COLS,
    XsRank,
    ml_available,
    rank_ic,
    usable_rows,
)

# --------------------------------------------------------------------------- embargo


@pytest.mark.parametrize(
    ("n", "h", "usable"),
    [(100, 20, 60), (101, 20, 61), (41, 20, 1), (40, 20, 0), (39, 20, 0), (0, 5, 0), (12, 1, 10)],
)
def test_usable_rows(n: int, h: int, usable: int) -> None:
    """Rows ``0 .. n - 1 - 2h`` train a model at row ``n - 1``: ``max(n - 2h, 0)`` of them."""
    assert usable_rows(n, h) == usable


# --------------------------------------------------------------------------- rank IC


def test_rank_ic_per_timestamp() -> None:
    ts = np.array([0, 0, 0, 1, 1, 1])
    assert rank_ic(ts, np.array([1.0, 2, 3, 3, 2, 1]), np.array([10.0, 20, 30, 10, 20, 30])) == [
        1.0,
        -1.0,
    ]
    # A constant prediction has no correlation: that timestamp is skipped.
    assert rank_ic(np.array([0, 0, 1, 1]), np.array([1.0, 1, 1, 2]), np.array([1.0, 2, 1, 2])) == [
        1.0
    ]
    empty = np.array([], dtype=float)
    assert rank_ic(empty, empty, empty) == []


# --------------------------------------------------------------------------- the [ml] extra


def test_missing_lightgbm_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "lightgbm", None)  # import fails as if not installed
    assert not ml_available() and not XsRank.available()
    with pytest.raises(ConfigError) as err:
        build_strategy("xs_rank")
    msg = str(err.value)
    assert msg.startswith("strategy xs_rank needs LightGBM: install kestrel[ml]")
    assert "(pip install 'kestrel[ml]')" in msg and "import failed:" in msg


def test_a_broken_install_counts_as_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(name: str, package: str | None = None) -> None:
        raise ValueError(f"{name}.__spec__ is None")

    monkeypatch.setattr(importlib.util, "find_spec", broken)
    assert not ml_available()


def test_with_the_extra_installed_the_strategy_is_available() -> None:
    assert ml_available() and XsRank.available() and XsRank.extra == "ml"
    assert not XsRank.description.startswith("needs")
    assert STRATEGIES["xs_rank"] is XsRank


# --------------------------------------------------------------------------- params and inputs


def test_params_have_descriptions_ranges_and_defaults() -> None:
    props = XsRank.schema()["properties"]
    assert len(props) == 10 and XsRank.schema_problems() == []
    defaults = {k: v["default"] for k, v in props.items()}
    assert defaults == {
        "horizon": 20,
        "retrain_every": 60,
        "rebalance_every": 5,
        "top_k": 5,
        "min_train_bars": 250,
        "n_estimators": 200,
        "learning_rate": 0.05,
        "num_leaves": 15,
        "seed": 42,
        "model_dir": "artifacts/models",
    }
    assert "backtest.seed" in props["seed"]["description"]


@pytest.mark.parametrize(
    "bad",
    [
        {"horizon": 0},
        {"top_k": 0},
        {"seed": -1},
        {"retrain_every": 10_000},
        {"learning_rate": 0},
        {"model_dir": ""},
        {"colour": "red"},
    ],
)
def test_bad_params_are_a_config_error(bad: dict[str, Any]) -> None:
    with pytest.raises(ConfigError, match="invalid params for strategy 'xs_rank'") as err:
        build_strategy("xs_rank", bad)
    assert f"  {next(iter(bad))}:" in str(err.value)


def test_model_inputs_are_registry_features_and_their_cross_sectional_ranks() -> None:
    assert BASE_FEATURES == ("ret_5", "ret_20", "ret_60", "vol_20", "vol_60", "volz_20")
    assert XsRank.cross_sectional == CROSS_SECTIONAL
    assert CROSS_SECTIONAL == ("ret_5", "ret_20", "ret_60", "vol_20", "vol_60")
    produced = set(outputs_of(BASE_FEATURES)) | set(cross_sectional_outputs(CROSS_SECTIONAL))
    assert set(FEATURE_COLS) == produced and len(FEATURE_COLS) == 16
