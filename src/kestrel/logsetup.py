"""structlog configuration: JSON lines on disk, console on stderr, secrets redacted.

Spec section 16. Every event, from kestrel or from a third-party library through the stdlib root
logger, goes through one processor chain:

1. Context: ``run_id``, ``cycle_id``, ``bar_ts``, ``strategy`` and ``market`` are bound with
   :func:`bind_run` and :func:`bind_cycle` (``structlog.contextvars``) and present on every event,
   as ``null`` when unbound.
2. Redaction (:func:`redact_processor`): a field whose name looks secret is masked; every string is
   scanned for ``name=value`` assignments, ``Bearer`` credentials, ``sk-`` keys, Telegram bot
   tokens and long base64 or hex runs; ``SecretStr`` values render as ``***``.
3. Output: JSON lines to ``logs/kestrel-YYYY-MM-DD.jsonl`` (one file per UTC day, the newest 30
   kept, see :class:`DailyJsonlFileHandler`), and a console stream on **stderr**, never stdout, so
   ``--json`` output on stdout stays valid. The console is pretty when stderr is a terminal and
   JSON lines otherwise (a service manager or a pipe).

Levels: ``DEBUG`` for feature values and adapter payloads (off by default), ``INFO`` for cycle
summaries and orders, ``WARNING`` for skipped bars, drift and degraded integrations, ``ERROR`` for
adapter failures, ``CRITICAL`` for halts and crashes (:func:`log_unhandled`).
"""

from __future__ import annotations

import contextlib
import importlib.util
import logging
import math
import os
import re
import sys
import time
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from datetime import date, datetime
from pathlib import Path, PurePath
from typing import IO, Any, TextIO

import structlog
from pydantic import SecretBytes, SecretStr
from structlog.typing import EventDict, Processor, WrappedLogger

from kestrel.clock import Clock, RealClock, ensure_utc
from kestrel.errors import KestrelError

MASK = "***"
"""What a redacted value is replaced with."""

LOG_FILE_PREFIX = "kestrel-"
LOG_FILE_SUFFIX = ".jsonl"
_LOG_FILE_RE = re.compile(r"^kestrel-(\d{4}-\d{2}-\d{2})\.jsonl$")

CONTEXT_FIELDS: tuple[str, ...] = ("run_id", "cycle_id", "bar_ts", "strategy", "market")
"""Fields present on every event (spec section 16)."""

SAFE_FIELDS: frozenset[str] = frozenset(
    {
        # Names that contain "key" or "token" but hold no secret.
        "config_key",
        "cache_key",
        "sort_key",
        "manifest_key",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "tokens_used",
        "max_output_tokens",
        "monthly_token_budget",
        "token_budget",
        # Digests and ids whose values are long hex runs by design.
        "config_fingerprint",
        "data_fingerprint",
        "params_hash",
        "git_sha",
        "uv_lock_sha256",
        "run_id",
        "ledger_run_id",
        "client_order_id",
        "order_id",
    }
)
"""Field names exempt from the key-name mask and the long-run scan.

The other value patterns (``name=value``, ``Bearer``, ``sk-``, Telegram tokens) still apply to
them. Add a name here only when it can never hold a credential.
"""

_SECRET_NAME_RE = re.compile(r"(?i)(key|secret|token|passw|credential|authori[sz]ation)")
# ``name=value`` / ``name: value`` / ``"name": "value"``. The name starts a token, so the scan
# is linear in the text length; the value is matched separately and only for secret names.
_NAME_SEP_RE = re.compile(r"""(?<![\w.\-])(?P<name>[\w.\-]+)["']?[ \t]*[=:][ \t]*""")
_VALUE_RE = re.compile(r""""[^"\n]*"|'[^'\n]*'|[^\s"',;&)}\]]+""")
_BEARER_RE = re.compile(r"(?i)\b(?P<scheme>bearer|basic)\s+[A-Za-z0-9._~+/=\-]{8,}")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}")
_TELEGRAM_RE = re.compile(r"(?<![0-9])[0-9]{8,10}:[A-Za-z0-9_\-]{35}(?![A-Za-z0-9_\-])")
_LONG_RUN_RE = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{32,}={0,2}(?![A-Za-z0-9+/=])")
_MAX_DEPTH = 8


# --------------------------------------------------------------------------- redaction


