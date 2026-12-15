"""Provider clients and the advice check, offline.

The OpenAI client runs over ``httpx.MockTransport``; the Anthropic client over a fake SDK object
and, in the integration-marked tests (importing the ``anthropic`` SDK costs about a second), over
the real SDK with an in-process transport. One retry, then ``LLMError``; never a secret in an
error or a ``repr``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from kestrel.integrations.anthropic_client import (
    ANTHROPIC_DEFAULT_MODEL,
    FALLBACK_BETA,
    THINKING_HEADROOM,
    AnthropicClient,
    sdk_available,
)
from kestrel.integrations.base import LLMError
from kestrel.integrations.llm import MemoryUsageStore, Narrator, advice_violation, build_client
from kestrel.integrations.openai_client import (
    MAX_BACKOFF_S,
    OPENAI_DEFAULT_MODEL,
    OPENAI_URL,
    REASONING_HEADROOM,
    OpenAIClient,
)
from tests.unit.integrations._doubles import (
    daily_payload,
    events,
    fake_key,
    llm_cfg,
    make_secrets,
    sim_clock,
    warnings_in,
)

KEY = fake_key("openai")


# --------------------------------------------------------------------------- advice check


@pytest.mark.parametrize(
    ("text", "pattern"),
    [
        ("Equity rose. Buy BTC before the close.", "imperative"),
        ("- sell ETH", "imperative"),
        ("Now go long on SOL.", "imperative"),
        ("You should consider buying more.", "modal"),
        (
            "Investors may want to reduce exposure... investors may want to reduce their stake.",
            "modal",
        ),
        ("We recommend selling the position.", "recommendation"),
        ("It suggests to hold for now.", "recommendation"),
        ("Consider adding to BTC.", "consider"),
        ("It would be wise to exit.", "consider"),
        ("This is a good time to buy.", "timing"),
        ("I would sell here.", "first_person"),
        ("A strong buy rating.", "rating"),
    ],
)
def test_advice_is_caught(text: str, pattern: str) -> None:
    assert advice_violation(text) == pattern


@pytest.mark.parametrize(
    "text",
    [
        "Equity rose 1.25% on the day, led by BTC/USDT.",
        "The strategy holds a symbol when the fast average is above the slow one.",
        "Buy orders filled at the open; sell signals fired twice.",
        "Buy-and-hold returned 4% over the same period.",
        "The verdict is caution: the deflated Sharpe ratio is 0.91.",
        "Two stale_data warnings fired; the reconcile check found no drift.",
    ],
)
def test_description_passes(text: str) -> None:
    assert advice_violation(text) is None


# --------------------------------------------------------------------------- OpenAI


def openai(
    handler: Callable[[httpx.Request], httpx.Response], **kw: Any
) -> tuple[OpenAIClient, list[float]]:
    waits: list[float] = []
    client = OpenAIClient(
        KEY, http=httpx.Client(transport=httpx.MockTransport(handler)), sleep=waits.append, **kw
    )
    return client, waits


def completion(
    content: str | None = "Equity rose.", finish: str = "stop", refusal: str | None = None
) -> dict[str, Any]:
    return {
        "model": "gpt-5-mini-2026-08-01",
        "choices": [{"finish_reason": finish, "message": {"content": content, "refusal": refusal}}],
        "usage": {"prompt_tokens": 1100, "completion_tokens": 250},
    }


def test_openai_request_and_reply() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=completion())

    client, waits = openai(handler)
    resp = client.complete("system text", "user text", max_tokens=800)
    (req,) = seen
    assert str(req.url) == OPENAI_URL and req.method == "POST"
    assert req.headers["authorization"] == f"Bearer {KEY}"
    assert KEY not in str(req.url)
    body = json.loads(req.content)
    assert body == {
        "model": OPENAI_DEFAULT_MODEL,
        "max_completion_tokens": 800 + REASONING_HEADROOM,
        "messages": [
            {"role": "system", "content": "system text"},
            {"role": "user", "content": "user text"},
        ],
    }
    assert (resp.text, resp.input_tokens, resp.output_tokens) == ("Equity rose.", 1100, 250)
    assert (resp.provider, resp.model, resp.stop_reason) == (
        "openai",
        "gpt-5-mini-2026-08-01",
        "end_turn",
    )
    assert waits == []
    assert client.output_ceiling(800) == 800 + REASONING_HEADROOM


@pytest.mark.parametrize(
    ("reply", "stop", "text"),
    [
        (completion(finish="length"), "max_tokens", ""),
        (completion(finish="content_filter"), "refusal", ""),
        (completion(content=None, refusal="I can't help with that."), "refusal", ""),
        (completion(finish="tool_calls"), "other", ""),
        (completion(content=None), "end_turn", ""),
    ],
)
def test_openai_stop_reasons(reply: dict[str, Any], stop: str, text: str) -> None:
    client, _ = openai(lambda r: httpx.Response(200, json=reply))
    resp = client.complete("s", "p", max_tokens=10)
    assert (resp.stop_reason, resp.text) == (stop, text)
    assert resp.input_tokens == 1100  # billed either way


def test_openai_retries_once_honouring_retry_after() -> None:
    script = [
        httpx.Response(429, headers={"retry-after": "7"}),
        httpx.Response(200, json=completion()),
    ]
    client, waits = openai(lambda r: script.pop(0))
    assert client.complete("s", "p", max_tokens=10).text == "Equity rose."
    assert waits == [7.0]


@pytest.mark.parametrize(
    ("statuses", "headers", "kind", "status", "waits"),
    [
        ([429, 429], {"retry-after": "120"}, "rate_limited", 429, [MAX_BACKOFF_S]),
        ([500, 503], {}, "http_status", 503, [2.0]),
        ([502, 200], {"retry-after": "soon"}, None, None, [2.0]),
        ([400], {}, "http_status", 400, []),
        ([401], {}, "http_status", 401, []),
    ],
)
def test_openai_error_statuses(
    statuses: list[int],
    headers: dict[str, str],
    kind: str | None,
    status: int | None,
    waits: list[float],
) -> None:
    script = [
        httpx.Response(s, headers=headers, json=completion() if s == 200 else {"error": {}})
        for s in statuses
    ]
    client, seen_waits = openai(lambda r: script.pop(0))
    if kind is None:
        assert client.complete("s", "p", max_tokens=10).text == "Equity rose."
    else:
        with pytest.raises(LLMError) as info:
            client.complete("s", "p", max_tokens=10)
        assert (info.value.kind, info.value.status) == (kind, status)
        assert KEY not in str(info.value)
    assert seen_waits == waits


@pytest.mark.parametrize(
    ("error", "kind"),
    [(httpx.ReadTimeout("slow"), "timeout"), (httpx.ConnectError("refused"), "connection")],
)
def test_openai_transport_errors_are_not_retried(error: Exception, kind: str) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise error

    client, _ = openai(handler)
    with pytest.raises(LLMError) as info:
        client.complete("s", "p", max_tokens=10)
    assert info.value.kind == kind and len(calls) == 1


@pytest.mark.parametrize("body", [b"not json", b'{"choices": []}', b'{"nothing": 1}'])
def test_openai_unreadable_reply(body: bytes) -> None:
    client, _ = openai(lambda r: httpx.Response(200, content=body))
    with pytest.raises(LLMError) as info:
        client.complete("s", "p", max_tokens=10)
    assert info.value.kind == "bad_response"


def test_openai_repr_and_defaults_hide_the_key() -> None:
    client, _ = openai(lambda r: httpx.Response(200, json=completion()), reasoning_headroom=-5)
    assert repr(client) == f"OpenAIClient(model={OPENAI_DEFAULT_MODEL!r})" and KEY not in repr(
        client
    )
    assert client.output_ceiling(100) == 100


def test_openai_through_the_narrator() -> None:
    client, _ = openai(lambda r: httpx.Response(500, json={}))
    store = MemoryUsageStore()
    with events() as logs:
        assert (
            Narrator(client, llm_cfg(), store, clock=sim_clock()).narrate("daily", daily_payload())
            is None
        )
    (warning,) = warnings_in(logs)
    assert (warning["reason"], warning["kind"], warning["status"], warning["provider"]) == (
        "provider_error",
        "http_status",
        500,
        "openai",
    )


def test_build_client_gives_an_openai_client_for_an_openai_key() -> None:
    client = build_client(llm_cfg(provider="openai", model="gpt-x"), make_secrets("OPENAI_API_KEY"))
    assert isinstance(client, OpenAIClient) and client.model == "gpt-x"


# --------------------------------------------------------------------------- Anthropic (no SDK)


class FakeMessages:
    """Stands in for ``anthropic.Anthropic().beta.messages``: records kwargs, replays replies."""

    def __init__(self, *replies: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self.replies = list(replies)

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        r = self.replies.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r


def sdk_reply(
    text: str = "Equity rose.", stop: str = "end_turn", model: str | None = "claude-opus-5-5"
) -> Any:
    return SimpleNamespace(
        stop_reason=stop,
        model=model,
        content=[
            SimpleNamespace(type="thinking", thinking="hidden reasoning"),
            SimpleNamespace(type="text", text=text),
            SimpleNamespace(type="text", text=" More."),
        ],
        usage=SimpleNamespace(
            input_tokens=1200,
            output_tokens=340,
            cache_read_input_tokens=7,
            cache_creation_input_tokens=None,
        ),
    )


def anthropic(*replies: Any, **kw: Any) -> tuple[AnthropicClient, FakeMessages]:
    messages = FakeMessages(*replies)
    sdk = SimpleNamespace(beta=SimpleNamespace(messages=messages))
    return AnthropicClient(fake_key("anthropic"), client=sdk, **kw), messages


def test_anthropic_request_shape() -> None:
    client, _ = anthropic()
    kwargs = client.request_kwargs("system text", "user text", max_tokens=800)
    assert kwargs == {
        "model": ANTHROPIC_DEFAULT_MODEL,
        "max_tokens": 800 + THINKING_HEADROOM,
        "system": "system text",
        "messages": [{"role": "user", "content": "user text"}],
        "output_config": {"effort": "low"},
        "betas": [FALLBACK_BETA],
        "fallbacks": "default",
    }
    assert not {"thinking", "temperature", "top_p", "top_k"} & set(kwargs)
    assert fake_key("anthropic") not in json.dumps(kwargs)
    assert (
        ANTHROPIC_DEFAULT_MODEL == "claude-opus-5-5"
        and FALLBACK_BETA == "server-side-fallback-2026-07-01"
    )


def test_anthropic_options() -> None:
    client, _ = anthropic(model="claude-x", effort="high", thinking_headroom=-1, fallbacks=False)
    kwargs = client.request_kwargs("s", "p", max_tokens=100)
    assert kwargs["model"] == "claude-x" and kwargs["max_tokens"] == 100
    assert kwargs["output_config"] == {"effort": "high"}
    assert "betas" not in kwargs and "fallbacks" not in kwargs


def test_the_ai_extra_is_detected_without_importing_it() -> None:
    assert sdk_available() is True  # the lane runs with every extra installed


# --------------------------------------------------------------------------- Anthropic (the SDK)


@pytest.mark.integration  # imports the anthropic SDK (about a second)
def test_anthropic_reply_reads_text_blocks_and_usage() -> None:
    client, messages = anthropic(sdk_reply())
    resp = client.complete("s", "p", max_tokens=800)
    assert resp.text == "Equity rose. More."  # thinking is never part of the answer
    assert (resp.input_tokens, resp.output_tokens, resp.total_tokens) == (1200, 340, 1540)
    assert (resp.cache_read_input_tokens, resp.cache_creation_input_tokens) == (7, 0)
    assert (resp.provider, resp.model, resp.stop_reason) == (
        "anthropic",
        "claude-opus-5-5",
        "end_turn",
    )
    assert messages.calls[0]["max_tokens"] == 800 + THINKING_HEADROOM


@pytest.mark.integration
@pytest.mark.parametrize(
    ("stop", "want"),
    [
        ("end_turn", "end_turn"),
        ("stop_sequence", "end_turn"),
        ("max_tokens", "max_tokens"),
        ("refusal", "refusal"),
        ("pause_turn", "other"),
        (None, "other"),
    ],
)
def test_anthropic_stop_reasons(stop: str | None, want: str) -> None:
    client, _ = anthropic(sdk_reply(stop=stop))  # type: ignore[arg-type]
    resp = client.complete("s", "p", max_tokens=10)
    assert resp.stop_reason == want
    assert resp.text == ("Equity rose. More." if want == "end_turn" else "")
    assert resp.input_tokens == 1200  # a refused or cut reply was still billed


@pytest.mark.integration
def test_anthropic_served_model_and_missing_usage() -> None:
    client, _ = anthropic(
        sdk_reply(model=None), SimpleNamespace(stop_reason="end_turn", content=[])
    )
    assert client.complete("s", "p", max_tokens=10).model == ANTHROPIC_DEFAULT_MODEL
    with pytest.raises(LLMError) as info:
        client.complete("s", "p", max_tokens=10)
    assert info.value.kind == "bad_response"


@pytest.mark.integration
def test_anthropic_sdk_errors_map_most_specific_first() -> None:
    import anthropic as sdk
    import httpx2

    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    cases: list[tuple[BaseException, str, int | None]] = [
        (
            sdk.RateLimitError("rl", response=httpx2.Response(429, request=req), body=None),
            "rate_limited",
            429,
        ),
        (
            sdk.InternalServerError("st", response=httpx2.Response(500, request=req), body=None),
            "http_status",
            500,
        ),
        (sdk.APITimeoutError(request=req), "timeout", None),
        (sdk.APIConnectionError(request=req), "connection", None),
        (
            sdk.APIResponseValidationError(response=httpx2.Response(200, request=req), body=None),
            "bad_response",
            None,
        ),
    ]
    for exc, kind, status in cases:
        client, _ = anthropic(exc)
        with pytest.raises(LLMError) as info:
            client.complete("s", "p", max_tokens=10)
        assert (info.value.kind, info.value.status) == (kind, status)


@pytest.mark.integration
def test_anthropic_over_the_real_sdk_and_an_in_process_transport() -> None:
    import anthropic as sdk
    import httpx2

    key = fake_key("anthropic")
    seen: list[Any] = []

    def handler(request: Any) -> Any:
        seen.append(request)
        return httpx2.Response(
            200,
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": [
                    {"type": "thinking", "thinking": "", "signature": "sig"},
                    {"type": "text", "text": "Equity rose on the day."},
                ],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 1200, "output_tokens": 340},
            },
        )

    real = sdk.Anthropic(
        api_key=key,
        base_url="https://api.anthropic.com",
        max_retries=1,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    store = MemoryUsageStore()
    with events() as logs:
        text = Narrator(
            AnthropicClient(key, client=real), llm_cfg(), store, clock=sim_clock()
        ).narrate("daily", daily_payload())
    assert text == "Equity rose on the day." and warnings_in(logs) == []
    (req,) = seen
    body = json.loads(req.content)
    assert req.url.path == "/v1/messages"
    assert FALLBACK_BETA in req.headers.get("anthropic-beta", "")
    assert body["fallbacks"] == "default" and body["output_config"] == {"effort": "low"}
    assert key in (req.headers.get("x-api-key", "") + req.headers.get("authorization", ""))
    assert store.rows[0][3:5] == (1200, 340)


@pytest.mark.integration
def test_build_client_gives_an_anthropic_client_with_the_key_from_secrets() -> None:
    client = build_client(
        llm_cfg(), make_secrets("ANTHROPIC_API_KEY", "OPENAI_API_KEY"), effort="medium"
    )
    assert isinstance(client, AnthropicClient)
    assert client.effort == "medium" and client.model == ANTHROPIC_DEFAULT_MODEL
    assert client._client.api_key == fake_key("anthropic_api_key")
