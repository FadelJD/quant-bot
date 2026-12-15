"""Re-run every "Done when" check of plan 02d (risk layer).

Standard library plus kestrel only. No network: the quickstart runs on synthetic bars cached in a
temporary folder. One line per check; exit 1 if any check fails. Run from the repo root:

    uv run python scripts/checks/02d.py
    uv run python scripts/checks/02d.py --fast    # skip ruff, mypy and lint-imports

Done-when lines and the checks that cover them:

- Order of operations documented in the package docstring and matches the code: ``pipeline-order``.
- Trade count on the synthetic quickstart drops with the band on (D02): ``band-mechanism`` and
  ``band-quickstart``. The plan's "order of magnitude" is not reached at the decided band of 0.02
  (B08); the measured factor is printed on a ``PARKED`` line that does not change the exit code.
  See ``docs/handoff/02d.md``.
- Halting twice produces one set of flatten orders: ``halt-idempotent``.
- ``RiskEngine.state()`` round-trips through JSON: ``state-json``.
- D07 closed: ``d07-start-of-day``.
- Static checks: ``ruff-check``, ``ruff-format``, ``mypy`` (whole tree), ``lint-imports``.

The other work items: ``breach``, ``sizing``, ``limits-invariants``, ``limit-report``,
``stale-adapter``, ``backtest-halts``, ``caller-api``.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import inspect
import json
import math
import os
import pickle
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import kestrel.risk
from kestrel.config import RiskConfig, load_run_config, template_dir
from kestrel.risk import (
    BREACH_KINDS,
    PIPELINE_STEPS,
    Breach,
    LimitReport,
    RiskEngine,
    apply_limits,
    size_fixed_fraction,
    size_vol_target,
)
from kestrel.risk import limits as limits_mod
from kestrel.risk import sizing as sizing_mod
from kestrel.types import MarketMeta, OrderIntent

ROOT = Path(__file__).resolve().parents[2]
RISK_SRC = ROOT / "src" / "kestrel" / "risk"
SCRATCH: Path
T0 = datetime(2025, 1, 6, 14, 0, tzinfo=UTC)
"""A Monday, 14:00 UTC (09:00 in New York)."""
BAND_MIN_FACTOR = 5.0
"""Regression floor for D02: without the band the quickstart re-trades drift on every bar."""
PARKED: list[str] = []


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def expect(cond: bool, msg: str) -> None:
    """Raise CheckError with ``msg`` unless ``cond``."""
    if not cond:
        raise CheckError(msg)


def run(cmd: list[str]) -> str:
    """Run a command from the repo root; raise CheckError with the output tail on failure."""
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


META = MarketMeta(symbol="*", min_notional=10.0, lot_step=1e-6)


def book(
    weights: dict[str, float], *, equity: float = 100_000.0, price: float = 100.0
) -> tuple[dict[str, float], dict[str, float], dict[str, MarketMeta]]:
    """Positions holding ``weights`` of ``equity`` at one price, with matching prices and meta."""
    positions = {s: w * equity / price for s, w in weights.items() if w > 0}
    return positions, dict.fromkeys(weights, price), {s: META for s in weights}


def post_weights(
    orders: list[OrderIntent],
    positions: dict[str, float],
    prices: dict[str, float],
    equity: float,
) -> dict[str, float]:
    """Weights after the orders fill at their reference prices."""
    qty = dict(positions)
    for o in orders:
        qty[o.symbol] = qty.get(o.symbol, 0.0) + (o.qty if o.side == "buy" else -o.qty)
    return {s: q * prices[s] / equity for s, q in qty.items() if q > 1e-12}


# --------------------------------------------------------------------------- checks


def check_pipeline_order() -> str:
    doc = kestrel.risk.__doc__ or ""
    documented = re.findall(r"^\s*\d+\.\s+``(\w+)``", doc, flags=re.MULTILINE)
    expect(
        tuple(documented) == PIPELINE_STEPS,
        f"package docstring lists {documented}, PIPELINE_STEPS is {list(PIPELINE_STEPS)}",
    )
    functions = {
        "clamp_negatives": "clamp_negatives",
        "size": "size_weights",
        "cap_per_symbol": "cap_per_symbol",
        "scale_gross": "scale_gross",
        "no_trade_band": "no_trade_band",
        "delta_orders": "delta_orders",
        "lot_rounding": "round_lots",
        "min_notional": "drop_below_min_notional",
        "max_orders_per_bar": "cap_order_count",
    }
    expect(set(functions) == set(PIPELINE_STEPS), "step-to-function map out of date")
    tree = ast.parse(inspect.getsource(limits_mod.apply_limits))
    calls = sorted(
        (node.lineno, node.col_offset, node.func.id)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in functions.values()
    )
    in_code = [name for _, _, name in calls]
    expected = [functions[s] for s in PIPELINE_STEPS]
    expect(in_code == expected, f"apply_limits calls {in_code}, expected {expected}")
    positions, prices, meta = book({"A": 0.2, "B": 0.1})
    _, report = apply_limits(
        {"A": 0.3, "C": 0.2},
        equity=100_000.0,
        positions=positions,
        prices={**prices, "C": 100.0},
        meta=meta,
        cfg=RiskConfig(),
    )
    expect(tuple(report.steps) == PIPELINE_STEPS, f"apply_limits ran {report.steps}")
    return f"docstring, PIPELINE_STEPS, apply_limits calls and trace agree: {len(expected)} steps"


def check_band_mechanism() -> str:
    cfg = RiskConfig()
    expect(cfg.rebalance_band == 0.02, f"risk.rebalance_band default is {cfg.rebalance_band}")
    eq = 100_000.0
    # Drift inside the band: nothing trades.
    positions, prices, meta = book({"A": 0.24, "B": 0.26, "C": 0.2})
    targets = {"A": 0.25, "B": 0.25, "C": 0.2}
    orders, report = apply_limits(
        targets, equity=eq, positions=positions, prices=prices, meta=meta, cfg=cfg
    )
    expect(orders == [], f"drift inside the band traded: {orders}")
    expect(report.held_by_band == 3, f"held_by_band {report.held_by_band}, expected 3")
    # Same book with the band off: the drift is re-traded (D02).
    off = RiskConfig(rebalance_band=0.0)
    orders_off, _ = apply_limits(
        targets, equity=eq, positions=positions, prices=prices, meta=meta, cfg=off
    )
    expect({o.symbol for o in orders_off} == {"A", "B"}, f"band off traded {orders_off}")
    # Outside the band: trades back to target.
    positions, prices, meta = book({"A": 0.20, "B": 0.25})
    orders, _ = apply_limits(
        {"A": 0.25, "B": 0.25}, equity=eq, positions=positions, prices=prices, meta=meta, cfg=cfg
    )
    expect([(o.symbol, o.side) for o in orders] == [("A", "buy")], f"outside band: {orders}")
    after = post_weights(orders, positions, prices, eq)
    expect(abs(after["A"] - 0.25) < 1e-6, f"A rebalanced to {after['A']}")
    # Entries and exits always go, however small.
    positions, prices, meta = book({"A": 0.25, "E": 0.01, "D": 0.0})
    orders, _ = apply_limits(
        {"A": 0.25, "D": 0.01}, equity=eq, positions=positions, prices=prices, meta=meta, cfg=cfg
    )
    got = {(o.symbol, o.side, o.reason) for o in orders}
    expect(got == {("D", "buy", "signal"), ("E", "sell", "signal")}, f"entry/exit: {got}")
    expect(
        next(o for o in orders if o.symbol == "E").qty == positions["E"], "exit left a remainder"
    )
    # Gross pressure from a top-up: the top-up is deferred, gross stays within the limit.
    positions, prices, meta = book({"A": 0.26, "B": 0.26, "C": 0.26, "D": 0.20})
    targets4 = dict.fromkeys("ABCD", 0.25)
    orders, report = apply_limits(
        targets4, equity=eq, positions=positions, prices=prices, meta=meta, cfg=cfg
    )
    expect(orders == [], f"top-up under gross pressure should be deferred: {orders}")
    # Gross pressure from an entry: the entry goes, held positions above target are trimmed.
    positions, prices, meta = book({"A": 0.26, "B": 0.26, "C": 0.26, "D": 0.0})
    orders, _ = apply_limits(
        targets4, equity=eq, positions=positions, prices=prices, meta=meta, cfg=cfg
    )
    after = post_weights(orders, positions, prices, eq)
    expect(any(o.symbol == "D" and o.side == "buy" for o in orders), f"entry dropped: {orders}")
    expect(sum(after.values()) <= 1.0 + 1e-9, f"post-trade gross {sum(after.values()):.6f} > 1")
    return (
        "drift < 0.02 holds (3 held, 0 orders; band off re-trades 2); > 0.02 trades to target; "
        "entries and exits always go; gross limit kept (top-up deferred, entry funded by trims)"
    )


_FRAMES: dict[str, Any] = {}


def _quickstart_trades(band: float) -> int:
    from kestrel.backtest.engine import Backtester
    from kestrel.data.service import DataService
    from kestrel.data.universe import load_universe
    from kestrel.strategies.base import build_strategy

    cfg = load_run_config(template_dir() / "quickstart_synthetic.yaml")
    if not _FRAMES:
        universe = load_universe(cfg.universe, template_dir() / "universes")
        service = DataService.from_config(cfg.data, cfg.market, root=SCRATCH)
        bars = service.get_universe_bars(
            universe.symbols, cfg.timeframe, cfg.backtest.start_ts, cfg.backtest.end_ts
        )
        _FRAMES.update(dict(bars))
    run_cfg = cfg.model_copy(deep=True)
    run_cfg.risk.rebalance_band = band
    strategy = build_strategy(
        run_cfg.strategy.name, run_cfg.strategy.params, timeframe=run_cfg.timeframe
    )
    result = Backtester(run_cfg, strategy, dict(_FRAMES), run_id=f"check02d-{band}").run()
    return len(result.trades)


def check_band_quickstart() -> str:
    band = load_run_config(template_dir() / "quickstart_synthetic.yaml").risk.rebalance_band
    expect(band == 0.02, f"quickstart rebalance_band is {band}, expected 0.02 (B08)")
    off, on = _quickstart_trades(0.0), _quickstart_trades(band)
    expect(on > 0, "no trades with the band on")
    factor = off / on
    expect(
        factor >= BAND_MIN_FACTOR,
        f"{off} -> {on} trades is only {factor:.1f}x (D02 regression floor {BAND_MIN_FACTOR}x)",
    )
    if factor < 10.0:
        PARKED.append(
            f"band-order-of-magnitude: plan target 10x not reached at band {band}: "
            f"{off} -> {on} trades ({factor:.1f}x); see docs/handoff/02d.md"
        )
    return f"synthetic quickstart sma_cross: {off} trades with band 0 -> {on} with band {band}"


def check_halt_idempotent() -> str:
    e = RiskEngine(RiskConfig(), initial_equity=100_000.0)
    positions = {"A": 10.0, "B": 5.0}
    prices = {"A": 100.0, "B": 200.0}
    flatten_sets: list[list[OrderIntent]] = []

    def caller(breach: Breach | None) -> None:
        """What a backtester or live loop does: flatten only when a breach comes back."""
        if breach:
            orders = e.flatten_orders(positions, prices)
            if orders:
                flatten_sets.append(orders)
            positions.clear()  # the orders execute

    expect(e.on_equity(T0, 100_000.0) is None, "no breach expected at the start")
    first = e.on_equity(T0 + timedelta(hours=1), 96_000.0)
    expect(
        isinstance(first, Breach) and first.kind == "daily_loss", f"first halt returned {first!r}"
    )
    caller(first)
    expect(
        [(o.symbol, o.side, o.qty, o.reason) for o in flatten_sets[0]]
        == [("A", "sell", 10.0, "risk_exit"), ("B", "sell", 5.0, "risk_exit")],
        f"flatten orders {flatten_sets[0]}",
    )
    # The same breach again, and a second daily-loss halt: nothing changes.
    second = e.on_equity(T0 + timedelta(hours=2), 95_000.0)
    expect(second is None, f"second daily-loss mark returned {second!r}")
    caller(second)
    expect(
        e.set_halt("again", T0, until_next_day=True, kind="daily_loss") is False,
        "set_halt while halted changed the state",
    )
    expect(len(e.breaches) == 1, f"{len(e.breaches)} breaches after halting twice, expected 1")
    orders, report = e.targets_to_orders(
        {"A": 0.2}, equity=95_000.0, positions={}, prices=prices, meta={}
    )
    expect(orders == [] and bool(report.notes), "targets traded while halted")
    # Escalation: a drawdown during a daily-loss halt turns it into one that needs a resume;
    # the book is already flat, so no second set of flatten orders appears.
    escalated = e.on_equity(T0 + timedelta(hours=3), 84_000.0)
    expect(
        isinstance(escalated, Breach) and escalated.kind == "drawdown",
        f"escalation returned {escalated!r}",
    )
    caller(escalated)
    expect(e.halt.kind == "drawdown" and not e.halt.until_next_day, f"halt is {e.halt}")
    for later in (
        e.on_equity(T0 + timedelta(hours=4), 83_000.0),
        e.manual_halt("owner /halt", T0 + timedelta(hours=5)),
        e.on_adapter_error(T0 + timedelta(hours=5)),
    ):
        expect(later is None, f"halted engine returned {later!r}")
        caller(later)
    expect(e.set_halt("x", T0) is False, "set_halt while halted changed the state")
    expect(len(flatten_sets) == 1, f"{len(flatten_sets)} flatten sets, expected 1")
    expect(e.flatten_orders({}, {}) == [], "flatten with no positions is not empty")
    # The simplest form: a person halts twice.
    m = RiskEngine(RiskConfig(), initial_equity=1.0)
    once = m.manual_halt("halt", T0)
    twice = m.manual_halt("halt", T0)
    expect(isinstance(once, Breach) and twice is None, f"manual halts: {once!r}, {twice!r}")
    return "halting twice (each way) gives 1 breach and 1 flatten set; escalation adds none"


def check_state_json() -> str:
    cfg = RiskConfig()
    e = RiskEngine(cfg, initial_equity=100_000.0, session_tz="America/New_York")
    e.on_equity(T0, 100_000.0)
    e.on_equity(T0 + timedelta(hours=2), 110_000.0)
    expect(e.on_equity(T0 + timedelta(days=1), 107_000.0) is None, "unexpected breach")
    e.on_adapter_error(T0)
    e.on_adapter_error(T0)
    e.targets_to_orders({"A": -0.1}, equity=100_000.0, positions={}, prices={}, meta={})
    e.manual_halt("owner pressed /halt", T0 + timedelta(days=1, hours=1))
    state = e.state()
    text = json.dumps(state, allow_nan=False, sort_keys=True)
    restored = RiskEngine(cfg, initial_equity=1.0, session_tz="America/New_York")
    restored.load_state(json.loads(text))
    expect(restored.state() == state, "state differs after a JSON round trip")
    expect(
        json.dumps(restored.state(), allow_nan=False, sort_keys=True) == text,
        "JSON differs after a round trip",
    )
    expect(
        restored.peak_equity == 110_000.0 and restored.sod_equity == 110_000.0,
        "peak or start-of-day not restored",
    )
    expect(restored.halt.halted and restored.halt.kind == "manual", "halt not restored")
    expect(restored.breaches == e.breaches, "breaches not restored")
    for engine in (e, restored):
        engine.clear_halt()
    a = e.on_equity(T0 + timedelta(days=1, hours=2), 93_000.0)
    b = restored.on_equity(T0 + timedelta(days=1, hours=2), 93_000.0)
    expect(a == b and isinstance(a, Breach), f"restored engine behaves differently: {a!r} {b!r}")
    try:
        restored.load_state({**state, "schema_version": 99})
    except ValueError:
        pass
    else:
        raise CheckError("load_state accepted an unknown schema version")
    return f"state() -> JSON ({len(text)} bytes) -> load_state() is identical and behaves the same"


def check_d07() -> str:
    cfg = RiskConfig()
    # First day: start-of-day is the initial equity, so a crash on the first mark halts at once.
    e = RiskEngine(cfg, initial_equity=100_000.0)
    first = e.on_equity(T0, 96_000.0)
    expect(
        isinstance(first, Breach) and first.kind == "daily_loss",
        f"first-mark crash vs initial equity returned {first!r} (D07)",
    )
    # Rollover: the new day's start is the last equity of the previous day, no record_equity call.
    e = RiskEngine(cfg, initial_equity=100_000.0)
    expect(e.on_equity(T0, 100_000.0) is None, "unexpected breach")
    expect(e.on_equity(T0 + timedelta(hours=6), 102_000.0) is None, "unexpected breach")
    crash = e.on_equity(T0 + timedelta(days=1), 98_500.0)
    expect(
        e.sod_equity == 102_000.0 and e.sod_date == date(2025, 1, 7),
        f"start of day {e.sod_equity} on {e.sod_date}, expected 102000.0 on 2025-01-07",
    )
    expect(
        isinstance(crash, Breach) and crash.kind == "daily_loss",
        f"crash day returned {crash!r}",
    )
    # A daily-loss halt lifts at the next rollover; a drawdown halt does not.
    expect(e.on_equity(T0 + timedelta(days=2), 98_500.0) is None, "breach after rollover")
    expect(not e.halt.halted, "daily-loss halt did not lift on the next day")
    d = RiskEngine(cfg, initial_equity=100_000.0)
    dd = d.on_equity(T0, 84_000.0)
    expect(isinstance(dd, Breach) and dd.kind == "drawdown", f"drawdown returned {dd!r}")
    d.on_equity(T0 + timedelta(days=1), 84_000.0)
    expect(d.halt.halted, "drawdown halt lifted without a resume")
    d.clear_halt()
    expect(d.on_equity(T0 + timedelta(days=1, hours=1), 84_000.0) is None, "re-halted on resume")
    # Optional session rollover: 03:00 UTC is still the previous day in New York.
    utc, ny = (
        RiskEngine(cfg, initial_equity=1.0),
        RiskEngine(cfg, initial_equity=1.0, session_tz="America/New_York"),
    )
    late = datetime(2025, 1, 7, 3, 0, tzinfo=UTC)
    expect(utc.day_of(late) == date(2025, 1, 7), "UTC rollover wrong")
    expect(ny.day_of(late) == date(2025, 1, 6), "session rollover wrong")
    for engine in (utc, ny):
        engine.on_equity(datetime(2025, 1, 6, 20, 0, tzinfo=UTC), 100.0)
        engine.on_equity(late, 101.0)
    expect(utc.sod_equity == 100.0 and ny.sod_equity == 1.0, "rollover reference wrong")
    sources = "\n".join(p.read_text(encoding="utf-8") for p in sorted(RISK_SRC.glob("*.py")))
    expect("hasattr" not in sources, "hasattr is back in src/kestrel/risk")
    expect("sod_equity_for_new_day" not in sources, "the D07 helper is back")
    return (
        "first-day start is the initial equity; rollover start is the prior day's last equity; "
        "daily halt lifts next day, drawdown needs a resume; session zone optional; no hasattr"
    )


def check_breach() -> str:
    expect(
        BREACH_KINDS == ("daily_loss", "drawdown", "adapter_errors", "manual"),
        f"kinds {BREACH_KINDS}",
    )
    b = Breach("drawdown", "drawdown -16.00% exceeds 15%", T0)
    expect(
        [f.name for f in dataclasses.fields(b)] == ["kind", "reason", "ts", "until_next_day"],
        "fields",
    )
    expect(str(b) == b.reason and type(str(b)) is str, "str(breach) is not the reason")
    expect(bool(b) and b.flattens and not b.until_next_day, "truthiness or flags wrong")
    try:
        b.kind = "manual"  # type: ignore[misc]
    except dataclasses.FrozenInstanceError:
        pass
    else:
        raise CheckError("Breach is not frozen")
    expect(
        json.dumps({"r": b}) == json.dumps({"r": b.reason}), "Breach does not JSON as its reason"
    )
    expect(pickle.loads(pickle.dumps(b)) == b, "Breach does not pickle")
    expect(Breach.from_dict(b.to_dict()) == b, "to_dict/from_dict round trip")
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE halt(reason TEXT)")
    con.execute("INSERT INTO halt VALUES(?)", (b,))
    expect(con.execute("SELECT reason FROM halt").fetchone()[0] == b.reason, "sqlite bind")
    for bad in (("bogus", "x"), ("manual", "")):
        try:
            Breach(bad[0], bad[1], T0)  # type: ignore[arg-type]
        except ValueError:
            continue
        raise CheckError(f"Breach{bad} was accepted")
    errors = RiskEngine(RiskConfig(max_consecutive_adapter_errors=1), initial_equity=1.0)
    streak = errors.on_adapter_error(T0)
    expect(
        isinstance(streak, Breach) and streak.kind == "adapter_errors" and not streak.flattens,
        f"adapter streak returned {streak!r}",
    )
    return (
        "frozen (kind, reason, ts, until_next_day); str is the reason; truthy; JSON/pickle/sqlite"
    )


def check_sizing() -> str:
    ff = size_fixed_fraction({"A": 0.6, "B": 0.6, "C": -0.1}, 1.0)
    expect(ff == {"A": 0.5, "B": 0.5}, f"fixed_fraction {ff}")
    kw = {"target_vol": 0.15, "max_weight": 0.25, "max_gross": 1.0}
    vt = size_vol_target({"A": 0.5, "B": 0.5}, {"A": 0.6, "B": 0.3}, **kw)
    expect(math.isclose(vt["A"], 0.125) and math.isclose(vt["B"], 0.25), f"vol_target {vt}")
    capped = size_vol_target({"A": 0.5, "B": 0.5}, {"A": 0.3, "B": 0.15}, **kw)
    expect(capped == {"A": 0.25, "B": 0.25}, f"vol_target cap {capped}")
    unknown = size_vol_target({"A": 0.1, "B": 0.5}, {"A": float("nan"), "B": 0.0}, **kw)
    expect(unknown == {"A": 0.1, "B": 0.25}, f"unknown-vol fallback {unknown}")
    gross = size_vol_target(dict.fromkeys("ABCDE", 0.2), dict.fromkeys("ABCDE", 0.05), **kw)
    expect(all(math.isclose(w, 0.2) for w in gross.values()), f"gross cap {gross}")
    doc = (limits_mod.size_weights.__doc__ or "") + (sizing_mod.vol_target_weights.__doc__ or "")
    expect("correlation" in doc, "vol_target docstring does not mention correlation")
    positions, prices, meta = book({"A": 0.0, "B": 0.0})
    _, report = apply_limits(
        {"A": 0.5, "B": 0.5},
        equity=100_000.0,
        positions=positions,
        prices=prices,
        meta=meta,
        cfg=RiskConfig(sizing="vol_target"),
        vols={"A": 0.6, "B": 0.3},
    )
    sized = {r["symbol"]: r["sized"] for r in report.rows}
    expect(math.isclose(sized["A"], 0.125) and math.isclose(sized["B"], 0.25), f"pipeline {sized}")
    return (
        "fixed_fraction gross scaling; vol_target (target_vol/n)/vol_i, caps, unknown-vol fallback"
    )


def check_limits_invariants() -> str:
    rng = random.Random(2026_12_10)
    cases = 600
    for case in range(cases):
        n = rng.randint(1, 25)
        symbols = [f"S{i}" for i in range(n)]
        cfg = RiskConfig(
            max_weight_per_symbol=rng.choice([0.05, 0.1, 0.25, 0.5, 1.0]),
            max_gross_exposure=rng.choice([0.3, 0.5, 0.8, 1.0]),
            rebalance_band=rng.choice([0.0, 0.01, 0.02, 0.05]),
            max_orders_per_bar=rng.choice([1, 3, 20, 50]),
        )
        equity = rng.choice([5_000.0, 100_000.0, 2_000_000.0])
        prices = {s: rng.choice([0.5, 30.0, 100.0, 4_000.0]) for s in symbols}
        meta = {
            s: MarketMeta(
                s, min_notional=rng.choice([1.0, 10.0]), lot_step=rng.choice([1e-6, 1e-3])
            )
            for s in symbols
        }
        weights = [rng.choice([0.0, 0.0, rng.uniform(0, 0.6)]) for _ in symbols]
        positions = {s: w * equity / prices[s] for s, w in zip(symbols, weights, strict=True) if w}
        raw = [rng.choice([0.0, -0.2, rng.uniform(0, 1)]) for _ in symbols]
        total = sum(w for w in raw if w > 0) or 1.0
        targets = {s: (w / total if w > 0 else w) for s, w in zip(symbols, raw, strict=True)}
        orders, report = apply_limits(
            targets, equity=equity, positions=positions, prices=prices, meta=meta, cfg=cfg
        )
        where = f"case {case}"
        expect(len(orders) <= cfg.max_orders_per_bar, f"{where}: {len(orders)} orders")
        expect(len({o.symbol for o in orders}) == len(orders), f"{where}: two orders per symbol")
        after = post_weights(orders, positions, prices, equity)
        dropped_sells = report.dropped_small + report.dust_left + report.dropped_excess
        tolerance = 1e-9 + dropped_sells * max(m.min_notional for m in meta.values()) / equity
        for o in orders:
            expect(o.qty > 0, f"{where}: non-positive qty {o}")
            expect(o.notional >= meta[o.symbol].min_notional, f"{where}: below minimum {o}")
            if o.side == "sell":
                expect(o.qty <= positions.get(o.symbol, 0.0) + 1e-12, f"{where}: oversell {o}")
            else:
                expect(
                    after[o.symbol] <= cfg.max_weight_per_symbol + 1e-9,
                    f"{where}: buy above the cap {o} -> {after[o.symbol]:.6f}",
                )
        if report.dropped_excess == 0:
            gross = sum(after.values())
            expect(
                gross <= cfg.max_gross_exposure + tolerance,
                f"{where}: post-trade gross {gross:.6f} > {cfg.max_gross_exposure}",
            )
    big_buy, small_buy, sell, small_sell = (
        OrderIntent("A", "buy", 10.0, 100.0),
        OrderIntent("B", "buy", 1.0, 100.0),
        OrderIntent("C", "sell", 2.0, 100.0),
        OrderIntent("D", "sell", 1.0, 100.0),
    )
    kept, dropped = limits_mod.cap_order_count([small_buy, big_buy, small_sell, sell], 3)
    expect(
        [o.symbol for o in kept] == ["A", "C", "D"] and dropped == ["B"],
        f"order cap kept {kept}, dropped {dropped}",
    )
    kept, dropped = limits_mod.cap_order_count([small_buy, big_buy, small_sell, sell], 2)
    expect(sorted(dropped) == ["A", "B"], f"order cap dropped {dropped}; buys go first")
    return (
        f"{cases} random books: order cap, min notional, no oversell, buys within the cap, "
        "gross within the limit; the order cap drops the smallest, buys before sells"
    )


def check_limit_report() -> str:
    eq = 100_000.0
    positions, prices, meta = book({"A": 0.0, "C": 0.11, "D": 0.05})
    prices["B"] = 100.0
    orders, report = apply_limits(
        {"A": 0.6, "B": -0.2, "C": 0.1},
        equity=eq,
        positions=positions,
        prices=prices,
        meta=meta,
        cfg=RiskConfig(),
    )
    rows = {r["symbol"]: r for r in report.rows}
    expect(set(rows) == {"A", "B", "C", "D"}, f"rows for {sorted(rows)}")
    expect(
        rows["A"]["raw"] == 0.6
        and math.isclose(rows["A"]["final"], 0.25, abs_tol=1e-6)
        and "cap_per_symbol" in rows["A"]["rules"],
        f"A row {rows['A']}",
    )
    expect(rows["B"]["rules"] == ["clamp_negatives"] and rows["B"]["raw"] == -0.2, f"B {rows['B']}")
    expect(
        rows["C"]["rules"] == ["no_trade_band"]
        and math.isclose(rows["C"]["final"], rows["C"]["current"]),
        f"C row {rows['C']}",
    )
    expect(rows["D"]["final"] == 0.0 and rows["D"]["raw"] == 0.0, f"D row {rows['D']}")
    expect(report.clamped_shorts == 1 and report.clamped_weights == 1, "report counts")
    text = report.explain()
    expect(all(s in text for s in "ABCD"), "explain() misses a symbol")
    json.dumps(report.__dict__, allow_nan=False)
    expect({o.symbol for o in orders} == {"A", "D"}, f"orders {orders}")
    return "per-symbol raw, sized, final and rules; explain(); report.__dict__ is JSON"


def check_stale_adapter() -> str:
    e = RiskEngine(RiskConfig(), initial_equity=1.0)
    now = datetime(2025, 1, 6, 12, 0, 30, tzinfo=UTC)
    hour = 3600
    fresh = now - timedelta(hours=1, seconds=30)  # the bar that just closed
    edge = now - timedelta(hours=3)  # closed exactly 2 bar lengths ago
    old = edge - timedelta(seconds=1)
    expect(not e.is_stale(fresh, now, hour), "fresh bar reported stale")
    expect(not e.is_stale(edge, now, hour), "bar closed exactly 2 bar lengths ago is stale")
    expect(e.is_stale(old, now, hour), "bar older than 2 bar lengths not stale")
    limit = e.cfg.max_consecutive_adapter_errors
    results = [e.on_adapter_error(now) for _ in range(limit - 1)]
    expect(results == [None] * (limit - 1), f"breach before {limit} errors")
    e.on_adapter_ok()
    expect(e.consecutive_adapter_errors == 0, "on_adapter_ok did not reset")
    results = [e.on_adapter_error(now) for _ in range(limit)]
    expect(isinstance(results[-1], Breach), f"no breach at {limit} errors")
    expect(e.on_adapter_error(now) is None, "second breach while halted")
    e.clear_halt()
    expect(e.consecutive_adapter_errors == 0 and not e.halt.halted, "clear_halt left the streak")
    return f"stale after 2 bar lengths from the close; breach at {limit} consecutive errors"


def check_backtest_halts() -> str:
    cfg = load_run_config(template_dir() / "quickstart_synthetic.yaml")
    printed = cfg.model_dump(mode="json")["risk"]
    expect(printed.get("backtest_halts") == "record", f"printed risk config {printed}")
    expect(not RiskEngine(cfg.risk, initial_equity=1.0).enforce_backtest_halts, "record mode")
    enforce = RiskConfig(backtest_halts="enforce")
    expect(RiskEngine(enforce, initial_equity=1.0).enforce_backtest_halts, "enforce mode")
    return "risk.backtest_halts is in the printed config (record by default); engine exposes it"


def check_caller_api() -> str:
    init = inspect.signature(RiskEngine.__init__).parameters
    expect(init["initial_equity"].kind is inspect.Parameter.KEYWORD_ONLY, "initial_equity")
    params = inspect.signature(RiskEngine.targets_to_orders).parameters
    expect(
        list(params)
        == ["self", "targets", "equity", "positions", "prices", "meta", "vols", "reason"]
        and params["vols"].default is None
        and params["reason"].default == "signal",
        f"targets_to_orders signature {list(params)}",
    )
    for name in ("on_equity", "record_equity", "clear_halt", "flatten_orders", "on_adapter_error"):
        expect(callable(getattr(RiskEngine, name, None)), f"RiskEngine.{name} missing")
    e = RiskEngine(RiskConfig(), initial_equity=100_000.0)
    e.on_equity(T0, 90_000.0)
    e.record_equity(90_000.0)
    ts, reason = e.breaches[0]
    expect(isinstance(ts, datetime) and type(reason) is str, "breaches is not [(datetime, str)]")
    orders, report = e.targets_to_orders({"A": -0.5}, equity=1.0, positions={}, prices={}, meta={})
    expect(isinstance(report, LimitReport) and orders == [], "targets_to_orders while halted")
    e.clear_halt()
    e.targets_to_orders({"A": -0.5, "B": -0.1}, equity=1.0, positions={}, prices={}, meta={})
    expect(e.clamped_shorts == 2, f"clamped_shorts {e.clamped_shorts}")
    return "signatures and attributes the backtester and live loop use are unchanged"


def check_ruff() -> str:
    run([uv(), "run", "--frozen", "ruff", "check", "."])
    return "ruff check . clean"


def check_format() -> str:
    run([uv(), "run", "--frozen", "ruff", "format", "--check", "."])
    return "ruff format --check . clean"


def check_mypy() -> str:
    run([uv(), "run", "--frozen", "mypy", "--strict"])
    return "mypy --strict clean on the whole tree"


def check_lint_imports() -> str:
    out = run([uv(), "run", "--frozen", "lint-imports"])
    expect("broken" in out and " 0 broken" in out, f"lint-imports: {out.strip()[-80:]}")
    return "lint-imports: contracts kept"


CHECKS: tuple[tuple[str, Callable[[], str], bool], ...] = (
    # (name, function, static)
    ("pipeline-order", check_pipeline_order, False),
    ("band-mechanism", check_band_mechanism, False),
    ("band-quickstart", check_band_quickstart, False),
    ("halt-idempotent", check_halt_idempotent, False),
    ("state-json", check_state_json, False),
    ("d07-start-of-day", check_d07, False),
    ("breach", check_breach, False),
    ("sizing", check_sizing, False),
    ("limits-invariants", check_limits_invariants, False),
    ("limit-report", check_limit_report, False),
    ("stale-adapter", check_stale_adapter, False),
    ("backtest-halts", check_backtest_halts, False),
    ("caller-api", check_caller_api, False),
    ("ruff-check", check_ruff, True),
    ("ruff-format", check_format, True),
    ("mypy", check_mypy, True),
    ("lint-imports", check_lint_imports, True),
)


def main(argv: list[str] | None = None) -> int:
    global SCRATCH
    parser = argparse.ArgumentParser(description="plan 02d done-when checks")
    parser.add_argument("--fast", action="store_true", help="skip ruff, mypy and lint-imports")
    args = parser.parse_args(argv)
    from kestrel.logsetup import configure_logging

    configure_logging(console=False)
    failed: list[str] = []
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kestrel-check02d-", ignore_cleanup_errors=True) as tmp:
        SCRATCH = Path(tmp)
        for name, fn, static in CHECKS:
            if static and args.fast:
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
                f"{'PASS' if ok else 'FAIL':5} {name}: {detail} [{time.perf_counter() - t0:.1f}s]"
            )
            if not ok:
                failed.append(name)
    for note in PARKED:
        print(f"PARKED {note}")
    total = time.perf_counter() - started
    if failed:
        print(f"checks/02d: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/02d: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
