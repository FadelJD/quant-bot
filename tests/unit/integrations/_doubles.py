"""Offline doubles for the integrations lane: a provider client, secrets, a notifier, a clock.

No provider is ever called: the fake client replays canned replies, and the HTTP clients in the
provider tests run over ``httpx.MockTransport``. Keys are placeholders assembled at run time.
"""

from __future__ import annotations

from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from structlog.testing import capture_logs

from kestrel.clock import SimClock
from kestrel.config import LLMConfig, Secrets
from kestrel.integrations.base import LLMError, LLMResponse, StopReason
from kestrel.integrations.payload import Payload, build_payload
from kestrel.notify.base import Alert

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)

KEY_NAMES = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "KESTREL_NEWS_API_KEY")


def fake_key(tag: str) -> str:
    """A key-shaped placeholder built at run time (never a real credential)."""
    return "-".join(["lane05f", tag, "placeholder"])


def make_secrets(*present: str) -> Secrets:
    """Secrets with only the named variables set; the environment and ``.env`` are ignored."""
    values: dict[str, Any] = {n: (fake_key(n.lower()) if n in present else None) for n in KEY_NAMES}
    return Secrets(_env_file=None, **values)


def llm_cfg(**kw: Any) -> LLMConfig:
    return LLMConfig(**{"enabled": True, **kw})


def sim_clock(when: datetime = NOW) -> SimClock:
    return SimClock(when)


def reply(
    text: str = "Equity rose 1.25% on the day, led by BTC/USDT.",
    *,
    stop: StopReason = "end_turn",
    tin: int = 900,
    tout: int = 300,
    model: str = "fake-model-1",
) -> LLMResponse:
    return LLMResponse(text, tin, tout, "fake", model, stop)


class FakeClient:
    """An ``LLMClient`` that replays replies (or raises) and records every call."""

    provider = "fake"

    def __init__(self, *replies: LLMResponse | BaseException, headroom: int = 0) -> None:
        self.model = "fake-model-1"
        self.replies: list[LLMResponse | BaseException] = list(replies) or [reply()]
        self.calls: list[tuple[str, str, int]] = []
        self.headroom = headroom

    def output_ceiling(self, max_tokens: int) -> int:
        return max_tokens + self.headroom

    def complete(self, system: str, prompt: str, *, max_tokens: int) -> LLMResponse:
        self.calls.append((system, prompt, max_tokens))
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(r, BaseException):
            raise r
        return r


class FakeNotifier:
    name = "fake"

    def __init__(self, *, error: BaseException | None = None) -> None:
        self.alerts: list[Alert] = []
        self.error = error

    def send(self, alert: Alert) -> bool:
        if self.error is not None:
            raise self.error
        self.alerts.append(alert)
        return True


class BareUsageStore:
    """A ``UsageStore`` without the optional per-model breakdown."""

    def __init__(self, used: int = 0) -> None:
        self.used = used
        self.rows: list[tuple[Any, ...]] = []

    def add_llm_usage(
        self,
        ts: datetime,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        purpose: str,
    ) -> None:
        self.rows.append((ts, provider, model, input_tokens, output_tokens, purpose))
        self.used += input_tokens + output_tokens

    def llm_tokens_since(self, since: datetime) -> int:
        return self.used


class BrokenStore(BareUsageStore):
    def add_llm_usage(self, *args: Any, **kwargs: Any) -> None:
        raise OSError("database is locked")


def daily_payload() -> Payload:
    return build_payload(
        "daily",
        strategy="sma_cross",
        market="crypto",
        metrics={"equity": 101_250.0, "daily_return": 0.0125, "drawdown": -0.031},
        positions=[{"symbol": "BTC/USDT", "weight": 0.25, "pnl": 812.5}],
        warnings={"stale_data": 1},
    )


def provider_error(kind: str = "http_status", status: int | None = 500) -> LLMError:
    return LLMError("fake", kind, status=status)  # type: ignore[arg-type]


@contextmanager
def events() -> Iterator[list[MutableMapping[str, Any]]]:
    """Every structlog event emitted inside the block."""
    with capture_logs() as logs:
        yield logs


def warnings_in(logs: list[MutableMapping[str, Any]]) -> list[MutableMapping[str, Any]]:
    return [e for e in logs if e["log_level"] in ("warning", "error", "critical")]
