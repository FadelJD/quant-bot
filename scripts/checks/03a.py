"""Re-run every "Done when" check of plan 03a (validation layer).

Standard library plus kestrel (and its dependencies) only. No network. One line per check; exit 1
if any check fails. Run from the repo root (identical in PowerShell and bash):

    uv run python scripts/checks/03a.py           # every Done-when check (about 4 minutes)
    uv run python scripts/checks/03a.py --fast    # skip static checks, smoke, and 17 of the
                                                  # 20 random-walk seeds
    uv run python scripts/checks/03a.py --spec-workload   # also plan item 1's budgets on the
                                                          # 20-symbol spec workload (~6 minutes)

Defects proved closed here:

- D05, validation half: ``speed-full`` and ``speed-quick`` (quickstart budgets of 60 s and
  15 s), ``one-backtester-per-params`` (walk-forward builds one backtester whatever the number of
  windows; fails if validation goes back to a backtester per window).
- D24, validation half: ``determinism`` (two identical runs give byte-identical payloads and
  hashes although their ``generated_at`` differ; fails if a wall-clock value enters the payload).

The three named outcomes (spec section 10; numbers in ``docs/handoff/03a.md`` for wave 5):
``overfit-fixture`` must be ``fail``, ``planted-drift`` must be ``pass``, ``random-walk-20``
must never be ``pass`` across seeds 0 to 19.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import inspect
import itertools
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from pydantic import Field

from kestrel.backtest.engine import Backtester, BacktestResult
from kestrel.backtest.runner import load_frames, run_backtest
from kestrel.clock import SimClock
from kestrel.config import RunConfig, install_templates, load_run_config, parse_run_config
from kestrel.data.synthetic import make_synthetic_ohlcv
from kestrel.features import feature_name
from kestrel.features.registry import FEATURES, register
from kestrel.ledger import SqliteRunLedger
from kestrel.logsetup import configure_logging
from kestrel.strategies.base import BarContext, Strategy, StrategyParams, build_strategy
from kestrel.validation import (
    ValidationReport,
    latest_verdict,
    lookahead_audit,
    purged_kfold,
    run_validation,
)
from kestrel.validation.bootstrap import block_bootstrap_sharpe
from kestrel.validation.cost_stress import cost_stress_flag, stressed_config
from kestrel.validation.deflated_sharpe import deflated_sharpe, expected_max_sharpe
from kestrel.validation.monte_carlo import monte_carlo_drawdown
from kestrel.validation.runner import _Runs
from kestrel.validation.schema import Checks, check_validation_result
from kestrel.validation.sensitivity import neighbour_grid, parameter_sensitivity
from kestrel.validation.trials import resolve_trials
from kestrel.validation.verdict import PASS_REASON, decide
from kestrel.validation.walk_forward import WindowScore, walk_forward, walk_forward_windows

ROOT = Path(__file__).resolve().parents[2]
OWNED = ["src/kestrel/validation", "scripts/checks/03a.py"]
EXAMPLE = ROOT / "src" / "kestrel" / "_templates" / "examples" / "validation_example.json"
FULL_BUDGET_S = 60.0
QUICK_BUDGET_S = 15.0
SCRATCH: Path
FAST = False
_CACHE: dict[str, Any] = {}


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def expect(cond: bool, msg: str) -> None:
    if not cond:
        raise CheckError(msg)


def close(a: float | None, b: float, tol: float = 1e-9) -> bool:
    return a is not None and abs(a - b) <= tol * max(1.0, abs(a), abs(b))


def run(cmd: list[str], timeout: int = 900) -> str:
    env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8"}
    env.pop("VIRTUAL_ENV", None)
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-4:])
        raise CheckError(f"`{' '.join(cmd[:4])}` exited {proc.returncode}: {tail}")
    return proc.stdout


def uv() -> str:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return path


# --------------------------------------------------------------------------- scenarios
#
# Wave 5: these recipes are the fixed-seed scenarios whose verdicts and numbers are recorded in
# docs/handoff/03a.md. Every one is deterministic.


def config(strategy: str, params: dict[str, Any] | None = None, **sections: Any) -> RunConfig:
    """A daily crypto config over 2022-01-01 to 2025-12-31 with every other default."""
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
    return parse_run_config(raw, source="checks/03a")


def quickstart() -> tuple[RunConfig, dict[str, pd.DataFrame], Path]:
    """The quickstart config and its synthetic bars, from a fresh ``kestrel init`` folder."""
    if "quickstart" not in _CACHE:
        project = SCRATCH / "project"
        project.mkdir(parents=True, exist_ok=True)
        install_templates(project)
        cfg = load_run_config(project / "configs" / "quickstart_synthetic.yaml")
        _CACHE["quickstart"] = (cfg, load_frames(cfg, root=project), project)
    cached: tuple[RunConfig, dict[str, pd.DataFrame], Path] = _CACHE["quickstart"]
    return cached


def quickstart_result() -> BacktestResult:
    if "quickstart_result" not in _CACHE:
        cfg, frames, project = quickstart()
        _CACHE["quickstart_result"] = run_backtest(cfg, frames=frames, root=project)
    result: BacktestResult = _CACHE["quickstart_result"]
    return result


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
    ``sha256(f"{coin_seed}:{block}:{symbol}")``, so the signals are deterministic, causal and
    carry no information about prices.
    """

    name = "coin_flip"
    Params = CoinFlipParams
    description = "Check fixture: coin-flip signals."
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
    return CoinFlip(CoinFlipParams(**params))


def overfit_module() -> Any:
    path = ROOT / "tests" / "fixtures" / "overfit_strategy.py"
    spec = importlib.util.spec_from_file_location("overfit_strategy_fixture", path)
    if spec is None or spec.loader is None:
        raise CheckError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def summary(rep: ValidationReport) -> str:
    c = rep.checks
    dsr = c["dsr"] if c["dsr"] is not None else float("nan")
    return (
        f"{rep.verdict} (Sharpe {c['sharpe']:.3f}, DSR {dsr:.4f}, {c['n_round_trips']} round trips)"
    )


