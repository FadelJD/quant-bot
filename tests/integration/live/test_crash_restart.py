"""Crash safety and restart (spec section 13: state store and restart safety; plan 03b items 5, 13).

Spec 13: "a crash mid-cycle leaves either the previous or the new state, never a mix"; "On
start, read the last persisted bar ts. If the current time is more than one bar past it, run
reconcile first and log that cycles were missed; do not try to replay them."

The crash is the runner's ``fail_after_step`` hook: after step 1 to 7, or ``persist`` (inside the
step-6 transaction, after every row is written and before the commit). A restart is a new
process: a new store connection, strategy and runner on the same files and the same broker.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from kestrel.live.runner import InjectedCrashError
from kestrel.strategies.base import state_to_json
from tests.unit.live.live_rig import RUN_ID, Rig, store_vs_broker

H = timedelta(hours=1)
POINTS: list[Any] = [1, 2, 3, 4, 5, "persist", 6, 7]
TABLES = ("runs", "cycles", "orders", "fills", "positions_snapshot", "equity", "events", "signals")


def dump(db: Path) -> dict[str, list[tuple[Any, ...]]]:
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return {
            t: sorted(map(tuple, conn.execute(f"SELECT * FROM {t}").fetchall())) for t in TABLES
        }
    finally:
        conn.close()


def stamp(bar: datetime) -> str:
    return bar.strftime("%Y%m%dT%H%M%S")


def last_row(rig: Rig) -> dict[str, Any]:
    row = rig.runner.store.last_cycle(RUN_ID)
    assert row is not None
    return row


@pytest.mark.parametrize("point", POINTS, ids=[f"after-{p}" for p in POINTS])
def test_a_crash_between_cycle_steps_leaves_consistent_state(tmp_path: Path, point: Any) -> None:
    rig = Rig(tmp_path)
    try:
        rig.until_positions()  # the crash must hit a runner that holds positions
        # Fresh cash at the broker: the crashed cycle rebalances, so it sends orders.
        rig.mock.cash += Decimal(30_000)
        before = dump(rig.db)
        last_risk = json.loads(last_row(rig)["risk_state_json"])
        n_requests = len(rig.adapter.requests)
        rig.clock.sleep_until(rig.runner.next_cycle_time(rig.clock.now()))
        crashed_bar = rig.runner._bar_ts_for(rig.clock.now())

        with pytest.raises(InjectedCrashError):
            rig.runner.run_cycle(fail_after_step=point)

        alert = rig.notifier.titled("kestrel cycle crashed")[-1]
        assert alert.level == "critical" and "InjectedCrashError" in alert.body
        sent = [r for _, r in rig.adapter.requests[n_requests:]]
        assert bool(sent) == (point not in (1, 2, 3, 4)), sent
        persisted = point in (6, 7)
        after = dump(rig.db)
        if persisted:
            # The new state, complete: the cycle, its snapshot, equity and every order and fill.
            assert rig.runner.store.last_bar_ts(RUN_ID) == crashed_bar
            assert store_vs_broker(rig.runner.store, RUN_ID, rig.mock) == []
            snap = rig.runner.store.last_snapshot(RUN_ID)
            assert snap is not None and snap.bar_ts == crashed_bar
            assert snap.positions == rig.broker() and snap.cash == rig.mock.cash
        else:
            # The previous state, byte for byte: nothing of the crashed cycle reached the file.
            assert after == before
        half = rig.raw(
            "SELECT c.bar_ts FROM cycles c LEFT JOIN equity e ON e.run_id = c.run_id "
            "AND e.bar_ts = c.bar_ts WHERE c.snapshot = 1 AND e.bar_ts IS NULL"
        )
        assert half == []

        # Restart 20 s later, as a supervisor would.
        rig.clock.advance(timedelta(seconds=20))
        n_before_restart = len(rig.adapter.requests)
        runner = rig.restart()
        assert len(rig.adapter.requests) == n_before_restart  # start() trades nothing
        assert runner.book == rig.broker()  # reconciled before anything else
        assert runner._cash == rig.mock.cash
        missed = rig.events("missed_bars")
        if persisted:
            assert missed == []
            restored = json.loads(last_row(rig)["risk_state_json"])
        else:
            assert [e["n"] for e in missed] == [1]
            assert missed[0]["last_bar"] == (crashed_bar - H).isoformat()
            restored = last_risk
        assert json.loads(json.dumps(runner.risk.state())) == restored
        if sent and not persisted:
            # The crashed cycle's fills never reached the store: the broker's book was adopted.
            assert rig.events("reconcile_drift")

        n_after = len(rig.adapter.requests)
        statuses = [s["status"] for s in rig.cycle(3)]
        assert statuses == ["ok"] * 3
        replayed = [
            r.client_order_id
            for _, r in rig.adapter.requests[n_after:]
            if stamp(crashed_bar) in r.client_order_id
        ]
        assert replayed == []
        bars = [r[0] for r in rig.raw("SELECT bar_ts FROM cycles ORDER BY bar_ts")]
        assert (crashed_bar.isoformat() in bars) == persisted
        assert bars[-3:] == [(crashed_bar + k * H).isoformat() for k in (1, 2, 3)]
        assert rig.problems() == []
        # The only broker orders the store never saw are the crashed cycle's unpersisted ones.
        problems = store_vs_broker(rig.runner.store, RUN_ID, rig.mock)
        unknown = {p.split()[2] for p in problems if p.startswith("broker order ")}
        assert [p for p in problems if not p.startswith("broker order ")] == []
        assert unknown == (set() if persisted else {r.client_order_id for r in sent})
    finally:
        rig.close()


def test_restart_after_missed_bars_reconciles_first_and_does_not_replay(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.until_positions()
        last = rig.runner.store.last_cycle(RUN_ID)
        assert last is not None
        last_bar = rig.runner.store.last_bar_ts(RUN_ID)
        assert last_bar is not None
        last_index = json.loads(last["summary_json"])["bar_index"]
        held = rig.broker()
        assert held
        # Down for five and a half hours; meanwhile half of a position is sold outside kestrel.
        rig.runner.store.close()
        rig.clock.advance(timedelta(hours=5, minutes=30))
        sym = sorted(held)[0]
        rig.mock.drift(sym, -held[sym] / 2)
        rig.mock.cash += held[sym] / 2 * rig.mock._price(sym)  # sold at the market: equity kept
        n_requests = len(rig.adapter.requests)
        bars_before = [r[0] for r in rig.raw("SELECT bar_ts FROM cycles ORDER BY bar_ts")]

        runner = rig.restart()

        # Reconciled first: the broker's book is adopted and the drift recorded.
        assert runner.book == rig.broker() and runner.book[sym] == held[sym] / 2
        drift = rig.events("reconcile_drift")
        assert [d["symbol"] for d in drift[-1]["diffs"]] == [sym, "CASH"]
        # The five bars after the last one closed while it was down: logged, not replayed. The
        # sixth closes 30 minutes after the restart and gets the next cycle.
        missed = rig.events("missed_bars")
        assert [(e["n"], e["last_bar"]) for e in missed] == [(5, last_bar.isoformat())]
        assert "not replayed" in missed[0]["note"]
        assert runner.missed_bars == 5
        assert len(rig.adapter.requests) == n_requests  # start() trades nothing
        assert [r[0] for r in rig.raw("SELECT bar_ts FROM cycles ORDER BY bar_ts")] == bars_before

        summaries = rig.cycle(2)
        assert [s["status"] for s in summaries] == ["ok", "ok"]
        acted = [last_bar + k * H for k in (6, 7)]
        assert [s["bar_ts"] for s in summaries] == [b.isoformat() for b in acted]
        assert summaries[0]["bar_index"] == last_index + 1
        bars = [r[0] for r in rig.raw("SELECT bar_ts FROM cycles ORDER BY bar_ts")]
        assert bars == [*bars_before, *(b.isoformat() for b in acted)]
        skipped = {stamp(last_bar + k * H) for k in range(1, 6)}
        late = [r.client_order_id for _, r in rig.adapter.requests[n_requests:]]
        assert not [cid for cid in late if any(s in cid for s in skipped)]
        assert rig.problems() == []
    finally:
        rig.close()


def test_a_restart_restores_strategy_and_risk_state(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        strategy="boll_revert",
        params={"k": 1.0, "rsi_entry": 45.0, "disable_in_high_vol": False},
    )
    try:
        for _ in range(60):
            rig.cycle()
            if rig.runner.strategy.state()["held"]:
                break
        state = rig.runner.strategy.state()
        assert state["held"], "boll_revert never entered a position"
        row = rig.runner.store.last_cycle(RUN_ID)
        assert row is not None and row["strategy_state_json"] == state_to_json(rig.runner.strategy)
        risk = json.loads(row["risk_state_json"])
        bound: list[str] = []
        rig.runner.store.close()
        new = rig.new_runner()
        new.strategy.bind_run = bound.append  # type: ignore[attr-defined]
        new.start()
        rig.runner = new
        assert bound == [RUN_ID]  # bound before the state is restored (03d request)
        assert new.strategy.state() == state
        assert json.loads(json.dumps(new.risk.state())) == risk
        assert new.book == rig.broker()
        rig.cycle(3)
        assert new.parity is not None and new.parity.drifts == 0
        assert rig.problems() == []
    finally:
        rig.close()


def test_unreadable_saved_state_is_logged_and_the_run_goes_on(tmp_path: Path) -> None:
    rig = Rig(tmp_path, strategy="boll_revert")
    try:
        rig.cycle(2)
        conn = sqlite3.connect(rig.db)
        conn.execute(
            "UPDATE cycles SET strategy_state_json = ?, risk_state_json = ?, summary_json = ?",
            ('{"held": {"SYN1/USDT": -1}}', "{not json", "{not json"),
        )
        conn.commit()
        conn.close()
        runner = rig.restart()
        what = sorted(e["what"] for e in rig.events("state_unreadable"))
        assert what == ["risk", "strategy"]
        assert runner.strategy.state() == {"held": {}}
        assert runner.risk.state()["peak_equity"] == float(rig.mock.get_balance().equity)
        assert [s["status"] for s in rig.cycle(2)] == ["ok", "ok"]
    finally:
        rig.close()
