"""Token-bucket rate limiter and a polite backoff on HTTP 429.

Every network source owns one :class:`TokenBucket`. A rate-limit error is retried after an
exponential delay with jitter, capped at 60 seconds, or after the provider's ``Retry-After`` when
the error carries one (whichever is longer). A ``Retry-After`` above five minutes is not waited
out: the fetch fails with :class:`~kestrel.errors.DataError` so a run never hangs on a provider.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from kestrel.errors import DataError

MAX_BACKOFF_S = 60.0
"""Upper bound of one jittered backoff delay."""
MAX_RETRY_AFTER_S = 300.0
"""Longest ``Retry-After`` the data layer waits out; longer requests fail the fetch."""


@dataclass
class TokenBucket:
    """Classic token bucket: ``rate`` tokens per second up to ``capacity``.

    The sleep and clock functions are injectable so tests never wait.
    """

    rate: float
    capacity: float
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    _tokens: float = field(init=False)
    _last: float = field(init=False)
    slept_total: float = field(init=False, default=0.0)

    def __post_init__(self) -> None:
        """Start full."""
        if self.rate <= 0 or self.capacity <= 0:
            raise ValueError("token bucket rate and capacity must be positive")
        self._tokens = self.capacity
        self._last = self.monotonic()

    def _refill(self) -> None:
        now = self.monotonic()
        self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate)
        self._last = now

    def acquire(self, n: float = 1.0) -> None:
        """Block until ``n`` tokens are available, then consume them."""
        self._refill()
        if self._tokens < n:
            wait = (n - self._tokens) / self.rate
            self.slept_total += wait
            self.sleep(wait)
            self._refill()
            self._tokens = max(self._tokens, n)
        self._tokens -= n


def _safe_attr(obj: object, name: str) -> Any:
    """``getattr`` that also survives SDK properties that raise while being read."""
    try:
        return getattr(obj, name, None)
    except Exception:  # noqa: BLE001 - an SDK property failed; treat it as absent
        return None


def parse_retry_after(value: object, *, now: datetime | None = None) -> float | None:
    """Seconds to wait from a ``Retry-After`` value (delta seconds or an HTTP date).

    Args:
        value: The header value.
        now: Reference time for an HTTP date; defaults to the wall clock.

    Returns:
        Non-negative seconds, or ``None`` if the value cannot be read.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return max(float(value), 0.0)
    text = str(value).strip()
    try:
        return max(float(text), 0.0)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    ref = now or datetime.now(tz=UTC)
    return max((when - ref).total_seconds(), 0.0)


def _header(headers: object, name: str) -> object:
    if isinstance(headers, Mapping):
        for key, value in headers.items():
            if str(key).lower() == name:
                return value
        return None
    getter = _safe_attr(headers, "get")
    if callable(getter):
        try:
            return getter(name) or getter(name.title())
        except Exception:  # noqa: BLE001 - foreign header container; treat as absent
            return None
    return None


def retry_after_from_headers(headers: object) -> float | None:
    """``Retry-After`` seconds from a header mapping (any case), or ``None``."""
    if headers is None:
        return None
    return parse_retry_after(_header(headers, "retry-after"))


def retry_after_seconds(exc: BaseException) -> float | None:
    """``Retry-After`` carried by an exception, or ``None``.

    Looks at ``exc.retry_after``, ``exc.headers`` and ``exc.response.headers`` (requests, httpx
    and alpaca-py errors).

    Args:
        exc: The rate-limit error.

    Returns:
        Seconds to wait, or ``None``.
    """
    direct = parse_retry_after(_safe_attr(exc, "retry_after"))
    if direct is not None:
        return direct
    found = retry_after_from_headers(_safe_attr(exc, "headers"))
    if found is not None:
        return found
    response = _safe_attr(exc, "response")
    if response is not None:
        return retry_after_from_headers(_safe_attr(response, "headers"))
    return None


def with_backoff(
    fn: Callable[[], object],
    *,
    is_rate_limited: Callable[[BaseException], bool],
    sleep: Callable[[float], None] = time.sleep,
    max_attempts: int = 5,
    base_delay: float = 1.0,
    max_delay: float = MAX_BACKOFF_S,
    retry_after: Callable[[BaseException], float | None] = retry_after_seconds,
    jitter: Callable[[], float] = random.random,
) -> object:
    """Call ``fn``; on a rate-limit error wait and retry.

    The wait before retry ``k`` (from 0) is ``min(max_delay, base_delay * 2**k)`` scaled by a
    jitter factor in ``[0.5, 1.0)``, raised to the error's ``Retry-After`` when that is longer.

    Args:
        fn: Zero-argument callable.
        is_rate_limited: Predicate deciding whether an exception is a 429-style limit.
        sleep: Injectable sleep.
        max_attempts: Total attempts before giving up.
        base_delay: First delay in seconds.
        max_delay: Cap of the jittered exponential delay (60 s).
        retry_after: Reads a ``Retry-After`` from the error; ``None`` when absent.
        jitter: Returns a float in ``[0, 1)``; injectable for deterministic tests.

    Returns:
        Whatever ``fn`` returns.

    Raises:
        DataError: After ``max_attempts`` consecutive rate-limit errors, or when the provider
            asks for a wait longer than :data:`MAX_RETRY_AFTER_S`.
    """
    last: BaseException | None = None
    for attempt in range(max_attempts):
        try:
            return fn()
        except Exception as exc:
            if not is_rate_limited(exc):
                raise
            last = exc
            if attempt == max_attempts - 1:
                break
            delay = min(max_delay, base_delay * (2**attempt)) * (0.5 + 0.5 * jitter())
            hinted = retry_after(exc)
            if hinted is not None:
                if hinted > MAX_RETRY_AFTER_S:
                    raise DataError(
                        f"provider asked to wait {hinted:.0f} s before retrying; try again later"
                    ) from exc
                delay = max(delay, hinted)
            sleep(delay)
    raise DataError(f"rate limited after {max_attempts} attempts: {last}") from last