# --------------------------------------------------------------------------- static checks


def check_ruff() -> str:
    run([uv(), "run", "ruff", "check", *OWNED])
    return "ruff check clean on owned files"


def check_format() -> str:
    run([uv(), "run", "ruff", "format", "--check", *OWNED])
    return "ruff format --check clean on owned files"


def check_mypy() -> str:
    run([uv(), "run", "mypy", "--strict"])
    return "mypy --strict clean (whole tree)"


def check_lint_imports() -> str:
    out = run([uv(), "run", "lint-imports"])
    expect("0 broken" in out, "import-linter reports broken contracts")
    return "lint-imports: contracts kept"


# --------------------------------------------------------------------------- quickstart runs


def full_quickstart(tag: str, clock: SimClock | None = None) -> tuple[ValidationReport, float]:
    """``kestrel validate`` on the quickstart without the CLI: backtest plus full validation."""
    key = f"full:{tag}"
    if key not in _CACHE:
        cfg, frames, project = quickstart()
        t0 = time.perf_counter()
        res = run_backtest(cfg, frames=frames, root=project)
        rep = run_validation(cfg, frames, result=res, root=project, clock=clock)
        _CACHE[key] = (rep, time.perf_counter() - t0)
    cached: tuple[ValidationReport, float] = _CACHE[key]
    return cached


def check_schema_shape() -> str:
    rep, _ = full_quickstart("a")
    doc = json.loads(rep.to_json())
    problems = check_validation_result(doc)
    expect(not problems, "report does not match schema 2: " + "; ".join(problems[:4]))
    example = json.loads(EXAMPLE.read_text(encoding="utf-8"))

    def keys(obj: Any, path: str = "$") -> set[str]:
        out: set[str] = set()
        if isinstance(obj, dict) and path not in ("$.params",) and not path.endswith(".params"):
            for k, v in obj.items():
                out.add(f"{path}.{k}")
                out |= keys(v, f"{path}.{k}")
        elif isinstance(obj, list) and obj:
            out |= keys(obj[0], f"{path}[]")
        return out

    diff = keys(doc) ^ keys(example)
    expect(not diff, f"key shape differs from validation_example.json: {sorted(diff)[:5]}")
    path = SCRATCH / "reports" / rep.run_id / "validation.json"
    rep.save(path)
    back = ValidationReport.load(path)
    expect(back.to_json() == rep.to_json(), "save/load round trip changed the report")
    expect(rep.schema_version == 2 and doc["market"] == "crypto", "schema_version or market wrong")
    raw = path.read_bytes()
    expect(b"\r\n" not in raw and raw.endswith(b"}\n"), "validation.json is not LF-terminated")
    old = SCRATCH / "old.json"
    old.write_text(json.dumps({"schema_version": 1, "verdict": "pass"}), encoding="utf-8")
    try:
        ValidationReport.load(old)
    except Exception as exc:  # noqa: BLE001 - any refusal is fine, a silent load is not
        refused = "schema" in str(exc)
    else:
        refused = False
    expect(refused, "a schema 1 document loaded without complaint")
    return (
        f"quickstart report matches schema 2 and the example's key shape; save/load identical; "
        f"schema 1 refused; verdict {rep.verdict}"
    )


def check_speed_full() -> str:
    rep, secs = full_quickstart("a")
    expect(secs < FULL_BUDGET_S, f"full validation took {secs:.1f}s (budget {FULL_BUDGET_S:.0f}s)")
    budget = f"{FULL_BUDGET_S:.0f}s"
    return f"D05: full validation on the quickstart {secs:.1f}s < {budget} ({summary(rep)})"


def check_speed_quick() -> str:
    cfg, frames, project = quickstart()
    t0 = time.perf_counter()
    res = run_backtest(cfg, frames=frames, root=project)
    rep = run_validation(cfg, frames, result=res, root=project, quick=True)
    secs = time.perf_counter() - t0
    expect(rep.quick, "quick report does not say quick")
    expect(rep.checks["n_windows"] == 3, f"quick mode ran {rep.checks['n_windows']} windows, not 3")
    expect(
        len(rep.memorisation["resampled_sharpes"]) <= 2,
        "quick mode ran more than 2 memorisation runs",
    )
    expect(rep.lookahead_audit["n_bars_checked"] <= 10, "quick audit checked more than 10 bars")
    expect(not check_validation_result(rep.to_dict()), "quick report does not match schema 2")
    expect(
        secs < QUICK_BUDGET_S, f"quick validation took {secs:.1f}s (budget {QUICK_BUDGET_S:.0f}s)"
    )
    budget = f"{QUICK_BUDGET_S:.0f}s"
    return f"D05: quick validation on the quickstart {secs:.1f}s < {budget} ({summary(rep)})"


def check_one_backtester() -> str:
    cfg, frames, project = quickstart()
    res = quickstart_result()
    from kestrel.backtest.meta import load_market_meta
    from kestrel.backtest.runner import market_meta_path

    meta = load_market_meta(market_meta_path(cfg, root=project), symbols=sorted(frames))
    params = build_strategy("sma_cross", cfg.strategy.params).params.model_dump(mode="json")
    index = list(res.equity_curve.index[40:])
    builds: list[int] = []
    original = Backtester._build

    def counting(self: Backtester) -> Any:
        builds[-1] += 1
        return original(self)

    Backtester._build = counting  # type: ignore[method-assign]
    try:
        counts = []
        for n_windows in (3, 8):
            builds.append(0)
            runs = _Runs(cfg, frames, meta, lambda p: build_strategy("sma_cross", p), "check")
            wf = walk_forward(runs.window, index, n_windows=n_windows, params=params)
            expect(len(wf["windows"]) == n_windows, f"{len(wf['windows'])} windows for {n_windows}")
            counts.append((n_windows, builds[-1], runs.built))
    finally:
        Backtester._build = original  # type: ignore[method-assign]
    for n_windows, n_builds, n_backtesters in counts:
        expect(
            n_builds == 1 and n_backtesters == 1,
            f"{n_windows} windows built features {n_builds} times on {n_backtesters} backtesters",
        )
    return "D05: walk-forward with 3 and 8 windows built one backtester and its features once each"


