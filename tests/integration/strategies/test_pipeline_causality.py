"""No lookahead anywhere between bars and targets (spec 7: "A feature at bar t may use data up to
and including bar t's close only"; spec 8: ``xs_rank`` trains "only on data strictly before the
prediction timestamp").

The causality guard truncates the input after each cut and, separately, scales every later row
by 1.37; outputs at or before the cut must not move. Here it runs on:

- every feature family at its example parameters (the unit tier covers small parameters);
- the full ``xs_rank`` feature pipeline, cross-sectional ranks included, with a late listing;
- each reference strategy's targets, built the way the engine builds them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from kestrel.features import FEATURES, FeatureBuilder, assert_causal, feature_fn, feature_name
from kestrel.strategies.base import build_strategy
from kestrel.strategies.xs_rank import BASE_FEATURES, CROSS_SECTIONAL
from tests.helpers import synthetic_frames
from tests.unit.features.test_indicators import random_ohlcv
from tests.unit.strategies.support import drive


@pytest.mark.parametrize("family", sorted(FEATURES))
def test_family_is_causal_at_its_example_parameters(family: str) -> None:
    spec = FEATURES[family]
    name = feature_name(family, spec.example)
    frame = random_ohlcv(n=330, seed=17)
    # From inside the lookback to the second-last row; both truncation and perturbation.
    assert_causal(feature_fn(name, per_year=252.0), frame, n_cuts=8)


def test_the_xs_rank_feature_pipeline_is_causal() -> None:
    frames = {
        "A": random_ohlcv(n=140, seed=1),
        "B": random_ohlcv(n=140, seed=2),
        "C": random_ohlcv(n=140, seed=3).iloc[30:],  # listed 30 bars later
    }

    def pipeline(fr: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
        built = FeatureBuilder(per_year=365.0).build(
            fr, list(BASE_FEATURES), timeframe="1d", cross_sectional=list(CROSS_SECTIONAL)
        )
        return {
            s: f.drop(columns=["open", "high", "low", "close", "volume"]) for s, f in built.items()
        }

    assert_causal(pipeline, frames, n_cuts=6, min_rows=40)


STRATEGY_PARAMS: dict[str, dict[str, Any]] = {
    "sma_cross": {"fast": 5, "slow": 20, "max_positions": 2},
    "boll_revert": {
        "window": 10,
        "k": 1.0,
        "rsi_window": 5,
        "rsi_entry": 45.0,
        "max_positions": 2,
        "weight_per_position": 0.5,
        "max_hold_bars": 4,
        "vol_regime_window": 5,
        "vol_regime_lookback": 20,
    },
    "xs_rank": {
        "horizon": 5,
        "retrain_every": 15,
        "rebalance_every": 3,
        "top_k": 2,
        "min_train_bars": 50,
        "n_estimators": 10,
        "num_leaves": 4,
    },
}


@pytest.mark.parametrize("name", sorted(STRATEGY_PARAMS))
def test_strategy_targets_are_causal(name: str, tmp_path: Path) -> None:
    """Targets at a bar never change when later bars are removed or perturbed: for ``xs_rank``
    this is the embargo at work (no label window reaches past the decision bar)."""
    params = dict(STRATEGY_PARAMS[name])
    if name == "xs_rank":
        params["model_dir"] = str(tmp_path)
    probe = build_strategy(name, params)
    warm = FeatureBuilder.warmup(probe.requires) + probe.warmup_bars()
    frames = synthetic_frames(n=warm + 45, seed=9, vol=0.8)

    def targets(fr: dict[str, pd.DataFrame]) -> pd.DataFrame:
        strat = build_strategy(name, params)
        feats = FeatureBuilder(per_year=365.0).build(
            fr,
            strat.requires,
            timeframe="1d",
            cross_sectional=list(strat.cross_sectional) or None,
        )
        return drive(strat, feats, warm)

    full = targets(frames)
    assert (full.to_numpy() > 0).any(), f"{name} never invested: the check would be empty"
    assert_causal(targets, frames, n_cuts=3, min_rows=warm + 15)
