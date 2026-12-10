"""Re-run every "Done when" check of plan 02c (backtest engine and metrics).

Standard library plus kestrel (and its dependencies) only. No network. One line per check; exit 1
if any check fails. Run from the repo root:

    uv run python scripts/checks/02c.py           # everything (about 2 minutes)
    uv run python scripts/checks/02c.py --fast    # skip the benchmark and the static checks

Defects proved closed here: D03 (``round-trips``), D05 engine half (``speed``, ``no-loc-in-loop``,
``windowed-runs``), D18 (``warmup-per-symbol``), D19 (``prev-bar-volume``).
"""

from __future__ import annotations

import argparse
import inspect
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
from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import structlog.testing

from kestrel.backtest import AccountingError, Backtester, BacktestResult, Portfolio
from kestrel.backtest import engine as engine_module
from kestrel.backtest.fills import FillModel
from kestrel.backtest.meta import load_market_meta
from kestrel.backtest.runner import load_frames, run_backtest
from kestrel.config import (
    FeeConfig,
    RunConfig,
    SlippageConfig,
    annualisation_factor,
    install_templates,
    load_run_config,
    parse_run_config,
    template_dir,
)
from kestrel.errors import ConfigError
from kestrel.features.builder import FeatureBuilder
from kestrel.logsetup import configure_logging
from kestrel.reporting import metrics as mx
from kestrel.strategies.base import BarContext, Strategy, StrategyParams, build_strategy
from kestrel.types import MarketMeta, OrderIntent

ROOT = Path(__file__).resolve().parents[2]
OWNED = [
    "src/kestrel/backtest",
    "src/kestrel/reporting/metrics.py",
    "src/kestrel/reporting/__init__.py",
    "scripts/bench_backtest.py",
    "scripts/checks/02c.py",
]
SCRATCH: Path
D0 = datetime(2024, 1, 1, tzinfo=UTC)


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def expect(cond: bool, msg: str) -> None:
    if not cond:
        raise CheckError(msg)


def close(a: float, b: float, tol: float = 1e-9) -> bool:
    return abs(a - b) <= tol * max(1.0, abs(a), abs(b))


def run(cmd: list[str]) -> str:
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
        timeout=900,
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


# --------------------------------------------------------------------------- scenario helpers


def bars(
    closes: list[float] | np.ndarray,
    *,
    opens: list[float] | np.ndarray | None = None,
    volumes: list[float] | np.ndarray | None = None,
    start: datetime = D0,
) -> pd.DataFrame:
    c = np.asarray(closes, dtype=float)
    o = np.asarray(opens if opens is not None else c, dtype=float)
    v = np.asarray(volumes if volumes is not None else np.full(len(c), 1e9), dtype=float)
    idx = pd.date_range(start, periods=len(c), freq="1D", tz="UTC", name="ts")
    return pd.DataFrame(
        {
            "open": o,
            "high": np.maximum(o, c) * 1.001,
            "low": np.minimum(o, c) * 0.999,
            "close": c,
            "volume": v,
        },
        index=idx,
    )


def config(*, backtest: dict[str, Any] | None = None, risk: dict[str, Any] | None = None) -> Any:
    raw: dict[str, Any] = {
        "market": "crypto",
        "timeframe": "1d",
        "universe": "check_02c",
        "data": {"source": "synthetic"},
        "strategy": {"name": "sma_cross"},
        "risk": {
            "max_weight_per_symbol": 1.0,
            "max_gross_exposure": 1.0,
            "max_daily_loss": 1.0,
            "max_drawdown": 1.0,
            "rebalance_band": 0.0,
            **(risk or {}),
        },
        "backtest": {"start": "2024-01-01", "end": "2025-12-31", **(backtest or {})},
    }
    return parse_run_config(raw, source="checks/02c")


class Scripted(Strategy):
    """A strategy driven by a function of the context; records what it saw."""

    name = "scripted_check"

    def __init__(
        self,
        plan: Callable[[BarContext], dict[str, float]],
        requires: tuple[str, ...] = (),
        warmup: int = 0,
    ) -> None:
        self._req = list(requires)
        self._warm = warmup
        self._plan = plan
        self.seen: list[tuple[datetime, tuple[str, ...]]] = []
        super().__init__(StrategyParams())

    @property
    def requires(self) -> list[str]:
        return list(self._req)

    def warmup_bars(self) -> int:
        return self._warm

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        self.seen.append((ctx.ts, tuple(ctx.features)))
        return self._plan(ctx)


