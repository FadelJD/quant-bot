"""OpenAI provider for the AI narrative: Chat Completions over ``httpx`` (core dependency).

Second provider behind the same :class:`~kestrel.integrations.base.LLMClient` protocol (spec
section 15). Kept apart from the Anthropic client on purpose: the two providers never share a
file.

Request shape (``POST https://api.openai.com/v1/chat/completions``; recorded from the skeleton and
general knowledge on 2026-12-15, **not** verified: the provider's docs host is blocked from the
build environment, so this is an owner check in ``docs/handoff/03e.md``):

- headers ``Authorization: Bearer <key>``; body ``model``, ``messages`` (one system and one user
  message) and ``max_completion_tokens`` (the current name; reasoning models reject the older
  ``max_tokens``). No sampling parameters are sent.
- reply ``choices[0].message.content``, ``choices[0].finish_reason`` (``stop``, ``length``,
  ``content_filter``), ``choices[0].message.refusal``; usage ``prompt_tokens`` and
  ``completion_tokens``.

Timeout 60 s; one retry on 429 or 5xx with backoff (``Retry-After`` when given, capped), then the
call gives up.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from kestrel.integrations.base import LLMError, LLMResponse, StopReason

if TYPE_CHECKING:
    import httpx

PROVIDER = "openai"

OPENAI_URL = "https://api.openai.com/v1/chat/completions"

OPENAI_DEFAULT_MODEL = "gpt-5-mini"
"""Unverified default (owner check): override with ``integrations.llm.model``."""

REASONING_HEADROOM = 3_200
"""Output tokens added to the answer allowance for reasoning models' hidden reasoning."""

TIMEOUT_S = 60.0
BACKOFF_S = 2.0
"""Wait before the single retry when the response gives no usable ``Retry-After``."""
MAX_BACKOFF_S = 30.0


def _stop_reason(finish: object, refusal: object) -> StopReason:
    if refusal:
        return "refusal"
    if finish == "stop":
        return "end_turn"
    if finish == "length":
        return "max_tokens"
    if finish == "content_filter":
        return "refusal"
    return "other"


def _int(value: object) -> int:
    return int(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0


def _retry_after(response: httpx.Response) -> float:
    raw = response.headers.get("retry-after")
    try:
        wait = float(raw) if raw is not None else BACKOFF_S
    except ValueError:
        wait = BACKOFF_S
    return min(max(wait, 0.0), MAX_BACKOFF_S)


class OpenAIClient:
    """Chat Completions over httpx.

    Args:
        api_key: The key from :class:`kestrel.config.Secrets`.
        model: Model id; :data:`OPENAI_DEFAULT_MODEL` when ``None``.
        http: An ``httpx.Client`` (tests pass one over ``httpx.MockTransport``).
        timeout_s: Per-request timeout.
        reasoning_headroom: Output tokens added to each call's answer allowance.
        sleep: Called with the backoff before the single retry (tests pass a no-op).
    """

    provider = PROVIDER

    def __init__(
        self,
        api_key: str,
        model: str | None = None,
        *,
        http: httpx.Client | None = None,
        timeout_s: float = TIMEOUT_S,
        reasoning_headroom: int = REASONING_HEADROOM,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._key = api_key
        self.model = model or OPENAI_DEFAULT_MODEL
        self.timeout_s = timeout_s
        self.reasoning_headroom = max(0, int(reasoning_headroom))
        if http is None:
            import httpx  # lazy: keeps `import kestrel.integrations` light

            http = httpx.Client(timeout=timeout_s)
        self._http = http
        self._sleep = sleep

    def __repr__(self) -> str:
        return f"OpenAIClient(model={self.model!r})"

    def output_ceiling(self, max_tokens: int) -> int:
        """Return the ``max_completion_tokens`` the request is sent with.

        Args:
            max_tokens: The answer allowance.

        Returns:
            ``max_tokens + reasoning_headroom``.
        """
        return int(max_tokens) + self.reasoning_headroom

    def request_body(self, system: str, prompt: str, *, max_tokens: int) -> dict[str, Any]:
        """Build the JSON body (no secret inside).

        Args:
            system: The system prompt.
            prompt: The single user message.
            max_tokens: The answer allowance.

        Returns:
            The body, exactly as sent.
        """
        return {
            "model": self.model,
            "max_completion_tokens": self.output_ceiling(max_tokens),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
        }

    def complete(self, system: str, prompt: str, *, max_tokens: int) -> LLMResponse:
        """Send one request (one retry on 429 or 5xx); return the reply with its usage.

        Args:
            system: The system prompt.
            prompt: The single user message.
            max_tokens: The answer allowance.

        Returns:
            The reply, its normalised stop reason and its usage.

        Raises:
            LLMError: Timeout, connection failure, an error status after the retry, or an
                unreadable body.
        """
        import httpx

        body = self.request_body(system, prompt, max_tokens=max_tokens)
        headers = {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"}
        response: httpx.Response | None = None
        for attempt in range(2):
            try:
                response = self._http.post(
                    OPENAI_URL, headers=headers, json=body, timeout=self.timeout_s
                )
            except httpx.TimeoutException as exc:
                raise LLMError(PROVIDER, "timeout") from exc
            except httpx.HTTPError as exc:
                raise LLMError(PROVIDER, "connection") from exc
            retryable = response.status_code == 429 or response.status_code >= 500
            if retryable and attempt == 0:
                self._sleep(_retry_after(response))
                continue
            break
        assert response is not None  # the loop runs at least once
        if response.status_code == 429:
            raise LLMError(PROVIDER, "rate_limited", status=429)
        if response.status_code >= 400:
            raise LLMError(PROVIDER, "http_status", status=response.status_code)
        try:
            return self._read(response.json())
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMError(PROVIDER, "bad_response") from exc

    def _read(self, data: Any) -> LLMResponse:
        choice = data["choices"][0]
        message = choice.get("message") or {}
        stop = _stop_reason(choice.get("finish_reason"), message.get("refusal"))
        content = message.get("content")
        usage = data.get("usage") or {}
        served = data.get("model")
        return LLMResponse(
            text=content if stop == "end_turn" and isinstance(content, str) else "",
            input_tokens=_int(usage.get("prompt_tokens", 0)),
            output_tokens=_int(usage.get("completion_tokens", 0)),
            provider=PROVIDER,
            model=served if isinstance(served, str) and served else self.model,
            stop_reason=stop,
        )