def check_determinism() -> str:
    a, _ = full_quickstart("a")
    b, _ = full_quickstart("b", clock=SimClock(datetime(2031, 7, 4, 12, 0, tzinfo=UTC)))
    expect("generated_at" not in a.payload(), "generated_at is inside the payload")
    expect(a.generated_at != b.generated_at, "the two runs carry the same generated_at")
    expect(b.generated_at.startswith("2031-07-04T12:00:00"), "clock not used for generated_at")
    expect(a.payload_json() == b.payload_json(), "two identical runs gave different payloads")
    expect(a.payload_hash() == b.payload_hash(), "payload hashes differ")
    expect(a.to_json() != b.to_json(), "the whole documents are equal; generated_at is not written")
    digest = a.payload_hash()[:12]
    return f"D24: identical payloads and hash {digest} across runs; generated_at outside"


# --------------------------------------------------------------------------- methods


def check_walk_forward() -> str:
    idx = list(pd.date_range("2024-01-01", periods=70, freq="1D", tz="UTC"))
    for mode in ("rolling", "anchored"):
        wins = walk_forward_windows(idx, 6, mode)
        expect(len(wins) == 6, f"{mode}: {len(wins)} windows")
        oos = [(idx.index(w.oos_start), idx.index(w.oos_end)) for w in wins]
        expect(
            oos[0][0] == 10 and oos[-1][1] == 69, f"{mode}: OOS does not tile slices 1..6: {oos}"
        )
        for (_, hi), (nlo, _) in itertools.pairwise(oos):
            expect(nlo == hi + 1, f"{mode}: OOS windows overlap or leave a gap")
        for k, w in enumerate(wins):
            is_lo = 0 if mode == "anchored" else 10 * k
            expect(idx.index(w.is_start) == is_lo, f"{mode}: IS start of window {k}")
            expect(
                idx.index(w.is_end) == idx.index(w.oos_start) - 1, f"{mode}: IS/OOS not adjacent"
            )
    expect(walk_forward_windows(idx[:13], 6) == [], "too few bars should give no windows")

    # Positive OOS *return* (spec), not Sharpe sign: OOS windows 1 and 2 have a positive Sharpe
    # but a negative return.
    script = {1: (0.5, -0.02), 2: (0.4, -0.01), 3: (-0.2, 0.03)}

    def score(start: pd.Timestamp, end: pd.Timestamp, p: dict[str, Any]) -> WindowScore:
        k = idx.index(start) // 10
        s, r = script.get(k, (1.0, 0.05))
        return WindowScore(s + p.get("bump", 0.0), r)

    wf = walk_forward(score, idx, n_windows=6, params={"bump": 0.0})
    frac = wf["fraction_positive_oos"]
    expect(close(frac, 4 / 6), f"fraction_positive_oos {frac} is not the share of positive returns")
    expect(
        close(wf["fraction_positive"], 5 / 6), "legacy fraction_positive is not the Sharpe share"
    )
    is_mean, oos_mean = wf["is_sharpe_mean"], wf["oos_sharpe_mean"]
    expect(
        is_mean is not None
        and oos_mean is not None
        and close(wf["oos_is_ratio"], oos_mean / is_mean),
        "OOS/IS ratio is not the ratio of the means",
    )
    # Grid tuning: the IS winner is evaluated OOS.
    grid = [{"bump": 0.0}, {"bump": 0.3}, {"bump": -1.0}]
    tuned = walk_forward(score, idx, n_windows=6, params={"bump": 0.0}, grid=grid)
    expect(all(w["params"] == {"bump": 0.3} for w in tuned["windows"]), "grid winner not chosen")
    expect(close(tuned["windows"][0]["oos_sharpe"], 0.8), "winner's OOS score not the one reported")
    neg = walk_forward(lambda s, e, p: WindowScore(-0.5, -0.01), idx, n_windows=3)
    expect(neg["oos_is_ratio"] is None, "a non-positive IS mean must give a null ratio")
    return "6 OOS windows tile the period (rolling, anchored); positive-return share; grid tuning"


def check_purged_kfold() -> str:
    sig = inspect.signature(purged_kfold)
    expect(
        str(sig) == "(n_samples: 'int', n_splits: 'int', *, label_horizon: 'int', "
        "embargo: 'int | None' = None) -> 'list[tuple[np.ndarray, np.ndarray]]'",
        f"purged_kfold signature changed: {sig}",
    )
    n, h = 100, 5
    folds = purged_kfold(n, 5, label_horizon=h)
    tests = np.concatenate([t for _, t in folds])
    expect(np.array_equal(tests, np.arange(n)), "test folds do not tile the samples in order")
    for train, test in folds:
        t0, t1 = int(test[0]), int(test[-1])
        expect(np.all(np.diff(test) == 1), "a test fold is not contiguous")
        bad = [i for i in train if i <= t1 and i + h >= t0]
        expect(not bad, f"training samples {bad[:3]} have labels overlapping the test fold")
        emb = [i for i in train if t1 < i <= t1 + h]
        expect(not emb, f"training samples {emb[:3]} sit inside the embargo")
        expected = {i for i in range(n) if not (i <= t1 and i + h >= t0) and not t1 < i <= t1 + h}
        expect(set(train.tolist()) == expected, "train set is not everything else")
    first_train = folds[0][0]
    expect(int(first_train[0]) == 20 + h, f"embargo after fold 0 wrong: starts {first_train[0]}")
    custom = purged_kfold(100, 4, label_horizon=3, embargo=0)
    expect(int(custom[0][0][0]) == 25, "embargo=0 still drops samples after the fold")
    for bad_args in ((1, 2, 0), (10, 1, 0), (10, 2, -1)):
        try:
            purged_kfold(bad_args[0], bad_args[1], label_horizon=bad_args[2])
        except ValueError:
            continue
        raise CheckError(f"purged_kfold accepted {bad_args}")
    return "frozen signature; contiguous folds; overlap purged; embargo of label_horizon bars"