def hold_or(schedule: dict[int, dict[str, float]]) -> Callable[[BarContext], dict[str, float]]:
    """Targets on the scheduled bars; otherwise hold the current weights (no new orders)."""

    def plan(ctx: BarContext) -> dict[str, float]:
        if ctx.bar_index in schedule:
            return dict(schedule[ctx.bar_index])
        return {s: ctx.weight(s) for s in ctx.positions if ctx.weight(s) > 0}

    return plan


def quickstart(tmp: Path) -> tuple[RunConfig, dict[str, pd.DataFrame]]:
    project = tmp / "project"
    if not (project / "configs" / "quickstart_synthetic.yaml").is_file():
        project.mkdir(parents=True, exist_ok=True)
        install_templates(project)
    cfg = load_run_config(project / "configs" / "quickstart_synthetic.yaml")
    return cfg, load_frames(cfg, root=project)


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


# --------------------------------------------------------------------------- engine structure


def check_loop_order() -> str:
    doc = engine_module.__doc__ or ""
    steps = ["1. **Fill**", "2. **Mark**", "3. **Risk monitoring**", "4. **Context**"]
    steps += ["5. **Strategy**", "6. **Risk** converts", "7. **Queue**"]
    at = [doc.find(s) for s in steps]
    expect(all(i >= 0 for i in at) and at == sorted(at), "loop order missing from the docstring")
    expect("this_close" in doc and "diagnostic" in doc, "this_close diagnostic not documented")
    src = inspect.getsource(Backtester.run)
    marks = [src.find(f"# {k}. ") for k in range(1, 8)]
    expect(all(i >= 0 for i in marks) and marks == sorted(marks), "run() does not follow 1..7")
    return "module docstring states steps 1-7; Backtester.run follows them in order"


def check_no_loc() -> str:
    src = Path(engine_module.__file__).read_text(encoding="utf-8")
    expect(".loc[" not in src and ".at[" not in src, "label lookups (.loc/.at) in the engine")
    view = inspect.getsource(engine_module._FeatureView.__getitem__)
    expect(".iloc[:" in view, "ctx.features is not an iloc view")
    return "no .loc/.at in backtest/engine.py; ctx.features[s] is frame.iloc[:row + 1]"


def check_contract() -> str:
    frozen = ["run_id", "strategy", "params", "equity_curve", "trades", "metrics", "config"]
    frozen += ["events", "regimes", "features"]
    names = [f.name for f in fields(BacktestResult)]
    expect(names[: len(frozen)] == frozen, f"BacktestResult frozen fields changed: {names}")
    sig = inspect.signature(Backtester.__init__)
    for name, default in (("meta", None), ("risk", None), ("enforce_halts", False)):
        expect(sig.parameters[name].default == default, f"Backtester({name}) default changed")
    expect(sig.parameters["run_id"].default == "backtest", "Backtester(run_id) default changed")
    run_sig = inspect.signature(Backtester.run)
    expect(
        run_sig.parameters["start"].default is None and run_sig.parameters["end"].default is None,
        "run(start, end) must default to None",
    )
    expect(hasattr(BacktestResult, "save") and hasattr(BacktestResult, "load"), "no save/load")
    return "BacktestResult frozen fields first; Backtester signature kept; run(start, end) added"


# --------------------------------------------------------------------------- fills (D19)


def check_fill_model() -> str:
    fm = FillModel(FeeConfig(rate_bps=10), SlippageConfig(base_bps=5, impact_k=0.1, cap_bps=50))
    meta = MarketMeta("X", min_notional=10.0, lot_step=0.001)
    r = fm.fill(OrderIntent("X", "buy", 10, 100), ref_price=100, bar_volume=1000, meta=meta)
    slip = 0.0005 + 0.1 * 1000 / 100_000
    expect(close(r.price, 100 * (1 + slip)), f"buy price {r.price}")
    expect(close(r.fee, 10 * r.price * 0.001), f"fee {r.fee}")
    expect(close(r.slippage_cost, 10 * 100 * slip), f"slippage cost {r.slippage_cost}")
    s = fm.fill(OrderIntent("X", "sell", 10, 100), ref_price=100, bar_volume=1000, meta=meta)
    expect(close(s.price, 100 * (1 - slip)), f"sell price {s.price}")
    p = fm.fill(OrderIntent("X", "buy", 80, 100), ref_price=100, bar_volume=1000, meta=meta)
    expect(p.qty == 50 and close(p.cancelled_qty, 30), f"participation cap {p}")
    expect(p.reason == "participation_cap" and close(p.price, 100.5), f"cap slippage {p}")
    lot = fm.fill(
        OrderIntent("X", "buy", 1.23456789, 100), ref_price=100, bar_volume=1e6, meta=meta
    )
    expect(close(lot.qty, 1.234), f"lot rounding down {lot.qty}")
    small = fm.fill(OrderIntent("X", "buy", 0.05, 100), ref_price=100, bar_volume=1e6, meta=meta)
    expect(not small.filled and small.reason == "below_min_notional", f"min notional {small}")
    dry = fm.fill(OrderIntent("X", "buy", 1, 100), ref_price=100, bar_volume=0, meta=meta)
    expect(not dry.filled and dry.reason == "no_volume", f"zero volume {dry}")
    whole = fm.fill(
        OrderIntent("X", "sell", 1.2345678, 100),
        ref_price=100,
        bar_volume=1e6,
        meta=meta,
        full_exit=True,
    )
    expect(whole.qty == 1.2345678, f"full exit must sell the exact position, got {whole.qty}")
    return "slippage, fee, participation cap, lot rounding, min notional, zero volume, full exit"


