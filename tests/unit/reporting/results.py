"""Inputs for the reporting tests: one small backtest, validations shaped for it, and the
check that a report makes no external reference.

The backtest runs once per process (two synthetic pairs, 2024 daily, ``sma_cross``; about 0.1 s)
and every caller gets a deep copy, so no test can change another test's input.
"""

from __future__ import annotations

import copy
import functools
import json
import re
from typing import Any

from kestrel.backtest.engine import BacktestResult
from kestrel.config import RunConfig, template_dir
from kestrel.reporting.html import plotly_js
from tests.helpers import make_run_config, synthetic_frames, to_utc

WINDOW = {"start": "2024-01-01", "end": "2024-12-31"}
SYMBOLS = ("SYN1/USDT", "SYN2/USDT")
EXAMPLE_VALIDATION = template_dir() / "examples" / "validation_example.json"
"""The frozen schema-2 validation shape (``docs/CONTRACTS.md``), used as a template."""


def small_config() -> RunConfig:
    """The run config of :func:`small_result`."""
    return make_run_config(backtest=WINDOW)


@functools.cache
def _result() -> BacktestResult:
    from kestrel.backtest.runner import run_backtest

    frames = synthetic_frames(SYMBOLS, n=366, start=to_utc(WINDOW["start"]))
    return run_backtest(small_config(), frames=frames)


def small_result() -> BacktestResult:
    """A fresh deep copy of the shared small backtest."""
    return copy.deepcopy(_result())


def validation_for(
    result: BacktestResult,
    *,
    verdict: str = "fail",
    quick: bool = False,
    reasons: list[str] | None = None,
    generated_at: str = "2026-12-10T00:00:00+00:00",
    **fields: Any,
) -> dict[str, Any]:
    """A schema-2 validation document that belongs to ``result`` (same run id and config)."""
    from kestrel.reporting.export import config_fingerprint_of

    doc: dict[str, Any] = json.loads(EXAMPLE_VALIDATION.read_text(encoding="utf-8"))
    doc.update(
        run_id=result.run_id,
        strategy=result.strategy,
        market=str(result.config.get("market")),
        config_fingerprint=config_fingerprint_of(result),
        params=dict(result.params),
        verdict=verdict,
        quick=quick,
        generated_at=generated_at,
    )
    if reasons is not None:
        doc["reasons"] = reasons
    doc.update(fields)
    return doc


def outside_bundle(page: str) -> str:
    """The page without the inlined plotly.js bundle (third-party code, checked by hash)."""
    return page.replace(plotly_js(), "")


def external_references(page: str) -> list[str]:
    """Every URL or remote-loading construct outside the bundle, config dump and manifest."""
    rest = outside_bundle(page)
    start, end = rest.find('id="config"'), rest.find('id="provenance"')
    if start != -1 and end != -1:
        rest = rest[:start] + rest[end:]
    found = re.findall(r"(?:https?:)?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}[^\s\"'<>]*", rest)
    for pattern in (r"<link\b", r"<img\b", r"<iframe\b", r"\ssrc=", r"@import", r"url\("):
        found += re.findall(pattern, rest)
    return found