def check_deflated_sharpe() -> str:
    # Bailey and Lopez de Prado (2014), numerical example: 100 trials, SR 2.5 a year over 1250
    # daily returns, skew -3, kurtosis 10, variance of the trials' Sharpes 0.5 a year.
    sr = 2.5 / math.sqrt(250)
    out = deflated_sharpe(sr, n_trials=100, n_obs=1250, skew=-3.0, kurt=10.0, sr_variance=0.5 / 250)
    expect(abs(out["dsr"] - 0.9004) < 5e-4, f"paper example DSR {out['dsr']:.6f}, paper 0.9004")
    expect(abs(expected_max_sharpe(100, 0.5) - 1.7894) < 1e-3, "E[max SR] of the example wrong")
    one = deflated_sharpe(sr, n_trials=1, n_obs=1250, skew=0.0, kurt=3.0)
    expect(one["sr_star"] == 0.0 and one["dsr"] == one["psr_vs_zero"], "1 trial must not deflate")
    many = deflated_sharpe(sr, n_trials=50, n_obs=1250, skew=0.0, kurt=3.0)
    expect(many["dsr"] < one["dsr"], "more trials did not lower the DSR")

    # Trials source order: cli > sweep > ledger > default; the ledger wins when it counts more.
    ledger = SqliteRunLedger(SCRATCH / "trials" / "ledger.db")
    expect(resolve_trials("x")["source"] == "default", "no information should give default")
    expect(resolve_trials("x", cli=7)["n_trials"] == 7, "cli count ignored")
    expect(resolve_trials("x", cli=7, grid_size=9)["source"] == "cli", "cli must beat sweep")
    expect(resolve_trials("x", grid_size=9)["source"] == "sweep", "grid size ignored")
    for i in range(4):
        ledger.record_run(
            "sweep", "x", {"p": i}, "fp", {"sharpe": 0.1 * i, "periods_per_year": 365}
        )
    t = resolve_trials("x", ledger=ledger)
    expect(t == {"n_trials": 4, "source": "ledger", "sharpe_variance": None}, f"4 trials: {t}")
    t = resolve_trials("x", cli=2, ledger=ledger)
    expect(t["source"] == "ledger" and t["n_trials"] == 4, f"a flag below the ledger won: {t}")
    t = resolve_trials("x", cli=9, ledger=ledger)
    expect(t["source"] == "cli" and t["n_trials"] == 9, f"a flag above the ledger lost: {t}")
    ledger.record_run("sweep", "x", {"p": 9}, "fp", {"sharpe": 1.0, "periods_per_year": 365})
    t = resolve_trials("x", ledger=ledger)
    var = ledger.sharpe_variance("x")
    expect(var is not None and close(t["sharpe_variance"], var), f"5 trials, no variance: {t}")
    return (
        f"paper example DSR {out['dsr']:.4f} (paper 0.9004); trials cli > sweep > ledger > "
        "default; ledger overrides an understated flag; variance only from 5 trials"
    )


def check_sensitivity() -> str:
    centre = {"fast": 10, "slow": 30, "max_positions": 20, "k": 2.0, "flag": True, "seed": 4}
    grid = neighbour_grid(centre, 0.2, axes=["fast", "slow", "max_positions"])
    expect(len(grid) == 11 and grid.count(centre) == 1, f"{len(grid)} points, centre once")
    expect(
        {(p["fast"], p["slow"]) for p in grid[:9]}
        == {(f, s) for f in (8, 10, 12) for s in (24, 30, 36)},
        "first nine points are not the fast x slow heatmap",
    )
    expect(all(p["max_positions"] == 20 for p in grid[:9]), "heatmap points move the third axis")
    expect({p["max_positions"] for p in grid[9:]} == {16, 24}, "third axis not moved alone")
    expect(all(isinstance(p["fast"], int) for p in grid), "integer params became floats")
    small = neighbour_grid({"n": 1}, 0.2, axes=["n"])
    expect([p["n"] for p in small] == [0, 1, 2], f"small integers not distinct: {small}")
    floats = neighbour_grid({"k": 2.0}, 0.2, axes=["k"])
    expect([p["k"] for p in floats] == [1.6, 2.0, 2.4], f"float neighbours {floats}")

    def evaluate(p: dict[str, Any]) -> float | None:
        if (p["fast"], p["slow"]) == (12, 24):  # an invalid combination: skipped, not failed
            return None
        return 1.0 - abs(p["fast"] - 10) * 0.2 - abs(p["slow"] - 30) * 0.01

    s = parameter_sensitivity(evaluate, centre, explicit=["fast", "slow"])
    expect(s["axes"] == ["fast", "slow"], f"axes {s['axes']}")
    expect(any(pt["sharpe"] is None for pt in s["points"]), "invalid combination not kept as null")
    expect(s["centre"] == 1.0 and close(s["min_neighbour"], 0.54), f"centre/min {s}")
    expect(not s["sharp_peak"], "a 46% drop is not a sharp peak at 50%")
    spike = parameter_sensitivity(
        lambda p: 1.0 if p["fast"] == 10 else 0.3, centre, explicit=["fast", "slow"]
    )
    expect(spike["sharp_peak"], "neighbours keeping 30% must be a sharp peak")
    star = parameter_sensitivity(lambda p: 1.0, centre, design="star", max_axes=2)
    expect(len(star["points"]) == 5, f"quick star design has {len(star['points'])} points")
    seeds = neighbour_grid({"seed": 3, "coin_seed": 1, "flag": True, "z": 0.0}, 0.2)
    expect(seeds == [{"seed": 3, "coin_seed": 1, "flag": True, "z": 0.0}], "seeds were varied")
    return "+-20% on 3 params (11 points, 3x3 heatmap first); ints distinct; invalid -> null; peak"