def _d19_run(basis: str) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    n = 40
    volumes = np.full(n, 1e6)
    volumes[20] = 100.0  # the decision bar: thin
    volumes[21] = 1e9  # the fill bar: huge, unknown at its open
    frames = {"AAA/USDT": bars(np.full(n, 100.0), volumes=volumes)}
    cfg = config(backtest={"participation_basis": basis})
    strat = Scripted(lambda ctx: {"AAA/USDT": 0.5} if ctx.bar_index == 20 else {})
    res = Backtester(cfg, strat, frames).run()
    return res.trades, res.events


def check_prev_bar_volume() -> str:
    expect(config().backtest.participation_basis == "prev_bar", "default basis is not prev_bar")
    trades, events = _d19_run("prev_bar")
    fill_ts = pd.Timestamp(D0) + pd.Timedelta(days=21)
    buys = trades[(trades["side"] == "buy")]
    expect(len(buys) == 1 and buys["ts_fill"].iloc[0] == fill_ts, f"one buy at bar 21: {buys}")
    qty, price = float(buys["qty"].iloc[0]), float(buys["price"].iloc[0])
    expect(close(qty, 5.0), f"prev_bar cap is 5% of the previous bar's 100 units, got {qty}")
    expect(close(price, 100 * 1.005), f"prev_bar slippage hits the 50 bps cap, got {price}")
    partial = [e for e in events if e["type"] == "partial_fill"]
    cancelled = partial[0]["cancelled_qty"] if len(partial) == 1 else -1.0
    expect(close(cancelled, 495.0, 1e-6), f"partial_fill event {partial}")
    expect(int((trades["side"] == "buy").sum()) == 1, "the cancelled remainder was carried")
    trades_fb, _ = _d19_run("fill_bar")
    buy = trades_fb[trades_fb["side"] == "buy"]
    q2, p2 = float(buy["qty"].iloc[0]), float(buy["price"].iloc[0])
    # The risk layer's MarketMeta.round_qty turns 500 into 499.99999 (one lot of float edge).
    slip = 0.0005 + 0.1 * (q2 * 100) / (100 * 1e9)
    expect(close(q2, 500.0, 1e-6) and close(p2, 100 * (1 + slip)), f"fill_bar fill {q2} @ {p2}")
    return "prev_bar: 5 of 500 filled at the 50 bps cap, rest cancelled; fill_bar: 500 filled"


# --------------------------------------------------------------------------- warm-up (D18)


