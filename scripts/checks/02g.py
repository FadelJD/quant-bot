"""Re-run every "Done when" check of plan 02g (run ledger and observability).

Standard library plus kestrel (and its dependencies) only. No network. One line per check; exit 1
if any check fails. Run from the repo root:

    uv run python scripts/checks/02g.py

Every fake secret below is assembled at run time so the repository's secrets scan stays clean.
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import io
import json
import logging
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import traceback
import typing
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
OWNED = ["src/kestrel/logsetup.py", "src/kestrel/ledger.py", "scripts/checks/02g.py"]
HANDOFF = "docs/handoff/02g.md"
SCRATCH: Path


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def run(
    cmd: list[str], *, env: dict[str, str] | None = None, cwd: Path = ROOT
) -> subprocess.CompletedProcess[str]:
    """Run a command; raise CheckError with the output tail on a non-zero exit."""
    full_env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8", **(env or {})}
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=full_env,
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
    return proc


def uv() -> str:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return path


def expect(cond: bool, message: str) -> None:
    if not cond:
        raise CheckError(message)


# --------------------------------------------------------------------------- fake secrets


def fake_secrets() -> dict[str, str]:
    """Credential-shaped strings, built here so no literal secret sits in the repository."""
    hex40 = "".join("0123456789abcdef"[(i * 7) % 16] for i in range(40))
    return {
        "telegram": "1234567" + "89:" + "AAH" + "q9Zx" * 8,  # Telegram bot token shape
        "openai": "s" + "k-" + "proj" + "Rw7" * 9,
        "hex": hex40,
        "base64": "".join(
            f"{chr(65 + i * 11 % 26)}{i % 10}{chr(97 + i * 5 % 26)}" for i in range(12)
        ),
        "assigned": "Zr8" * 4,
        "pydantic": "hunter" + "Two" * 3,
        "nested": "nst" + "Vq4" * 3,
    }


# --------------------------------------------------------------------------- static checks


def check_ruff() -> str:
    run([uv(), "run", "ruff", "check", *OWNED])
    run([uv(), "run", "ruff", "format", "--check", *OWNED])
    return f"ruff check and ruff format --check clean on {len(OWNED)} owned files"


def check_mypy() -> str:
    run([uv(), "run", "mypy", "--strict"])
    run([uv(), "run", "mypy", "--strict", "--platform", "win32"])
    return "mypy --strict clean on the whole tree (linux and win32)"


def check_lint_imports() -> str:
    out = run([uv(), "run", "lint-imports"]).stdout
    expect("0 broken" in out, "import-linter reports broken contracts")
    return "lint-imports: contracts kept"


def check_secrets_scan() -> str:
    files = [*OWNED, HANDOFF] if (ROOT / HANDOFF).is_file() else OWNED
    run([uv(), "run", "detect-secrets-hook", "--baseline", ".secrets.baseline", *files])
    return f"detect-secrets-hook clean on the {len(files)} owned files"


# --------------------------------------------------------------------------- logging

_REDACTION_SCRIPT = """
import logging, sys
from pathlib import Path
from pydantic import SecretStr
from kestrel.logsetup import bind_cycle, bind_run, configure_logging, get_logger
from datetime import datetime, timezone

