"""The payload allowlist: the one path from run data to a language model (spec section 15).

"The model never sees keys, account identifiers, or the raw trade log beyond aggregates." A field
is copied only when its name is listed and its value has the expected shape; everything else is
dropped and named (never its value) in ``Payload.dropped``.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from kestrel.integrations.payload import (
    MAX_POSITIONS,
    MAX_REASON_CHARS,
    MAX_REASONS,
    MAX_WARNING_KINDS,
    METRIC_FIELDS,
    TOP_LEVEL_KEYS,
    Payload,
    build_payload,
)
from tests.unit.integrations._doubles import fake_key

SECRET = fake_key("leak")


def test_only_build_payload_makes_a_payload() -> None:
    with pytest.raises(TypeError, match="built only by"):
        Payload("daily", "{}")
    with pytest.raises(ValueError, match="unknown purpose 'trade'"):
        build_payload("trade")  # type: ignore[arg-type]


def test_the_body_is_canonical_json() -> None:
    p = build_payload("daily", metrics={"sharpe": 1.5, "cagr": 0.1})
    assert p.body == '{"metrics":{"cagr":0.1,"sharpe":1.5},"purpose":"daily"}'
    assert p.data == {"purpose": "daily", "metrics": {"cagr": 0.1, "sharpe": 1.5}}
    assert p.data is not p.data  # a fresh copy each time
    assert set(build_payload("explain").data) == {"purpose"}


def test_metrics_are_allowlisted_and_numeric() -> None:
    p = build_payload(
        "explain",
        metrics={
            "sharpe": 1.23456789,
            "n_trades": 12,
            "max_drawdown": Decimal("-0.25"),
            "exposure": True,
            "cagr": float("nan"),
            "calmar": None,
            "start": "2024-01-01",
            "end": date(2025, 12, 31),
            "account_id": "PA123",
            "sharpe_note": "great",
            "final_equity": "lots",
        },
    )
    assert p.data["metrics"] == {
        "sharpe": 1.234568,
        "n_trades": 12,
        "max_drawdown": -0.25,
        "exposure": True,
        "cagr": None,
        "calmar": None,
        "start": "2024-01-01",
        "end": "2025-12-31",
    }
    assert sorted(p.dropped) == [
        "metrics.account_id",
        "metrics.final_equity",
        "metrics.sharpe_note",
    ]
    assert "lots" not in json.dumps(p.dropped)


def test_secret_named_fields_are_dropped_without_their_values() -> None:
    p = build_payload(
        "daily",
        metrics={"api_key": SECRET, "equity": 1.0},
        params={"secret": SECRET, "token_limit": 5, "fast": 10},
        positions=[{"symbol": "BTC/USDT", "weight": 0.5, "password": SECRET}],
    )
    assert SECRET not in p.body and SECRET not in " ".join(p.dropped)
    assert "metrics.<invalid key>" in p.dropped
    assert p.data["params"] == {"fast": 10}


def test_ids_configs_and_trade_logs_never_pass() -> None:
    p = build_payload(
        "daily",
        params={"fast": 10, "slow": 50, "mode": "trend", "config": {"risk": 1}, "path": "/home/x"},
        positions=[
            {"symbol": "BTC/USDT", "weight": 0.25, "pnl": 812.5, "qty": 1.5, "order_id": "o-1"},
            {"symbol": "ETH/USDT", "weight": 0.1, "pnl": -5, "client_order_id": "kst-x"},
        ],
        metrics={"trades": [{"ts": "2026-12-15", "qty": 1}], "run_id": "r1"},
    )
    assert p.data["params"] == {"fast": 10, "slow": 50, "mode": "trend"}
    assert p.data["positions"] == [
        {"symbol": "BTC/USDT", "weight": 0.25, "pnl": 812.5},
        {"symbol": "ETH/USDT", "weight": 0.1, "pnl": -5},
    ]
    for path in (
        "params.config",
        "params.path",
        "positions[0].qty",
        "positions[0].order_id",
        "positions[1].client_order_id",
        "metrics.trades",
        "metrics.run_id",
    ):
        assert path in p.dropped
    assert "kst-x" not in p.body and "o-1" not in p.body


def test_positions_need_a_plain_symbol_and_numbers() -> None:
    p = build_payload(
        "daily",
        positions=[
            {"symbol": "BTC/USDT", "weight": True, "pnl": "big"},
            {"symbol": "bad symbol!", "weight": 0.1},
            "not a mapping",  # type: ignore[list-item]
            {"weight": 0.2},
        ],
    )
    assert p.data["positions"] == [{"symbol": "BTC/USDT"}]
    assert {
        "positions[0].weight",
        "positions[0].pnl",
        "positions[1]",
        "positions[2]",
        "positions[3]",
    } <= set(p.dropped)
    many = build_payload("daily", positions=[{"symbol": f"S{i}"} for i in range(MAX_POSITIONS + 5)])
    assert len(many.data["positions"]) == MAX_POSITIONS
    assert f"positions[{MAX_POSITIONS}]" in many.dropped


def test_warnings_are_counts_of_known_kinds() -> None:
    raw: dict[Any, Any] = {
        "stale_data": 2,
        "reconcile_drift": 0,
        "Bad Kind": 1,
        "halt": -1,
        "x": True,
    }
    raw.update({f"kind_{i}": 1 for i in range(MAX_WARNING_KINDS + 3)})
    p = build_payload("daily", warnings=raw)
    w = p.data["warnings"]
    assert w["stale_data"] == 2 and w["reconcile_drift"] == 0
    assert len(w) == MAX_WARNING_KINDS
    assert "warnings.<invalid key>" in p.dropped and "warnings.halt" in p.dropped


def test_validation_verdict_reasons_and_checks() -> None:
    long_reason = "r" * (MAX_REASON_CHARS + 50)
    p = build_payload(
        "explain",
        verdict="caution",
        reasons=["ok\x00 reason\nwith  spaces", long_reason, 42, *["x"] * MAX_REASONS],
        checks={
            "dsr": 0.97,
            "n_trials": 12,
            "lookahead_passed": True,
            "trials_source": "sweep",
            "cost_stress_flag": "nope",
            "secret_check": 1,
        },
    )
    v = p.data["validation"]
    assert v["verdict"] == "caution"
    assert v["reasons"][0] == "ok reason with spaces"
    assert len(v["reasons"][1]) == MAX_REASON_CHARS and v["reasons"][1].endswith("...")
    assert len(v["reasons"]) == MAX_REASONS
    assert v["checks"] == {
        "dsr": 0.97,
        "n_trials": 12,
        "lookahead_passed": True,
        "trials_source": "sweep",
    }
    assert "validation.reasons[2]" in p.dropped
    assert "validation.checks.cost_stress_flag" in p.dropped
    bad = build_payload("explain", verdict="buy", reasons=[], checks={})
    assert "validation" not in bad.data and bad.dropped == ("validation.verdict",)


def test_reasons_are_redacted() -> None:
    p = build_payload("explain", verdict="fail", reasons=[f"api_key={SECRET} in the config"])
    assert SECRET not in p.body


def test_context_fields() -> None:
    p = build_payload(
        "weekly",
        strategy="sma_cross",
        market="crypto",
        timeframe="1d",
        period_start=datetime(2026, 12, 8, tzinfo=UTC),
        period_end="2026-12-14",
    )
    assert p.data["context"] == {
        "strategy": "sma_cross",
        "market": "crypto",
        "timeframe": "1d",
        "period_start": "2026-12-08T00:00:00+00:00",
        "period_end": "2026-12-14",
    }
    bad = build_payload(
        "weekly", strategy="rm -rf /", market="forex", timeframe="2d", period_start="last week"
    )
    assert "context" not in bad.data
    assert sorted(bad.dropped) == [
        "context.market",
        "context.period_start",
        "context.strategy",
        "context.timeframe",
    ]


def test_params_keep_numbers_and_short_identifiers_only() -> None:
    params: dict[str, Any] = {
        "fast": 10,
        "ratio": 0.5,
        "mode": "trend",
        "label": "x" * 30,
        "flag": None,
    }
    params.update({f"p{i}": i for i in range(40)})
    p = build_payload("explain", params=params)
    kept = p.data["params"]
    assert kept["fast"] == 10 and kept["ratio"] == 0.5 and kept["mode"] == "trend"
    assert "label" not in kept and "flag" not in kept
    assert len(kept) == 30
    assert "params.label" in p.dropped


def test_strategy_doc_for_describe() -> None:
    p = build_payload(
        "describe",
        strategy_doc={
            "name": "sma_cross",
            "description": "Moving average crossover.",
            "docstring": "Long when fast > slow.\n\nParams: fast, slow.",
            "source": "class SmaCross:\n    fast: int = 10\n",
            "params": {
                "fast": {
                    "type": "integer",
                    "default": 10,
                    "minimum": 2,
                    "maximum": 100,
                    "description": "fast window",
                    "examples": [5],
                },
                "bad key!": {"type": "integer"},
                "slow": "not a schema",
            },
            "secret_notes": SECRET,
        },
    )
    doc = p.data["strategy_doc"]
    assert doc["name"] == "sma_cross" and doc["docstring"].count("\n") == 2
    assert doc["source"].startswith("class SmaCross:\n")
    assert doc["params"] == {
        "fast": {
            "type": "integer",
            "default": 10,
            "minimum": 2,
            "maximum": 100,
            "description": "fast window",
        }
    }
    assert "strategy_doc.params.fast.examples" in p.dropped
    assert (
        "strategy_doc.params.<invalid key>" in p.dropped and "strategy_doc.params.slow" in p.dropped
    )
    assert SECRET not in p.body


def test_the_document_never_has_keys_outside_the_top_level_set() -> None:
    p = build_payload(
        "daily",
        strategy="s",
        params={"a": 1},
        metrics={"equity": 1},
        verdict="pass",
        positions=[{"symbol": "A"}],
        warnings={"stale_data": 1},
    )
    assert set(p.data) <= TOP_LEVEL_KEYS
    assert "equity" in METRIC_FIELDS
    assert not math.isnan(p.data["metrics"]["equity"])
