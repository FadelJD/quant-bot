"""Logging (``kestrel.logsetup``), spec section 16: JSON lines on disk, stderr only, redacted.

Fake secrets are assembled at run time from harmless pieces so no literal looks like a key.
"""

from __future__ import annotations

import importlib.util
import io
import json
import logging
import sys
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath
from typing import Any

import pytest
import structlog
from pydantic import SecretBytes, SecretStr

from kestrel import logsetup
from kestrel.clock import SimClock
from kestrel.errors import ConfigError
from kestrel.logsetup import (
    CONTEXT_FIELDS,
    MASK,
    SAFE_FIELDS,
    DailyJsonlFileHandler,
    bind_cycle,
    bind_run,
    configure_logging,
    get_logger,
    is_secret_field,
    log_unhandled,
    redact,
    redact_processor,
    timed,
    unbind_cycle,
)

FAKE: dict[str, str] = {
    "assigned": "".join(["x9", "Q2", "v7", "L4", "p1", "Z8"]),
    "telegram": "1234567890:"
    + "".join(["AAH", "fake", "Token", "Value", "ForTests", "Only1234", "Ab"]),
    "openai": "sk-" + "".join(["proj", "Fake", "Value", "For", "Tests", "0123"]),
    "hex": "".join(["0a1b", "2c3d", "4e5f"] * 4),
    "base64": "".join(["QWxhZGRpbjpvcGVu", "c2VzYW1lZm9yZXZl", "cjEyMzQ1Ng=="]),
}


class _FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


class _ClosedStream(io.StringIO):
    def isatty(self) -> bool:
        raise ValueError("I/O operation on closed file")


@pytest.fixture
def log_dir(tmp_path: Path) -> Iterator[Path]:
    """A folder for log files; kestrel's handlers are closed afterwards."""
    yield tmp_path / "logs"
    configure_logging(None, console=False)


def open_file(handler: DailyJsonlFileHandler) -> Path | None:
    """``handler.current_path``, read through a call so each read is fresh for the type checker."""
    return handler.current_path


def events_in(folder: Path) -> list[dict[str, Any]]:
    """Every JSON line of every daily file in ``folder``, oldest file first."""
    return [
        json.loads(line)
        for path in sorted(folder.glob("kestrel-*.jsonl"))
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


# --------------------------------------------------------------------------- redaction


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("api_key=" + FAKE["assigned"], "api_key=" + MASK),
        ("Secret: " + FAKE["assigned"], "Secret: " + MASK),
        ("password = '" + FAKE["assigned"] + "'", "password = " + MASK),
        ('{"apiKey": "' + FAKE["assigned"] + '", "x": 1}', '{"apiKey": ' + MASK + ', "x": 1}'),
        (
            "https://x.example/?apiKey=" + FAKE["assigned"] + "&b=1",
            "https://x.example/?apiKey=***&b=1",
        ),
        ("Authorization: Bearer " + FAKE["assigned"] * 2, "Authorization: " + MASK + " " + MASK),
        ("header Bearer " + FAKE["assigned"] * 2, "header Bearer " + MASK),
        ("basic " + FAKE["assigned"] * 2 + " end", "basic " + MASK + " end"),
        ("bot" + FAKE["telegram"] + "/getMe", "bot" + MASK + "/getMe"),
        ("key " + FAKE["openai"], "key " + MASK),
        ("commit " + FAKE["hex"], "commit " + MASK),
        ("b64 " + FAKE["base64"], "b64 " + MASK),
    ],
)
def test_redact_masks_secret_shapes(text: str, want: str) -> None:
    assert redact(text) == want


@pytest.mark.parametrize(
    "text",
    [
        "reports/sma_cross-crypto-20220101-20251231-8810596f/report.html",
        "kst-sma_cross-BTC-USDT-20260101T000000-0",
        "C:\\Users\\owner\\Documents\\kestrel\\logs\\kestrel-2026-12-10.jsonl",
        "550e8400-e29b-41d4-a716-446655440000",
        "fetched 1461 bars for SYN1/USDT from 2022-01-01T00:00:00+00:00",
        "ratio: 0.5, symbol=BTC/USDT",
        "/".join(["a", "long", "path", "with", "many", "short", "pieces", "abcd" + "1234", "xyz"]),
        "ABCDEFGHIJKLMNOPQRSTUVWXYZABCDEFGHIJ",  # letters only: not a key shape
    ],
)
def test_redact_keeps_harmless_text(text: str) -> None:
    assert redact(text) == text


