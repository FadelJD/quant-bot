"""Halts in the running loop (spec section 11 hard limits and kill-switch, section 13 step 2; D13).

Spec 11: the live runner checks the halt flag before every cycle and does nothing while halted;
a halt cancels open orders and flattens every position; a daily-loss breach flattens and halts
until the next day, a drawdown breach until the owner resumes, an adapter error streak halts and
notifies. ``/resume`` (or ``kestrel resume``) needs the reason typed back.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from kestrel.execution.safety import client_order_id
from kestrel.live.kill_switch import request_halt, resume_halt
from tests.unit.live.live_rig import RUN_ID, START, HookClock, Rig

H = timedelta(hours=1)


def since(rig: Rig) -> datetime:
    flag = rig.runner.store.get_halt()
    return datetime.fromisoformat(str(flag["since"]))


def test_d13_external_halt_flattens_on_the_next_cycle(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.until_positions()
        held = rig.broker()
        assert held == rig.runner.book
        # `kestrel halt` (or /halt) from another process: a second connection on the database.
        other = rig.side_store()
        assert request_halt(other, "manual stop", rig.clock.now())
        assert not request_halt(other, "second reason", rig.clock.now())
        assert rig.broker() == held  # setting the flag sells nothing by itself
        n = len(rig.adapter.requests)

        summary = rig.cycle()[0]

        assert summary["status"] == "halted" and summary["halt_reason"] == "manual stop"
        assert summary["flattened"] is True
        assert rig.broker() == {} and rig.runner.book == {}
        sells = [r for _, r in rig.adapter.requests[n:]]
        episode = since(rig)
        assert sorted((r.symbol, r.side, r.qty, r.client_order_id) for r in sells) == sorted(
            (s, "sell", q, client_order_id("sma_cross", s, episode, 9000)) for s, q in held.items()
        )
        assert all(isinstance(r.qty, Decimal) for r in sells)  # exact quantities (D22)
        stored = rig.raw("SELECT reason, status FROM orders WHERE client_order_id LIKE '%-9000'")
        assert sorted(stored) == [("risk_exit", "filled")] * len(held)
        snap = rig.runner.store.last_snapshot(RUN_ID)
        assert snap is not None and snap.positions == {}  # the post-flatten book was persisted
        assert {"halt_seen", "flatten"} <= set(rig.event_types())

        # Halted: the loop does nothing else, cycle after cycle.
        n = len(rig.adapter.requests)
        assert [s["status"] for s in rig.cycle(3)] == ["halted"] * 3
        assert len(rig.adapter.requests) == n
        # The same flatten again (a restart, another process) is de-duplicated by the broker.
        n_orders = len(rig.mock._orders)
        again = rig.mock.place_order(sells[0])
        assert len(rig.mock._orders) == n_orders and again.status == "filled"
        assert rig.broker() == {}

        # Resume needs the reason typed back; then the limits re-arm and trading resumes.
        assert not resume_halt(other, "wrong")
        assert rig.cycle()[0]["status"] == "halted"
        assert resume_halt(other, "  Manual   STOP ")
        assert rig.cycle()[0]["status"] == "ok"
        assert not rig.runner.risk.halt.halted
        assert "resumed" in rig.event_types()
        assert rig.notifier.titled("kestrel resumed")
        rig.until_positions()
        assert rig.problems() == []
        other.close()
    finally:
        rig.close()


def test_a_halt_while_the_loop_waits_flattens_within_the_watch_interval(tmp_path: Path) -> None:
    clock = HookClock(START)
    rig = Rig(tmp_path, clock=clock, halt_watch_s=600.0)
    try:
        rig.until_positions()
        assert rig.runner.halt_watch_s == 600.0
        other = rig.side_store()
        halted_at = rig.clock.now() + timedelta(minutes=12)
        clock.at(halted_at, lambda: request_halt(other, "urgent", halted_at))
        n = len(rig.adapter.requests)
        end = rig.clock.now() + H

        assert rig.runner.run_until(end) == 1

        sold = [t for t, _ in rig.adapter.requests[n:]]
        assert sold and all(halted_at <= t <= halted_at + timedelta(minutes=10) for t in sold)
        assert rig.broker() == {}
        events = rig.events("halt_between_bars")
        assert [e["reason"] for e in events] == ["urgent"]  # flattened once, not per slice
        assert not rig.runner.check_halt_now()
        assert rig.runner.last_summary["status"] == "halted"
        assert rig.problems() == []
        other.close()
    finally:
        rig.close()


def test_a_crash_day_halts_on_the_same_bar_and_lifts_the_next_day(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.until_positions()
        rig.cycle(2)
        # A synthetic crash: 5% of equity disappears from one position (max daily loss is 3%).
        equity = rig.mock.get_balance().equity
        sym, qty = max(rig.broker().items(), key=lambda kv: kv[1] * rig.mock._price(kv[0]))
        cut = equity * Decimal("0.05") / rig.mock._price(sym)
        assert cut < qty
        rig.mock.drift(sym, -cut)
        n = len(rig.adapter.requests)

        summary = rig.cycle()[0]

        flag = rig.runner.store.get_halt()
        assert summary["status"] == "halted"
        assert flag["kind"] == "daily_loss" and flag["until_next_day"]
        assert rig.broker() == {}  # flattened within the same bar
        assert all(r.side == "sell" for _, r in rig.adapter.requests[n:])
        (alert,) = rig.notifier.of("halt")
        assert alert.level == "critical" and "daily loss" in alert.body
        # Halted for the rest of the UTC day; lifted by itself at the first cycle of the next.
        day = rig.clock.now().date()
        while rig.runner.next_cycle_time(rig.clock.now()).date() == day:
            assert rig.cycle()[0]["status"] == "halted"
        assert rig.events("halt_lifted") == []
        assert rig.cycle()[0]["status"] == "ok"
        assert rig.clock.now().date() > day
        assert [e["reason"] for e in rig.events("halt_lifted")] == [flag["reason"]]
        assert not rig.runner.store.get_halt()["halted"]
        assert rig.problems() == []
    finally:
        rig.close()


def test_a_drawdown_halt_stays_until_the_owner_resumes(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.until_positions()
        equity = rig.mock.get_balance().equity
        rig.mock.cash -= equity * Decimal("0.2")  # 20% gone (max drawdown is 15%)
        assert rig.cycle()[0]["status"] == "halted"
        flag = rig.runner.store.get_halt()
        assert flag["kind"] == "drawdown" and not flag["until_next_day"]
        assert rig.broker() == {}
        rig.cycle(30)  # across the next UTC midnight: still halted
        assert rig.runner.last_summary["status"] == "halted"
        assert rig.events("halt_lifted") == []
        assert resume_halt(rig.runner.store, flag["reason"])
        assert rig.cycle()[0]["status"] == "ok"
        # Re-armed from the current equity, so the resume does not trip again at once.
        assert rig.runner.risk.state()["peak_equity"] < float(equity)
    finally:
        rig.close()


def test_an_adapter_error_streak_halts_and_notifies_without_selling(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.until_positions()
        held = rig.broker()
        snapshot = rig.runner.store.last_snapshot(RUN_ID)
        equity_rows = rig.raw("SELECT COUNT(*) FROM equity")[0][0]
        rig.mock.scenario.fail_calls = ["get_positions"] * 5

        statuses = [s["status"] for s in rig.cycle(5)]

        assert statuses == ["adapter_error"] * 5
        flag = rig.runner.store.get_halt()
        assert flag["halted"] and flag["kind"] == "adapter_errors"
        (alert,) = rig.notifier.of("adapter_error_streak")
        assert "5 consecutive adapter errors" in alert.body
        assert rig.broker() == held  # an error streak never sells
        # No cycle without a broker read wrote a snapshot or a (zero) equity.
        assert rig.raw("SELECT COUNT(*) FROM equity")[0][0] == equity_rows
        assert rig.runner.store.last_snapshot(RUN_ID) == snapshot
        assert [e["step"] for e in rig.events("adapter_error")] == [1] * 5
        # Halted, positions kept; the owner resumes and the loop trades again.
        assert rig.cycle()[0]["status"] == "halted" and rig.broker() == held
        assert resume_halt(rig.runner.store, flag["reason"])
        assert rig.cycle()[0]["status"] == "ok"
        assert rig.problems() == []
    finally:
        rig.close()


def test_errors_short_of_the_streak_recover_on_their_own(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.until_positions()
        # One failed order in a cycle (an adapter error short of the streak), then a clean one.
        rig.mock.cash += Decimal(20_000)
        rig.mock.scenario.fail_calls = ["place_order"]
        first = rig.cycle()[0]
        assert first["status"] == "adapter_error"
        assert first["adapter_error_streak"] == 1
        assert rig.events("order_failed")
        assert rig.cycle()[0]["status"] == "ok"
        assert rig.runner.risk.consecutive_adapter_errors == 0
        assert not rig.runner.store.get_halt()["halted"]
        assert rig.problems() == []
    finally:
        rig.close()
