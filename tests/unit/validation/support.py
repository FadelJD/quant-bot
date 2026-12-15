"""Strategies, bars and configs shared by the validation tests (lane 05e, both tiers).

The fixed-seed recipes (``config``, ``drift_frames``, ``random_walk_frames``, ``CoinFlip`` and the
``peek`` feature) are copied from ``scripts/checks/03a.py``; their verdicts and numbers are the
ones recorded in ``docs/handoff/03a.md``. The tiny ones (``tiny_frames``, ``tiny_config``,
``Alternator``) keep a whole validation under half a second.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import types
from pathlib import Path
from typing import Any, cast

import pandas as pd
from pydantic import Field

from kestrel.config import RunConfig, parse_run_config, template_dir
from kestrel.data.synthetic import make_synthetic_ohlcv
from kestrel.features import feature_name
from kestrel.features.registry import FEATURES, register
from kestrel.strategies.base import BarContext, Strategy, StrategyParams
from kestrel.validation.report import ValidationReport
from kestrel.validation.schema import Checks
from tests.helpers import OVERFIT_STRATEGY_FILE, make_run_config, synthetic_frames

EXAMPLE_FILE = template_dir() / "examples" / "validation_example.json"
"""A complete schema 2 ``validation.json`` (owner 01/03a)."""

TINY_SYMBOLS = ("SYN1/USDT", "SYN2/USDT")
TINY_VALIDATION: dict[str, Any] = {
    "n_windows": 3,
    "mc_resamples": 50,
    "bootstrap_resamples": 50,
    "memorisation_resamples": 2,
    "lookahead_audit_bars": 3,
}
"""Small resample counts and a 3-cut audit: every check runs, on a budget."""


# --------------------------------------------------------------------------- recipes (03a)


def config(strategy: str, params: dict[str, Any] | None = None, **sections: Any) -> RunConfig:
    """A daily crypto config over 2022-01-01 to 2025-12-31 with every other default (03a)."""
    raw: dict[str, Any] = {
        "market": "crypto",
        "timeframe": "1d",
        "universe": "synthetic_5",
        "data": {"source": "synthetic"},
        "strategy": {"name": strategy, "params": dict(params or {})},
        "backtest": {"start": "2022-01-01", "end": "2025-12-31", "initial_cash": 100000},
    }
    for key, value in sections.items():
        raw[key] = {**raw.get(key, {}), **value}
    return parse_run_config(raw, source="tests/validation")


def drift_frames() -> dict[str, pd.DataFrame]:
    """Planted regime drift: 5 symbols, drift +-1.0 a year flipping every 90 bars, vol 0.25."""
    return {
        f"DRIFT{i}/USDT": make_synthetic_ohlcv(
            11 + i, 1.0, 0.25, 1461, symbol=f"DRIFT{i}/USDT", regime_length=90
        )
        for i in range(5)
    }


def random_walk_frames(seed: int) -> dict[str, pd.DataFrame]:
    """A random walk: 5 symbols, zero log drift, vol 0.6 a year (crypto-like), no regimes."""
    return {
        f"RW{j}/USDT": make_synthetic_ohlcv(
            5000 + 100 * seed + j, 0.0, 0.6, 1461, symbol=f"RW{j}/USDT"
        )
        for j in range(5)
    }


class CoinFlipParams(StrategyParams):
    """Coin-flip signals: which coin, and how many bars each flip is held."""

    coin_seed: int = Field(default=0, ge=0, description="Seed of the coin")
    hold_bars: int = Field(default=5, ge=1, le=100, description="Bars each flip is held")


class CoinFlip(Strategy):
    """Long a symbol when its coin lands heads; equal weight across longs.

    The coin for (symbol, block of ``hold_bars`` days) is bit 0 of
    ``sha256(f"{coin_seed}:{block}:{symbol}")``: deterministic, causal, and no information about
    prices.
    """

    name = "coin_flip"
    Params = CoinFlipParams
    description = "Test fixture: coin-flip signals."
    params: CoinFlipParams

    @property
    def requires(self) -> list[str]:
        """One cheap feature so warm-up is short."""
        return ["ret_1"]

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        """Heads means long."""
        block = int(ctx.ts.timestamp()) // 86_400 // self.params.hold_bars
        longs = [
            s
            for s in sorted(ctx.features)
            if hashlib.sha256(f"{self.params.coin_seed}:{block}:{s}".encode()).digest()[0] & 1
        ]
        return dict.fromkeys(longs, 1.0 / len(longs)) if longs else {}


def coin_flip(params: dict[str, Any]) -> Strategy:
    """Strategy factory for :class:`CoinFlip`."""
    return CoinFlip(CoinFlipParams(**params))


def register_peek() -> None:
    """Register ``peek``: the return ``n`` bars AHEAD, a lookahead on purpose (03a's fixture).

    Registered in the global registry because strategies check ``requires`` against it; the
    shared test setup removes a test's own registration afterwards.
    """
    if "peek" in FEATURES:
        return

    @register(
        "peek",
        n_params=1,
        param_names=("n",),
        example=(1,),
        lookback=lambda p: 1,
        description="Test fixture: the return n bars AHEAD (lookahead on purpose)",
    )
    def peek(df: pd.DataFrame, p: tuple[float, ...], per_year: float) -> pd.DataFrame:
        n = int(p[0])
        df[feature_name("peek", p)] = df["close"].shift(-n) / df["close"] - 1.0
        return df


class NoParams(StrategyParams):
    """No parameters."""


class Peeker(Strategy):
    """Long the symbols whose next bar goes up: the lookahead the audit must catch."""

    name = "peeker"
    Params = NoParams
    description = "Test fixture: reads the next bar."

    @property
    def requires(self) -> list[str]:
        """The leaky feature."""
        return ["peek_1"]

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        """Long when the next close is higher."""
        longs = [s for s in sorted(ctx.features) if float(ctx.last(s)["peek_1"]) > 0]
        return dict.fromkeys(longs, 1.0 / len(longs)) if longs else {}


class CrashingPeeker(Peeker):
    """Reads the next bar and raises when it is missing (on bars cut at the decision bar)."""

    name = "crashing_peeker"

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        """Raise ``ValueError`` when the next bar is unknown, else behave like :class:`Peeker`."""
        for s in ctx.features:
            if pd.isna(ctx.last(s)["peek_1"]):
                raise ValueError(f"no next bar for {s} at {ctx.ts.isoformat()}")
        return super().on_bar(ctx)


# --------------------------------------------------------------------------- tiny scenarios


class AlternatorParams(StrategyParams):
    """Calendar blocks: long every symbol for ``hold_bars`` days, then flat as long."""

    hold_bars: int = Field(default=3, ge=1, le=50, description="Days per block")
    weight: float = Field(default=1.0, gt=0, le=1, description="Total weight while long")


class Alternator(Strategy):
    """Long all symbols in even blocks of ``hold_bars`` days, flat in odd ones.

    Many round trips, no information about prices, so its Sharpe follows the drift of the bars:
    tiny frames with a strong drift give a high Sharpe, a negative drift a negative one.
    """

    name = "alternator"
    Params = AlternatorParams
    description = "Test fixture: calendar blocks."
    params: AlternatorParams

    @property
    def requires(self) -> list[str]:
        """One cheap feature so warm-up is short."""
        return ["ret_1"]

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        """Equal weight in even blocks, flat in odd ones."""
        block = int(ctx.ts.timestamp()) // 86_400 // self.params.hold_bars
        if block % 2:
            return {}
        symbols = sorted(ctx.features)
        return dict.fromkeys(symbols, self.params.weight / len(symbols))


def alternator(params: dict[str, Any]) -> Strategy:
    """Strategy factory for :class:`Alternator`."""
    return Alternator(AlternatorParams(**params))


class NotCopyable(Alternator):
    """An :class:`Alternator` that holds a module, so ``copy.deepcopy`` fails (as ``xs_rank``
    did before D28): the engine then resets it with ``load_state`` between runs."""

    name = "not_copyable"

    def __init__(self, params: AlternatorParams) -> None:
        super().__init__(params)
        self.module: types.ModuleType = json


def tiny_frames(
    drift: float = 0.8, *, n: int = 200, seed: int = 7, vol: float = 0.3, **kwargs: Any
) -> dict[str, pd.DataFrame]:
    """Two seeded synthetic symbols of ``n`` daily bars from 2022-01-01 (``kwargs``: ``start``)."""
    return synthetic_frames(TINY_SYMBOLS, seed=seed, n=n, drift=drift, vol=vol, **kwargs)


def tiny_config(strategy: str = "alternator", **overrides: Any) -> RunConfig:
    """The ``synthetic`` preset (2022, daily crypto) with the small validation settings."""
    validation = {**TINY_VALIDATION, **overrides.pop("validation", {})}
    return make_run_config(
        "synthetic", strategy={"name": strategy}, validation=validation, **overrides
    )


# --------------------------------------------------------------------------- reports, checks


def example_doc() -> dict[str, Any]:
    """A fresh copy of the packaged schema 2 example document."""
    doc: dict[str, Any] = json.loads(EXAMPLE_FILE.read_text(encoding="utf-8"))
    return doc


def example_report(**changes: Any) -> ValidationReport:
    """The example document as a :class:`ValidationReport`, with top-level fields replaced."""
    doc = example_doc()
    doc.update(changes)
    return ValidationReport.from_dict(doc)


def clean_checks(**over: Any) -> Checks:
    """A ``checks`` section where every rule is comfortably within its threshold."""
    base: dict[str, Any] = {
        "sharpe": 1.5,
        "n_trades": 120,
        "n_round_trips": 60,
        "n_windows": 6,
        "oos_is_ratio": 0.8,
        "fraction_positive_oos": 0.8,
        "dsr": 0.99,
        "n_trials": 3,
        "trials_source": "ledger",
        "sharp_peak": False,
        "probability_of_ruin": 0.01,
        "bootstrap_ci_low": 0.2,
        "bootstrap_n_obs": 1000,
        "implausible": False,
        "implausible_reason": "",
        "memorisation": False,
        "memorisation_reason": "",
        "cost_stress_flag": "ok",
        "lookahead_passed": True,
    }
    unknown = set(over) - set(base)
    if unknown:
        raise KeyError(f"not a checks field: {sorted(unknown)}")
    return cast(Checks, {**base, **over})


def load_overfit_module() -> types.ModuleType:
    """Import ``tests/fixtures/overfit_strategy.py`` (the strategy validation must fail)."""
    return load_module(OVERFIT_STRATEGY_FILE, "overfit_strategy_fixture")


def load_module(path: Path, name: str) -> types.ModuleType:
    """Import a Python file as a module."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
