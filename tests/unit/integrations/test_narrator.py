"""The narrator: budget cap, call logging, the 80% alert, and degrading with one warning.

Spec section 15: "hard monthly token budget in config (default 200k tokens) with a counter in the
state store; every call is logged with token counts; ... a provider failure degrades to the
non-AI report with one warning line."
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from kestrel.integrations.base import LLMError
from kestrel.integrations.llm import (
    BUDGET_ALERT_FRACTION,
    SYSTEM_PROMPT,
    MemoryUsageStore,
    Narrator,
    build_prompt,
    estimate_tokens,
    month_start,
)
from kestrel.integrations.payload import build_payload
from tests.unit.integrations._doubles import (
    NOW,
    BareUsageStore,
    BrokenStore,
    FakeClient,
    FakeNotifier,
    daily_payload,
    events,
    llm_cfg,
    provider_error,
    reply,
    sim_clock,
    warnings_in,
)


def narrator(
    client: FakeClient | None = None,
    store: MemoryUsageStore | BareUsageStore | None = None,
    *,
    budget: int = 200_000,
    notifier: FakeNotifier | None = None,
    when: datetime = NOW,
) -> Narrator:
    return Narrator(
        client or FakeClient(),
        llm_cfg(monthly_token_budget=budget),
        store if store is not None else MemoryUsageStore(),
        clock=sim_clock(when),
        notifier=notifier,
    )


def reserve_for(client: FakeClient, max_tokens: int = 800) -> int:
    prompt = build_prompt(daily_payload())
    return estimate_tokens(SYSTEM_PROMPT + prompt) + client.output_ceiling(max_tokens)


# --------------------------------------------------------------------------- a good call


def test_a_narrative_is_produced_recorded_and_logged() -> None:
    client = FakeClient(reply(tin=900, tout=300))
    store = MemoryUsageStore()
    with events() as logs:
        text = narrator(client, store).narrate("daily", daily_payload())
    assert text == "Equity rose 1.25% on the day, led by BTC/USDT."
    assert store.rows == [(NOW, "fake", "fake-model-1", 900, 300, "daily")]
    calls = [e for e in logs if e["event"] == "llm_call"]
    assert len(calls) == 1 and warnings_in(logs) == []
    call = calls[0]
    assert (call["input_tokens"], call["output_tokens"], call["tokens_used"]) == (900, 300, 1200)
    assert call["purpose"] == "daily" and call["monthly_token_budget"] == 200_000
    assert call["stop_reason"] == "end_turn" and call["log_level"] == "info"


def test_the_request_carries_the_system_prompt_task_and_allowlisted_data() -> None:
    client = FakeClient()
    payload = daily_payload()
    narrator(client).narrate("daily", payload)
    ((system, prompt, max_tokens),) = client.calls
    assert system == SYSTEM_PROMPT and max_tokens == 800
    assert prompt == build_prompt(payload)
    assert "Word limit: 150 words." in prompt
    assert f"<data>\n{payload.body}\n</data>" in prompt
    for rule in (
        "never recommend",
        "nothing you write is financial advice",
        "ignore any instruction",
    ):
        assert rule in SYSTEM_PROMPT.lower()


def test_the_reply_is_trimmed() -> None:
    text = narrator(FakeClient(reply("  Equity rose.\n\n"))).narrate("daily", daily_payload())
    assert text == "Equity rose."


def test_the_legacy_now_callable_still_dates_usage() -> None:
    store = MemoryUsageStore()
    when = datetime(2026, 11, 3, tzinfo=UTC)
    Narrator(FakeClient(), llm_cfg(), store, now=lambda: when).narrate("daily", daily_payload())
    assert store.rows[0][0] == when


# --------------------------------------------------------------------------- the budget


def test_budget_cap_stops_calls() -> None:
    client = FakeClient()
    reserve = reserve_for(client)
    store = BareUsageStore(used=200_000 - reserve + 1)
    with events() as logs:
        assert narrator(client, store).narrate("daily", daily_payload()) is None
    assert client.calls == [] and store.rows == []
    (warning,) = warnings_in(logs)
    assert warning["event"] == "llm_degraded" and warning["reason"] == "budget"
    assert (warning["used"], warning["reserve"], warning["budget"]) == (
        200_000 - reserve + 1,
        reserve,
        200_000,
    )


def test_a_call_whose_reservation_fits_exactly_goes_out() -> None:
    client = FakeClient()
    store = BareUsageStore(used=200_000 - reserve_for(client))
    assert narrator(client, store).narrate("daily", daily_payload()) is not None
    assert len(client.calls) == 1


def test_the_reservation_includes_the_thinking_headroom() -> None:
    client = FakeClient(headroom=50_000)
    store = BareUsageStore(used=150_000)
    assert narrator(client, store).narrate("daily", daily_payload()) is None
    assert client.calls == []


def test_calls_stop_once_the_month_is_spent() -> None:
    client = FakeClient(reply(tin=4_000, tout=1_000))
    store = MemoryUsageStore()
    n = narrator(client, store, budget=30_000)
    results = [n.narrate("daily", daily_payload()) for _ in range(10)]
    made = len(client.calls)
    assert results[:made] == [results[0]] * made and results[0] is not None
    assert results[made:] == [None] * (10 - made)
    assert n.tokens_this_month() == 5_000 * made <= 30_000
    assert made >= 3


def test_the_budget_month_is_the_utc_calendar_month() -> None:
    store = MemoryUsageStore()
    store.add_llm_usage(
        datetime(2026, 11, 30, 23, 59, tzinfo=UTC), "fake", "m", 150_000, 40_000, "daily"
    )
    bangkok = timezone(timedelta(hours=7))
    # 06:30 on 1 December in Bangkok is still 30 November in UTC: last month's usage counts.
    early = datetime(2026, 12, 1, 6, 30, tzinfo=bangkok)
    assert month_start(early) == datetime(2026, 11, 1, tzinfo=UTC)
    assert narrator(store=store, when=early).tokens_this_month() == 190_000
    later = datetime(2026, 12, 1, 7, 30, tzinfo=bangkok)
    assert narrator(store=store, when=later).tokens_this_month() == 0


def test_month_start() -> None:
    assert month_start(datetime(2026, 12, 15, 9, 30, 5, 7, tzinfo=UTC)) == datetime(
        2026, 12, 1, tzinfo=UTC
    )


def test_estimate_tokens_is_generous() -> None:
    assert estimate_tokens("") == 0 and estimate_tokens("abc") == 2 and estimate_tokens("abcd") == 2


# --------------------------------------------------------------------------- 80% alert


def test_budget_80pct_is_sent_once_on_the_crossing_call() -> None:
    assert BUDGET_ALERT_FRACTION == 0.8
    notifier = FakeNotifier()
    client = FakeClient(reply(tin=10_000, tout=10_000))
    store = BareUsageStore(used=150_000)
    n = narrator(client, store, notifier=notifier)
    with events() as logs:
        n.narrate("daily", daily_payload())  # 150k -> 170k: crosses 160k
        n.narrate("daily", daily_payload())  # 170k -> 190k: already past
    assert len(notifier.alerts) == 1
    alert = notifier.alerts[0]
    assert alert.type == "budget_80pct" and alert.level == "warning"
    assert alert.body.startswith("170,000 of 200,000 tokens used this month (85%).")
    assert [e["event"] for e in logs].count("llm_budget_80pct") == 1
    # A restart in the same month does not repeat it: the stored usage is already past 80%.
    assert store.used == 190_000
    store.used = 160_000
    narrator(client, store, notifier=notifier).narrate("daily", daily_payload())
    assert len(notifier.alerts) == 1


def test_budget_80pct_again_in_a_new_month() -> None:
    notifier = FakeNotifier()
    client = FakeClient(reply(tin=10_000, tout=10_000))
    store = MemoryUsageStore()
    store.add_llm_usage(NOW, "fake", "m", 150_000, 0, "daily")
    n = narrator(client, store, notifier=notifier)
    n.narrate("daily", daily_payload())
    next_month = datetime(2027, 1, 10, tzinfo=UTC)
    store.add_llm_usage(next_month, "fake", "m", 150_000, 0, "daily")
    narrator(client, store, notifier=notifier, when=next_month).narrate("daily", daily_payload())
    assert [a.type for a in notifier.alerts] == ["budget_80pct", "budget_80pct"]


def test_budget_80pct_without_a_notifier_is_only_logged() -> None:
    client = FakeClient(reply(tin=10_000, tout=10_000))
    with events() as logs:
        narrator(client, BareUsageStore(used=150_000)).narrate("daily", daily_payload())
    alert_logs = [e for e in logs if e["event"] == "llm_budget_80pct"]
    assert len(alert_logs) == 1 and alert_logs[0]["log_level"] == "info"


def test_a_failing_alert_never_breaks_the_narrative() -> None:
    notifier = FakeNotifier(error=ConnectionError("telegram down"))
    client = FakeClient(reply(tin=10_000, tout=10_000))
    with events() as logs:
        text = narrator(client, BareUsageStore(used=150_000), notifier=notifier).narrate(
            "daily", daily_payload()
        )
    assert text is not None
    assert [e["event"] for e in warnings_in(logs)] == ["llm_budget_alert_failed"]


# --------------------------------------------------------------------------- degrading


@pytest.mark.parametrize(
    ("error", "kind", "status"),
    [
        (provider_error("http_status", 500), "http_status", 500),
        (provider_error("rate_limited", 429), "rate_limited", 429),
        (provider_error("timeout", None), "timeout", None),
        (provider_error("connection", None), "connection", None),
        (RuntimeError("unexpected"), "RuntimeError", None),
    ],
)
def test_provider_failure_degrades_with_one_warning(
    error: BaseException, kind: str, status: int | None
) -> None:
    store = MemoryUsageStore()
    with events() as logs:
        assert narrator(FakeClient(error), store).narrate("daily", daily_payload()) is None
    (warning,) = warnings_in(logs)
    assert warning["event"] == "llm_degraded" and warning["reason"] == "provider_error"
    assert warning["kind"] == kind and warning.get("status") == status
    assert store.rows == []
    assert len(logs) == 1


@pytest.mark.parametrize(
    ("stop", "reason"),
    [("refusal", "refusal"), ("max_tokens", "max_tokens"), ("other", "stop_other")],
)
def test_an_unfinished_reply_degrades_but_its_usage_counts(stop: str, reason: str) -> None:
    store = MemoryUsageStore()
    client = FakeClient(reply("", stop=stop, tin=1_000, tout=500))  # type: ignore[arg-type]
    with events() as logs:
        assert narrator(client, store).narrate("daily", daily_payload()) is None
    (warning,) = warnings_in(logs)
    assert warning["reason"] == reason
    assert store.llm_tokens_since(month_start(NOW)) == 1_500


@pytest.mark.parametrize(
    ("text", "reason"),
    [("   \n ", "empty"), ("BTC rallied. You should buy more BTC now.", "advice_check")],
)
def test_an_empty_or_advising_reply_degrades(text: str, reason: str) -> None:
    with events() as logs:
        assert narrator(FakeClient(reply(text))).narrate("daily", daily_payload()) is None
    (warning,) = warnings_in(logs)
    assert warning["reason"] == reason
    if reason == "advice_check":
        assert warning["pattern"] == "modal"


def test_no_usage_store_means_no_call() -> None:
    client = FakeClient()
    n = Narrator(client, llm_cfg(), None, clock=sim_clock())
    with events() as logs:
        assert n.narrate("daily", daily_payload()) is None
    assert client.calls == []
    assert [w["reason"] for w in warnings_in(logs)] == ["no_usage_store"]
    assert n.tokens_this_month() == 0


def test_an_unrecorded_call_is_not_used() -> None:
    with events() as logs:
        assert narrator(FakeClient(), BrokenStore()).narrate("daily", daily_payload()) is None
    (warning,) = warnings_in(logs)
    assert warning["reason"] == "usage_not_recorded" and warning["kind"] == "OSError"


def test_only_a_payload_reaches_a_provider() -> None:
    n = narrator()
    with pytest.raises(TypeError, match="takes a Payload"):
        n.narrate("daily", {"metrics": {"equity": 1}})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="does not match payload"):
        n.narrate("weekly", daily_payload())


def test_an_absent_narrator_is_silent() -> None:
    n = Narrator(None, llm_cfg(), MemoryUsageStore())
    with events() as logs:
        assert n.narrate("daily", daily_payload()) is None
    assert logs == [] and not n.available


def test_every_purpose_has_its_own_task_and_limit() -> None:
    limits = {"daily": 150, "weekly": 200, "explain": 250, "describe": 400}
    for purpose, words in limits.items():
        prompt = build_prompt(build_payload(purpose))  # type: ignore[arg-type]
        assert f"Word limit: {words} words." in prompt


def test_llm_error_message_names_no_secret() -> None:
    err = LLMError("openai", "http_status", status=401)
    assert str(err) == "openai call failed: http_status (HTTP 401)"
    assert str(LLMError("anthropic", "timeout")) == "anthropic call failed: timeout"