def check_warmup() -> str:
    a = bars(100 + np.sin(np.arange(200) / 7.0) * 5)
    b = bars(50 + np.cos(np.arange(100) / 5.0) * 3, start=D0 + pd.Timedelta(days=100))
    c = bars(np.full(10, 20.0), start=D0 + pd.Timedelta(days=150))
    frames = {"AAA/USDT": a, "BBB/USDT": b, "CCC/USDT": c}
    bad: list[str] = []

    def plan(ctx: BarContext) -> dict[str, float]:
        for sym, frame in ctx.features.items():
            if frame.index[-1] != pd.Timestamp(ctx.ts):
                bad.append(f"{sym} frame does not end at {ctx.ts}")
            if not math.isfinite(float(ctx.last(sym)["sma_20"])):
                bad.append(f"{sym} has NaN sma_20 at {ctx.ts}")
        return {}

    strat = Scripted(plan, requires=("sma_20",), warmup=5)
    bt = Backtester(config(), strat, frames)
    res = bt.run()
    expect(bt.bars_required() == 25, f"bars_required {bt.bars_required()} != 20 + 5")
    expect(not bad, bad[0] if bad else "")
    first: dict[str, datetime] = {}
    for ts, syms in strat.seen:
        for sym in syms:
            first.setdefault(sym, ts)
    want_a, want_b = a.index[25], b.index[25]
    expect(pd.Timestamp(first["AAA/USDT"]) == want_a, f"AAA first seen {first.get('AAA/USDT')}")
    expect(pd.Timestamp(first["BBB/USDT"]) == want_b, f"BBB first seen {first.get('BBB/USDT')}")
    expect("CCC/USDT" not in first, "CCC (10 bars) must never be tradable")
    warm = {e["symbol"]: e for e in res.events if e["type"] == "warmup"}
    expect(sorted(warm) == sorted(frames), f"one warmup event per symbol: {sorted(warm)}")
    n_warm = sum(1 for e in res.events if e["type"] == "warmup")
    expect(n_warm == 3, f"{n_warm} warmup events for 3 symbols")
    expect(warm["BBB/USDT"]["ts"] == want_b.isoformat(), f"BBB warmup event {warm['BBB/USDT']}")
    expect(warm["CCC/USDT"]["ts"] is None, "CCC warmup event should have ts None")
    return "late-listed BBB tradable only after 25 own bars; no NaN features seen; 3 warmup events"


# --------------------------------------------------------------------------- execution


def check_sells_before_buys() -> str:
    n = 40
    frames = {"AAA/USDT": bars(np.full(n, 100.0)), "BBB/USDT": bars(np.full(n, 50.0))}
    sched: dict[int, dict[str, float]] = {1: {"AAA/USDT": 1.0}, 20: {"BBB/USDT": 1.0}}
    res = Backtester(config(), Scripted(hold_or(sched)), frames).run()
    t = res.trades
    switch = t[t["ts_fill"] == pd.Timestamp(D0) + pd.Timedelta(days=21)]
    expect(list(switch["side"]) == ["sell", "buy"], f"switch bar order {list(switch['side'])}")
    expect(list(switch["symbol"]) == ["AAA/USDT", "BBB/USDT"], "sell AAA then buy BBB")
    bought = float(switch["qty"].iloc[1] * switch["price"].iloc[1])
    expect(bought > 0.95 * 100_000, f"the sale did not fund the buy ({bought:.0f})")
    caps = [e for e in res.events if e["type"] == "cash_cap"]
    expect(len(caps) >= 2, "100% targets with costs must be scaled to the cash (cash_cap)")
    expect(all(e["filled_qty"] < e["requested_qty"] for e in caps), "cash_cap did not scale")
    expect(float(res.equity_curve["cash"].min()) >= -1e-6, "cash went negative")
    return f"sells fill before buys; {len(caps)} cash_cap events, buys scaled, cash never < 0"


def check_reasons() -> str:
    n = 30
    frames = {"AAA/USDT": bars(np.full(n, 100.0))}
    sched = {1: {"AAA/USDT": 0.5}, 5: {"AAA/USDT": 0.8}, 10: {"AAA/USDT": 0.3}, 15: {}}
    res = Backtester(config(), Scripted(hold_or(sched)), frames).run()
    got = list(zip(res.trades["side"], res.trades["reason"], strict=True))
    want = [("buy", "signal"), ("buy", "rebalance"), ("sell", "rebalance"), ("sell", "signal")]
    expect(got == want, f"trade reasons {got}")
    closes = np.r_[np.full(10, 100.0), np.full(n - 10, 60.0)]
    crash = {"AAA/USDT": bars(closes)}
    keep = Scripted(lambda ctx: {"AAA/USDT": 1.0})
    cfg = config(risk={"max_drawdown": 0.15, "backtest_halts": "enforce"})
    enf = Backtester(cfg, keep, crash).run()
    reasons = list(enf.trades["reason"])
    expect("risk_exit" in reasons, f"no risk_exit trade under enforce: {reasons}")
    after = enf.trades.iloc[reasons.index("risk_exit") + 1 :]
    expect(not (after["side"] == "buy").any(), "bought again while halted")
    expect(len(enf.metrics["halts"]) == 1, f"halts {enf.metrics['halts']}")
    hold = Scripted(lambda ctx: {"AAA/USDT": 1.0})
    rec = Backtester(config(risk={"max_drawdown": 0.15}), hold, crash).run()
    expect("risk_exit" not in set(rec.trades["reason"]), "record mode must not flatten")
    expect(len(rec.metrics["halts"]) >= 1, "record mode must still record the breach")
    return "signal / rebalance / rebalance / signal; enforce flattens once (risk_exit), record not"


