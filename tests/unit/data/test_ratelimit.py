"""Token bucket and HTTP 429 backoff (``kestrel.data.ratelimit``) with an injected sleep and clock.

Spec section 6: a token bucket per source, plus our own backoff on HTTP 429. The jittered
exponential delay is capped at 60 s; a ``Retry-After`` is honoured when longer, up to 300 s;
anything longer fails the fetch instead of hanging the run.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from kestrel.data.ratelimit import (
    MAX_BACKOFF_S,
    MAX_RETRY_AFTER_S,
    TokenBucket,
    parse_retry_after,
    retry_after_from_headers,
    retry_after_seconds,
    with_backoff,
)
from kestrel.errors import DataError

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


class FakeTime:
    """A monotonic clock that only moves when ``sleep`` is called."""

    def __init__(self) -> None:
        self.now = 100.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class Http429Error(Exception):
    def __init__(self, headers: Any = None, **attrs: Any) -> None:
        super().__init__("429 Too Many Requests")
        self.status_code = 429
        self.response = type("R", (), {"headers": headers or {}, "status_code": 429})()
        for name, value in attrs.items():
            setattr(self, name, value)


def is_429(exc: BaseException) -> bool:
    return isinstance(exc, Http429Error)


def flaky(failures: int, error: BaseException | None = None) -> Any:
    calls = {"n": 0}

    def fn() -> str:
        calls["n"] += 1
        if calls["n"] <= failures:
            raise error if error is not None else Http429Error()
        return "ok"

    fn.calls = calls  # type: ignore[attr-defined]
    return fn


# --------------------------------------------------------------------------- token bucket


def test_token_bucket_bursts_to_capacity_then_waits_for_refill() -> None:
    t = FakeTime()
    bucket = TokenBucket(rate=2.0, capacity=2.0, sleep=t.sleep, monotonic=t.monotonic)
    bucket.acquire()
    bucket.acquire()
    assert t.slept == []  # a full bucket: two at once
    bucket.acquire()
    assert t.slept == [pytest.approx(0.5)]  # one token at 2 per second
    t.now += 10.0  # idle: refills, but only up to capacity
    bucket.acquire()
    bucket.acquire()
    assert len(t.slept) == 1
    bucket.acquire(2.0)
    assert t.slept[-1] == pytest.approx(1.0)
    assert bucket.slept_total == pytest.approx(1.5)


def test_token_bucket_paces_a_long_run_at_its_rate() -> None:
    t = FakeTime()
    bucket = TokenBucket(rate=5.0, capacity=1.0, sleep=t.sleep, monotonic=t.monotonic)
    start = t.now
    for _ in range(51):
        bucket.acquire()
    assert t.now - start == pytest.approx(10.0)  # 50 waits of 0.2 s


@pytest.mark.parametrize(("rate", "capacity"), [(0.0, 1.0), (1.0, 0.0), (-1.0, 1.0)])
def test_token_bucket_needs_positive_rate_and_capacity(rate: float, capacity: float) -> None:
    with pytest.raises(ValueError, match="must be positive"):
        TokenBucket(rate=rate, capacity=capacity)


# --------------------------------------------------------------------------- Retry-After


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("42", 42.0),
        (" 7.5 ", 7.5),
        (12, 12.0),
        (3.25, 3.25),
        (-5, 0.0),
        ("Thu, 10 Dec 2026 12:01:30 GMT", 90.0),
        ("Thu, 10 Dec 2026 11:00:00 GMT", 0.0),  # in the past
        ("Thu, 10 Dec 2026 12:00:10 -0000", 10.0),
        ("soon", None),
        ("", None),
        (None, None),
        (True, None),
    ],
)
def test_parse_retry_after(value: object, seconds: float | None) -> None:
    assert parse_retry_after(value, now=NOW) == seconds


def test_parse_retry_after_http_date_defaults_to_the_wall_clock() -> None:
    assert parse_retry_after("Mon, 01 Jan 2001 00:00:00 GMT") == 0.0


def test_retry_after_is_found_on_the_error_its_headers_or_its_response() -> None:
    assert retry_after_seconds(Http429Error(retry_after=9)) == 9.0
    assert retry_after_seconds(Http429Error(headers={"x": "1"}, retry_after=None)) is None
    with_headers = Http429Error()
    with_headers.headers = {"RETRY-AFTER": "4"}  # type: ignore[attr-defined]
    assert retry_after_seconds(with_headers) == 4.0
    assert retry_after_seconds(Http429Error(headers={"Retry-After": "11"})) == 11.0
    assert retry_after_seconds(RuntimeError("no headers anywhere")) is None


class _GetOnlyHeaders:
    """A header container with ``get`` only (requests' CaseInsensitiveDict-like)."""

    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    def get(self, name: str) -> str | None:
        return self.values.get(name)


class _BrokenHeaders:
    def get(self, name: str) -> str:
        raise RuntimeError("header container exploded")


class _RaisingAttrError(Exception):
    @property
    def retry_after(self) -> float:
        raise ValueError("lazy property failed")


def test_retry_after_from_odd_header_containers() -> None:
    assert retry_after_from_headers(None) is None
    assert retry_after_from_headers({"retry-after": "3"}) == 3.0
    assert retry_after_from_headers(_GetOnlyHeaders({"retry-after": "5"})) == 5.0
    assert retry_after_from_headers(_GetOnlyHeaders({"Retry-After": "6"})) == 6.0
    assert retry_after_from_headers(_BrokenHeaders()) is None
    assert retry_after_from_headers(object()) is None
    assert retry_after_seconds(_RaisingAttrError("x")) is None


# --------------------------------------------------------------------------- backoff


def test_backoff_doubles_with_jitter_and_caps_at_60_seconds() -> None:
    slept: list[float] = []
    fn = flaky(4)
    assert (
        with_backoff(
            fn, is_rate_limited=is_429, sleep=slept.append, base_delay=20.0, jitter=lambda: 0.999999
        )
        == "ok"
    )
    assert len(slept) == 4 and max(slept) <= MAX_BACKOFF_S == 60.0
    assert slept[0] == pytest.approx(20.0, rel=1e-5) and slept[-1] > 59
    floor: list[float] = []
    with_backoff(flaky(4), is_rate_limited=is_429, sleep=floor.append, jitter=lambda: 0.0)
    assert floor == [0.5, 1.0, 2.0, 4.0]  # the jitter factor is in [0.5, 1)


def test_backoff_honours_a_longer_retry_after_only() -> None:
    longer: list[float] = []
    with_backoff(
        flaky(1, Http429Error({"Retry-After": "42"})),
        is_rate_limited=is_429,
        sleep=longer.append,
        jitter=lambda: 0.0,
    )
    assert longer == [42.0]
    shorter: list[float] = []
    with_backoff(
        flaky(1, Http429Error({"Retry-After": "0"})),
        is_rate_limited=is_429,
        sleep=shorter.append,
        base_delay=8.0,
        jitter=lambda: 0.0,
    )
    assert shorter == [4.0]
    custom: list[float] = []
    with_backoff(
        flaky(1),
        is_rate_limited=is_429,
        sleep=custom.append,
        jitter=lambda: 0.0,
        retry_after=lambda exc: 120.0,
    )
    assert custom == [120.0]


def test_backoff_never_waits_out_a_retry_after_over_five_minutes() -> None:
    slept: list[float] = []
    with pytest.raises(DataError, match="asked to wait 900 s") as info:
        with_backoff(
            flaky(1, Http429Error({"retry-after": "900"})),
            is_rate_limited=is_429,
            sleep=slept.append,
        )
    assert slept == [] and isinstance(info.value.__cause__, Http429Error)
    at_limit: list[float] = []
    with_backoff(
        flaky(1, Http429Error({"retry-after": str(int(MAX_RETRY_AFTER_S))})),
        is_rate_limited=is_429,
        sleep=at_limit.append,
    )
    assert at_limit == [300.0]


def test_backoff_gives_up_after_max_attempts_and_passes_other_errors() -> None:
    slept: list[float] = []
    fn = flaky(10)
    with pytest.raises(DataError, match="rate limited after 3 attempts") as info:
        with_backoff(
            fn, is_rate_limited=is_429, sleep=slept.append, max_attempts=3, jitter=lambda: 0.0
        )
    assert fn.calls["n"] == 3 and len(slept) == 2  # no wait after the last attempt
    assert isinstance(info.value.__cause__, Http429Error)
    other = flaky(1, KeyError("not a rate limit"))
    with pytest.raises(KeyError):
        with_backoff(other, is_rate_limited=is_429, sleep=slept.append)
    assert other.calls["n"] == 1