def _mask_long_run(match: re.Match[str]) -> str:
    run = match.group(0)
    has_digit = any(c.isdigit() for c in run)
    has_alpha = any(c.isalpha() for c in run)
    # A path such as ``a/b/c`` splits into short pieces; a base64 secret does not.
    longest_piece = max(len(piece) for piece in run.split("/"))
    if has_digit and has_alpha and longest_piece >= 20:
        return MASK
    return run


def _mask_assignments(text: str) -> str:
    out: list[str] = []
    pos = 0
    while (m := _NAME_SEP_RE.search(text, pos)) is not None:
        out.append(text[pos : m.end()])
        pos = m.end()
        if _SECRET_NAME_RE.search(m.group("name")) is None:
            continue  # the value is scanned on as ordinary text
        value = _VALUE_RE.match(text, pos)
        if value is not None:
            out.append(MASK)
            pos = value.end()
    out.append(text[pos:])
    return "".join(out)


def _scan(text: str, *, allow_long_runs: bool = False) -> str:
    text = _BEARER_RE.sub(lambda m: f"{m.group('scheme')} {MASK}", text)
    text = _mask_assignments(text)
    text = _SK_RE.sub(MASK, text)
    text = _TELEGRAM_RE.sub(MASK, text)
    if not allow_long_runs:
        text = _LONG_RUN_RE.sub(_mask_long_run, text)
    return text


def redact(value: str) -> str:
    """Mask everything in ``value`` that looks like a credential.

    Masks the value of ``name=value``, ``name: value`` and ``"name": "value"`` where the name
    contains ``key``, ``secret``, ``token``, ``passw``, ``credential`` or ``authorization`` (a
    superset of the spec's pattern), ``Bearer`` and ``Basic`` credentials, ``sk-`` keys, Telegram
    bot tokens, and runs of 32 or more base64 or hex characters that mix letters and digits.

    Args:
        value: Arbitrary text.

    Returns:
        The text with every secret-looking part replaced by ``***``.
    """
    return _scan(value)


def is_secret_field(name: str) -> bool:
    """Whether a field named ``name`` is masked whatever its value.

    Args:
        name: An event field or mapping key.

    Returns:
        ``True`` when the name contains ``key``, ``secret``, ``token``, ``passw``, ``credential``
        or ``authorization`` and is not in :data:`SAFE_FIELDS`.
    """
    return name not in SAFE_FIELDS and _SECRET_NAME_RE.search(name) is not None


def _redact_value(value: Any, *, safe: bool, depth: int) -> Any:
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, SecretStr | SecretBytes):
        return MASK
    if isinstance(value, str):
        return _scan(value, allow_long_runs=safe)
    if depth >= _MAX_DEPTH:
        return _scan(str(value))
    if isinstance(value, Mapping):
        return _redact_mapping(value, depth=depth + 1)
    if isinstance(value, list | tuple | set | frozenset):
        return [_redact_value(v, safe=safe, depth=depth + 1) for v in value]
    if isinstance(value, bytes | bytearray):
        return _scan(bytes(value).decode("utf-8", errors="replace"), allow_long_runs=safe)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, PurePath):
        # Forward slashes on every platform, so a log line reads the same on Windows (D33).
        return _scan(value.as_posix(), allow_long_runs=safe)
    # Anything else (Decimal, exceptions, objects) is rendered and scanned here, so a
    # renderer's repr() fallback can never print an unscanned secret.
    return _scan(str(value), allow_long_runs=safe)


def _redact_mapping(mapping: Mapping[Any, Any], *, depth: int) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for raw_key, val in mapping.items():
        key = str(raw_key)
        if is_secret_field(key) and val is not None:
            out[key] = MASK
        else:
            out[key] = _redact_value(val, safe=key in SAFE_FIELDS, depth=depth)
    return out