# --------------------------------------------------------------------------- accounting


def check_strict_smoke() -> str:
    cfg, frames = quickstart(SCRATCH)
    done: list[str] = []
    for name in ("sma_cross", "boll_revert", "xs_rank"):
        c = cfg.with_strategy(name)
        params = dict(c.strategy.params)
        if name == "xs_rank":
            params["model_dir"] = str(SCRATCH / "models")
        try:
            strat = build_strategy(name, params, timeframe=c.timeframe, universe=c.universe)
        except ConfigError as exc:
            done.append(f"{name} skipped ({exc})")
            continue
        try:
            res = run_backtest(c, strategy=strat, frames=frames, strict=True)
        except AccountingError as exc:
            raise CheckError(f"{name}: strict accounting fired: {exc}") from exc
        eq = res.equity_curve
        ident = (eq["equity"] - eq["cash"]).abs().max()
        expect(math.isfinite(float(ident)), f"{name}: non-finite curve")
        done.append(f"{name} {res.metrics['n_trades']} fills")
    p = Portfolio(1000.0, strict=True)
    p.apply_fill(
        ts_signal=D0,
        ts_fill=D0,
        symbol="X",
        side="buy",
        qty=1.0,
        price=100.0,
        fee=0.1,
        slippage_cost=0.05,
        reason="signal",
    )
    p.mark(D0, {"X": 101.0})
    p.cash += 5.0
    try:
        p.mark(D0, {"X": 101.0})
    except AccountingError:
        pass
    else:
        raise CheckError("tampered cash was not caught")
    p.cash -= 5.0
    try:
        p.apply_fill(
            ts_signal=D0,
            ts_fill=D0,
            symbol="X",
            side="sell",
            qty=2.0,
            price=100.0,
            fee=0.0,
            slippage_cost=0.0,
            reason="signal",
        )
    except AccountingError:
        pass
    else:
        raise CheckError("oversized sell was not caught")
    p.fees_paid += 1.0
    try:
        p.verify()
    except AccountingError:
        pass
    else:
        raise CheckError("fee total mismatch was not caught")
    return "strict on, no assertion fired: " + ", ".join(done) + "; tampering is caught"


# --------------------------------------------------------------------------- determinism, I/O


def check_determinism() -> str:
    cfg, frames = quickstart(SCRATCH)
    paths = []
    metrics = []
    for k in range(2):
        strat = build_strategy("sma_cross", cfg.strategy.params)
        res = run_backtest(cfg, strategy=strat, frames=frames)
        paths.append(res.save(SCRATCH / f"det{k}"))
        metrics.append(res.metrics)
    for name in ("result.json", "events.jsonl"):
        a, b = ((p / name).read_bytes() for p in paths)
        expect(a == b, f"{name} differs between two identical runs")
    expect(metrics[0] == metrics[1], "metrics dicts differ between two identical runs")
    text = (paths[0] / "result.json").read_text(encoding="utf-8")
    expect("generated_at" not in text, "wall-clock field in result.json")
    return "two identical runs: byte-identical result.json and events.jsonl, equal metrics"


def check_save_load() -> str:
    cfg, frames = quickstart(SCRATCH)
    res = run_backtest(cfg, frames=frames)
    out = res.save(SCRATCH / "saved")
    back = BacktestResult.load(out)
    for name in ("run_id", "strategy", "params", "metrics", "config", "events", "banners"):
        expect(getattr(back, name) == getattr(res, name), f"{name} differs after load")
    pd.testing.assert_frame_equal(back.equity_curve, res.equity_curve)
    pd.testing.assert_frame_equal(back.trades, res.trades)
    pd.testing.assert_frame_equal(back.round_trips, res.round_trips)
    expect(res.regimes is not None and back.regimes is not None, "regimes lost")
    pd.testing.assert_frame_equal(back.regimes, res.regimes)
    expect(back.to_json() == res.to_json(), "result.json differs after a round trip")
    files = sorted(p.name for p in out.iterdir())
    return f"save/load round-trips every field but features; files {files}"


# --------------------------------------------------------------------------- metrics (D03)


