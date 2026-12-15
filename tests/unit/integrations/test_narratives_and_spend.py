"""The three uses of the AI narrative, the non-AI fallback, and the monthly spend estimate.

``kestrel explain`` reads a run folder (its id checked against path traversal);
``strategies describe`` sends a strategy's own code and docstrings; ``kestrel doctor`` prints the
spend estimate, labelled as an estimate from the owner's price table (kestrel ships no prices).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from kestrel.config import ModelPrice
from kestrel.errors import ConfigError
from kestrel.integrations.llm import MemoryUsageStore, Narrator, estimate_monthly_spend
from kestrel.integrations.narratives import (
    describe_strategy,
    explain_run,
    narrate_report,
    plain_summary,
    run_dir,
    run_payload,
    strategy_payload,
)
from kestrel.integrations.payload import build_payload
from tests.unit.integrations._doubles import (
    NOW,
    BareUsageStore,
    FakeClient,
    fake_key,
    llm_cfg,
    sim_clock,
)


def narrator(client: FakeClient | None = None) -> Narrator:
    return Narrator(client or FakeClient(), llm_cfg(), MemoryUsageStore(), clock=sim_clock())


def write_run(
    reports: Path, run_id: str = "sma_cross-20261215-abc", *, embedded: bool = False
) -> Path:
    folder = reports / run_id
    folder.mkdir(parents=True)
    validation = {
        "verdict": "caution",
        "reasons": ["deflated Sharpe below 0.95"],
        "checks": {"dsr": 0.91, "n_trials": 12},
    }
    metrics: dict[str, Any] = {
        "strategy": "sma_cross",
        "config": {"market": "crypto", "timeframe": "1d", "api_key": fake_key("config")},
        "params": {"fast": 10, "slow": 50},
        "metrics": {"sharpe": 1.1, "max_drawdown": -0.2, "n_trades": 40},
    }
    if embedded:
        metrics["validation"] = validation
    else:
        (folder / "validation.json").write_text(json.dumps(validation), encoding="utf-8")
    (folder / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")
    return folder


# --------------------------------------------------------------------------- the three uses


@pytest.mark.parametrize("period", ["daily", "weekly"])
def test_narrate_report_sends_the_allowlisted_figures(period: str) -> None:
    client = FakeClient()
    text = narrate_report(
        narrator(client),
        period,  # type: ignore[arg-type]
        metrics={"equity": 101_250.0, "daily_return": 0.0125, "order_ids": ["o-1"]},
        positions=[{"symbol": "BTC/USDT", "weight": 0.25, "pnl": 812.5, "qty": 3}],
        warnings={"stale_data": 1},
        strategy="sma_cross",
        market="crypto",
        timeframe="1d",
        period_start="2026-12-14",
        period_end="2026-12-15",
        verdict="pass",
        reasons=["all checks passed"],
    )
    assert text == "Equity rose 1.25% on the day, led by BTC/USDT."
    prompt = client.calls[0][1]
    assert '"equity":101250.0' in prompt and "o-1" not in prompt and '"qty"' not in prompt


@pytest.mark.parametrize("embedded", [False, True])
def test_explain_run_reads_metrics_and_validation(tmp_path: Path, embedded: bool) -> None:
    write_run(tmp_path, embedded=embedded)
    client = FakeClient()
    assert explain_run(narrator(client), tmp_path, "sma_cross-20261215-abc") is not None
    prompt = client.calls[0][1]
    for fragment in ('"verdict":"caution"', '"dsr":0.91', '"fast":10', '"strategy":"sma_cross"'):
        assert fragment in prompt
    assert fake_key("config") not in prompt  # the config's key field is not on the allowlist


@pytest.mark.parametrize("run_id", ["../etc", "a/b", "..", ".hidden", "", "x" * 201, "a\\b"])
def test_explain_run_refuses_a_run_id_that_is_not_a_plain_name(tmp_path: Path, run_id: str) -> None:
    with pytest.raises(ConfigError, match="invalid run id"):
        explain_run(narrator(), tmp_path, run_id)


def test_explain_run_needs_a_readable_metrics_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"no metrics\.json"):
        explain_run(narrator(), tmp_path, "missing")
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "metrics.json").write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(ConfigError, match="is not a JSON object"):
        run_payload(bad)
    (bad / "metrics.json").write_text("{nope", encoding="utf-8")
    with pytest.raises(ConfigError, match="cannot read"):
        run_payload(bad)


def test_run_payload_without_validation(tmp_path: Path) -> None:
    folder = tmp_path / "r1"
    folder.mkdir()
    (folder / "metrics.json").write_text(json.dumps({"metrics": {"sharpe": 2.0}}), encoding="utf-8")
    p = run_payload(folder)
    assert p.data == {"purpose": "explain", "metrics": {"sharpe": 2.0}}
    assert run_dir(tmp_path, "r1") == folder


def test_describe_strategy_sends_its_code_and_schema() -> None:
    client = FakeClient()
    assert describe_strategy(narrator(client), "sma_cross") is not None
    doc = strategy_payload("sma_cross").data["strategy_doc"]
    assert doc["name"] == "sma_cross" and "class" in doc["source"]
    assert doc["params"] and all(isinstance(v, dict) for v in doc["params"].values())
    assert "Word limit: 400 words." in client.calls[0][1]
    with pytest.raises(ConfigError, match="unknown strategy 'nope'; known:"):
        describe_strategy(narrator(), "nope")


def test_plain_summary_states_the_figures_as_given(tmp_path: Path) -> None:
    write_run(tmp_path)
    text = plain_summary(run_payload(tmp_path / "sma_cross-20261215-abc"))
    assert text.split("\n") == [
        "market: crypto strategy: sma_cross timeframe: 1d",
        "max_drawdown -0.2; n_trades 40; sharpe 1.1",
        "validation verdict: caution",
        "- deflated Sharpe below 0.95",
    ]
    daily = build_payload(
        "daily",
        positions=[{"symbol": "BTC/USDT", "weight": 0.25}],
        warnings={"stale_data": 2, "halt": 1},
    )
    assert plain_summary(daily).split("\n") == [
        "BTC/USDT: weight 0.25, pnl n/a",
        "warnings: halt x1, stale_data x2",
    ]
    doc = build_payload("describe", strategy_doc={"name": "s", "description": "does things"})
    assert plain_summary(doc) == "s: does things"
    assert plain_summary(build_payload("explain")) == ""


# --------------------------------------------------------------------------- spend estimate

PRICES = {
    "fake-model-1": ModelPrice(usd_per_million_input=5.0, usd_per_million_output=25.0),
    "claude-opus-5-5": ModelPrice(usd_per_million_input=10.0, usd_per_million_output=50.0),
}


def test_no_usage_means_no_spend() -> None:
    est = estimate_monthly_spend(llm_cfg(), MemoryUsageStore(), now=NOW)
    assert (est.tokens, est.usd, est.projected_usd, est.basis) == (0, 0.0, 0.0, "no_usage")
    assert estimate_monthly_spend(llm_cfg(), None, now=NOW).basis == "no_usage"


def test_spend_by_model_with_a_projection() -> None:
    store = MemoryUsageStore()
    store.add_llm_usage(NOW, "fake", "fake-model-1", 1_000_000, 100_000, "daily")
    store.add_llm_usage(
        datetime(2026, 11, 30, tzinfo=UTC), "fake", "fake-model-1", 9_999_999, 0, "daily"
    )
    when = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)  # exactly half of December
    est = estimate_monthly_spend(llm_cfg(price_table=PRICES), store, now=when)
    assert est.basis == "by_model" and est.tokens == 1_100_000
    assert est.usd == 7.5  # 1M x $5 + 0.1M x $25
    assert est.projected_usd == 15.0
    assert est.line() == (
        "about $7.50 so far this month, about $15.00 by month end (1,100,000 tokens; "
        "estimate from integrations.llm.price_table (owner-edited); not a bill)"
    )


def test_spend_without_a_price_says_so() -> None:
    store = MemoryUsageStore()
    store.add_llm_usage(NOW, "fake", "unpriced-model", 10, 10, "daily")
    est = estimate_monthly_spend(llm_cfg(price_table=PRICES), store, now=NOW)
    assert est.basis == "no_price" and est.usd is None
    assert est.line() == (
        "20 tokens this month; no estimate (no price for unpriced-model in "
        "integrations.llm.price_table)"
    )


def test_spend_upper_bound_when_the_store_has_no_breakdown() -> None:
    est = estimate_monthly_spend(
        llm_cfg(price_table=PRICES), BareUsageStore(used=1_000_000), now=NOW
    )
    assert est.basis == "upper_bound" and est.usd == 50.0  # every token at the dearer price
    none = estimate_monthly_spend(llm_cfg(provider="openai"), BareUsageStore(used=5), now=NOW)
    assert none.basis == "no_price" and "gpt-5-mini" in none.note


def test_spend_on_the_first_instant_of_the_month() -> None:
    start = datetime(2026, 12, 1, tzinfo=UTC)
    store = MemoryUsageStore()
    store.add_llm_usage(start, "fake", "fake-model-1", 1_000_000, 0, "daily")
    est = estimate_monthly_spend(llm_cfg(price_table=PRICES), store, now=start)
    assert est.usd == est.projected_usd == 5.0
    assert "by month end" in est.line()
