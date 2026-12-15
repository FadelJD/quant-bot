"""Anthropic provider for the AI narrative, over the official ``anthropic`` Python SDK.

The SDK is the optional ``[ai]`` extra (``uv sync --extra ai``). It is imported lazily, inside the
client, so the core install imports this module cleanly and :func:`sdk_available` reports the
feature as absent.

Request shape (Anthropic API reference, checked 2026-12-15 against the installed SDK 2.21 source,
``anthropic/resources/beta/messages/messages.py``):

- ``client.beta.messages.create(model, max_tokens, system, messages=[one user turn],
  output_config={"effort": ...}, betas=["server-side-fallback-2026-07-01"], fallbacks="default")``.
- Claude Opus 5.5 always thinks: no ``thinking`` parameter (``disabled`` and ``budget_tokens``
  return 400), no ``temperature``/``top_p``/``top_k`` (400), no assistant prefill (400).
  Thinking tokens count against ``max_tokens``, so the call adds :data:`THINKING_HEADROOM` to the
  answer allowance; answer length is limited in the prompt.
- ``fallbacks="default"`` lets the server re-run a policy decline on its default fallback model;
  ``stop_reason == "refusal"`` then means the whole chain declined.
- The reply is read from ``response.content`` blocks with ``type == "text"`` after checking
  ``response.stop_reason``. Usage: ``usage.input_tokens``, ``output_tokens``,
  ``cache_read_input_tokens``, ``cache_creation_input_tokens``.
- Errors are the SDK's typed exceptions, caught most specific first. The SDK retries 429, 5xx and
  connection errors itself (``max_retries``), so there is no retry loop here.
"""

from __future__ import annotations

import importlib.util
from typing import Any, Literal

from kestrel.integrations.base import LLMError, LLMResponse, StopReason

PROVIDER = "anthropic"

ANTHROPIC_DEFAULT_MODEL = "claude-opus-5-5"
"""Exact model id, no date suffix. ``scripts/checks/03e.py`` checks it against the ``Model`` list
of the installed SDK. Override with ``integrations.llm.model``."""

FALLBACK_BETA = "server-side-fallback-2026-07-01"
"""Beta flag that enables ``fallbacks="default"`` (server-side refusal fallback)."""

Effort = Literal["low", "medium", "high", "xhigh", "max"]

DEFAULT_EFFORT: Effort = "low"
"""Short summaries need little reasoning; ``low`` keeps thinking (and cost) small."""

THINKING_HEADROOM = 3_200
"""Output tokens added to the answer allowance for thinking. With the default
``integrations.llm.max_output_tokens`` of 800 a call is sent with ``max_tokens=4000``."""

TIMEOUT_S = 60.0
"""Per-request timeout in seconds (plan 03e item 2)."""

MAX_RETRIES = 1
"""SDK retries after the first attempt: one retry on 429, 5xx or a connection error, with the
SDK's own backoff (plan 03e item 2), then the call gives up."""


def sdk_available() -> bool:
    """Return whether the ``anthropic`` SDK (the ``[ai]`` extra) is installed, without importing it.

    Returns:
        ``True`` when ``import anthropic`` would find the package.
    """
    try:
        return importlib.util.find_spec("anthropic") is not None
    except (ImportError, ValueError):
        return False


def _stop_reason(raw: object) -> StopReason:
    if raw in ("end_turn", "stop_sequence"):
        return "end_turn"
    if raw == "max_tokens":
        return "max_tokens"
    if raw == "refusal":
        return "refusal"
    return "other"


