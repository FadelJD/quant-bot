"""Exception hierarchy for kestrel.

Every error raised by kestrel code derives from :class:`KestrelError` so callers can catch
one base. The CLI maps each subclass to an exit code (see :mod:`kestrel.cli`).
"""

from __future__ import annotations


class KestrelError(Exception):
    """Base class for all kestrel errors."""

    exit_code: int = 1


class ConfigError(KestrelError):
    """Invalid configuration, invalid strategy parameters, or a forbidden endpoint."""

    exit_code = 1


class DataError(KestrelError):
    """Missing, malformed, or gappy market data."""

    exit_code = 2


class AdapterError(KestrelError):
    """A broker or exchange adapter failed, refused, or is unreachable."""

    exit_code = 3


class RiskBreach(KestrelError):  # noqa: N818 - name fixed by spec section 5
    """A hard risk limit was breached and the book was halted."""

    exit_code = 4


class NaiveDatetimeWarning(UserWarning):
    """Raised as an error in tests when a naive datetime reaches a boundary that requires UTC."""


class RegionBlockedError(AdapterError):
    """A provider refused the request because of the caller's location (HTTP 451 and friends).

    A subclass of :class:`AdapterError`, so the CLI exit code is 3. The message names the provider
    and points at ``docs/thailand.md``.
    """

    def __init__(self, provider: str, detail: str = "") -> None:
        """Create the error.

        Args:
            provider: Provider name, e.g. ``binance`` or ``alpaca``.
            detail: The provider's own message, kept for the log.
        """
        self.provider = provider
        self.detail = detail
        message = f"provider {provider} blocked from this region; see docs/thailand.md"
        super().__init__(f"{message} ({detail})" if detail else message)


REGION_BLOCK_MARKERS: tuple[str, ...] = (
    "restricted location",
    "unavailable in your region",
    "not available in your region",
    "not available in your country",
    "unavailable in your country",
    "your country is restricted",
    "region is not supported",
    "jurisdiction",
)
"""Lower-case message fragments that mark a location block when the status is 403 or unknown."""


def _safe_attr(obj: object, name: str) -> object:
    """``getattr`` that returns None when the attribute itself raises."""
    try:
        return getattr(obj, name, None)
    except Exception:  # noqa: BLE001 - any failure in a lazy SDK property means "unknown"
        return None


def _safe_text(exc: BaseException) -> str:
    """``str(exc)`` that never raises."""
    try:
        return str(exc)
    except Exception:  # noqa: BLE001 - a broken __str__ must not hide the original error
        return type(exc).__name__


def _http_status(exc: BaseException) -> int | None:
    """Best-effort HTTP status from an SDK exception (httpx, requests, alpaca-py, ccxt)."""
    # Every read is guarded: some SDK errors compute these attributes lazily and raise (alpaca-py's
    # ``APIError.code`` parses the body as JSON and fails on an HTML 403 page from a region block).
    candidates: list[object] = [
        _safe_attr(exc, "status_code"),
        _safe_attr(exc, "status"),
        _safe_attr(exc, "http_status"),
        _safe_attr(exc, "code"),
    ]
    response = _safe_attr(exc, "response")
    if response is not None:
        candidates.append(_safe_attr(response, "status_code"))
        candidates.append(_safe_attr(response, "status"))
    for value in candidates:
        if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
            return value
        if isinstance(value, str) and value.isdigit() and 100 <= int(value) <= 599:
            return int(value)
    return None


def is_region_block(exc: BaseException) -> bool:
    """Whether ``exc`` looks like a location block rather than an ordinary failure.

    Rules: HTTP 451 is always a block; HTTP 403 is a block only with a location message; with no
    status, a location message or a literal ``451`` status in the text is a block.

    Args:
        exc: Any exception raised by a provider SDK or HTTP client.

    Returns:
        ``True`` for a region block.
    """
    status = _http_status(exc)
    text = _safe_text(exc).lower()
    has_marker = any(marker in text for marker in REGION_BLOCK_MARKERS)
    if status == 451:
        return True
    if status is not None:
        return status == 403 and has_marker
    return has_marker or " 451 " in f" {text} " or "status 451" in text


def raise_if_region_blocked(exc: BaseException, provider: str) -> None:
    """Raise :class:`RegionBlockedError` from ``exc`` when it is a region block; else return.

    Shared by the data sources (02a) and the execution adapters (02e) so both translate a
    location block the same way. Call it first in an ``except`` block, then translate the
    exception as usual if it returns.

    Args:
        exc: The exception caught from a provider SDK or HTTP client.
        provider: Provider name for the message, e.g. ``binance``.

    Raises:
        RegionBlockedError: If :func:`is_region_block` says so, chained from ``exc``.
    """
    if is_region_block(exc):
        raise RegionBlockedError(provider, _safe_text(exc)) from exc