def check_round_trips() -> str:
    days = [pd.Timestamp(D0) + pd.Timedelta(days=k) for k in range(4)]
    trades = pd.DataFrame(
        {
            "ts_fill": days,
            "symbol": ["X"] * 4,
            "side": ["buy", "buy", "sell", "sell"],
            "qty": [10.0, 10.0, 15.0, 5.0],
            "price": [100.0, 110.0, 120.0, 90.0],
            "fee": [1.0, 1.1, 1.8, 0.45],
        }
    )
    rt = mx.match_round_trips(trades, pd.DatetimeIndex(days))
    expect(len(rt) == 3, f"{len(rt)} round trips, want 3")
    want = [(10.0, 197.8, 2), (5.0, 48.85, 1), (5.0, -101.0, 2)]
    for row, (qty, pnl, held) in zip(rt.itertuples(), want, strict=True):
        expect(close(row.qty, qty) and close(row.pnl, pnl), f"round trip {row}")
        expect(row.bars_held == held, f"bars_held {row.bars_held} != {held}")
    stats = mx.trade_stats(trades)
    expect(stats["n_trades"] == 4 and stats["n_round_trips"] == 3, f"counts {stats}")
    expect(close(stats["hit_rate"], 2 / 3), f"hit rate {stats['hit_rate']}")
    expect(close(stats["avg_win"], (197.8 + 48.85) / 2), f"avg win {stats['avg_win']}")
    expect(close(stats["avg_loss"], -101.0), f"avg loss {stats['avg_loss']}")
    expect(close(stats["profit_factor"], (197.8 + 48.85) / 101.0), "profit factor")
    only_wins = mx.trade_stats(trades.iloc[:3])
    expect(only_wins["profit_factor"] is None, "profit factor with no losses must be None")
    cfg, frames = quickstart(SCRATCH)
    res = run_backtest(cfg, frames=frames)
    m, r = res.metrics, res.round_trips
    expect(m["n_round_trips"] == len(r) > 0, "n_round_trips != len(round_trips)")
    expect(m["n_trades"] == len(res.trades), "n_trades is not the fill count")
    expect(close(m["hit_rate"], float((r["pnl"] > 0).mean())), "hit rate not from round trips")
    sells = int((res.trades["side"] == "sell").sum())
    return (
        f"FIFO matches by hand; quickstart {len(res.trades)} fills, {sells} sells, {len(r)} trips"
    )


def check_metric_formulas() -> str:
    e = np.array([100.0, 110.0, 99.0, 108.9])
    idx = pd.date_range(D0, periods=4, freq="1D", tz="UTC", name="ts")
    curve = pd.DataFrame({"equity": e, "exposure": [0.0, 0.5, 0.5, 1.0]}, index=idx)
    r = np.diff(e) / e[:-1]
    sd = math.sqrt(sum((x - r.mean()) ** 2 for x in r) / (len(r) - 1))
    a = 365.0
    want_sharpe = r.mean() / sd * math.sqrt(a)
    want_sortino = r.mean() / math.sqrt(sum(min(x, 0.0) ** 2 for x in r) / len(r)) * math.sqrt(a)
    want_cagr = (108.9 / 100.0) ** (a / 3) - 1
    m = mx.compute_metrics(
        curve,
        pd.DataFrame(),
        per_year=a,
        initial_cash=100.0,
        gross_buys=1000.0,
        gross_sells=500.0,
        fees_paid=2.0,
        slippage_paid=1.0,
    )
    expect(close(m["sharpe"], want_sharpe) and close(m["sharpe"], 5.515131, 1e-6), "Sharpe")
    expect(close(m["sortino"], want_sortino) and close(m["sortino"], 11.030261, 1e-6), "Sortino")
    expect(close(m["volatility"], sd * math.sqrt(a)), "volatility")
    expect(close(m["max_drawdown"], -0.1) and m["max_drawdown_duration_bars"] == 2, "drawdown")
    expect(close(m["cagr"], want_cagr) and close(m["calmar"], want_cagr / 0.1), "CAGR/Calmar")
    expect(close(m["total_return"], 0.089), "total return")
    turnover = (1500.0 / 2) / e.mean() / (3 / a)
    expect(close(m["turnover_annual"], turnover), f"turnover {m['turnover_annual']}")
    expect(close(m["fees_pct_of_gross_pnl"], 2.0 / 11.9), "fees share of gross PnL")
    expect(close(m["exposure"], 0.5), "exposure")
    rr = np.array([0.01, 0.02, -0.03, 0.04, 0.0])
    z = (rr - rr.mean()) / rr.std(ddof=0)
    sk, ku = mx.skew_kurt(rr)
    expect(close(sk, float((z**3).mean())) and close(ku, float((z**4).mean())), "skew/kurt")
    factors = {
        ("crypto", "1d"): 365.0,
        ("equities", "1d"): 252.0,
        ("crypto", "1h"): 8760.0,
        ("equities", "1h"): 1638.0,
    }
    for (mkt, tf), want in factors.items():
        got = annualisation_factor(mkt, tf)
        expect(close(got, want), f"annualisation {mkt} {tf}: {got}")
    flat = pd.DataFrame({"equity": [100.0] * 5}, index=idx.append(idx[-1:] + pd.Timedelta("1D")))
    for case in (pd.DataFrame({"equity": []}), curve.iloc[:1], flat):
        out = mx.compute_metrics(case, pd.DataFrame(), per_year=a, initial_cash=0.0)
        bad = [k for k, v in out.items() if isinstance(v, float) and not math.isfinite(v)]
        expect(not bad, f"non-finite metrics on a degenerate curve: {bad}")
    reg = pd.DataFrame({"trend_regime_200": [1.0, 1.0, 0.0, 1.0]}, index=idx)
    by = mx.performance_by_regime(mx.bar_returns(curve["equity"]), reg, a)
    expect(list(by) == ["trend_regime_200=1"] and by["trend_regime_200=1"]["n_bars"] == 2, "regime")
    return "Sharpe, Sortino, vol, drawdown, CAGR, Calmar, turnover, fees share, skew, kurtosis, A"