def test_redact_is_linear_on_hostile_input() -> None:
    hostile = "key" * 20_000 + " " + "a=" * 20_000 + "x" * 20_000
    out = redact(hostile)
    assert len(out) <= len(hostile)


def test_secret_field_names() -> None:
    for name in (
        "api_key",
        "APCA_API_SECRET_KEY",
        "bot_token",
        "Password",
        "credentials",
        "authorization",
        "Authorisation",
    ):
        assert is_secret_field(name), name
    for name in SAFE_FIELDS:
        assert not is_secret_field(name), name
    for name in ("symbol", "event", "qty", "market"):
        assert not is_secret_field(name)


def test_redact_processor_walks_every_value() -> None:
    event: dict[str, Any] = {
        "event": "token " + FAKE["telegram"],
        "bot_token": FAKE["telegram"],
        "api_key": None,  # nothing to hide
        "alpaca": SecretStr(FAKE["assigned"]),
        "raw": SecretBytes(FAKE["assigned"].encode()),
        "nested": {"inner": {"password": FAKE["assigned"]}, "list": [SecretStr("v")]},
        "items": (1, "secret=" + FAKE["assigned"], {"token": "t"}),
        "payload": ("key=" + FAKE["assigned"]).encode(),
        "when": datetime(2026, 1, 2, tzinfo=UTC),
        "day": date(2026, 1, 2),
        "path": Path("logs") / ("x?token=" + FAKE["assigned"]),
        "ratio": 0.5,
        "bad": float("nan"),
        "inf": float("inf"),
        "flag": True,
        "count": 3,
        "input_tokens": 1234,
        "config_fingerprint": FAKE["hex"],
        "client_order_id": "kst-sma_cross-BTC-USDT-20260102T000000-0",
        "_record": "kept as is",
    }
    out = redact_processor(None, "info", event)
    assert out["event"] == "token " + MASK
    assert out["bot_token"] == MASK
    assert out["api_key"] is None
    assert out["alpaca"] == MASK and out["raw"] == MASK
    assert out["nested"] == {"inner": {"password": MASK}, "list": [MASK]}
    assert out["items"] == [1, "secret=" + MASK, {"token": MASK}]
    assert out["payload"] == "key=" + MASK
    assert out["when"] == "2026-01-02T00:00:00+00:00" and out["day"] == "2026-01-02"
    assert out["path"] == "logs/x?token=" + MASK
    assert out["ratio"] == 0.5 and out["bad"] == "nan" and out["inf"] == "inf"
    assert out["flag"] is True and out["count"] == 3 and out["input_tokens"] == 1234
    assert out["config_fingerprint"] == FAKE["hex"]  # safe field: long hex kept
    assert out["client_order_id"].startswith("kst-sma_cross")
    assert out["_record"] == "kept as is"


def test_redaction_has_a_depth_limit() -> None:
    deep: Any = "secret=" + FAKE["assigned"]
    for _ in range(12):
        deep = {"level": deep}
    out = redact_processor(None, "info", {"event": "deep", "value": deep})
    assert FAKE["assigned"] not in json.dumps(out)


# --------------------------------------------------------------------------- configuration


def test_console_is_stderr_json_lines_when_not_a_terminal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging(None, console=True)
    get_logger("tests.log").info("json_event", answer=42, api_key=FAKE["assigned"])
    logging.getLogger("thirdparty").warning("foreign %s", "event")
    configure_logging(None, console=False)
    captured = capsys.readouterr()
    assert captured.out == ""
    lines = [json.loads(line) for line in captured.err.splitlines() if line.strip()]
    assert [e["event"] for e in lines] == ["json_event", "foreign event"]
    first = lines[0]
    assert first["answer"] == 42 and first["api_key"] == MASK and first["level"] == "info"
    assert first["logger"] == "tests.log"
    assert datetime.fromisoformat(first["timestamp"]).utcoffset() == timedelta(0)
    assert all(field in first for field in CONTEXT_FIELDS)


