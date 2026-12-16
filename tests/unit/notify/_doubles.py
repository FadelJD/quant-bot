"""Offline doubles for the notify lane: a state reader, callbacks, senders and a waiting transport.

Nothing here talks to Telegram. Waiting is on events with a generous timeout, never on a sleep:
a test that waits returns as soon as the background thread has done its part.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from kestrel.notify.telegram import RecordingTransport

WAIT_S = 10.0
"""Upper bound for any wait on the background thread (a hang fails instead of blocking CI)."""


def fake_token() -> str:
    """A string shaped like a Telegram bot token, assembled at run time (never a real one)."""
    return "".join(["98765", "4321"]) + ":" + "-".join(["not", "a", "real", "bot", "token", "x"])


OWNER = "424242"
STRANGER = "999"


class FakeState:
    """A ``StateReader`` with fixed, realistic data and a mutable halt."""

    def __init__(self) -> None:
        self.halt: dict[str, Any] = {"halted": False, "reason": "", "since": None}
        self.report: Path | None = None
        self.n_positions = 3
        self.fail: set[str] = set()
        self.trade_requests: list[int] = []
        self.signals: dict[str, float] = {"BTC/USDT": 0.25, "ETH/USDT": 0.4, "SOL/USDT": 0.0}

    def _maybe_fail(self, name: str) -> None:
        if name in self.fail:
            raise RuntimeError("database is locked")

    def status(self) -> dict[str, Any]:
        self._maybe_fail("status")
        return {
            "run_id": "sma_cross-crypto-paper-mock",
            "strategy": "sma_cross",
            "market": "crypto",
            "last_cycle_ts": "2026-12-10T01:00:05+00:00",
            "last_bar_ts": "2026-12-10T01:00:00",
            "last_status": "ok",
            "halt": dict(self.halt),
        }

    def equity_summary(self) -> dict[str, Any]:
        self._maybe_fail("equity_summary")
        return {
            "equity": 1234567.891,
            "cash": 23456.5,
            "day_pnl": -1234.5,
            "week_pnl": 5678.25,
            "drawdown": -0.0345,
            "peak": 1300000.0,
        }

    def positions(self) -> list[dict[str, Any]]:
        self._maybe_fail("positions")
        rows = [
            {"symbol": "BTC/USDT", "qty": 1.5, "avg_cost": 60000.0, "market_value": 97500.0},
            {"symbol": "ETH/USDT", "qty": 12.25, "avg_cost": 3100.0, "market_value": 41650.0},
            {"symbol": "PEPE/USDT", "qty": 1e8, "avg_cost": 0.00001234, "market_value": 1300.0},
        ]
        extra = [
            {"symbol": f"SYM{i:03d}/USDT", "qty": i, "avg_cost": 1.0, "market_value": float(i)}
            for i in range(max(0, self.n_positions - 3))
        ]
        return (rows + extra)[: self.n_positions]

    def recent_trades(self, n: int) -> list[dict[str, Any]]:
        self._maybe_fail("recent_trades")
        self.trade_requests.append(n)
        base = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
        return [
            {
                "ts": base.isoformat(),
                "symbol": "BTC/USDT",
                "side": "buy",
                "qty": 0.5,
                "price": 65000.0,
            }
        ][:n]

    def last_signals(self) -> dict[str, float]:
        self._maybe_fail("last_signals")
        return dict(self.signals)

    def latest_report(self) -> Path | None:
        self._maybe_fail("latest_report")
        return self.report


class Callbacks:
    """Records ``halt`` and ``resume`` calls; ``resume`` succeeds on the active reason."""

    def __init__(self, state: FakeState) -> None:
        self.state = state
        self.halts: list[str] = []
        self.resumes: list[str] = []
        self.resume_result: bool | None = None

    def halt(self, reason: str) -> None:
        self.halts.append(reason)
        self.state.halt = {"halted": True, "reason": reason, "since": "2026-12-10T02:00:00+00:00"}

    def resume(self, reason: str) -> bool:
        self.resumes.append(reason)
        if self.resume_result is not None:
            return self.resume_result
        self.state.halt = {"halted": False, "reason": "", "since": None}
        return True


class WaitingTransport(RecordingTransport):
    """``RecordingTransport`` that lets a test wait until a number of replies arrived."""

    def __init__(self) -> None:
        super().__init__()
        self._cond = threading.Condition()

    def send_message(self, chat_id: str, text: str) -> None:
        with self._cond:
            super().send_message(chat_id, text)
            self._cond.notify_all()

    def send_document(self, chat_id: str, path: Path, caption: str = "") -> None:
        with self._cond:
            super().send_document(chat_id, path, caption)
            self._cond.notify_all()

    def wait_for(self, n: int, timeout: float = WAIT_S) -> bool:
        """Wait until ``n`` messages and documents in all have been recorded."""
        with self._cond:
            return self._cond.wait_for(
                lambda: len(self.messages) + len(self.documents) >= n, timeout
            )


class GatedSender:
    """An ``AsyncSender`` holding each delivery until ``gate`` is set; records thread and loop."""

    def __init__(self, *, open_gate: bool = False) -> None:
        self.gate = threading.Event()
        if open_gate:
            self.gate.set()
        self.started = threading.Event()
        self.texts: list[str] = []
        self.documents: list[tuple[str, Path, str]] = []
        self.threads: set[int] = set()
        self.loops: set[int] = set()

    async def _hold(self) -> None:
        self.threads.add(threading.get_ident())
        self.loops.add(id(asyncio.get_running_loop()))
        self.started.set()
        if not self.gate.is_set():
            await asyncio.to_thread(self.gate.wait, WAIT_S)

    async def send_message(self, chat_id: str, text: str) -> None:
        await self._hold()
        self.texts.append(text)

    async def send_document(self, chat_id: str, path: Path, caption: str = "") -> None:
        await self._hold()
        self.documents.append((chat_id, path, caption))


class FlakySender:
    """Fails its first ``failures`` attempts with ``error``, then delivers."""

    def __init__(self, failures: int, error: BaseException | None = None) -> None:
        self.failures = failures
        self.error = error or ConnectionError("telegram unreachable")
        self.attempts = 0
        self.texts: list[str] = []

    async def send_message(self, chat_id: str, text: str) -> None:
        self.attempts += 1
        if self.attempts <= self.failures:
            raise self.error
        self.texts.append(text)

    async def send_document(self, chat_id: str, path: Path, caption: str = "") -> None:
        await self.send_message(chat_id, caption)


class FakePtbBot:
    """The two-plus-two coroutine methods of a PTB ``Bot`` that kestrel uses, recorded."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.documents: list[dict[str, Any]] = []
        self.webhook_deleted: list[bool] = []
        self.update_calls: list[dict[str, Any]] = []
        self.updates: list[Any] = []
        self.fail_updates = False

    async def send_message(self, **kwargs: Any) -> None:
        self.sent.append(kwargs)

    async def send_document(self, **kwargs: Any) -> None:
        self.documents.append(kwargs)

    async def delete_webhook(self, drop_pending_updates: bool) -> bool:
        self.webhook_deleted.append(drop_pending_updates)
        return True

    async def get_updates(self, **kwargs: Any) -> list[Any]:
        self.update_calls.append(kwargs)
        if self.fail_updates:
            raise ConnectionError("https://api.telegram.org/bot" + fake_token() + "/getUpdates")
        return list(self.updates)
