"""Reset the process-wide state kestrel changes, so tests pass in any order (``pytest-randomly``).

``tests/conftest.py`` takes a :class:`Snapshot` before every test and restores it afterwards:

- logging: the root logger's handlers and level, and every logger's level. ``kestrel`` commands
  call ``configure_logging``, which replaces the root handlers with a stream bound to that
  moment's ``sys.stderr`` and a daily file under ``logs/``; left in place they would write into
  the next test's captured output or a deleted folder. pytest's own capture handlers are left
  alone;
- structlog: its configuration and the context variables bound by ``bind_run`` / ``bind_cycle``;
- registries: ``STRATEGIES`` and ``FEATURES``. A registration made by a test (from a module outside
  ``kestrel``) is removed; one made by a kestrel module imported during the test is kept;
- the ``SIGINT`` and ``SIGTERM`` handlers (``LiveRunner.serve`` installs its own).
"""

from __future__ import annotations

import logging
import signal
import threading
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any

import structlog

# Imported for their side effect: the built-in feature families and strategies register, so a
# snapshot taken before the first test already holds them.
import kestrel.features
import kestrel.strategies  # noqa: F401
from kestrel.features import registry as feature_registry
from kestrel.logsetup import get_logger
from kestrel.strategies.base import STRATEGIES

_SIGNALS = tuple(getattr(signal, name) for name in ("SIGINT", "SIGTERM") if hasattr(signal, name))

# Before any test: kestrel's default structlog setup (redacted events on stderr, never stdout).
get_logger("tests")


def _is_pytest_handler(handler: logging.Handler) -> bool:
    return type(handler).__module__.startswith("_pytest")


@dataclass
class Snapshot:
    """Process-wide state at one moment."""

    handlers: list[logging.Handler]
    """Every root handler, pytest's capture handlers included."""
    root_level: int
    logger_levels: dict[str, int]
    structlog_config: dict[str, Any]
    contextvars: dict[str, Any]
    strategies: dict[str, Any]
    features: dict[str, Any]
    signals: dict[int, Any]


def take_snapshot() -> Snapshot:
    """Record the state :func:`restore` and :func:`isolated_logging` put back."""
    root = logging.getLogger()
    main = threading.current_thread() is threading.main_thread()
    return Snapshot(
        handlers=list(root.handlers),
        root_level=root.level,
        logger_levels=_logger_levels(),
        structlog_config=structlog.get_config(),
        contextvars=structlog.contextvars.get_contextvars(),
        strategies=dict(STRATEGIES),
        features=dict(feature_registry.FEATURES),
        signals={s: signal.getsignal(s) for s in _SIGNALS} if main else {},
    )


def begin_test() -> Snapshot:
    """Snapshot before a test, then clear structlog's bound context so the test starts empty."""
    snap = take_snapshot()
    structlog.contextvars.clear_contextvars()
    return snap


def restore(snap: Snapshot) -> None:
    """After a test: put back what :func:`begin_test` recorded; close handlers added since.

    pytest's capture handlers are left to pytest: those of the setup phase are gone by teardown.
    """
    _restore_logging(snap, keep_pytest=False)
    structlog.configure(**snap.structlog_config)
    structlog.contextvars.clear_contextvars()
    _restore_registry(STRATEGIES, snap.strategies, lambda cls: getattr(cls, "__module__", ""))
    if _restore_registry(
        feature_registry.FEATURES, snap.features, lambda spec: getattr(spec.fn, "__module__", "")
    ):
        # The registry's parse caches are keyed by this counter; bump it so none survives.
        version = getattr(feature_registry, "_VERSION", None)
        if isinstance(version, list):
            version[0] += 1
    for sig, handler in snap.signals.items():
        if signal.getsignal(sig) is not handler and handler is not None:
            signal.signal(sig, handler)


@contextmanager
def isolated_logging() -> Iterator[None]:
    """Run a block (such as one in-process ``kestrel`` command) and undo its logging setup.

    ``configure_logging`` removes every root handler, pytest's capture handlers (``caplog``)
    included; this puts back exactly the handlers, levels, structlog configuration and bound
    context there were before the block.
    """
    snap = take_snapshot()
    try:
        yield
    finally:
        _restore_logging(snap, keep_pytest=True)
        structlog.configure(**snap.structlog_config)
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(**snap.contextvars)


def _logger_levels() -> dict[str, int]:
    manager = logging.Logger.manager
    return {
        name: logger.level
        for name, logger in list(manager.loggerDict.items())
        if isinstance(logger, logging.Logger)
    }


def _restore_logging(snap: Snapshot, *, keep_pytest: bool) -> None:
    """Root handlers back to the snapshot. ``keep_pytest``: pytest's handlers are restored too."""
    root = logging.getLogger()
    wanted = [h for h in snap.handlers if keep_pytest or not _is_pytest_handler(h)]
    for handler in list(root.handlers):
        if handler in wanted or (not keep_pytest and _is_pytest_handler(handler)):
            continue
        root.removeHandler(handler)
        if not _is_pytest_handler(handler):
            with suppress(Exception):
                handler.close()
    for handler in wanted:
        if handler not in root.handlers:
            root.addHandler(handler)
    root.setLevel(snap.root_level)
    manager = logging.Logger.manager
    for name, level in snap.logger_levels.items():
        logger = manager.loggerDict.get(name)
        if isinstance(logger, logging.Logger) and logger.level != level:
            logger.setLevel(level)


def _restore_registry(
    current: MutableMapping[str, Any], saved: dict[str, Any], module_of: Any
) -> bool:
    """Undo a test's registrations; keep the ones kestrel modules made. Returns whether changed."""
    changed = False
    for key in [k for k in current if k not in saved]:
        if not str(module_of(current[key])).startswith("kestrel."):
            del current[key]
            changed = True
    for key, value in saved.items():
        if current.get(key) is not value:
            current[key] = value
            changed = True
    return changed
