"""The two guards every test runs under: no network, no real secrets (spec sections 1 and 17).

:class:`SocketGuard` blocks every Internet connection, datagram and host-name lookup made from
Python code, records it, and ``tests/conftest.py`` fails the test phase in which it happened,
even when the code under test caught the error. Loopback is blocked too, because a local proxy
can forward anywhere. Two things stay allowed: ``AF_UNIX`` sockets (local IPC, no network) and
the loopback pair :func:`socket.socketpair` builds on Windows for asyncio's self-pipe.

Clients written in C (``curl_cffi`` inside yfinance) do not use Python sockets, so the guard
cannot see them. For those, :func:`scrub_environment` points the proxy variables at a closed
local port (:data:`PROXY_BACKSTOP`): such a request fails without leaving the machine. Tests
still inject a fake for every provider.

:func:`scrub_environment` also removes every variable that could hold a key or a kestrel setting,
so a developer's real keys never reach a test.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, NoReturn

_INET = (socket.AF_INET, socket.AF_INET6)
_MISSING = object()

PROXY_BACKSTOP = "http://127.0.0.1:9"
"""Proxy URL set for every test: port 9 (discard) on loopback, where nothing answers."""
PROXY_VARIABLES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
NO_PROXY_VARIABLES = ("NO_PROXY", "no_proxy")
SECRET_PREFIXES = ("KESTREL_", "APCA_", "ALPACA_", "ANTHROPIC_", "OPENAI_", "TELEGRAM_", "NEWSAPI_")
"""Variables with these prefixes are removed: kestrel settings and every provider's keys."""
SECRET_PARTS = ("API_KEY", "TOKEN", "SECRET", "PASSWORD", "ACCESS_KEY", "CREDENTIAL")
"""Variables whose name contains one of these are removed, whatever their prefix."""


def is_secret_name(name: str) -> bool:
    """Whether the scrubber removes the environment variable ``name`` (case-insensitive)."""
    upper = name.upper()
    return upper.startswith(SECRET_PREFIXES) or any(part in upper for part in SECRET_PARTS)


def scrub_environment(environ: MutableMapping[str, str]) -> list[str]:
    """Remove secret and kestrel variables, and point every proxy variable at the backstop.

    Args:
        environ: The mapping to change, normally ``os.environ``.

    Returns:
        The names removed, sorted.
    """
    removed = sorted(name for name in environ if is_secret_name(name))
    for name in removed:
        del environ[name]
    for name in NO_PROXY_VARIABLES:
        environ.pop(name, None)
    for name in PROXY_VARIABLES:
        environ[name] = PROXY_BACKSTOP
    return removed


def restore_environment(environ: MutableMapping[str, str], saved: Mapping[str, str]) -> None:
    """Make ``environ`` equal to ``saved`` again (added names removed, changed values reset)."""
    for name in [n for n in environ if n not in saved]:
        del environ[name]
    for name, value in saved.items():
        if environ.get(name) != value:
            environ[name] = value


class SocketBlockedError(RuntimeError):
    """A test tried to reach the network; kestrel's tests never do (spec section 17)."""


@dataclass(frozen=True)
class BlockedAttempt:
    """One network attempt the guard stopped."""

    call: str
    """The blocked call: ``connect``, ``connect_ex``, ``sendto``, ``getaddrinfo``, ..."""
    target: str
    """The address or host name, as ``repr``."""
    thread: str
    """Name of the thread that made the call."""

    def describe(self) -> str:
        """One line for a test failure."""
        return f"{self.call}({self.target}) in thread {self.thread!r}"


class SocketGuard:
    """Process-wide network blocker; install once per test process.

    ``allow_network`` lifts the block for the current test; ``tests/conftest.py`` sets it only for
    a ``contract`` test when ``KESTREL_INTEGRATION=1`` (the owner's machine, never CI).
    """

    def __init__(self) -> None:
        """Create an uninstalled guard."""
        self.allow_network = False
        self._lock = threading.Lock()
        self._attempts: list[BlockedAttempt] = []
        self._saved: list[tuple[Any, str, object]] = []
        self._local = threading.local()

    @property
    def installed(self) -> bool:
        """Whether the socket functions are currently patched."""
        return bool(self._saved)

    def install(self) -> None:
        """Patch the socket module. Calling it twice is a no-op."""
        if self._saved:
            return
        for name in ("connect", "connect_ex", "sendto"):
            self._patch(socket.socket, name, self._guard_method(name, getattr(socket.socket, name)))
        for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
            self._patch(socket, name, self._guard_lookup(name, getattr(socket, name)))
        self._patch(socket, "socketpair", self._allow_within(socket.socketpair))

    def uninstall(self) -> None:
        """Undo :meth:`install`."""
        for owner, name, previous in reversed(self._saved):
            if previous is _MISSING:
                delattr(owner, name)
            else:
                setattr(owner, name, previous)
        self._saved.clear()

    def take(self) -> list[BlockedAttempt]:
        """Return the attempts recorded since the last call, and forget them."""
        with self._lock:
            out, self._attempts = self._attempts, []
        return out

    @contextmanager
    def expect_blocked(self) -> Iterator[list[BlockedAttempt]]:
        """Let a test assert that code inside the block tried the network and was stopped.

        The attempts made inside are handed to the test (the yielded list is filled on exit) and
        do not fail it. Exiting without any attempt raises ``AssertionError``.

        Yields:
            The list that receives the blocked attempts.
        """
        with self._lock:
            start = len(self._attempts)
        seen: list[BlockedAttempt] = []
        yield seen
        with self._lock:
            seen.extend(self._attempts[start:])
            del self._attempts[start:]
        if not seen:
            raise AssertionError("expected the socket guard to block a network attempt; none made")

    # ------------------------------------------------------------------ internals

    def _patch(self, owner: Any, name: str, new: object) -> None:
        previous = owner.__dict__.get(name, _MISSING) if hasattr(owner, "__dict__") else _MISSING
        self._saved.append((owner, name, previous))
        setattr(owner, name, new)

    def _permitted(self) -> bool:
        return self.allow_network or getattr(self._local, "depth", 0) > 0

    def _block(self, call: str, target: object) -> NoReturn:
        attempt = BlockedAttempt(call, repr(target), threading.current_thread().name)
        with self._lock:
            self._attempts.append(attempt)
        raise SocketBlockedError(
            f"network access blocked by the test suite's socket guard: {attempt.describe()}. "
            "Tests never touch the network; inject a fake (see tests/README.md)."
        )

    def _guard_method(self, name: str, original: Callable[..., Any]) -> Callable[..., Any]:
        guard = self

        def method(sock: socket.socket, *args: Any) -> Any:
            if sock.family in _INET and not guard._permitted():
                guard._block(name, args[-1] if args else None)
            return original(sock, *args)

        method.__name__ = name
        return method

    def _guard_lookup(self, name: str, original: Callable[..., Any]) -> Callable[..., Any]:
        guard = self

        def lookup(host: Any, *args: Any, **kwargs: Any) -> Any:
            if host is not None and not guard._permitted():
                guard._block(name, host)
            return original(host, *args, **kwargs)

        lookup.__name__ = name
        return lookup

    def _allow_within(self, original: Callable[..., Any]) -> Callable[..., Any]:
        guard = self

        def socketpair(*args: Any, **kwargs: Any) -> Any:
            guard._local.depth = getattr(guard._local, "depth", 0) + 1
            try:
                return original(*args, **kwargs)
            finally:
                guard._local.depth -= 1

        return socketpair