def redact_processor(
    _logger: WrappedLogger, _method: str, event_dict: EventDict
) -> MutableMapping[str, Any]:
    """Structlog processor that masks secret-looking fields and values in every event.

    A field whose name looks secret (:func:`is_secret_field`) is replaced by ``***``. Every other
    value is scanned with :func:`redact`, recursively through mappings and sequences; values that
    are not JSON primitives are rendered with ``str()`` first so nothing reaches a renderer
    unscanned. ``SecretStr`` and ``SecretBytes`` render as ``***``.

    Args:
        _logger: The wrapped logger (unused).
        _method: The log method name (unused).
        event_dict: The event being processed.

    Returns:
        The same event dictionary, redacted in place.
    """
    for key in list(event_dict):
        if key in ("_record", "_from_structlog"):
            continue  # ProcessorFormatter metadata, removed before rendering
        val = event_dict[key]
        if key != "event" and is_secret_field(key) and val is not None:
            event_dict[key] = MASK
        else:
            event_dict[key] = _redact_value(val, safe=key in SAFE_FIELDS, depth=0)
    return event_dict


# --------------------------------------------------------------------------- processors


class _ClockTimestamper:
    """Adds ``timestamp`` (ISO 8601 UTC) from a :class:`~kestrel.clock.Clock`."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock

    def __call__(self, _logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
        event_dict.setdefault("timestamp", ensure_utc(self._clock.now()).isoformat())
        return event_dict


def add_context_fields(
    _logger: WrappedLogger, _method: str, event_dict: EventDict
) -> MutableMapping[str, Any]:
    """Make sure every event carries the spec's context fields, ``None`` when unbound.

    Args:
        _logger: The wrapped logger (unused).
        _method: The log method name (unused).
        event_dict: The event being processed.

    Returns:
        The event with ``run_id``, ``cycle_id``, ``bar_ts``, ``strategy`` and ``market`` set.
    """
    for name in CONTEXT_FIELDS:
        event_dict.setdefault(name, None)
    return event_dict


def _event_chain(clock: Clock, *, stdlib: bool) -> list[Processor]:
    """Processors shared by kestrel events and foreign stdlib records (rendering excluded)."""
    chain: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
    ]
    if stdlib:
        chain.append(structlog.stdlib.add_logger_name)
    chain += [
        _ClockTimestamper(clock),
        add_context_fields,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        redact_processor,  # last, so rendered tracebacks are scanned too
    ]
    return chain


def _isatty(stream: IO[str]) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _colours_ok() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    # structlog needs colorama for colours on Windows; without it, stay monochrome.
    return sys.platform != "win32" or importlib.util.find_spec("colorama") is not None


def _console_renderer(stream: IO[str]) -> Processor:
    if _isatty(stream):
        return structlog.dev.ConsoleRenderer(colors=_colours_ok())
    return structlog.processors.JSONRenderer()


# --------------------------------------------------------------------------- file handler


class DailyJsonlFileHandler(logging.Handler):
    """Append records to ``<log_dir>/kestrel-YYYY-MM-DD.jsonl``, one file per UTC day.

    The stdlib ``TimedRotatingFileHandler`` names rotated files ``base.suffix`` and renames the
    open file at midnight, which fails on Windows while another process holds it. This handler
    never renames: it writes straight to the dated file, and when the clock's UTC date changes it
    closes that file and opens the next one. After each switch it deletes the oldest files so that
    ``retention_days`` remain; a file another process still holds open (Windows) is left for the
    next switch. Files are opened lazily, so a process that logs nothing creates no file.
    """

    def __init__(
        self, log_dir: Path | str, *, retention_days: int = 30, clock: Clock | None = None
    ) -> None:
        """Create the handler and the log directory.

        Args:
            log_dir: Directory that holds the daily files; created when missing.
            retention_days: How many daily files to keep (newest by the date in the name).
            clock: Source of "today"; defaults to the wall clock. A ``SimClock`` simulates
                midnight.

        Raises:
            ValueError: If ``retention_days`` is below 1.
        """
        super().__init__()
        if retention_days < 1:
            raise ValueError("retention_days must be at least 1")
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.retention_days = retention_days
        self._clock: Clock = clock or RealClock()
        self._stream: TextIO | None = None
        self._day: date | None = None

    def path_for(self, day: date) -> Path:
        """File name for ``day``: ``kestrel-YYYY-MM-DD.jsonl`` in the log directory.

        Args:
            day: A UTC calendar date.

        Returns:
            The path of that day's file.
        """
        return self.log_dir / f"{LOG_FILE_PREFIX}{day.isoformat()}{LOG_FILE_SUFFIX}"

    @property
    def current_path(self) -> Path | None:
        """The file currently open for writing, or ``None`` before the first record."""
        return self.path_for(self._day) if self._day is not None and self._stream else None

    def log_files(self) -> list[Path]:
        """Daily log files in the directory, oldest first.

        Returns:
            Paths whose names match ``kestrel-YYYY-MM-DD.jsonl``, sorted by date.
        """
        found = [p for p in self.log_dir.iterdir() if _LOG_FILE_RE.match(p.name) and p.is_file()]
        return sorted(found, key=lambda p: p.name)

    def emit(self, record: logging.LogRecord) -> None:
        """Format ``record`` and append it to today's file, switching files at UTC midnight.

        Args:
            record: The log record.
        """
        try:
            line = self.format(record)
            day = ensure_utc(self._clock.now()).date()
            if self._stream is None or day != self._day:
                self._switch_to(day)
            stream = self._stream
            if stream is not None:
                stream.write(line + "\n")
                stream.flush()
        except (OSError, ValueError, TypeError, KestrelError):
            self.handleError(record)  # a log handler never raises into the caller

    def _switch_to(self, day: date) -> None:
        self._close_stream()
        self._day = day
        self._stream = open(  # noqa: SIM115 - kept open across emits, closed in close()
            self.path_for(day), "a", encoding="utf-8", newline="\n"
        )
        self._prune()

    def _prune(self) -> None:
        files = self.log_files()
        current = self.path_for(self._day) if self._day is not None else None
        for path in files[: max(len(files) - self.retention_days, 0)]:
            if path == current:
                continue
            # A file held open elsewhere (Windows) stays until the next switch.
            with contextlib.suppress(OSError):
                path.unlink()

    def _close_stream(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.flush()
            finally:
                stream.close()

    def close(self) -> None:
        """Close the open file and release the handler."""
        self.acquire()
        try:
            self._close_stream()
        finally:
            self.release()
        super().close()


# --------------------------------------------------------------------------- configuration

_KESTREL_HANDLER = "_kestrel_handler"
_NOISY_LOGGERS = ("httpx", "httpcore")


def configure_logging(
    log_dir: Path | None = None,
    level: str = "INFO",
    console: bool = True,
    retention_days: int = 30,
) -> None:
    """Configure structlog and the stdlib root logger.

    Calling it again replaces the previous configuration and closes the files it opened.

    Args:
        log_dir: Directory for ``kestrel-YYYY-MM-DD.jsonl`` files. ``None`` disables file logs.
        level: Minimum level name (``DEBUG``, ``INFO``, ...). ``DEBUG`` is off by default.
        console: Whether to write events to **stderr** (pretty on a terminal, JSON lines
            otherwise). Nothing is ever written to stdout.
        retention_days: How many daily files to keep.

    Raises:
        ValueError: If ``level`` is not a logging level name or ``retention_days`` is below 1.
    """
    level_no = logging.getLevelName(level.upper())
    if not isinstance(level_no, int):
        raise ValueError(f"unknown log level {level!r}")
    clock = RealClock()
    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *_event_chain(clock, stdlib=True),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
        if getattr(handler, _KESTREL_HANDLER, False):
            handler.close()
    root.setLevel(level_no)
    # httpx logs every request URL at INFO, and a Telegram URL embeds the bot token.
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.NOTSET if level_no <= logging.DEBUG else "WARNING")

    foreign_chain = _event_chain(clock, stdlib=True)
    if console:
        stream = sys.stderr
        console_handler = logging.StreamHandler(stream)
        console_handler.setFormatter(
            structlog.stdlib.ProcessorFormatter(
                processor=_console_renderer(stream), foreign_pre_chain=foreign_chain
            )
        )
        setattr(console_handler, _KESTREL_HANDLER, True)
        root.addHandler(console_handler)

    if log_dir is not None:
        file_handler = DailyJsonlFileHandler(log_dir, retention_days=retention_days, clock=clock)
        file_handler.setFormatter(
            structlog.stdlib.ProcessorFormatter(
                processor=structlog.processors.JSONRenderer(), foreign_pre_chain=foreign_chain
            )
        )
        setattr(file_handler, _KESTREL_HANDLER, True)
        root.addHandler(file_handler)


def _stderr_logger(*_args: Any) -> structlog.PrintLogger:
    # Resolved per logger, so a later redirection of sys.stderr is honoured.
    return structlog.PrintLogger(sys.stderr)


def _configure_default() -> None:
    """Fallback before :func:`configure_logging`: redacted INFO events to stderr, no files."""
    structlog.configure(
        processors=[*_event_chain(RealClock(), stdlib=False), _console_renderer(sys.stderr)],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        logger_factory=_stderr_logger,
        cache_logger_on_first_use=False,
    )


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """Return a structlog logger for ``name``.

    Before :func:`configure_logging` runs, events still go to stderr (never stdout), redacted, at
    ``INFO`` and above.

    Args:
        name: Logger name, usually ``__name__``.

    Returns:
        A lazily bound logger that follows the current configuration.
    """
    if not structlog.is_configured():
        _configure_default()
    return structlog.get_logger(name)  # type: ignore[no-any-return]


# --------------------------------------------------------------------------- context


def bind_run(run_id: str, *, strategy: str | None = None, market: str | None = None) -> None:
    """Bind the run's context to every following event in this thread or task.

    Clears any cycle fields left from an earlier run.

    Args:
        run_id: The run id (backtest run id or live run id).
        strategy: Strategy name.
        market: ``crypto`` or ``equities``.
    """
    structlog.contextvars.unbind_contextvars("cycle_id", "bar_ts")
    structlog.contextvars.bind_contextvars(run_id=run_id, strategy=strategy, market=market)


def bind_cycle(cycle_id: str | int, bar_ts: datetime | None = None) -> None:
    """Bind the current live cycle to every following event; a later call replaces it.

    Args:
        cycle_id: Identifier of the cycle.
        bar_ts: Timestamp of the bar the cycle acts on (timezone-aware UTC).

    Raises:
        ConfigError: If ``bar_ts`` is naive.
    """
    structlog.contextvars.bind_contextvars(
        cycle_id=str(cycle_id),
        bar_ts=ensure_utc(bar_ts).isoformat() if bar_ts is not None else None,
    )


def unbind_cycle() -> None:
    """Remove the cycle fields bound by :func:`bind_cycle` (the run fields stay)."""
    structlog.contextvars.unbind_contextvars("cycle_id", "bar_ts")


# --------------------------------------------------------------------------- helpers

_LEVELS = ("debug", "info", "warning", "error", "critical")


@contextlib.contextmanager
def timed(
    event: str,
    *,
    logger: Any | None = None,
    level: str = "info",
    slow_s: float | None = None,
    **fields: Any,
) -> Iterator[dict[str, Any]]:
    """Log how long the block took, as one event with ``duration_ms`` and ``ok``.

    Example::

        with timed("features", symbols=5) as extra:
            frames = build(...)
            extra["rows"] = len(frames)

    Args:
        event: Event name.
        logger: Logger to use; defaults to ``kestrel.timing``.
        level: Level for a normal run.
        slow_s: When given and the block takes longer, the event is logged at ``WARNING``.
        **fields: Extra fields for the event.

    Yields:
        A dictionary the block can add fields to before the event is written.

    Raises:
        ValueError: If ``level`` is not a log level name.
    """
    if level not in _LEVELS:
        raise ValueError(f"unknown log level {level!r}")
    log = logger if logger is not None else get_logger("kestrel.timing")
    extra: dict[str, Any] = dict(fields)
    ok = False
    start = time.perf_counter()
    try:
        yield extra
        ok = True
    finally:
        elapsed = time.perf_counter() - start
        name = "warning" if slow_s is not None and elapsed > slow_s else level
        method: Callable[..., Any] = getattr(log, name)
        method(event, duration_ms=round(elapsed * 1000.0, 3), ok=ok, **extra)


def log_unhandled(exc: BaseException, *, logger: Any | None = None, **fields: Any) -> None:
    """Write an unhandled exception as one ``CRITICAL`` event with its traceback.

    Meant for the single top-level ``except Exception`` of the live runner: the event carries the
    bound run and cycle context, the exception type, and the redacted traceback in ``exception``
    (one JSON line in the file).

    Args:
        exc: The exception.
        logger: Logger to use; defaults to ``kestrel.crash``.
        **fields: Extra fields for the event.
    """
    log = logger if logger is not None else get_logger("kestrel.crash")
    log.critical("unhandled_exception", exc_type=type(exc).__name__, exc_info=exc, **fields)
