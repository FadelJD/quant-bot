"""Exception hierarchy and region-block detection (``kestrel.errors``)."""

from __future__ import annotations

from typing import Any

import pytest

from kestrel.errors import (
    REGION_BLOCK_MARKERS,
    AdapterError,
    ConfigError,
    DataError,
    KestrelError,
    NaiveDatetimeWarning,
    RegionBlockedError,
    RiskBreach,
    is_region_block,
    raise_if_region_blocked,
)


class _StatusError(Exception):
    """An SDK-style error with status attributes set from keyword arguments."""

    def __init__(self, message: str = "", **attrs: Any) -> None:
        super().__init__(message)
        for name, value in attrs.items():
            setattr(self, name, value)


class _Response:
    def __init__(self, **attrs: Any) -> None:
        for name, value in attrs.items():
            setattr(self, name, value)


class _LazyCodeError(Exception):
    """Like alpaca-py's ``APIError``: ``code`` parses the body and raises on an HTML page."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.response = _Response(status_code=status)

    @property
    def code(self) -> int:
        raise ValueError("Expecting value: line 1 column 1 (char 0)")


class _BrokenStrError(Exception):
    """An error whose ``__str__`` itself raises."""

    status_code = 451

    def __str__(self) -> str:
        raise RuntimeError("broken __str__")


def test_hierarchy_and_exit_codes() -> None:
    assert [c.exit_code for c in (ConfigError, DataError, AdapterError, RiskBreach)] == [1, 2, 3, 4]
    for cls in (ConfigError, DataError, AdapterError, RiskBreach, RegionBlockedError):
        assert issubclass(cls, KestrelError)
    assert KestrelError.exit_code == 1
    assert issubclass(RegionBlockedError, AdapterError)
    assert RegionBlockedError("binance").exit_code == 3
    assert issubclass(NaiveDatetimeWarning, UserWarning)


def test_region_blocked_error_names_provider_and_guide() -> None:
    bare = RegionBlockedError("alpaca")
    assert str(bare) == "provider alpaca blocked from this region; see docs/thailand.md"
    assert (bare.provider, bare.detail) == ("alpaca", "")
    detailed = RegionBlockedError("binance", "HTTP 451")
    assert str(detailed).endswith("see docs/thailand.md (HTTP 451)")
    assert detailed.detail == "HTTP 451"


@pytest.mark.parametrize(
    ("exc", "blocked"),
    [
        (_StatusError("Unavailable For Legal Reasons", status_code=451), True),
        (_StatusError("anything", status=451), True),
        (_StatusError("anything", http_status=451), True),
        (_StatusError("anything", code="451"), True),
        (_StatusError("anything", response=_Response(status_code=451)), True),
        (_StatusError("anything", response=_Response(status=451)), True),
        (_StatusError("Service unavailable from a restricted location", status_code=403), True),
        (_StatusError("This service is NOT AVAILABLE IN YOUR REGION", status_code=403), True),
        (_StatusError("Forbidden", status_code=403), False),
        (_StatusError("restricted location", status_code=500), False),
        (_StatusError("restricted location", status_code=429), False),
        (_StatusError("your country is restricted"), True),
        (_StatusError("binance GET https://x 451 Unavailable"), True),
        (_StatusError("upstream status 451"), True),
        (_StatusError("error 4510 at offset 451000"), False),
        (_StatusError("connection reset"), False),
        (_StatusError("restricted location", status_code=True), True),  # a bool is no status
        (_StatusError("Forbidden", status_code=99), False),  # out of the HTTP range: ignored
        (_StatusError("Forbidden", code="abc", status=403), False),
    ],
)
def test_is_region_block_rules(exc: BaseException, blocked: bool) -> None:
    assert is_region_block(exc) is blocked


def test_every_marker_counts_without_a_status() -> None:
    for marker in REGION_BLOCK_MARKERS:
        assert is_region_block(_StatusError(f"Provider says: {marker.upper()}."))


def test_lazy_sdk_attributes_that_raise_are_read_safely() -> None:
    # 02a request 6: alpaca-py's APIError.code raised JSONDecodeError on a CDN's HTML 403 page.
    html = _LazyCodeError("<html>This service is not available in your region</html>", 403)
    assert is_region_block(html)
    assert not is_region_block(_LazyCodeError("<html>Forbidden</html>", 403))
    with pytest.raises(RegionBlockedError, match="provider alpaca blocked"):
        raise_if_region_blocked(html, "alpaca")


def test_raise_if_region_blocked_chains_and_passes_others() -> None:
    original = _StatusError("Unavailable For Legal Reasons", status_code=451)
    with pytest.raises(RegionBlockedError) as info:
        raise_if_region_blocked(original, "bybit")
    assert info.value.__cause__ is original
    assert info.value.provider == "bybit"
    assert "Unavailable For Legal Reasons" in info.value.detail
    raise_if_region_blocked(_StatusError("Forbidden", status_code=403), "bybit")  # returns


def test_raise_if_region_blocked_survives_a_broken_str() -> None:
    # A broken __str__ must not hide the original error (errors._safe_text): a 451 still
    # becomes RegionBlockedError, chained from the original.
    broken = _BrokenStrError()
    assert is_region_block(broken)
    with pytest.raises(RegionBlockedError) as info:
        raise_if_region_blocked(broken, "okx")
    assert info.value.__cause__ is broken
    assert info.value.provider == "okx"