def check_monte_carlo() -> str:
    res = quickstart_result()
    pnl = res.round_trips["pnl"].to_numpy(dtype=float)
    mc = monte_carlo_drawdown(pnl, initial_equity=100_000, ruin_drawdown=0.15, seed=42)
    expect(mc["n_trades"] == len(res.round_trips), "Monte Carlo input is not the round trips")
    rng = np.random.default_rng(42)
    mdds = []
    for _ in range(1000):
        path = np.concatenate([[100_000.0], 100_000 + np.cumsum(rng.permutation(pnl))])
        mdds.append(float(np.min(path / np.maximum.accumulate(path) - 1)))
    expect(close(mc["p05_max_drawdown"], float(np.percentile(mdds, 5))), "p05 drawdown differs")
    expect(
        close(mc["probability_of_ruin"], float(np.mean(np.array(mdds) <= -0.15))), "ruin differs"
    )
    rep, _ = full_quickstart("a")
    expect(rep.monte_carlo["n_trades"] == len(res.round_trips), "report MC is not on round trips")
    none = monte_carlo_drawdown(np.array([1.0]), initial_equity=1.0)
    expect(none["p05_max_drawdown"] is None, "one round trip must give null figures")
    return (
        f"{mc['n_trades']} round-trip PnLs, 1000 shuffles: p05 drawdown "
        f"{mc['p05_max_drawdown']:.3f}, ruin {mc['probability_of_ruin']:.3f} (recomputed)"
    )


def check_bootstrap() -> str:
    rng = np.random.default_rng(1)
    r = rng.normal(0.001, 0.02, 1000)
    b = block_bootstrap_sharpe(r, per_year=365, block=20, n_resamples=1000, seed=42)
    from kestrel.reporting.metrics import sharpe

    gen = np.random.default_rng(42)
    samples = []
    for _ in range(1000):
        starts = gen.integers(0, 1000 - 20 + 1, size=50)
        idx = np.concatenate([np.arange(s, s + 20) for s in starts])[:1000]
        samples.append(sharpe(r[idx], 365))
    expect(close(b["ci_low"], float(np.percentile(samples, 2.5))), "CI low differs")
    expect(close(b["ci_high"], float(np.percentile(samples, 97.5))), "CI high differs")
    expect(b["ci_low"] is not None and b["ci_low"] < b["sharpe"] < b["ci_high"], "CI around SR")
    short = block_bootstrap_sharpe(r[:15], per_year=365)
    expect(short["ci_low"] is None and short["n_obs"] == 15, "a short series must give a null CI")
    rep, _ = full_quickstart("a")
    expect(rep.bootstrap["n_obs"] == len(quickstart_result().returns), "bootstrap not on returns")
    return f"block 20, 1000 resamples: CI [{b['ci_low']:.2f}, {b['ci_high']:.2f}] (recomputed)"


def check_cost_stress() -> str:
    cfg, _, _ = quickstart()
    s = stressed_config(cfg, 2.0)
    fees, slip = s.backtest.fees, s.backtest.slippage
    base_fees, base_slip = cfg.backtest.fees, cfg.backtest.slippage
    expect(fees.rate_bps == 2 * base_fees.rate_bps, "fees not doubled")
    expect(
        slip.base_bps == 2 * base_slip.base_bps
        and slip.impact_k == 2 * base_slip.impact_k
        and slip.cap_bps == 2 * base_slip.cap_bps,
        "slippage curve not doubled",
    )
    expect(cfg.backtest.fees.rate_bps == base_fees.rate_bps, "the original config was changed")
    cases = [
        ((0.8, 0.5), "ok"),
        ((0.8, 0.3), "caution"),
        ((0.8, -0.1), "fail"),
        ((-0.2, -0.9), "ok"),
    ]
    for (base, stressed), want in cases:
        got = cost_stress_flag(base, stressed)
        expect(got == want, f"cost stress {base}->{stressed} gave {got}, want {want}")
    rep, _ = full_quickstart("a")
    cs = rep.cost_stress
    expect(cs["multiplier"] == 2.0 and cs["sharpe_base"] == rep.checks["sharpe"], "base wrong")
    stressed_sharpe = cs["sharpe_stressed"]
    expect(
        stressed_sharpe is not None and stressed_sharpe < rep.checks["sharpe"],
        "2x costs did not lower the Sharpe",
    )
    return (
        f"fees and slippage x2; quickstart Sharpe {cs['sharpe_base']:.3f} -> "
        f"{stressed_sharpe:.3f} ({cs['flag']}); flag rules ok/caution/fail"
    )


_PEEK_REGISTERED = False


def _register_peek() -> None:
    """A deliberately leaky feature family for the audit check: next bar's return."""
    global _PEEK_REGISTERED
    if _PEEK_REGISTERED or "peek" in FEATURES:
        _PEEK_REGISTERED = True
        return

    @register(
        "peek",
        n_params=1,
        param_names=("n",),
        example=(1,),
        lookback=lambda p: 1,
        description="Check fixture: the return n bars AHEAD (lookahead on purpose)",
    )
    def peek(df: pd.DataFrame, p: tuple[float, ...], per_year: float) -> pd.DataFrame:
        n = int(p[0])
        df[feature_name("peek", p)] = df["close"].shift(-n) / df["close"] - 1.0
        return df

    _PEEK_REGISTERED = True