def test_console_is_pretty_on_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    tty, out = _FakeTTY(), io.StringIO()
    monkeypatch.setattr(sys, "stderr", tty)
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setenv("NO_COLOR", "1")
    configure_logging(None, console=True)
    get_logger("tests.log").info("pretty_event", answer=42)
    configure_logging(None, console=False)
    assert "pretty_event" in tty.getvalue()
    assert '"event"' not in tty.getvalue()
    assert "\x1b[" not in tty.getvalue()  # NO_COLOR honoured
    assert out.getvalue() == ""


def test_colour_and_terminal_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    assert logsetup._isatty(_ClosedStream()) is False
    assert logsetup._isatty(_FakeTTY()) is True
    monkeypatch.setenv("NO_COLOR", "1")
    assert logsetup._colours_ok() is False
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setattr(sys, "platform", "linux")
    assert logsetup._colours_ok() is True
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    assert logsetup._colours_ok() is False


def test_file_logs_context_levels_and_debug_off_by_default(log_dir: Path) -> None:
    configure_logging(log_dir, console=False)
    log = get_logger("tests.log")
    log.info("before_bind")
    bind_run("run-ctx", strategy="boll_revert", market="equities")
    bind_cycle("c-1", datetime(2026, 3, 4, 21, 30, tzinfo=timezone(timedelta(hours=7))))
    log.info("in_cycle")
    log.debug("hidden_debug")
    logging.getLogger("thirdparty").warning("foreign_event")
    logging.getLogger("httpx").info("HTTP Request: GET https://api.example/bot123/getMe")
    unbind_cycle()
    log.info("after_cycle")
    bind_cycle(8)
    log.info("no_bar")
    bind_run("run-two")
    log.info("second_run")
    configure_logging(log_dir, level="debug", console=False)
    log.debug("shown_debug")
    configure_logging(None, console=False)
    events = {e["event"]: e for e in events_in(log_dir)}
    assert set(events) == {
        "before_bind",
        "in_cycle",
        "foreign_event",
        "after_cycle",
        "no_bar",
        "second_run",
        "shown_debug",
    }
    for name, event in events.items():
        assert all(field in event for field in CONTEXT_FIELDS), name
    assert events["before_bind"]["run_id"] is None
    cyc = events["in_cycle"]
    assert (cyc["run_id"], cyc["cycle_id"], cyc["strategy"], cyc["market"]) == (
        "run-ctx",
        "c-1",
        "boll_revert",
        "equities",
    )
    assert cyc["bar_ts"] == "2026-03-04T14:30:00+00:00"
    assert events["foreign_event"]["run_id"] == "run-ctx"
    assert events["after_cycle"]["cycle_id"] is None and events["after_cycle"]["bar_ts"] is None
    assert events["no_bar"]["cycle_id"] == "8" and events["no_bar"]["bar_ts"] is None
    assert events["second_run"]["cycle_id"] is None  # a new run clears the old cycle
    assert events["second_run"]["strategy"] is None
    names = [p.name for p in log_dir.iterdir()]
    assert names == [f"kestrel-{datetime.now(UTC).date().isoformat()}.jsonl"]


def test_bind_cycle_refuses_a_naive_bar_time() -> None:
    with pytest.raises(ConfigError):
        bind_cycle(1, datetime(2026, 1, 1))


def test_configure_logging_rejects_unknown_level_and_quietens_httpx(log_dir: Path) -> None:
    with pytest.raises(ValueError, match="unknown log level 'LOUD'"):
        configure_logging(None, level="LOUD")
    configure_logging(log_dir, level="INFO", console=False)
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
    configure_logging(log_dir, level="DEBUG", console=False)
    assert logging.getLogger("httpx").level == logging.NOTSET


