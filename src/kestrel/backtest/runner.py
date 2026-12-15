"""Convenience: load data for a config, build the strategy, run, and return the result."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

import pandas as pd

from kestrel.backtest.engine import Backtester, BacktestResult
from kestrel.backtest.meta import META_FILE_NAME, load_market_meta
from kestrel.config import RunConfig
from kestrel.data.service import DataService
from kestrel.data.universe import load_universe
from kestrel.strategies.base import Strategy, build_strategy
from kestrel.types import MarketMeta


def run_id_for(cfg: RunConfig, strategy_name: str, now: datetime | None = None) -> str:
    """Deterministic run id: strategy, market, window, and a short config hash.

    ``now`` is accepted for backwards compatibility and ignored: run ids hold no wall-clock value.
    """
    digest = hashlib.sha256(
        json.dumps(cfg.model_dump(mode="json"), sort_keys=True).encode()
    ).hexdigest()[:8]
    window = f"{cfg.backtest.start:%Y%m%d}-{cfg.backtest.end:%Y%m%d}"
    return f"{strategy_name}-{cfg.market}-{window}-{digest}"


def load_frames(
    cfg: RunConfig, *, root: Path | None = None, alpaca_key: tuple[str, str] | None = None
) -> dict[str, pd.DataFrame]:
    """Load bars for the config's universe through the data service."""
    base = root or Path.cwd()
    universe = load_universe(
        cfg.universe,
        base / cfg.universe_dir if not cfg.universe_dir.is_absolute() else cfg.universe_dir,
    )
    service = DataService.from_config(cfg.data, cfg.market, root=base, alpaca_key=alpaca_key)
    return dict(
        service.get_universe_bars(
            universe.symbols, cfg.timeframe, cfg.backtest.start_ts, cfg.backtest.end_ts
        )
    )


def market_meta_path(cfg: RunConfig, *, root: Path | None = None) -> Path | None:
    """Where ``market_meta.json`` lives for this config: next to the fixtures, if any.

    Args:
        cfg: Run config; ``data.source`` and ``data.fixtures_dir`` are read.
        root: Project root for a relative fixtures folder (default: the working directory).

    Returns:
        ``<fixtures_dir>/market_meta.json`` when ``data.fixtures_dir`` is set, or
        ``tests/fixtures/market_meta.json`` for the ``fixtures`` source without one (the data
        service's default folder), else ``None`` (per-market defaults apply).
    """
    folder = cfg.data.fixtures_dir
    if folder is None and cfg.data.source == "fixtures":
        folder = Path("tests/fixtures")
    if folder is None:
        return None
    base = root or Path.cwd()
    return (folder if folder.is_absolute() else base / folder) / META_FILE_NAME


def run_backtest(
    cfg: RunConfig,
    *,
    strategy: Strategy | None = None,
    frames: dict[str, pd.DataFrame] | None = None,
    root: Path | None = None,
    enforce_halts: bool = False,
    alpaca_key: tuple[str, str] | None = None,
    meta: dict[str, MarketMeta] | None = None,
    strict: bool = True,
) -> BacktestResult:
    """Run a backtest for ``cfg``; frames, strategy and market metadata can be injected.

    Args:
        cfg: Run config.
        strategy: Strategy instance; built from ``cfg.strategy`` if omitted.
        frames: Symbol -> OHLCV frame; loaded through the data service if omitted.
        root: Project root for relative paths.
        enforce_halts: Flatten and stop on risk breaches, as the live loop does.
        alpaca_key: Optional Alpaca key pair for the data service.
        meta: Symbol -> market metadata; read with :func:`load_market_meta` from
            :func:`market_meta_path` (falling back to per-market defaults) if omitted.
        strict: Check the accounting invariants on every bar (default on).

    Returns:
        The result.
    """
    strat = strategy or build_strategy(
        cfg.strategy.name, cfg.strategy.params, timeframe=cfg.timeframe, universe=cfg.universe
    )
    data = frames if frames is not None else load_frames(cfg, root=root, alpaca_key=alpaca_key)
    rules = meta or load_market_meta(
        market_meta_path(cfg, root=root), symbols=sorted(data), market=cfg.market
    )
    bt = Backtester(
        cfg,
        strat,
        data,
        meta=rules,
        enforce_halts=enforce_halts,
        run_id=run_id_for(cfg, strat.name),
        strict=strict,
    )
    return bt.run()