class PeekParams(StrategyParams):
    """No parameters."""


class Peeker(Strategy):
    """Long the symbols whose next bar goes up: a lookahead the audit must catch."""

    name = "peeker"
    Params = PeekParams
    description = "Check fixture: reads the next bar."

    @property
    def requires(self) -> list[str]:
        """The leaky feature."""
        return ["peek_1"]

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        """Long when the next close is higher."""
        longs = [s for s in sorted(ctx.features) if float(ctx.last(s)["peek_1"]) > 0]
        return dict.fromkeys(longs, 1.0 / len(longs)) if longs else {}


def check_lookahead_audit() -> str:
    cfg, frames, project = quickstart()
    res = quickstart_result()
    clean = lookahead_audit(cfg, frames, lambda: build_strategy("sma_cross", cfg.strategy.params))
    expect(clean.section["passed"] and clean.section["n_bars_checked"] == 20, f"sma_cross: {clean}")
    boll = lookahead_audit(cfg, frames, lambda: build_strategy("boll_revert", {}), perturb=False)
    expect(boll.section["passed"], f"boll_revert failed the audit: {boll.mismatch}")
    _register_peek()
    leaky = lookahead_audit(cfg, frames, lambda: Peeker(PeekParams()), n_bars=5)
    first = leaky.section["first_mismatch_ts"]
    expect(not leaky.section["passed"] and first is not None, "the leaky strategy passed")
    expect(
        leaky.mismatch is not None and leaky.mismatch.key == "targets", "mismatch not in targets"
    )
    cut = pd.Timestamp(leaky.mismatch.cut)
    expect(pd.Timestamp(first) == cut, f"first mismatch {first} is not the first cut bar {cut}")
    rep = run_validation(
        config("peeker"),
        frames,
        strategy_factory=lambda p: Peeker(PeekParams(**p)),
        quick=True,
        root=project,
    )
    expect(rep.verdict == "fail", f"a lookahead strategy got {rep.verdict}")
    reason = [r for r in rep.reasons if "lookahead audit" in r]
    expect(
        bool(reason) and first[:10] in reason[0],
        f"no lookahead reason with the timestamp: {rep.reasons}",
    )
    expect(rep.lookahead_audit["first_mismatch_ts"] is not None, "report lacks the timestamp")
    del res
    return (
        f"sma_cross and boll_revert pass ({clean.section['n_bars_checked']} cuts); a next-bar "
        f"feature fails at {first[:10]} and the verdict is fail"
    )


