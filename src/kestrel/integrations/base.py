"""Types every language-model provider shares: the client protocol, its response and its error.

Each provider lives in its own module (:mod:`kestrel.integrations.anthropic_client`,
:mod:`kestrel.integrations.openai_client`) and implements :class:`LLMClient`. Nothing here imports a
provider SDK, so the core install (without the ``[ai]`` extra) imports this module cleanly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

Purpose = Literal["daily", "weekly", "explain", "describe"]
"""What a model call is for. Logged with every call and stored with its token use."""

PURPOSES: tuple[Purpose, ...] = ("daily", "weekly", "explain", "describe")

StopReason = Literal["end_turn", "max_tokens", "refusal", "other"]
"""Why the model stopped, normalised across providers. Only ``end_turn`` yields a narrative."""

ErrorKind = Literal["rate_limited", "http_status", "connection", "timeout", "bad_response"]
"""Why a provider call failed before a usable response came back."""


@dataclass(frozen=True)
class LLMResponse:
    """The model's text plus token accounting.

    Attributes:
        text: Concatenated text blocks of the reply (thinking blocks are never included).
        input_tokens: Billed input tokens.
        output_tokens: Billed output tokens, thinking included.
        provider: ``"anthropic"`` or ``"openai"``.
        model: The model that served the reply (a server-side fallback may differ from the one
            requested).
        stop_reason: Normalised stop reason; anything but ``end_turn`` degrades to the plain
            report.
        cache_read_input_tokens: Input tokens read from the provider's prompt cache (logged only).
        cache_creation_input_tokens: Input tokens written to the prompt cache (logged only).
    """

    text: str
    input_tokens: int
    output_tokens: int
    provider: str
    model: str
    stop_reason: StopReason = "end_turn"
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        """Input plus output tokens: what the monthly budget counts."""
        return self.input_tokens + self.output_tokens


class LLMError(Exception):
    """A provider call failed (after the provider's own retries). Never carries a secret.

    Attributes:
        provider: ``"anthropic"`` or ``"openai"``.
        kind: Short failure class for the log line.
        status: HTTP status when there was one.
    """

    def __init__(self, provider: str, kind: ErrorKind, *, status: int | None = None) -> None:
        self.provider = provider
        self.kind = kind
        self.status = status
        detail = f" (HTTP {status})" if status is not None else ""
        super().__init__(f"{provider} call failed: {kind}{detail}")


class LLMClient(Protocol):
    """A provider client: one prompt in, one :class:`LLMResponse` out.

    Implementations raise :class:`LLMError` on failure and return a response (with its usage) for
    every reply the provider billed, including refusals and truncated replies.
    """

    provider: str
    model: str

    def complete(self, system: str, prompt: str, *, max_tokens: int) -> LLMResponse:
        """Send one system prompt and one user message; return the reply and its usage.

        Args:
            system: The system prompt.
            prompt: The user message (task plus allowlisted data).
            max_tokens: Output tokens allowed for the visible answer.

        Returns:
            The reply, its normalised stop reason and its usage.
        """
        ...

    def output_ceiling(self, max_tokens: int) -> int:
        """Most output tokens one call with ``max_tokens`` can bill (thinking headroom included).

        Args:
            max_tokens: The answer allowance passed to :meth:`complete`.

        Returns:
            The provider-side output cap the call is sent with.
        """
        ...
