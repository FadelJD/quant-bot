"""``kestrel.backtest.runner``: run ids, where ``market_meta.json`` is looked up, and
``run_backtest`` with injected or loaded frames, strategy and market metadata.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kestrel.backtest.meta import META_FILE_NAME
from kestrel.backtest.runner import load_frames, market_meta_path, run_backtest, run_id_for
from kestrel.strategies.base import build_strategy
from kestrel.types import MarketMeta, default_meta
from tests.helpers import make_run_config, synthetic_frames
from tests.unit.backtest.support import Scripted, bt_config, hold_or

SYN = ("SYN1/USDT", "SYN2/USDT")


def test_run_id_is_strategy_market_window_and_config_hash() -> None:
    cfg = make_run_config()
    digest = hashlib.sha256(json.dumps(cfg.portable_dump(), sort_keys=True).encode()).hexdigest()
    assert run_id_for(cfg, "sma_cross") == f"sma_cross-crypto-20220101-20221231-{digest[:8]}"


def test_run_id_holds_no_wall_clock_value() -> None:
    cfg = make_run_config()
    later = datetime(2030, 1, 1, tzinfo=UTC)
    assert (
        run_id_for(cfg, "x")
        == run_id_for(cfg, "x", now=later)
        == run_id_for(make_run_config(), "x")
    )


def test_run_id_changes_with_the_config() -> None:
    base = run_id_for(make_run_config(), "x")
    assert run_id_for(make_run_config(backtest={"fees": {"rate_bps": 20}}), "x") != base


def test_market_meta_path_next_to_an_absolute_fixtures_folder(tmp_path: Path) -> None:
    cfg = make_run_config(data={"source": "fixtures", "fixtures_dir": tmp_path.as_posix()})
    assert market_meta_path(cfg) == tmp_path / META_FILE_NAME


def test_market_meta_path_relative_folder_resolves_against_the_root(tmp_path: Path) -> None:
    cfg = make_run_config(data={"source": "fixtures", "fixtures_dir": "data/fx"})
    assert market_meta_path(cfg, root=tmp_path) == tmp_path / "data" / "fx" / META_FILE_NAME
    assert market_meta_path(cfg) == Path.cwd() / "data" / "fx" / META_FILE_NAME


def test_market_meta_path_fixtures_source_defaults_to_tests_fixtures(tmp_path: Path) -> None:
    cfg = make_run_config(data={"source": "fixtures"})
    assert cfg.data.fixtures_dir is None
    assert market_meta_path(cfg, root=tmp_path) == tmp_path / "tests" / "fixtures" / META_FILE_NAME


def test_market_meta_path_is_none_without_fixtures() -> None:
    assert market_meta_path(make_run_config()) is None


def test_load_frames_reads_the_configured_universe_and_window() -> None:
    cfg = make_run_config()
    frames = load_frames(cfg)
    assert sorted(frames) == [f"SYN{k}/USDT" for k in range(1, 6)]
    for frame in frames.values():
        assert frame.index[0] >= cfg.backtest.start_ts
        assert frame.index[-1] <= cfg.backtest.end_ts


def test_load_frames_relative_universe_folder_resolves_against_the_root(tmp_path: Path) -> None:
    folder = tmp_path / "unis"
    folder.mkdir()
    (folder / "two.yaml").write_text(
        "market: crypto\nas_of: 2026-12-15\nnote: two pairs\nsymbols: [SYN1/USDT, SYN2/USDT]\n",
        encoding="utf-8",
    )
    cfg = make_run_config(universe="two", universe_dir="unis")
    assert sorted(load_frames(cfg, root=tmp_path)) == list(SYN)


def test_run_backtest_with_injected_frames_strategy_and_meta() -> None:
    frames = synthetic_frames(SYN, n=40, start=datetime(2022, 1, 1, tzinfo=UTC))
    cfg = bt_config(backtest={"start": "2022-01-01", "end": "2022-12-31"})
    lots = {s: MarketMeta(s, min_notional=10.0, lot_step=1.0) for s in SYN}
    strat = Scripted(hold_or({3: {SYN[0]: 0.5}}))
    res = run_backtest(cfg, strategy=strat, frames=frames, meta=lots)
    assert res.run_id == run_id_for(cfg, "scripted_05c")
    assert res.strategy == "scripted_05c"
    assert len(res.trades) >= 1
    assert all(float(q).is_integer() for q in res.trades["qty"])  # lot 1 from the given meta


def test_run_backtest_builds_the_strategy_and_reads_fixture_meta(tmp_path: Path) -> None:
    rules = {
        "schema_version": 1,
        "symbols": {
            s: {
                "market": "crypto",
                "min_notional": 10,
                "lot_step": 1,
                "tick_size": 0.01,
                "taker_fee": 0.001,
            }
            for s in SYN
        },
    }
    (tmp_path / META_FILE_NAME).write_text(json.dumps(rules), encoding="utf-8")
    cfg = make_run_config(
        data={"source": "synthetic", "fixtures_dir": tmp_path.as_posix()},
        strategy={"name": "sma_cross", "params": {"fast": 5, "slow": 20}},
        risk={"rebalance_band": 0.0},
    )
    frames = synthetic_frames(SYN, n=120, start=datetime(2022, 1, 1, tzinfo=UTC))
    res = run_backtest(cfg, frames=frames)
    assert res.strategy == "sma_cross"
    assert res.params == build_strategy("sma_cross", {"fast": 5, "slow": 20}).params.model_dump()
    assert len(res.trades) > 0
    assert all(float(q).is_integer() for q in res.trades["qty"])  # lot 1 from market_meta.json


def test_run_backtest_defaults_meta_per_market() -> None:
    frames = synthetic_frames(SYN, n=40, start=datetime(2022, 1, 1, tzinfo=UTC))
    strat = Scripted(hold_or({3: {SYN[0]: 0.5}}))
    res = run_backtest(bt_config(backtest={"start": "2022-01-01"}), strategy=strat, frames=frames)
    qty = float(res.trades["qty"].iloc[0])
    lot = default_meta(SYN[0], "crypto").lot_step
    assert qty == pytest.approx(round(qty / lot) * lot, abs=1e-12)