S = {secrets!r}
configure_logging(Path({log_dir!r}))
bind_run("run-check", strategy="sma_cross", market="crypto")
bind_cycle(7, datetime(2026, 1, 2, tzinfo=timezone.utc))
log = get_logger("check02g")
log.info(
    "fake token " + S["telegram"],
    bot_token=S["telegram"],
    alpaca=SecretStr(S["pydantic"]),
    note="calling with api_key=" + S["assigned"] + " and " + S["openai"],
    digest="sha " + S["hex"],
    blob=S["base64"],
    nested={{"inner": {{"password": S["nested"]}}, "list": [SecretStr(S["pydantic"])]}},
    input_tokens=1234,
    config_key="paper_crypto",
    config_fingerprint={fingerprint!r},
    client_order_id="kst-sma_cross-BTC-USDT-20260102T000000-0",
)
logging.getLogger("httpx").warning(
    "HTTP Request: POST https://api.telegram.org/bot%s/sendMessage", S["telegram"]
)
logging.getLogger("somelib").info("connected, header authorization: %s", S["openai"])
"""


def _secrets_in(text: str, secrets: dict[str, str]) -> list[str]:
    return [name for name, value in secrets.items() if value in text]


def check_redaction() -> str:
    secrets = fake_secrets()
    fingerprint = hashlib.sha256(b"config").hexdigest()
    work = SCRATCH / "redaction"
    work.mkdir()
    log_dir = work / "logs"
    script = work / "scratch_redaction.py"
    script.write_text(
        _REDACTION_SCRIPT.format(secrets=secrets, log_dir=str(log_dir), fingerprint=fingerprint),
        encoding="utf-8",
    )
    proc = run([sys.executable, str(script)], cwd=work)
    files = sorted(log_dir.glob("*.jsonl"))
    expect(len(files) == 1, f"expected one log file, found {[f.name for f in files]}")
    file_text = files[0].read_text(encoding="utf-8")
    expect(proc.stdout == "", f"logging wrote to stdout: {proc.stdout[:120]!r}")
    for where, text in (("stderr", proc.stderr), ("file", file_text)):
        leaked = _secrets_in(text, secrets)
        expect(not leaked, f"{where} shows fake secrets: {leaked}")
        expect("***" in text, f"{where} has no mask at all")
    events = [json.loads(line) for line in file_text.splitlines()]
    expect(len(events) == 3, f"expected 3 events in the file, got {len(events)}")
    first = events[0]
    expect(first["alpaca"] == "***", "SecretStr did not render as ***")
    expect(first["bot_token"] == "***", "a secret field name was not masked")
    expect(first["nested"]["inner"]["password"] == "***", "a nested secret was not masked")
    expect(first["nested"]["list"] == ["***"], "a SecretStr inside a list was not masked")
    expect(first["input_tokens"] == 1234, "safe field input_tokens was masked")
    expect(first["config_key"] == "paper_crypto", "safe field config_key was masked")
    expect(first["config_fingerprint"] == fingerprint, "a fingerprint field was masked")
    expect(first["client_order_id"].startswith("kst-sma_cross-BTC-USDT"), "client_order_id masked")
    stderr_events = [json.loads(line) for line in proc.stderr.splitlines() if line.strip()]
    expect(len(stderr_events) == 3, "console (stderr, not a terminal) is not JSON lines")
    return (
        f"{len(secrets)} fake secrets (Telegram token, sk- key, SecretStr, name=value, hex, "
        "base64, nested) absent from stderr and the file; stdout empty; safe fields kept"
    )


def check_redaction_patterns() -> str:
    from kestrel.logsetup import MASK, redact

    s = fake_secrets()
    masked = {
        "api_key=" + s["assigned"]: "api_key=" + MASK,
        "Secret: " + s["assigned"]: "Secret: " + MASK,
        '{"apiKey": "' + s["assigned"] + '", "x": 1}': '{"apiKey": ' + MASK + ', "x": 1}',
        "https://x.example/?apiKey=" + s["assigned"] + "&b=1": "https://x.example/?apiKey=***&b=1",
        "Bearer " + s["assigned"] + s["assigned"]: "Bearer " + MASK,
        "bot" + s["telegram"] + "/getMe": "bot" + MASK + "/getMe",
        "key " + s["openai"]: "key " + MASK,
        "commit " + s["hex"]: "commit " + MASK,
        "b64 " + s["base64"]: "b64 " + MASK,
    }
    kept = [
        "reports/sma_cross-crypto-20220101-20251231-8810596f/report.html",
        "kst-sma_cross-BTC-USDT-20260101T000000-0",
        "C:\\Users\\owner\\Documents\\kestrel\\logs\\kestrel-2026-12-10.jsonl",
        "550e8400-e29b-41d4-a716-446655440000",
        "fetched 1461 bars for SYN1/USDT from 2022-01-01T00:00:00+00:00",
    ]
    for text, want in masked.items():
        got = redact(text)
        expect(got == want, f"redact({text[:24]}...) gave {got!r}")
    for text in kept:
        expect(redact(text) == text, f"redact masked a harmless value: {redact(text)!r}")
    hostile = "key" * 60_000 + " " + "a=" * 60_000 + "x" * 60_000
    t0 = time.perf_counter()
    redact(hostile)
    elapsed = time.perf_counter() - t0
    expect(elapsed < 2.0, f"redact took {elapsed:.1f}s on a 300 kB hostile string")
    return (
        f"{len(masked)} secret shapes masked, {len(kept)} harmless values kept; "
        f"300 kB hostile input in {elapsed:.2f}s"
    )


class _FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


@contextlib.contextmanager
def _swap_stderr(stream: io.StringIO) -> Iterator[None]:
    old = sys.stderr
    sys.stderr = stream
    try:
        yield
    finally:
        sys.stderr = old


def _reset_logging() -> None:
    from kestrel.logsetup import configure_logging

    configure_logging(None, console=False)  # closes the files kestrel opened


def check_console() -> str:
    from kestrel.logsetup import configure_logging, get_logger

    out = io.StringIO()
    tty = _FakeTTY()
    with _swap_stderr(tty), contextlib.redirect_stdout(out):
        configure_logging(None, console=True)
        get_logger("check02g").info("pretty_event", answer=42)
    pipe = io.StringIO()
    with _swap_stderr(pipe), contextlib.redirect_stdout(out):
        configure_logging(None, console=True)
        get_logger("check02g").info("json_event", answer=42)
    _reset_logging()
    expect(out.getvalue() == "", f"console logging wrote to stdout: {out.getvalue()[:80]!r}")
    expect("pretty_event" in tty.getvalue(), "nothing on a terminal stderr")
    expect('"event"' not in tty.getvalue(), "terminal console is JSON, expected pretty")
    line = json.loads(pipe.getvalue().strip())
    expect(line.get("event") == "json_event", "non-terminal console is not JSON lines")

    # Before configure_logging runs, kestrel modules still log to stderr, never stdout.
    code = (
        "from kestrel.logsetup import get_logger\n"
        "value = 'x1y2z3'\n"
        "get_logger('kestrel.data.service').info('fetch', **{'api' + '_key': value})\n"
    )
    proc = run([sys.executable, "-c", code], cwd=SCRATCH)
    expect(proc.stdout == "", f"unconfigured logging wrote to stdout: {proc.stdout[:80]!r}")
    expect("fetch" in proc.stderr and "x1y2z3" not in proc.stderr, "fallback not redacted")
    return "pretty on a terminal, JSON lines otherwise, always stderr (also before configure)"


def check_context_and_levels() -> str:
    import structlog

    from kestrel.logsetup import (
        CONTEXT_FIELDS,
        bind_cycle,
        bind_run,
        configure_logging,
        get_logger,
        unbind_cycle,
    )

    log_dir = SCRATCH / "context"
    configure_logging(log_dir, console=False)
    log = get_logger("check02g")
    log.info("before_bind")
    bind_run("run-ctx", strategy="boll_revert", market="equities")
    bind_cycle("c-1", datetime(2026, 3, 4, 14, 30, tzinfo=UTC))
    log.info("in_cycle")
    log.debug("hidden_debug")
    logging.getLogger("thirdparty").warning("foreign_event")
    unbind_cycle()
    log.info("after_cycle")
    try:
        configure_logging(None, level="LOUD")
    except ValueError:
        pass
    else:
        raise CheckError("an unknown level name was accepted")
    configure_logging(log_dir, level="DEBUG", console=False)
    log.debug("shown_debug")
    _reset_logging()
    structlog.contextvars.clear_contextvars()
    events = {
        e["event"]: e
        for path in sorted(log_dir.glob("*.jsonl"))
        for e in map(json.loads, path.read_text(encoding="utf-8").splitlines())
    }
    for name, event in events.items():
        missing = [f for f in CONTEXT_FIELDS if f not in event]
        expect(not missing, f"event {name} lacks {missing}")
    expect(events["before_bind"]["run_id"] is None, "unbound run_id is not null")
    cyc = events["in_cycle"]
    expect(
        (cyc["run_id"], cyc["cycle_id"], cyc["strategy"], cyc["market"])
        == ("run-ctx", "c-1", "boll_revert", "equities"),
        f"bound context missing: {cyc}",
    )
    expect(cyc["bar_ts"] == "2026-03-04T14:30:00+00:00", "bar_ts is not ISO 8601 UTC")
    expect(events["foreign_event"]["run_id"] == "run-ctx", "stdlib records lack the context")
    expect(events["after_cycle"]["cycle_id"] is None, "unbind_cycle left cycle_id bound")
    expect("hidden_debug" not in events, "DEBUG is on by default")
    expect("shown_debug" in events, "level=DEBUG does not enable DEBUG")
    return f"{len(events)} events carry {', '.join(CONTEXT_FIELDS)}; DEBUG off by default"


def check_log_file_name() -> str:
    from kestrel.logsetup import configure_logging, get_logger

    log_dir = SCRATCH / "names"
    configure_logging(log_dir, console=False)
    get_logger("check02g").info("named")
    today = datetime.now(UTC).date()
    _reset_logging()
    names = sorted(p.name for p in log_dir.iterdir())
    expect(names == [f"kestrel-{today.isoformat()}.jsonl"], f"log files are {names}")
    return f"configure_logging writes logs/{names[0]}"


def check_rotation() -> str:
    import psutil

    from kestrel.clock import SimClock
    from kestrel.logsetup import DailyJsonlFileHandler

    log_dir = SCRATCH / "rotation"
    clock = SimClock(datetime(2026, 12, 31, 23, 59, 58, tzinfo=UTC))
    handler = DailyJsonlFileHandler(log_dir, retention_days=30, clock=clock)
    handler.setFormatter(logging.Formatter('{"event": "%(message)s"}'))
    logger = logging.getLogger("check02g.rotation")
    logger.propagate = False
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        logger.info("before_midnight")
        first = handler.current_path
        clock.advance(timedelta(seconds=4))
        logger.info("after_midnight")
        second = handler.current_path
        open_files = {Path(f.path).resolve() for f in psutil.Process().open_files()}
        expect(first is not None and second is not None, "handler opened no file")
        assert first is not None and second is not None
        expect(first.name == "kestrel-2026-12-31.jsonl", f"first file is {first.name}")
        expect(second.name == "kestrel-2027-01-01.jsonl", f"second file is {second.name}")
        expect(first.read_text().count("\n") == 1, "first file does not hold one line")
        expect(second.read_text().count("\n") == 1, "second file does not hold one line")
        expect(first.resolve() not in open_files, "the previous day's file is still open")
        expect(second.resolve() in open_files, "today's file is not the open one")
        for _ in range(40):
            clock.advance(timedelta(days=1))
            logger.info("day")
        files = handler.log_files()
        newest = clock.now().date()
        expected = [
            f"kestrel-{(newest - timedelta(days=n)).isoformat()}.jsonl" for n in range(29, -1, -1)
        ]
        expect([p.name for p in files] == expected, "retention did not keep the newest 30 days")
        expect(
            not [p for p in log_dir.iterdir() if not p.name.startswith("kestrel-")],
            "stray files (rotation by rename?) in the log folder",
        )
    finally:
        logger.removeHandler(handler)
        handler.close()
    return (
        "midnight (SimClock) switches kestrel-2026-12-31.jsonl -> kestrel-2027-01-01.jsonl "
        "without renaming; old file closed; 30 newest kept after 42 days"
    )


def check_timed_and_crash() -> str:
    import structlog

    from kestrel.logsetup import bind_run, configure_logging, get_logger, log_unhandled, timed

    s = fake_secrets()
    log_dir = SCRATCH / "timed"
    configure_logging(log_dir, console=False)
    log = get_logger("check02g")
    bind_run("run-crash", strategy="sma_cross", market="crypto")
    with timed("fast_step", logger=log, symbols=5) as extra:
        extra["rows"] = 10
    with timed("slow_step", logger=log, slow_s=0.0):
        time.sleep(0.01)
    try:
        with timed("failed_step", logger=log):
            raise KeyError("missing")
    except KeyError:
        pass
    else:
        raise CheckError("timed() swallowed an exception")
    try:
        raise RuntimeError("adapter said secret=" + s["assigned"] + " " + s["openai"])
    except RuntimeError as exc:
        log_unhandled(exc, logger=log)
    _reset_logging()
    structlog.contextvars.clear_contextvars()
    lines = [
        json.loads(line)
        for path in sorted(log_dir.glob("*.jsonl"))
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    by_event = {e["event"]: e for e in lines}
    fast = by_event["fast_step"]
    expect(fast["level"] == "info" and fast["ok"] is True, "timed() event wrong")
    expect(isinstance(fast["duration_ms"], float) and fast["rows"] == 10, "timed() fields wrong")
    expect(by_event["slow_step"]["level"] == "warning", "slow step not logged at WARNING")
    expect(by_event["failed_step"]["ok"] is False, "failed step not marked ok=false")
    crash = [e for e in lines if e["event"] == "unhandled_exception"]
    expect(len(crash) == 1, "log_unhandled did not write exactly one event")
    event = crash[0]
    expect(event["level"] == "critical", "crash event is not CRITICAL")
    expect(event["run_id"] == "run-crash", "crash event lacks the bound context")
    expect("Traceback" in event.get("exception", ""), "crash event has no traceback")
    expect(not _secrets_in(json.dumps(event), s), "crash event leaks a secret")
    return "timed() logs duration_ms/ok (WARNING when slow); log_unhandled writes one redacted line"


# --------------------------------------------------------------------------- ledger


_PROTOCOL = {
    "record_run": "(self, kind, strategy, params, config_fingerprint, metrics, *, "
    "data_fingerprint=None, verdict=None)",
    "trials_for": "(self, strategy, data_fingerprint=None)",
    "sharpe_variance": "(self, strategy)",
    "provenance": "(self, config_fingerprint=None, data_fingerprint=None)",
}


def _bare_signature(fn: Callable[..., Any]) -> str:
    sig = inspect.signature(fn)
    params = [p.replace(annotation=inspect.Parameter.empty) for p in sig.parameters.values()]
    return str(sig.replace(parameters=params, return_annotation=inspect.Signature.empty))


def check_ledger_protocol() -> str:
    from kestrel.ledger import RunKind, RunLedger, SqliteRunLedger

    kinds = set(typing.get_args(RunKind))
    expect(kinds == {"backtest", "sweep", "validation", "paper"}, f"RunKind changed: {kinds}")
    for name, frozen in _PROTOCOL.items():
        proto = _bare_signature(getattr(RunLedger, name))
        impl = _bare_signature(getattr(SqliteRunLedger, name))
        expect(proto == frozen, f"RunLedger.{name} changed: {proto}")
        expect(impl == frozen, f"SqliteRunLedger.{name} differs from the protocol: {impl}")
    return "RunLedger unchanged; SqliteRunLedger matches all 4 methods (mypy proves the types)"


def _quickstart(start: str | None = None) -> tuple[Any, dict[str, Any]]:
    from datetime import date

    from kestrel.backtest.runner import load_frames
    from kestrel.config import load_run_config, template_dir

    cfg = load_run_config(template_dir() / "quickstart_synthetic.yaml")
    if start is not None:
        cfg = cfg.model_copy(
            update={
                "backtest": cfg.backtest.model_copy(update={"start": date.fromisoformat(start)})
            }
        )
    return cfg, load_frames(cfg, root=ROOT)


def check_ledger_trials() -> str:
    from kestrel.backtest.runner import run_backtest
    from kestrel.clock import SimClock
    from kestrel.ledger import SqliteRunLedger, frames_fingerprint

    cfg, frames = _quickstart("2025-01-01")
    data_fp = frames_fingerprint(frames)
    path = SCRATCH / "ledger" / "state" / "ledger.db"
    clock = SimClock(datetime(2026, 12, 10, tzinfo=UTC))
    ledger = SqliteRunLedger(path, clock=clock)
    grid = [(fast, slow) for fast in (5, 10, 15) for slow in (30, 50, 100)]

    def sweep() -> list[float]:
        per_bar: list[float] = []
        for fast, slow in grid:
            params = {"fast": fast, "slow": slow}
            run_cfg = cfg.model_copy(
                update={"strategy": cfg.strategy.model_copy(update={"params": params})}
            )
            res = run_backtest(run_cfg, frames=frames)
            metrics = {**res.metrics, "periods_per_year": run_cfg.annualisation}
            ledger.record_run(
                "sweep", "sma_cross", params, run_cfg.fingerprint(), metrics,
                data_fingerprint=data_fp,
            )  # fmt: skip
            per_bar.append(res.metrics["sharpe"] / run_cfg.annualisation**0.5)
            clock.advance(timedelta(seconds=1))
        return per_bar

    expect(ledger.trials_for("sma_cross") == 0, "empty ledger does not report 0 trials")
    expect(not path.exists(), "a read created the ledger file")
    per_bar = sweep()
    first = ledger.trials_for("sma_cross")
    expect(first == 9, f"trials_for after a 3 x 3 sweep is {first}, expected 9")
    sweep()
    second = ledger.trials_for("sma_cross")
    expect(second == 9, f"trials_for after re-running the sweep is {second}, expected 9")
    expect(len(ledger.list_runs("sma_cross")) == 18, "re-running did not add 9 rows")
    expect(ledger.trials_for("sma_cross", data_fingerprint=data_fp) == 9, "data filter wrong")
    expect(ledger.trials_for("sma_cross", data_fingerprint="other") == 0, "data filter leaks")
    variance = ledger.sharpe_variance("sma_cross")
    want = statistics.variance(per_bar)
    expect(
        variance is not None and abs(variance - want) <= 1e-12 + 1e-9 * want,
        f"sharpe_variance {variance} != {want}",
    )
    # Key order and 10 versus 10.0 are the same trial; a new value is a new one.
    ledger.record_run("backtest", "sma_cross", {"slow": 30.0, "fast": 5}, "fp", {"sharpe": 0.1})
    expect(ledger.trials_for("sma_cross") == 9, "equal parameters counted as a new trial")
    ledger.record_run("validation", "sma_cross", {"fast": 6, "slow": 30}, "fp", {}, verdict="fail")
    expect(ledger.trials_for("sma_cross") == 10, "a new parameter set was not counted")
    expect(ledger.trials_for("boll_revert") == 0, "another strategy's count leaked")
    expect(ledger.sharpe_variance("boll_revert") is None, "variance without trials not None")
    for bad in (
        lambda: ledger.record_run("live", "x", {}, "fp", {}),
        lambda: ledger.record_run("backtest", "x", {}, "fp", {}, verdict="maybe"),
    ):
        try:
            bad()
        except ValueError:
            continue
        raise CheckError("an invalid kind or verdict was recorded")
    deleted = ledger.reset("sma_cross")
    expect(deleted == 20 and ledger.trials_for("sma_cross") == 0, "reset did not clear")
    shutil.rmtree(path.parent)  # no handle outlives a call (Windows)
    return (
        f"3 x 3 sweep -> {first} trials, re-run -> {second}; sharpe_variance {variance:.3g} "
        "matches; reads create nothing; reset clears"
    )


def check_run_json() -> str:
    from kestrel import __version__
    from kestrel.backtest.runner import run_backtest
    from kestrel.ledger import (
        SqliteRunLedger,
        frames_fingerprint,
        manifest_fingerprint,
        provenance,
        write_run_json,
    )
    from kestrel.reporting.export import write_metrics_json

    cfg, frames = _quickstart()
    res = run_backtest(cfg, frames=frames)
    out = SCRATCH / "reports" / res.run_id
    write_metrics_json(res, out / "metrics.json")
    ledger = SqliteRunLedger(SCRATCH / "unused" / "ledger.db")
    doc = {"run_id": res.run_id, **ledger.provenance(cfg.fingerprint(), frames_fingerprint(frames))}
    path = write_run_json(out, doc)
    expect(path == out / "run.json" and (out / "metrics.json").is_file(), "run.json not beside")
    data = json.loads(path.read_text(encoding="utf-8"))
    keys = {
        "schema_version", "kestrel_version", "git_sha", "git_dirty", "python_version",
        "platform", "uv_lock_sha256", "config_fingerprint", "data_fingerprint", "packages",
    }  # fmt: skip
    expect(keys <= set(data), f"run.json lacks {sorted(keys - set(data))}")
    head = run(["git", "rev-parse", "HEAD"]).stdout.strip()
    expect(data["git_sha"] == head, f"git_sha {data['git_sha']} != HEAD {head}")
    expect(isinstance(data["git_dirty"], bool), "git_dirty is not a bool in a checkout")
    lock = (ROOT / "uv.lock").read_bytes().replace(b"\r\n", b"\n")
    expect(data["uv_lock_sha256"] == hashlib.sha256(lock).hexdigest(), "uv.lock hash wrong")
    expect(data["kestrel_version"] == __version__, "kestrel_version wrong")
    expect(data["config_fingerprint"] == cfg.fingerprint(), "config fingerprint wrong")
    expect(data["data_fingerprint"] == frames_fingerprint(frames), "data fingerprint unstable")
    expect(provenance("a", "b") == provenance("a", "b"), "provenance is not deterministic")
    expect(not (SCRATCH / "unused").exists(), "provenance() created a ledger file")
    manifest = SCRATCH / "manifest.json"
    manifest.write_text('{"entries": {}, "schema_version": 1}\r\n', encoding="utf-8")
    fp_crlf = manifest_fingerprint(manifest)
    manifest.write_text('{"schema_version": 1, "entries": {}}\n', encoding="utf-8")
    expect(fp_crlf == manifest_fingerprint(manifest), "manifest fingerprint depends on layout")
    expect(manifest_fingerprint(SCRATCH / "nope.json") is None, "missing manifest not None")
    return f"backtest {res.run_id} -> run.json beside metrics.json; git_sha {head[:10]}"


def check_provenance_outside_checkout() -> str:
    copy = SCRATCH / "site" / "kestrel"
    shutil.copytree(ROOT / "src" / "kestrel", copy, ignore=shutil.ignore_patterns("__pycache__"))
    code = (
        "import json, kestrel\n"
        "from kestrel.ledger import provenance\n"
        "print(json.dumps({'file': kestrel.__file__, **provenance('cfg', None)}))\n"
    )
    proc = run([sys.executable, "-c", code], cwd=copy.parent, env={"PYTHONPATH": str(copy.parent)})
    doc = json.loads(proc.stdout.strip().splitlines()[-1])
    expect(Path(doc["file"]).resolve().is_relative_to(copy.resolve()), "copy not imported")
    nulls = {k: doc[k] for k in ("git_sha", "git_dirty", "uv_lock_sha256")}
    expect(all(v is None for v in nulls.values()), f"outside a checkout: {nulls}")
    expect(doc["config_fingerprint"] == "cfg" and doc["kestrel_version"], "fields missing")
    return "installed layout (no checkout): git_sha, git_dirty, uv_lock_sha256 are null"


# --------------------------------------------------------------------------- main

CHECKS: tuple[tuple[str, Callable[[], str]], ...] = (
    ("ruff", check_ruff),
    ("mypy", check_mypy),
    ("lint-imports", check_lint_imports),
    ("secrets-scan", check_secrets_scan),
    ("redaction", check_redaction),
    ("redaction-patterns", check_redaction_patterns),
    ("console-stderr", check_console),
    ("context-and-levels", check_context_and_levels),
    ("log-file-name", check_log_file_name),
    ("rotation", check_rotation),
    ("timed-and-crash", check_timed_and_crash),
    ("ledger-protocol", check_ledger_protocol),
    ("ledger-trials", check_ledger_trials),
    ("run-json", check_run_json),
    ("provenance-outside-checkout", check_provenance_outside_checkout),
)


def main() -> int:
    global SCRATCH
    failed: list[str] = []
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kestrel-check02g-", ignore_cleanup_errors=True) as tmp:
        SCRATCH = Path(tmp)
        for name, fn in CHECKS:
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
        print(f"checks/02g: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/02g: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
