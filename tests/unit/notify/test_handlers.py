"""Telegram command handlers (spec section 14).

- Only the chat id in ``KESTREL_TELEGRAM_CHAT_ID`` is served; every other sender is ignored and
  logged once.
- No command places an order; ``/halt`` and ``/resume`` are the only state changes.
- Replies are plain text with fixed-width tables, under 40 lines.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from structlog.testing import capture_logs

from kestrel.notify import telegram as telegram_module
from kestrel.notify.formatting import ELLIPSIS, FENCE, MAX_CAPTION
from kestrel.notify.telegram import COMMANDS, CommandHandlers
from tests.unit.notify._doubles import OWNER, STRANGER, Callbacks, FakeState


def handlers(
    state: FakeState | None = None, *, chat: str = OWNER
) -> tuple[CommandHandlers, FakeState, Callbacks]:
    st = state or FakeState()
    cb = Callbacks(st)
    return (
        CommandHandlers(st, allowed_chat_id=chat, halt=cb.halt, resume=cb.resume),
        st,
        cb,
    )


def text(reply: object) -> str:
    assert isinstance(reply, str), reply
    return reply


# --------------------------------------------------------------------------- authorisation


def test_unknown_chat_is_ignored_and_logged_once() -> None:
    h, st, cb = handlers()
    with capture_logs() as logs:
        for cmd in ("/status", "/halt now", "/resume x", "/positions"):
            assert h.handle_text(cmd, STRANGER) is None
        assert h.handle("halt", ["stop"], "1234") is None
    assert cb.halts == [] and cb.resumes == [] and st.trade_requests == []
    warned = [e for e in logs if e["event"] == "telegram_unknown_sender"]
    assert [e["chat_id"] for e in warned] == [STRANGER, "1234"]
    assert h.ignored == 5


def test_the_owner_chat_id_is_compared_as_text() -> None:
    h, _, _ = handlers(chat=f" {OWNER} ")
    assert h.is_allowed(int(OWNER)) and h.is_allowed(f"{OWNER}\n")
    assert not h.is_allowed(OWNER + "0") and not h.is_allowed("")


def test_an_empty_configured_chat_id_serves_nobody() -> None:
    h, _, _ = handlers(chat="")
    assert h.handle("help", [], "") is None
    assert h.handle("help", [], OWNER) is None


def test_the_warned_set_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telegram_module, "_MAX_WARNED", 2)
    h, _, _ = handlers()
    with capture_logs() as logs:
        for sender in ("1", "2", "3", "3"):
            h.is_allowed(sender)
    assert len(logs) == 2 and h.ignored == 4


# --------------------------------------------------------------------------- no order path


def test_the_command_set_is_read_only_plus_halt_and_resume() -> None:
    assert set(COMMANDS) == {
        "status",
        "equity",
        "positions",
        "trades",
        "signals",
        "halt",
        "resume",
        "report",
        "help",
    }
    public = {name for name in dir(CommandHandlers) if not name.startswith("_")}
    assert {f"cmd_{c}" for c in COMMANDS} <= public
    words = ("order", "buy", "sell", "trade_", "place", "flatten", "submit")
    assert [n for n in public if any(w in n for w in words)] == []


@pytest.mark.parametrize(
    "cmd", ["status", "equity", "positions", "trades", "signals", "report", "help"]
)
def test_read_commands_change_nothing(cmd: str) -> None:
    h, _, cb = handlers()
    h.handle(cmd, [], OWNER)
    assert cb.halts == [] and cb.resumes == []


def test_unknown_commands_and_plain_text() -> None:
    h, _, _ = handlers()
    assert h.handle("/buy", ["BTC"], OWNER) == "Unknown command. Send /help."
    assert h.handle_text("buy BTC now", OWNER) is None
    assert h.handle_text("   ", OWNER) is None


# --------------------------------------------------------------------------- read commands


def test_help_lists_every_command() -> None:
    h, _, _ = handlers()
    reply = text(h.handle("/help", [], OWNER))
    for cmd in COMMANDS:
        assert f"/{cmd}" in reply
    assert "No command places an order" in reply
    assert reply.endswith("times in Asia/Bangkok")
    assert text(h.handle("/start", [], OWNER)) == reply
    assert text(h.handle("/HELP@kestrel_bot", [], OWNER)) == reply
    assert text(h.handle_text("/help@kestrel_bot extra words", OWNER)) == reply


def test_status_shows_local_times_and_the_halt() -> None:
    h, st, _ = handlers()
    reply = text(h.handle("status", [], OWNER))
    assert reply.split("\n") == [
        "status",
        "run: sma_cross-crypto-paper-mock",
        "strategy: sma_cross  market: crypto",
        "last cycle: 2026-12-10 08:00 +07 (ok)",
        "last bar: 2026-12-10 08:00 +07",
        "halted: no",
    ]
    st.halt = {"halted": True, "reason": "daily loss", "since": "2026-12-10T02:00:00+00:00"}
    assert text(h.handle("status", [], OWNER)).endswith(
        "HALTED: daily loss (since 2026-12-10 09:00 +07)"
    )


def test_status_before_any_run() -> None:
    st = FakeState()
    st.status = lambda: {"halt": None}  # type: ignore[method-assign]
    h, _, _ = handlers(st)
    assert text(h.handle("status", [], OWNER)) == "status\nno paper run recorded yet\nhalted: no"


def test_equity_table() -> None:
    h, _, _ = handlers()
    reply = text(h.handle("equity", [], OWNER))
    assert reply.split("\n") == [
        "equity",
        FENCE,
        "equity    1,234,567.89",
        "cash         23,456.50",
        "day pnl      -1,234.50",
        "week pnl     +5,678.25",
        "drawdown        -3.45%",
        "peak      1,300,000.00",
        FENCE,
    ]
    empty = FakeState()
    empty.equity_summary = lambda: {}  # type: ignore[method-assign]
    assert handlers(empty)[0].handle("equity", [], OWNER) == "no equity recorded yet"


def test_positions_table() -> None:
    h, _, _ = handlers()
    lines = text(h.handle("positions", [], OWNER)).split("\n")
    assert lines[0] == "positions: 3, value 140,450.00"
    assert lines[1] == FENCE and lines[-1] == FENCE
    assert "PEPE/USDT" in lines[-2] and "100,000,000" in lines[-2] and "0.00001234" in lines[-2]
    st = FakeState()
    st.n_positions = 0
    assert handlers(st)[0].handle("positions", [], OWNER) == "no open positions"


def test_a_long_reply_stays_under_forty_lines() -> None:
    st = FakeState()
    st.n_positions = 120
    reply = text(handlers(st)[0].handle("positions", [], OWNER))
    lines = reply.split("\n")
    assert len(lines) <= 40
    assert lines[-2:] == [FENCE, ELLIPSIS]


@pytest.mark.parametrize(("args", "asked"), [([], 10), (["5"], 5), (["30"], 30), (["100"], 30)])
def test_trades_count(args: list[str], asked: int) -> None:
    h, st, _ = handlers()
    reply = text(h.handle("trades", args, OWNER))
    assert st.trade_requests == [asked]
    assert reply.startswith("last 1 fill(s), times in Asia/Bangkok")
    assert "12-10 08:00  BTC/USDT  buy" in reply and "65,000.00" in reply


@pytest.mark.parametrize("arg", ["0", "-1", "ten", "1.5", "99999", "+5", ""])
def test_trades_refuses_a_bad_count(arg: str) -> None:
    h, st, _ = handlers()
    assert h.handle("trades", [arg], OWNER) == "usage: /trades [n]  (n from 1 to 30)"
    assert st.trade_requests == []


def test_trades_when_there_are_none() -> None:
    st = FakeState()
    st.recent_trades = lambda n: []  # type: ignore[method-assign]
    assert handlers(st)[0].handle("trades", [], OWNER) == "no trades yet"


def test_signals_largest_weight_first() -> None:
    h, st, _ = handlers()
    lines = text(h.handle("signals", [], OWNER)).split("\n")
    assert lines[0] == "target weights from the last cycle (gross 65.0%)"
    assert lines[2].split() == ["symbol", "weight"]
    assert [line.split()[0] for line in lines[3:-1]] == ["ETH/USDT", "BTC/USDT", "SOL/USDT"]
    st.signals = {}
    assert h.handle("signals", [], OWNER) == "no signals yet"


# --------------------------------------------------------------------------- halt and resume


def test_halt_needs_a_reason_and_sets_the_flag() -> None:
    h, _st, cb = handlers()
    assert h.handle("halt", [], OWNER) == "usage: /halt <reason>"
    with capture_logs() as logs:
        reply = text(h.handle("halt", ["going", "on", "holiday"], OWNER))
    assert cb.halts == ["going on holiday"]
    assert reply == "halt set: going on holiday\nresume with: /resume going on holiday"
    assert {"event": "telegram_halt", "reason": "going on holiday", "log_level": "critical"} in logs


def test_halt_never_overwrites_an_active_halt() -> None:
    h, st, cb = handlers()
    st.halt = {"halted": True, "reason": "daily loss", "since": None}
    reply = text(h.handle("halt", ["other"], OWNER))
    assert reply.startswith("already halted: daily loss")
    assert cb.halts == []


def test_halt_goes_through_when_the_state_cannot_be_read() -> None:
    """Fail toward halting."""
    h, st, cb = handlers()
    st.fail = {"status"}
    with capture_logs() as logs:
        text(h.handle("halt", ["db", "trouble"], OWNER))
    assert cb.halts == ["db trouble"]
    assert any(e["event"] == "telegram_halt_state_unreadable" for e in logs)


def test_resume_only_with_the_active_reason() -> None:
    h, _st, cb = handlers()
    assert h.handle("resume", [], OWNER) == (
        "usage: /resume <reason>  (type the active halt reason back)"
    )
    assert h.handle("resume", ["anything"], OWNER) == "not halted; nothing to resume"
    cb.halt("Daily  Loss")
    refused = "resume refused: that is not the active halt reason (see /status)"
    assert h.handle("resume", ["something", "else"], OWNER) == refused
    assert cb.resumes == []
    assert h.handle("resume", ["daily", "LOSS"], OWNER) == "resumed: halt cleared"
    assert cb.resumes == ["daily LOSS"]


def test_resume_reports_a_refusal_from_the_kill_switch() -> None:
    h, _, cb = handlers()
    cb.halt("x")
    cb.resume_result = False
    assert h.handle("resume", ["x"], OWNER) == (
        "resume refused: that is not the active halt reason (see /status)"
    )


def test_resume_defers_to_the_callback_when_the_state_cannot_be_read() -> None:
    h, st, cb = handlers()
    cb.halt("x")
    st.fail = {"status"}
    assert h.handle("resume", ["x"], OWNER) == "resumed: halt cleared"
    assert cb.resumes == ["x"]


# --------------------------------------------------------------------------- failures and report


@pytest.mark.parametrize(
    ("cmd", "method"),
    [
        ("status", "status"),
        ("equity", "equity_summary"),
        ("positions", "positions"),
        ("trades", "recent_trades"),
        ("signals", "last_signals"),
        ("report", "latest_report"),
    ],
)
def test_a_failing_read_is_answered_and_logged(cmd: str, method: str) -> None:
    h, st, _ = handlers()
    st.fail = {method}
    with capture_logs() as logs:
        reply = h.handle(cmd, [], OWNER)
    assert reply == f"/{cmd} failed (RuntimeError). See the logs."
    assert logs[-1]["event"] == "telegram_command_failed" and logs[-1]["command"] == cmd


def test_a_failing_halt_callback_is_logged_as_critical() -> None:
    h, _, _cb = handlers()

    def broken(reason: str) -> None:
        raise OSError("disk full")

    h._halt = broken
    with capture_logs() as logs:
        assert h.handle("halt", ["stop"], OWNER) == "/halt failed (OSError). See the logs."
    assert logs[-1]["event"] == "telegram_halt_failed" and logs[-1]["log_level"] == "critical"


def test_report_sends_the_latest_file(tmp_path: Path) -> None:
    h, st, _ = handlers()
    assert h.handle("report", [], OWNER) == "no report yet"
    st.report = tmp_path / "gone.html"
    assert text(h.handle("report", [], OWNER)).startswith(
        "report not sent: file missing: gone.html"
    )
    st.report = tmp_path
    assert text(h.handle("report", [], OWNER)).startswith("report not sent: not a file")
    report = tmp_path / "report.html"
    report.write_text("<html>" + "x" * 2_000_000 + "</html>", encoding="utf-8")
    st.report = report
    reply = h.handle("report", [], OWNER)
    assert isinstance(reply, tuple)
    caption, path = reply
    assert path == report and caption == "latest report: report.html (2.00 MB)"
    assert len(caption) <= MAX_CAPTION


def test_report_over_the_upload_limit_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telegram_module, "MAX_DOCUMENT_BYTES", 1_000)
    report = tmp_path / "report.html"
    report.write_text("x" * 1_001, encoding="utf-8")
    h, st, _ = handlers()
    st.report = report
    reply = text(h.handle("report", [], OWNER))
    assert reply.startswith("report not sent: report.html is 0.0 MB, over Telegram's 50 MB limit")
    assert "open it on the PC" in reply