def _checks(**over: Any) -> Checks:
    base: Checks = {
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
    merged: dict[str, Any] = {**base, **over}
    return merged  # type: ignore[return-value]


def check_verdict_rules() -> str:
    cfg, _, _ = quickstart()
    v = cfg.validation
    verdict, reasons = decide(_checks(), v)
    expect((verdict, reasons) == ("pass", [PASS_REASON]), f"clean checks gave {verdict} {reasons}")
    fails = {
        "trades": (_checks(n_round_trips=12, n_trades=24), ["12 round trips", "30"]),
        "dsr": (_checks(dsr=0.71), ["0.71", "0.90", "3 trials", "trial ledger"]),
        "ratio": (_checks(oos_is_ratio=0.12), ["0.12", "0.30"]),
        "implausible": (_checks(implausible=True, implausible_reason="Sharpe 9 > 5"), ["Sharpe 9"]),
        "memorised": (_checks(memorisation=True, memorisation_reason="kept 3%"), ["kept 3%"]),
        "lookahead": (_checks(lookahead_passed=False), ["lookahead audit"]),
    }
    for name, (checks, needles) in fails.items():
        verdict, reasons = decide(checks, v)
        text = " ".join(reasons)
        expect(verdict == "fail" and reasons[0].startswith("fail: "), f"{name}: {verdict}")
        missing = [n for n in needles if n not in text]
        expect(not missing, f"{name}: reason lacks {missing}: {reasons}")
    cs = {"multiplier": 2.0, "sharpe_base": 0.8, "sharpe_stressed": -0.1, "flag": "fail"}
    verdict, reasons = decide(_checks(cost_stress_flag="fail"), v, cost_stress=cs)  # type: ignore[arg-type]
    expect(verdict == "fail" and "-0.10" in reasons[0] and "2.0x" in reasons[0], f"cost {reasons}")
    cautions = {
        "dsr": (_checks(dsr=0.93), ["0.93", "0.95"]),
        "ratio": (_checks(oos_is_ratio=0.4), ["0.40", "0.50"]),
        "fraction": (_checks(fraction_positive_oos=1 / 3), ["33%", "50%"]),
        "peak": (_checks(sharp_peak=True), ["sharp peak"]),
        "bootstrap": (_checks(bootstrap_ci_low=-0.68), ["-0.68"]),
        "ruin": (_checks(probability_of_ruin=0.2), ["20%", "5%"]),
        "cost": (_checks(cost_stress_flag="caution"), ["cost stress"]),
    }
    for name, (checks, needles) in cautions.items():
        verdict, reasons = decide(checks, v)
        text = " ".join(reasons)
        expect(verdict == "caution", f"{name}: {verdict} {reasons}")
        missing = [n for n in needles if n not in text]
        expect(not missing, f"{name}: reason lacks {missing}: {reasons}")
    verdict, reasons = decide(_checks(dsr=0.9499996), v)
    expect("0.9500" in reasons[0] and "0.95 threshold" in reasons[0], f"rounding: {reasons}")
    verdict, reasons = decide(_checks(dsr=0.5, sharp_peak=True), v)
    expect(
        [r.split(":")[0] for r in reasons] == ["fail", "caution"], "fail reasons must come first"
    )
    return f"{len(fails) + 1} fail rules and {len(cautions)} caution rules, each with its numbers"


def check_gate_helper() -> str:
    base, _ = full_quickstart("a")
    folder = SCRATCH / "gate"
    clock = SimClock(datetime(2026, 1, 1, tzinfo=UTC))

    def write(name: str, verdict: str, fingerprint: str, days: int, **extra: Any) -> None:
        doc = json.loads(base.to_json())
        doc.update(verdict=verdict, config_fingerprint=fingerprint, **extra)
        doc["generated_at"] = (clock.now() + timedelta(days=days)).isoformat()
        ValidationReport.from_dict(doc).save(folder / name / "validation.json")

    fp = base.config_fingerprint
    write("a-old-pass", "pass", fp, 0)
    write("b-new-fail", "fail", fp, 5)
    write("c-newer-pass-other-params", "pass", "0" * 64, 9)
    write("d-newest-other-strategy", "pass", fp, 12, strategy="boll_revert")
    write("e-newest-other-market", "pass", fp, 12, market="equities")
    (folder / "f-garbage").mkdir()
    (folder / "f-garbage" / "validation.json").write_text("{not json", encoding="utf-8")
    got = latest_verdict(base.strategy, "crypto", folder, fp)
    expect(got is not None and got.verdict == "fail", f"gate returned {got and got.verdict}")
    expect(latest_verdict(base.strategy, "crypto", folder, "f" * 64) is None, "unknown fp matched")
    expect(latest_verdict(base.strategy, "crypto", SCRATCH / "none", fp) is None, "missing folder")
    write("g-newest-pass", "pass", fp, 20)
    got = latest_verdict(base.strategy, "crypto", folder, fp)
    expect(got is not None and got.verdict == "pass", "a newer pass for this config was ignored")
    sig = inspect.signature(latest_verdict)
    expect(
        list(sig.parameters) == ["strategy", "market", "reports_dir", "config_fingerprint"],
        str(sig),
    )
    return "newest report with the same strategy, market and config fingerprint; others ignored"


def check_ledger_write() -> str:
    cfg, frames, project = quickstart()
    res = quickstart_result()
    ledger = SqliteRunLedger(SCRATCH / "ledger" / "ledger.db")
    first = run_validation(cfg, frames, result=res, root=project, quick=True, ledger=ledger)
    second = run_validation(cfg, frames, result=res, root=project, quick=True, ledger=ledger)
    rows = ledger.list_runs(res.strategy)
    kinds = sorted(r["kind"] for r in rows)
    expect(kinds == ["backtest", "validation", "validation"], f"ledger rows {kinds}")
    vals = [r for r in rows if r["kind"] == "validation"]
    expect({r["verdict"] for r in vals} == {first.verdict}, "verdict not recorded")
    expect(all(r["sharpe_per_bar"] is not None for r in rows), "per-bar Sharpe not stored")
    expect(first.trials["source"] == "ledger" and first.trials["n_trials"] == 1, str(first.trials))
    expect(first.payload_json() == second.payload_json(), "a second run with the ledger differs")
    grid = [{"fast": f, "slow": s} for f in (8, 10, 12) for s in (30, 40)]
    tuned = run_validation(
        cfg, frames, result=res, root=project, quick=True, ledger=ledger, grid=grid
    )
    expect(tuned.trials["n_trials"] == 6 and tuned.trials["source"] == "sweep", str(tuned.trials))
    expect(
        sorted({r["kind"] for r in ledger.list_runs(res.strategy)})
        == ["backtest", "sweep", "validation"],
        "grid candidates not recorded as sweep runs",
    )
    expect(tuned.trials["sharpe_variance"] is not None, "6 trials but no ledger variance")
    expect("from the ledger" in tuned.trials_text(), tuned.trials_text())
    return (
        f"validation rows carry the verdict; identical payloads on a re-run; a 6-point grid "
        f"(centre included) gives {tuned.trials_text()}"
    )


# --------------------------------------------------------------------------- named outcomes


def check_overfit_fixture() -> str:
    _, frames, project = quickstart()
    mod = overfit_module()
    fixture_cfg = config("overfit_lookup")

    def factory(p: dict[str, Any]) -> Strategy:
        strat: Strategy = mod.OverfitStrategy(mod.OverfitParams(**p), frames, timeframe="1d")
        return strat

    rep = run_validation(fixture_cfg, frames, strategy_factory=factory, root=project)
    _CACHE["overfit"] = rep
    expect(rep.verdict == "fail", f"overfit fixture got {rep.verdict}: {rep.reasons}")
    expect(rep.checks["implausible"] and rep.checks["memorisation"], "overfit pattern not matched")
    return (
        f"{summary(rep)}; implausible and memorised "
        f"(resampled median kept {rep.memorisation['retained']:.0%})"
    )


def check_planted_drift() -> str:
    frames = drift_frames()
    rep = run_validation(config("sma_cross", {"fast": 5, "slow": 20}), frames)
    _CACHE["drift"] = rep
    expect(rep.verdict == "pass", f"planted drift got {rep.verdict}: {rep.reasons}")
    c = rep.checks
    return (
        f"{summary(rep)}; OOS/IS {c['oos_is_ratio']:.2f}, CI low {c['bootstrap_ci_low']:.2f}, "
        f"ruin {c['probability_of_ruin']:.3f}, memorisation kept {rep.memorisation['retained']:.0%}"
    )


def check_random_walk() -> str:
    seeds = range(3) if FAST else range(20)
    counts: dict[str, int] = {}
    rows: list[str] = []
    for seed in seeds:
        rep = run_validation(
            config("coin_flip", {"coin_seed": seed, "hold_bars": 5}),
            random_walk_frames(seed),
            strategy_factory=coin_flip,
        )
        counts[rep.verdict] = counts.get(rep.verdict, 0) + 1
        rows.append(f"{seed}:{rep.verdict[0]}{rep.checks['sharpe']:+.2f}")
        expect(rep.verdict != "pass", f"seed {seed}: a coin flip passed ({summary(rep)})")
    _CACHE["random_walk"] = rows
    tally = ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
    return f"{len(rows)} seeds, no pass ({tally}); seed:verdict Sharpe " + " ".join(rows)


def check_smoke_validate() -> str:
    out = run([sys.executable, str(ROOT / "scripts" / "smoke.py"), "--only", "validate"])
    line = next((ln for ln in out.splitlines() if " validate:" in ln), "")
    expect(line.startswith("PASS"), f"smoke validate step: {line or out[-200:]}")
    detail = line.split("validate:", 1)[1].strip().rsplit(" [", 1)[0]
    return f"scripts/smoke.py --only validate: {detail}"


SPEC_QUICK_BUDGET_S = 30.0
SPEC_FULL_BUDGET_S = 180.0


def check_spec_workload() -> str:
    """Plan 03a item 1: quick under 30 s and full under 3 minutes on the spec workload.

    The workload is ``scripts/bench_backtest.py``'s (20 symbols, 1 461 daily bars) for each spec
    strategy with its defaults (``xs_rank`` only with the ``ml`` extra). Times include the
    full-period backtest, as ``kestrel validate`` does.
    """
    sys.path.insert(0, str(ROOT / "scripts"))
    from bench_backtest import make_frames

    frames = make_frames()
    names = ["sma_cross", "boll_revert"]
    if importlib.util.find_spec("lightgbm") is not None:
        names.append("xs_rank")
    parts: list[str] = []
    over: list[str] = []
    for name in names:
        params = {"model_dir": str(SCRATCH / "models")} if name == "xs_rank" else {}
        cfg = config(name, params)
        for quick, budget in ((True, SPEC_QUICK_BUDGET_S), (False, SPEC_FULL_BUDGET_S)):
            t0 = time.perf_counter()
            res = run_backtest(cfg, frames=frames)
            run_validation(cfg, frames, result=res, quick=quick)
            secs = time.perf_counter() - t0
            label = f"{name} {'quick' if quick else 'full'} {secs:.0f}s"
            parts.append(label)
            if secs >= budget:
                over.append(f"{label} (budget {budget:.0f}s)")
    expect(not over, "over budget: " + "; ".join(over) + " | all: " + ", ".join(parts))
    return "spec workload within budgets: " + ", ".join(parts)


CHECKS: tuple[tuple[str, Callable[[], str], bool], ...] = (
    ("ruff-check", check_ruff, True),
    ("ruff-format", check_format, True),
    ("mypy", check_mypy, True),
    ("lint-imports", check_lint_imports, True),
    ("schema-shape", check_schema_shape, False),
    ("speed-full", check_speed_full, False),
    ("speed-quick", check_speed_quick, False),
    ("one-backtester-per-params", check_one_backtester, False),
    ("determinism", check_determinism, False),
    ("walk-forward", check_walk_forward, False),
    ("purged-kfold", check_purged_kfold, False),
    ("deflated-sharpe-trials", check_deflated_sharpe, False),
    ("sensitivity", check_sensitivity, False),
    ("monte-carlo", check_monte_carlo, False),
    ("bootstrap", check_bootstrap, False),
    ("cost-stress", check_cost_stress, False),
    ("lookahead-audit", check_lookahead_audit, False),
    ("verdict-rules", check_verdict_rules, False),
    ("gate-helper", check_gate_helper, False),
    ("ledger-write", check_ledger_write, False),
    ("overfit-fixture", check_overfit_fixture, False),
    ("planted-drift", check_planted_drift, False),
    ("random-walk-20", check_random_walk, False),
    ("smoke-validate", check_smoke_validate, True),
)
OPT_IN: tuple[tuple[str, Callable[[], str], bool], ...] = (
    ("spec-workload", check_spec_workload, True),
)


def main(argv: list[str] | None = None) -> int:
    global SCRATCH, FAST
    parser = argparse.ArgumentParser(description="plan 03a done-when checks")
    parser.add_argument(
        "--fast", action="store_true", help="skip static checks and smoke; 3 random-walk seeds"
    )
    parser.add_argument("--only", action="append", help="run only the named check (repeatable)")
    parser.add_argument(
        "--spec-workload",
        action="store_true",
        help="also time plan item 1's budgets on the 20-symbol spec workload",
    )
    args = parser.parse_args(argv)
    selected = CHECKS + (OPT_IN if args.spec_workload else ())
    FAST = bool(args.fast)
    configure_logging(level="ERROR", console=False)
    failed: list[str] = []
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kestrel-check03a-", ignore_cleanup_errors=True) as tmp:
        SCRATCH = Path(tmp)
        for name, fn, slow in selected:
            if args.only and name not in args.only:
                continue
            if slow and args.fast:
                print(f"SKIP  {name} (--fast)")
                continue
            t0 = time.perf_counter()
            try:
                detail, ok = fn(), True
            except CheckError as exc:
                detail, ok = str(exc), False
            except Exception as exc:  # noqa: BLE001 - any crash is a failed check
                detail, ok = f"{type(exc).__name__}: {exc}", False
                traceback.print_exc()
            print(
                f"{'PASS' if ok else 'FAIL':5} {name}: {detail} [{time.perf_counter() - t0:.1f}s]",
                flush=True,
            )
            if not ok:
                failed.append(name)
    total = time.perf_counter() - started
    if failed:
        print(f"checks/03a: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/03a: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
