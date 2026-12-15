"""D12, wiring half: ``serve()`` (``kestrel run``) starts the Telegram bot and stops it on exit.

Spec 14: Telegram is read-only plus ``/halt`` and ``/resume``; only the configured chat id is
accepted; no command places an order. Spec 11 and D13: a halt sets the flag, and the loop
flattens at its next cycle. The transport and the update source are injected (the recording
fakes): no token exists and nothing leaves the machine.
"""

from __future__ import annotations

import threading
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from kestrel.config import Secrets
from kestrel.notify.bot import FakeUpdateSource
from kestrel.notify.telegram import RecordingTransport
from tests.unit.live.live_rig import START, HookClock, Rig

OWNER = "4242"
H = timedelta(hours=1)


class WatchedTransport(RecordingTransport):
    """Records replies and lets the loop thread wait for one (the bot answers on its thread)."""

    def __init__(self) -> None:
        super().__init__()
        self.cond = threading.Condition()

    def send_message(self, chat_id: str, text: str) -> None:
        with self.cond:
            super().send_message(chat_id, text)
            self.cond.notify_all()

    def wait_for(self, prefix: str, timeout: float = 10.0) -> str:
        def found() -> str | None:
            return next((t for _, t in self.messages if t.startswith(prefix)), None)

        with self.cond:
            self.cond.wait_for(lambda: found() is not None, timeout)
            text = found()
        assert text is not None, f"no reply starting {prefix!r} in {self.messages}"
        return text


def test_d12_serve_wires_the_telegram_bot(tmp_path: Path) -> None:
    clock = HookClock(START)
    rig = Rig(tmp_path, clock=clock)
    transport = WatchedTransport()
    updates = FakeUpdateSource()
    seen: dict[str, Any] = {}

    def first_contact() -> None:
        bot = rig.runner.bot
        assert bot is not None and bot.running  # started by serve(), before the first cycle
        updates.push("999", "/halt intruder")  # any other chat is ignored
        updates.push(OWNER, "/status")
        transport.wait_for("status")
        with rig.side_store(readonly=True) as side:
            assert not side.get_halt()["halted"]

    def halt_when_holding() -> None:
        if "halted_at" in seen or not rig.runner.book:
            return
        seen["held"] = rig.broker()
        seen["halted_at"] = clock.now()
        seen["orders_before"] = len(rig.mock._orders)
        updates.push(OWNER, "/halt phone stop")
        reply = transport.wait_for("halt set")
        assert reply == "halt set: phone stop\nresume with: /resume phone stop"
        with rig.side_store(readonly=True) as side:
            assert side.get_halt()["halted"] and side.get_halt()["reason"] == "phone stop"
        # The command only set the flag: nothing was sold on the bot's thread.
        assert rig.broker() == seen["held"] and len(rig.mock._orders) == seen["orders_before"]

    def after_the_halted_cycle() -> None:
        if "halted_at" not in seen or "flat" in seen or clock.now() < seen["halted_at"] + H:
            return  # wait for the cycle after the /halt
        seen["flat"] = rig.broker()
        seen["status"] = rig.runner.last_summary["status"]
        updates.push(OWNER, "/resume PHONE  stop")
        transport.wait_for("resumed")

    clock.at(START + timedelta(seconds=1), first_contact)
    for k in range(48):  # half past every hour: between two cycles
        at = START + k * H + timedelta(minutes=30)
        clock.at(at, halt_when_holding)
        clock.at(at + timedelta(minutes=1), after_the_halted_cycle)
    secrets = Secrets(KESTREL_TELEGRAM_CHAT_ID=OWNER)  # no token: the fakes stand in
    try:
        n = rig.runner.serve(
            secrets=secrets, telegram_transport=transport, telegram_updates=updates, max_cycles=30
        )
        assert n == 30
        assert "halted_at" in seen, "never held a position to halt"
        # The next cycle after /halt flattened (D13), then /resume let it trade again.
        assert seen["status"] == "halted" and seen["flat"] == {}
        assert not rig.runner.store.get_halt()["halted"]
        assert "resumed" in rig.event_types()
        sold = [o for o in rig.mock._orders.values() if o.client_order_id.endswith("-9000")]
        assert {o.symbol for o in sold} == set(seen["held"])
        assert all(o.filled_qty == seen["held"][o.symbol] for o in sold)
        assert sum(o.filled_qty for o in sold) == sum(seen["held"].values(), Decimal(0))
        # Replies went to the owner only; the bot is stopped and the lock released on exit.
        assert {chat for chat, _ in transport.messages} == {OWNER}
        bot = rig.runner.bot
        assert bot is not None and not bot.running
        assert updates.started and updates.closed
        assert not rig.runner.store.lock_path.exists()
        assert rig.problems() == []
    finally:
        rig.close()


def test_without_a_chat_id_no_bot_runs(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        assert rig.runner.serve(secrets=Secrets(), max_cycles=1) == 1
        assert rig.runner.bot is None
    finally:
        rig.close()