def test_reconfiguring_closes_kestrels_handlers_and_keeps_others(log_dir: Path) -> None:
    configure_logging(log_dir, console=False)
    root = logging.getLogger()
    file_handlers = [h for h in root.handlers if isinstance(h, DailyJsonlFileHandler)]
    assert len(file_handlers) == 1
    get_logger("tests.log").info("opened")
    first = file_handlers[0]
    assert open_file(first) is not None
    configure_logging(None, console=False)
    assert first not in root.handlers and open_file(first) is None  # closed
    assert not [h for h in root.handlers if isinstance(h, DailyJsonlFileHandler)]


def test_unconfigured_logging_goes_to_stderr_redacted(capsys: pytest.CaptureFixture[str]) -> None:
    structlog.reset_defaults()
    assert not structlog.is_configured()
    get_logger("kestrel.data.service").info("fetch", **{"api" + "_key": FAKE["assigned"]})
    get_logger("kestrel.data.service").debug("too_quiet")
    assert structlog.is_configured()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "fetch" in captured.err and FAKE["assigned"] not in captured.err
    assert "too_quiet" not in captured.err


# --------------------------------------------------------------------------- daily files


def _file_logger(handler: logging.Handler, name: str) -> logging.Logger:
    handler.setFormatter(logging.Formatter('{"event": "%(message)s"}'))
    logger = logging.getLogger(name)
    logger.propagate = False
    logger.setLevel(logging.INFO)
    logger.handlers = [handler]
    return logger


def test_daily_files_switch_at_utc_midnight_without_renaming(tmp_path: Path) -> None:
    clock = SimClock(datetime(2026, 12, 31, 23, 59, 58, tzinfo=UTC))
    handler = DailyJsonlFileHandler(tmp_path / "logs", retention_days=30, clock=clock)
    assert open_file(handler) is None
    assert handler.log_files() == []  # lazy: nothing logged, no file
    logger = _file_logger(handler, "tests.rotation")
    try:
        logger.info("before_midnight")
        first = open_file(handler)
        clock.advance(timedelta(seconds=4))
        logger.info("after_midnight")
        second = open_file(handler)
        assert first is not None and second is not None
        assert first.name == "kestrel-2026-12-31.jsonl"
        assert second.name == "kestrel-2027-01-01.jsonl"
        assert first.read_text(encoding="utf-8") == '{"event": "before_midnight"}\n'
        assert second.read_text(encoding="utf-8") == '{"event": "after_midnight"}\n'
        assert handler.path_for(date(2027, 1, 1)) == second
        for _ in range(40):
            clock.advance(timedelta(days=1))
            logger.info("day")
        newest = clock.now().date()
        assert [p.name for p in handler.log_files()] == [
            f"kestrel-{(newest - timedelta(days=n)).isoformat()}.jsonl" for n in range(29, -1, -1)
        ]
        (tmp_path / "logs" / "notes.txt").write_text("not a log", encoding="utf-8")
        (tmp_path / "logs" / "kestrel-2020-01-01.jsonl.bak").write_text("x", encoding="utf-8")
        clock.advance(timedelta(days=1))
        logger.info("day")
        assert (tmp_path / "logs" / "notes.txt").exists()  # only kestrel's own files are pruned
        assert len(handler.log_files()) == 30
    finally:
        handler.close()
    assert open_file(handler) is None


def test_retention_keeps_the_open_file_and_survives_locked_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "logs"
    folder.mkdir()
    for day in ("2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04"):
        (folder / f"kestrel-{day}.jsonl").write_text("{}\n", encoding="utf-8")
    locked = folder / "kestrel-2026-01-01.jsonl"
    real_unlink = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self == locked:
            raise PermissionError("held open by another process")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    clock = SimClock(datetime(2026, 1, 2, 12, tzinfo=UTC))  # an older day than the newest file
    handler = DailyJsonlFileHandler(folder, retention_days=1, clock=clock)
    logger = _file_logger(handler, "tests.retention")
    try:
        logger.info("written to an older day's file")
    finally:
        handler.close()
    left = sorted(p.name for p in folder.iterdir())
    # Newest by name kept (04); the locked file stays for the next switch (01); the file being
    # written is never pruned (02); everything else goes (03).
    assert left == [
        "kestrel-2026-01-01.jsonl",
        "kestrel-2026-01-02.jsonl",
        "kestrel-2026-01-04.jsonl",
    ]