# --------------------------------------------------------------------------- windows, diagnostics


def check_windowed() -> str:
    cfg, frames = quickstart(SCRATCH)
    calls = {"n": 0}
    original = FeatureBuilder.build

    def counting(self: FeatureBuilder, *args: Any, **kwargs: Any) -> dict[str, pd.DataFrame]:
        calls["n"] += 1
        return original(self, *args, **kwargs)

    c = cfg.with_strategy("boll_revert")
    FeatureBuilder.build = counting  # type: ignore[method-assign]
    try:
        bt = Backtester(c, build_strategy("boll_revert"), frames)
        full = bt.run()
        w1 = bt.run(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 12, 31, tzinfo=UTC))
        w2 = bt.run(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 12, 31, tzinfo=UTC))
    finally:
        FeatureBuilder.build = original  # type: ignore[method-assign]
    expect(calls["n"] == 1, f"features built {calls['n']} times for 3 runs")
    expect(w1.metrics == w2.metrics, "two identical windowed runs differ (state leaked)")
    pd.testing.assert_frame_equal(w1.trades, w2.trades)
    fresh = Backtester(c, build_strategy("boll_revert"), frames).run(
        datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 12, 31, tzinfo=UTC)
    )
    expect(fresh.metrics == w1.metrics, "a window after a full run differs from a fresh window")
    first, last = w1.equity_curve.index[0], w1.equity_curve.index[-1]
    expect(str(first.date()) == "2024-01-01" and str(last.date()) == "2024-12-31", "window edges")
    expect(full.metrics["n_bars"] > w1.metrics["n_bars"], "window not narrower than full run")
    return f"features built once for 3 runs; window {first.date()}..{last.date()} reproducible"


def check_this_close() -> str:
    n = 30
    frames = {"AAA/USDT": bars(100 + np.arange(n, dtype=float))}
    cfg = config(backtest={"fill_at": "this_close"})
    with structlog.testing.capture_logs() as logs:
        res = Backtester(cfg, Scripted(hold_or({3: {"AAA/USDT": 0.5}, 9: {}})), frames).run()
    warned = [e for e in logs if e.get("event") == "fill_at_this_close"]
    expect(bool(warned) and warned[0]["log_level"] == "warning", "no this_close warning logged")
    expect(bool(res.banners) and "this_close" in res.banners[0], "no banner in the result")
    expect(res.metrics["fill_at"] == "this_close", "fill_at not recorded in metrics")
    same = (res.trades["ts_fill"] == res.trades["ts_signal"]).all()
    expect(len(res.trades) == 2 and bool(same), "this_close fills must be on the signal bar")
    normal = Backtester(config(), Scripted(hold_or({3: {"AAA/USDT": 0.5}})), frames).run()
    expect(not normal.banners, "banner set without this_close")
    lag = (normal.trades["ts_fill"] - normal.trades["ts_signal"]).iloc[0]
    expect(lag == pd.Timedelta(days=1), f"next_open fill lag {lag}")
    return "this_close: warning logged, banner set, fills on the signal bar; next_open lags 1 bar"


