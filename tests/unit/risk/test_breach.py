"""``Breach``: the value a halt returns, read by field and also usable as its reason string."""

from __future__ import annotations

import copy
import dataclasses
import json
import pickle
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from kestrel.errors import ConfigError
from kestrel.risk import BREACH_KINDS, Breach
from tests.unit.risk.books import T0


def test_kinds_are_daily_loss_drawdown_adapter_errors_and_manual() -> None:
    assert BREACH_KINDS == ("daily_loss", "drawdown", "adapter_errors", "manual")


def test_breach_is_a_frozen_value_with_four_fields() -> None:
    b = Breach("drawdown", "drawdown -16.00% exceeds 15%", T0)
    assert [f.name for f in dataclasses.fields(b)] == ["kind", "reason", "ts", "until_next_day"]
    assert (b.kind, b.reason, b.ts, b.until_next_day) == (
        "drawdown",
        "drawdown -16.00% exceeds 15%",
        T0,
        False,
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        b.kind = "manual"  # type: ignore[misc]


def test_breach_reads_as_its_reason_and_is_always_truthy() -> None:
    b = Breach("manual", "owner pressed /halt", T0)
    assert str(b) == "owner pressed /halt"
    assert type(str(b)) is str
    assert b == "owner pressed /halt"
    assert bool(b) is True
    # A caller written for the old ``str | None`` return keeps working: JSON sees the reason.
    assert json.dumps({"reason": b}) == json.dumps({"reason": "owner pressed /halt"})


@pytest.mark.parametrize(
    ("kind", "flattens"),
    [("daily_loss", True), ("drawdown", True), ("manual", True), ("adapter_errors", False)],
)
def test_every_halt_flattens_except_an_adapter_error_streak(kind: str, flattens: bool) -> None:
    # Spec section 11: daily loss and drawdown "flatten all"; adapter errors "halt, notify".
    assert Breach(kind, "why", T0).flattens is flattens  # type: ignore[arg-type]


def test_timestamp_is_normalised_to_utc_and_naive_is_refused() -> None:
    ny = datetime(2025, 1, 6, 9, 0, tzinfo=ZoneInfo("America/New_York"))
    b = Breach("manual", "x", ny)
    assert b.ts == T0
    assert b.ts.tzinfo is UTC
    with pytest.raises(ConfigError):
        Breach("manual", "x", datetime(2025, 1, 6, 14, 0))  # naive on purpose


@pytest.mark.parametrize(("kind", "reason"), [("bogus", "x"), ("manual", "")])
def test_unknown_kind_or_empty_reason_is_refused(kind: str, reason: str) -> None:
    with pytest.raises(ValueError, match="breach"):
        Breach(kind, reason, T0)  # type: ignore[arg-type]


def test_breach_survives_pickle_copy_and_its_dict_form() -> None:
    b = Breach("daily_loss", "daily loss -3.10% exceeds 3%", T0, until_next_day=True)
    for clone in (pickle.loads(pickle.dumps(b)), copy.copy(b), copy.deepcopy(b)):
        assert clone == b
        assert clone.until_next_day is True
        assert str(clone) == b.reason
    d = b.to_dict()
    assert d == {
        "kind": "daily_loss",
        "reason": "daily loss -3.10% exceeds 3%",
        "ts": "2025-01-06T14:00:00+00:00",
        "until_next_day": True,
    }
    assert Breach.from_dict(json.loads(json.dumps(d))) == b


def test_from_dict_defaults_until_next_day_to_false() -> None:
    b = Breach.from_dict({"kind": "manual", "reason": "x", "ts": T0.isoformat()})
    assert b == Breach("manual", "x", T0)
    assert b.until_next_day is False
