"""Simulated time and a scripted broker: ``SimClock`` and ``MockAdapter`` with YAML scenarios.

Scenario files live in ``tests/fixtures/scenarios/`` (one ``Scenario`` mapping each; the table is
in ``tests/README.md``). Load one by name, change any field for the test at hand, and hand it to
the adapter factory::

    adapter = make_mock_adapter("partial_fill", partial_fill_fraction=0.25)
    adapter.clock.advance(timedelta(hours=1))
"""

from __future__ import annotations

import copy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import pandas as pd

from kestrel.clock import SimClock, ensure_utc
from kestrel.execution.mock_adapter import BarPriceFeed, MockAdapter, Scenario
from kestrel.execution.money import Number
from kestrel.types import MarketMeta
from tests.helpers.data import load_fixture_frames
from tests.helpers.paths import SCENARIOS_DIR

SIM_START = datetime(2024, 3, 1, tzinfo=UTC)
"""Default simulated start: two months into the committed fixtures, so bars have closed."""


def make_sim_clock(start: datetime | str = SIM_START) -> SimClock:
    """A fresh :class:`~kestrel.clock.SimClock`.

    Args:
        start: Aware datetime, or an ISO string with an offset (``"2024-03-01T00:00:00+00:00"``).

    Raises:
        kestrel.errors.ConfigError: For a naive start.
    """
    when = datetime.fromisoformat(start) if isinstance(start, str) else start
    return SimClock(ensure_utc(when))


def scenario_names() -> list[str]:
    """Names of the committed scenarios (file stems), sorted."""
    return sorted(p.stem for p in SCENARIOS_DIR.glob("*.yaml"))


def scenario_path(name: str) -> Path:
    """Path of the committed scenario ``name``.

    Raises:
        FileNotFoundError: Naming the scenarios that exist.
    """
    path = SCENARIOS_DIR / f"{name}.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"no scenario {name!r} in {SCENARIOS_DIR}; have {scenario_names()}")
    return path


def load_scenario(scenario: str | Path | Scenario | None = None, **overrides: Any) -> Scenario:
    """A :class:`~kestrel.execution.mock_adapter.Scenario`, with fields changed for one test.

    Args:
        scenario: A committed scenario name, a YAML path, a ``Scenario``, or ``None`` (defaults).
        **overrides: Scenario fields to replace (validated again, as at load time).

    Returns:
        A new scenario (a deep copy: the adapter consumes ``fail_calls`` as it goes, and that
        never reaches the caller's object or the committed file).
    """
    if scenario is None:
        base = Scenario()
    elif isinstance(scenario, Scenario):
        base = scenario
    else:
        path = scenario if isinstance(scenario, Path) else scenario_path(scenario)
        base = Scenario.from_yaml(path)
    return copy.deepcopy(replace(base, **overrides))


def make_mock_adapter(
    scenario: str | Path | Scenario | None = None,
    *,
    market: Literal["crypto", "equities"] = "crypto",
    frames: dict[str, pd.DataFrame] | None = None,
    clock: SimClock | None = None,
    initial_cash: Number = 100_000.0,
    meta: dict[str, MarketMeta] | None = None,
    **overrides: Any,
) -> MockAdapter:
    """A :class:`~kestrel.execution.mock_adapter.MockAdapter` priced from bars, on a ``SimClock``.

    Args:
        scenario: As for :func:`load_scenario`.
        market: ``crypto`` or ``equities`` (picks the calendar and the default frames).
        frames: Bars for prices and ``get_bars``; default the committed fixtures of ``market``.
        clock: Default :func:`make_sim_clock` at :data:`SIM_START`; reach it as ``adapter.clock``.
        initial_cash: Starting cash.
        meta: Per-symbol trading rules; default the adapter's own defaults.
        **overrides: Scenario fields to replace, as for :func:`load_scenario`.

    Returns:
        The adapter. Prices are the close of the newest bar closed at ``clock.now()``.
    """
    bars = frames if frames is not None else load_fixture_frames(market)
    return MockAdapter(
        market=market,
        clock=clock if clock is not None else make_sim_clock(),
        price_feed=BarPriceFeed(bars),
        bars=bars,
        initial_cash=initial_cash,
        scenario=load_scenario(scenario, **overrides),
        meta=meta,
    )