def _int(value: object) -> int:
    return int(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0


class AnthropicClient:
    """Claude through ``client.beta.messages.create`` of the official SDK.

    Args:
        api_key: The key from :class:`kestrel.config.Secrets`; passed to the SDK explicitly, so
            an absent key always means an absent feature.
        model: Model id; :data:`ANTHROPIC_DEFAULT_MODEL` when ``None``.
        effort: ``output_config.effort``.
        thinking_headroom: Output tokens added to each call's answer allowance for thinking.
        fallbacks: Send ``fallbacks="default"`` with the server-side fallback beta.
        timeout_s: Per-request timeout.
        max_retries: SDK retries after the first attempt.
        client: An object with ``beta.messages.create(**kwargs)`` used instead of building an
            ``anthropic.Anthropic`` (tests inject a fake; nothing is sent anywhere).
    """

    provider = PROVIDER

    def __init__(
        self,
        api_key: str,
        model: str | None = None,
        *,
        effort: Effort = DEFAULT_EFFORT,
        thinking_headroom: int = THINKING_HEADROOM,
        fallbacks: bool = True,
        timeout_s: float = TIMEOUT_S,
        max_retries: int = MAX_RETRIES,
        client: Any | None = None,
    ) -> None:
        self.model = model or ANTHROPIC_DEFAULT_MODEL
        self.effort: Effort = effort
        self.thinking_headroom = max(0, int(thinking_headroom))
        self.fallbacks = fallbacks
        if client is None:
            import anthropic  # lazy: the [ai] extra is optional

            client = anthropic.Anthropic(
                api_key=api_key, timeout=timeout_s, max_retries=max_retries
            )
        self._client: Any = client

    def output_ceiling(self, max_tokens: int) -> int:
        """Return the ``max_tokens`` the request is sent with: answer allowance plus headroom.

        Args:
            max_tokens: The answer allowance.

        Returns:
            ``max_tokens + thinking_headroom``.
        """
        return int(max_tokens) + self.thinking_headroom

    def request_kwargs(self, system: str, prompt: str, *, max_tokens: int) -> dict[str, Any]:
        """Build the keyword arguments for ``beta.messages.create`` (no secret inside).

        Args:
            system: The system prompt.
            prompt: The single user message.
            max_tokens: The answer allowance.

        Returns:
            The request, exactly as sent.
        """
        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.output_ceiling(max_tokens),
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
            "output_config": {"effort": self.effort},
        }
        if self.fallbacks:
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = "default"
        return kwargs

    def complete(self, system: str, prompt: str, *, max_tokens: int) -> LLMResponse:
        """Send one request; return the reply with its usage.

        A refusal or a truncated reply still returns (its tokens were billed); the narrator
        records the usage and degrades. Transport and API failures raise :class:`LLMError`.

        Args:
            system: The system prompt.
            prompt: The single user message.
            max_tokens: The answer allowance.

        Returns:
            The reply, its normalised stop reason and its usage.

        Raises:
            LLMError: The SDK raised after its retries, or the reply could not be read.
        """
        import anthropic  # lazy: only reached when the SDK is installed

        kwargs = self.request_kwargs(system, prompt, max_tokens=max_tokens)
        try:
            response = self._client.beta.messages.create(**kwargs)
        except anthropic.RateLimitError as exc:
            raise LLMError(PROVIDER, "rate_limited", status=exc.status_code) from exc
        except anthropic.APIStatusError as exc:
            raise LLMError(PROVIDER, "http_status", status=exc.status_code) from exc
        except anthropic.APITimeoutError as exc:
            raise LLMError(PROVIDER, "timeout") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMError(PROVIDER, "connection") from exc
        except anthropic.APIError as exc:
            raise LLMError(PROVIDER, "bad_response") from exc
        return self._read(response)

    def _read(self, response: Any) -> LLMResponse:
        usage = getattr(response, "usage", None)
        if usage is None:
            raise LLMError(PROVIDER, "bad_response")
        stop = _stop_reason(getattr(response, "stop_reason", None))
        text = ""
        if stop == "end_turn":
            parts = [
                str(getattr(block, "text", ""))
                for block in getattr(response, "content", None) or []
                if getattr(block, "type", None) == "text"
            ]
            text = "".join(parts)
        served = getattr(response, "model", None)
        return LLMResponse(
            text=text,
            input_tokens=_int(getattr(usage, "input_tokens", 0)),
            output_tokens=_int(getattr(usage, "output_tokens", 0)),
            provider=PROVIDER,
            model=served if isinstance(served, str) and served else self.model,
            stop_reason=stop,
            cache_read_input_tokens=_int(getattr(usage, "cache_read_input_tokens", 0)),
            cache_creation_input_tokens=_int(getattr(usage, "cache_creation_input_tokens", 0)),
        )