def check_market_meta() -> str:
    example = template_dir() / "examples" / "market_meta_example.json"
    meta = load_market_meta(example, symbols=["BTC/USDT"], market="crypto")
    expect(meta["AAPL"].lot_step == 1e-6 and meta["AAPL"].min_notional == 1.0, "AAPL entry")
    expect(meta["SYN1/USDT"].lot_step == 1e-5, "SYN1/USDT entry")
    expect(meta["BTC/USDT"].min_notional == 10.0, "BTC/USDT default")
    absent = load_market_meta(SCRATCH / "nope.json", symbols=["MSFT"], market="equities")
    expect(absent["MSFT"].min_notional == 1.0 and absent["MSFT"].taker_fee == 0.0, "defaults")
    folder = SCRATCH / "metadir"
    folder.mkdir(exist_ok=True)
    (folder / "market_meta.json").write_text(example.read_text(encoding="utf-8"), "utf-8")
    expect("AAPL" in load_market_meta(folder), "directory form not read")
    bad = SCRATCH / "bad_meta.json"
    bad.write_text(json.dumps({"schema_version": 99, "symbols": {}}), encoding="utf-8")
    try:
        load_market_meta(bad)
    except ConfigError:
        pass
    else:
        raise CheckError("schema_version 99 was accepted")
    fixture = ROOT / "tests" / "fixtures" / "market_meta.json"
    note = "tests/fixtures/market_meta.json absent (02a)"
    if fixture.is_file():
        note = f"tests/fixtures/market_meta.json: {len(load_market_meta(fixture))} symbols"
    frames = {"AAA/USDT": bars(np.full(20, 100.0))}
    coarse = {"AAA/USDT": MarketMeta("AAA/USDT", min_notional=10.0, lot_step=1.0)}
    res = Backtester(
        config(), Scripted(hold_or({2: {"AAA/USDT": 0.333}})), frames, meta=coarse
    ).run()
    q = float(res.trades["qty"].iloc[0])
    expect(q == int(q) and q > 0, f"lot_step 1.0 not applied: qty {q}")
    return f"example and defaults load, bad version refused, lot step used by fills; {note}"


def check_speed() -> str:
    bench = str(ROOT / "scripts" / "bench_backtest.py")
    out = run([sys.executable, bench, "--budget", "60", "--json"])
    summary = json.loads(out.strip().splitlines()[-1])
    total = float(summary["total_seconds"])
    expect(total < 60.0, f"spec workload took {total:.1f}s (budget 60s)")
    per = ", ".join(f"{r['strategy']} {r['seconds']:.1f}s" for r in summary["runs"])
    skipped = f"; skipped {summary['skipped']}" if summary["skipped"] else ""
    return f"spec workload {total:.1f}s < 60s ({per}){skipped}"


CHECKS: tuple[tuple[str, Callable[[], str], bool], ...] = (
    ("ruff-check", check_ruff, True),
    ("ruff-format", check_format, True),
    ("mypy", check_mypy, True),
    ("lint-imports", check_lint_imports, True),
    ("loop-order", check_loop_order, False),
    ("no-loc-in-loop", check_no_loc, False),
    ("result-contract", check_contract, False),
    ("fill-model", check_fill_model, False),
    ("prev-bar-volume", check_prev_bar_volume, False),
    ("warmup-per-symbol", check_warmup, False),
    ("sells-before-buys", check_sells_before_buys, False),
    ("trade-reasons", check_reasons, False),
    ("strict-accounting", check_strict_smoke, False),
    ("determinism", check_determinism, False),
    ("save-load", check_save_load, False),
    ("round-trips", check_round_trips, False),
    ("metric-formulas", check_metric_formulas, False),
    ("windowed-runs", check_windowed, False),
    ("this-close", check_this_close, False),
    ("market-meta", check_market_meta, False),
    ("speed", check_speed, True),
)


def main(argv: list[str] | None = None) -> int:
    global SCRATCH
    parser = argparse.ArgumentParser(description="plan 02c done-when checks")
    parser.add_argument("--fast", action="store_true", help="skip the benchmark and static checks")
    args = parser.parse_args(argv)
    configure_logging(level="ERROR", console=False)
    failed: list[str] = []
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kestrel-check02c-", ignore_cleanup_errors=True) as tmp:
        SCRATCH = Path(tmp)
        for name, fn, slow in CHECKS:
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
        print(f"checks/02c: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/02c: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