def test_handler_never_raises_into_the_caller(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class _NaiveClock:
        def now(self) -> datetime:
            return datetime(2026, 1, 1)  # naive: ensure_utc raises ConfigError

        def sleep_until(self, when: datetime) -> None:
            return None

    handler = DailyJsonlFileHandler(tmp_path / "logs", clock=_NaiveClock())
    logger = _file_logger(handler, "tests.naive")
    try:
        logger.info("dropped, not raised")
    finally:
        handler.close()
    assert handler.log_files() == []
    assert "ConfigError" in capsys.readouterr().err  # logging's own error report


def test_retention_must_be_positive(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        DailyJsonlFileHandler(tmp_path, retention_days=0)
    with pytest.raises(ValueError):
        configure_logging(tmp_path, console=False, retention_days=0)


# --------------------------------------------------------------------------- helpers


def test_timed_logs_duration_and_outcome(log_dir: Path) -> None:
    configure_logging(log_dir, console=False)
    log = get_logger("tests.timed")
    with timed("fast_step", logger=log, symbols=5) as extra:
        extra["rows"] = 10
    with timed("slow_step", logger=log, slow_s=-1.0):
        pass
    with pytest.raises(KeyError), timed("failed_step", logger=log, level="debug"):
        raise KeyError("missing")
    with timed("default_logger"):
        pass
    with pytest.raises(ValueError, match="unknown log level 'loud'"), timed("bad", level="loud"):
        pass
    configure_logging(None, console=False)
    events = {e["event"]: e for e in events_in(log_dir)}
    fast = events["fast_step"]
    assert fast["level"] == "info" and fast["ok"] is True
    assert isinstance(fast["duration_ms"], float) and fast["duration_ms"] >= 0
    assert fast["rows"] == 10 and fast["symbols"] == 5
    assert events["slow_step"]["level"] == "warning"
    assert "failed_step" not in events  # DEBUG is off: the failure was logged below the level
    assert events["default_logger"]["logger"] == "kestrel.timing"


def test_failed_timed_block_is_marked_not_ok(log_dir: Path) -> None:
    configure_logging(log_dir, console=False)
    with pytest.raises(RuntimeError), timed("failed_step"):
        raise RuntimeError("boom")
    configure_logging(None, console=False)
    (event,) = events_in(log_dir)
    assert event["event"] == "failed_step" and event["ok"] is False


def test_log_unhandled_writes_one_redacted_critical_line(log_dir: Path) -> None:
    configure_logging(log_dir, console=False)
    bind_run("run-crash", strategy="sma_cross", market="crypto")
    try:
        raise RuntimeError("adapter said secret=" + FAKE["assigned"] + " " + FAKE["openai"])
    except RuntimeError as exc:
        log_unhandled(exc, where="cycle")
    configure_logging(None, console=False)
    (event,) = events_in(log_dir)
    assert event["event"] == "unhandled_exception" and event["level"] == "critical"
    assert event["exc_type"] == "RuntimeError" and event["where"] == "cycle"
    assert event["run_id"] == "run-crash" and event["logger"] == "kestrel.crash"
    assert "Traceback" in event["exception"]
    text = json.dumps(event)
    assert FAKE["assigned"] not in text and FAKE["openai"] not in text


def test_d33_log_lines_write_paths_with_slashes_on_every_platform() -> None:
    # Log lines are the same on Windows and Linux; a secret inside a path is still masked.
    win = PureWindowsPath("logs") / ("x?token=" + FAKE["assigned"])
    out = redact_processor(None, "info", {"event": "e", "win": win, "posix": Path("logs") / "x"})
    assert out["win"] == "logs/x?token=" + MASK
    assert out["posix"] == "logs/x"
