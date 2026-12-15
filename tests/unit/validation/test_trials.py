"""How many variants were tried (I1): source order, the ledger override, the variance."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import structlog

from kestrel.ledger import SqliteRunLedger, params_hash
from kestrel.validation.trials import (
    MIN_LEDGER_TRIALS,
    SOURCE_TEXT,
    ledger_knows,
    resolve_trials,
)


class FakeLedger:
    """A ledger that answers ``trials_for`` and ``sharpe_variance`` from fixed numbers."""

    def __init__(self, trials: int, variance: float | None = 0.004) -> None:
        self.trials = trials
        self.variance = variance
        self.variance_asked = 0

    def record_run(
        self,
        kind: str,
        strategy: str,
        params: Mapping[str, Any],
        config_fingerprint: str,
        metrics: Mapping[str, Any],
        *,
        data_fingerprint: str | None = None,
        verdict: str | None = None,
    ) -> str:
        return "run"

    def trials_for(self, strategy: str, data_fingerprint: str | None = None) -> int:
        assert data_fingerprint is None  # read without a data fingerprint: the stricter count
        return self.trials

    def sharpe_variance(self, strategy: str) -> float | None:
        self.variance_asked += 1
        return self.variance

    def provenance(
        self, config_fingerprint: str | None = None, data_fingerprint: str | None = None
    ) -> dict[str, Any]:
        return {}


class ListingLedger(FakeLedger):
    """A fake ledger that can also list its runs."""

    def __init__(self, rows: list[object]) -> None:
        super().__init__(0)
        self.rows = rows

    def list_runs(self, strategy: str | None = None) -> list[object]:
        return self.rows


def test_default_is_one_trial() -> None:
    assert resolve_trials("x") == {"n_trials": 1, "source": "default", "sharpe_variance": None}


@pytest.mark.parametrize(
    ("cli", "grid", "expected"),
    [
        (7, None, (7, "cli")),
        (7, 9, (7, "cli")),  # an explicit count beats the grid size
        (None, 9, (9, "sweep")),
        (0, 9, (9, "sweep")),  # a count below 1 is not a count
        (0, None, (1, "default")),
        (None, 0, (1, "default")),
    ],
)
def test_source_order_without_a_ledger(
    cli: int | None, grid: int | None, expected: tuple[int, str]
) -> None:
    t = resolve_trials("x", cli=cli, grid_size=grid)
    assert (t["n_trials"], t["source"]) == expected
    assert t["sharpe_variance"] is None


def test_ledger_count_is_used_when_nothing_else_is_known() -> None:
    t = resolve_trials("x", ledger=FakeLedger(3))
    assert t == {"n_trials": 3, "source": "ledger", "sharpe_variance": None}


def test_empty_ledger_leaves_the_default() -> None:
    assert resolve_trials("x", ledger=FakeLedger(0))["source"] == "default"


@pytest.mark.parametrize(("cli", "grid"), [(2, None), (None, 2), (2, 3)])
def test_ledger_overrides_an_understated_count_with_a_warning(
    cli: int | None, grid: int | None
) -> None:
    with structlog.testing.capture_logs() as logs:
        t = resolve_trials("x", cli=cli, grid_size=grid, ledger=FakeLedger(4))
    assert (t["n_trials"], t["source"]) == (4, "ledger")
    warnings = [e for e in logs if e["event"] == "n_trials_understated"]
    assert len(warnings) == 1
    assert warnings[0]["log_level"] == "warning"
    assert warnings[0]["ledger"] == 4


@pytest.mark.parametrize(("cli", "grid", "source"), [(9, None, "cli"), (None, 4, "sweep")])
def test_a_count_at_or_above_the_ledger_stands(
    cli: int | None, grid: int | None, source: str
) -> None:
    t = resolve_trials("x", cli=cli, grid_size=grid, ledger=FakeLedger(4))
    assert t["source"] == source
    assert t["n_trials"] == (cli or grid)


def test_variance_needs_five_ledger_trials() -> None:
    assert MIN_LEDGER_TRIALS == 5
    four = FakeLedger(4)
    assert resolve_trials("x", ledger=four)["sharpe_variance"] is None
    assert four.variance_asked == 0
    five = resolve_trials("x", ledger=FakeLedger(5, 0.004))
    assert five["sharpe_variance"] == 0.004
    # The variance comes with five trials whatever the source of the count.
    assert resolve_trials("x", cli=50, ledger=FakeLedger(5, 0.004))["sharpe_variance"] == 0.004


@pytest.mark.parametrize("raw", [None, 0.0, -0.1])
def test_unusable_ledger_variance_is_null(raw: float | None) -> None:
    assert resolve_trials("x", ledger=FakeLedger(6, raw))["sharpe_variance"] is None


def test_with_a_real_ledger(tmp_path: Path) -> None:
    ledger = SqliteRunLedger(tmp_path / "ledger.db")
    metrics = {"periods_per_year": 365.0}
    for i in range(4):
        ledger.record_run("sweep", "x", {"p": i}, "fp", {**metrics, "sharpe": 0.1 * i})
    ledger.record_run("sweep", "x", {"p": 0}, "fp", {**metrics, "sharpe": 0.0})  # a repeat
    ledger.record_run("sweep", "other", {"p": 9}, "fp", {**metrics, "sharpe": 1.0})
    t = resolve_trials("x", ledger=ledger)
    assert t == {"n_trials": 4, "source": "ledger", "sharpe_variance": None}
    assert resolve_trials("x", cli=2, ledger=ledger)["source"] == "ledger"
    assert resolve_trials("x", cli=9, ledger=ledger)["source"] == "cli"
    ledger.record_run("sweep", "x", {"p": 9}, "fp", {**metrics, "sharpe": 1.0})
    five = resolve_trials("x", ledger=ledger)
    variance = ledger.sharpe_variance("x")
    assert variance is not None
    assert five["n_trials"] == 5
    assert five["sharpe_variance"] == pytest.approx(variance)


def test_ledger_knows_a_parameter_set(tmp_path: Path) -> None:
    ledger = SqliteRunLedger(tmp_path / "ledger.db")
    assert not ledger_knows(ledger, "x", {"fast": 10})
    ledger.record_run("backtest", "x", {"fast": 10, "slow": 30}, "fp", {"sharpe": 1.0})
    assert ledger_knows(ledger, "x", {"slow": 30, "fast": 10})  # key order does not matter
    assert not ledger_knows(ledger, "x", {"fast": 11, "slow": 30})
    assert not ledger_knows(ledger, "y", {"fast": 10, "slow": 30})


def test_ledger_without_a_listing_is_assumed_not_to_know() -> None:
    assert ledger_knows(FakeLedger(3), "x", {"fast": 10}) is False


def test_ledger_listing_ignores_rows_that_are_not_mappings() -> None:
    wanted = params_hash({"fast": 10})
    rows: list[object] = ["junk", ("params_hash", wanted), {"params_hash": "other"}]
    assert ledger_knows(ListingLedger(rows), "x", {"fast": 10}) is False
    rows.append({"params_hash": wanted})
    assert ledger_knows(ListingLedger(rows), "x", {"fast": 10}) is True


def test_source_text_names_every_source() -> None:
    assert set(SOURCE_TEXT) == {"cli", "sweep", "ledger", "default"}
