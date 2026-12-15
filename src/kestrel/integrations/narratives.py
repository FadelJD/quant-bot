"""The three uses of the AI narrative (spec section 15, plan 03e item 7); 04a adds the commands.

- :func:`narrate_report`: the daily or weekly narrative for the live report.
- :func:`explain_run`: ``kestrel explain --run-id``, a walkthrough of a backtest and its verdict.
- :func:`describe_strategy`: ``kestrel strategies describe X``, a draft ``docs/strategies.md``
  section from the strategy's code and docstrings, for the owner to edit.

Each returns the text, or ``None`` when the feature is absent (silently) or degraded (the
narrator has logged one warning); the caller then writes the plain report. Each builds its data
through :func:`~kestrel.integrations.payload.build_payload` only. :func:`plain_summary` is a
deterministic non-AI fallback for ``explain``.
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

from kestrel.errors import ConfigError
from kestrel.integrations.llm import Narrator
from kestrel.integrations.payload import Payload, build_payload

_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,199}$")


def narrate_report(
    narrator: Narrator,
    period: Literal["daily", "weekly"],
    *,
    metrics: Mapping[str, Any],
    positions: Iterable[Mapping[str, Any]] | None = None,
    warnings: Mapping[str, int] | None = None,
    strategy: str | None = None,
    market: str | None = None,
    timeframe: str | None = None,
    period_start: datetime | date | str | None = None,
    period_end: datetime | date | str | None = None,
    verdict: str | None = None,
    reasons: Iterable[str] | None = None,
) -> str | None:
    """Return the daily or weekly narrative for the live report, or ``None``.

    Args:
        narrator: From :func:`~kestrel.integrations.llm.build_narrator`.
        period: ``daily`` or ``weekly``.
        metrics: The period's figures (allowlisted names, see ``payload.METRIC_FIELDS``).
        positions: Rows with ``symbol``, ``weight`` and ``pnl``.
        warnings: Warning kind to count over the period (``{"stale_data": 2}``).
        strategy: Strategy name.
        market: ``crypto`` or ``equities``.
        timeframe: Bar timeframe.
        period_start: Start of the period.
        period_end: End of the period.
        verdict: The strategy's latest validation verdict.
        reasons: Its reasons.

    Returns:
        The narrative, or ``None`` (write the report without it).
    """
    if not narrator.available:
        return None
    payload = build_payload(
        period,
        strategy=strategy,
        market=market,
        timeframe=timeframe,
        period_start=period_start,
        period_end=period_end,
        metrics=metrics,
        positions=positions,
        warnings=warnings,
        verdict=verdict,
        reasons=reasons,
    )
    return narrator.narrate(period, payload)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read {path.as_posix()}: {exc}") from exc
    if not isinstance(doc, dict):
        raise ConfigError(f"{path.as_posix()} is not a JSON object")
    return doc


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def run_dir(reports_dir: Path, run_id: str) -> Path:
    """Return ``reports_dir / run_id`` after checking that ``run_id`` is a plain name.

    Args:
        reports_dir: The reports folder (``cfg.reports_dir``).
        run_id: A run id as printed by ``kestrel backtest``.

    Returns:
        The run's folder.

    Raises:
        ConfigError: ``run_id`` is not a plain file name (no separators, no ``..``).
    """
    if not _RUN_ID.match(run_id) or ".." in run_id:
        raise ConfigError(f"invalid run id {run_id!r}")
    return Path(reports_dir) / run_id


def run_payload(folder: Path) -> Payload:
    """Build the ``explain`` payload from a run folder's ``metrics.json`` (and ``validation.json``).

    Args:
        folder: ``reports/<run_id>``.

    Returns:
        The allowlisted payload.

    Raises:
        ConfigError: ``metrics.json`` is missing or unreadable.
    """
    metrics_path = folder / "metrics.json"
    if not metrics_path.is_file():
        raise ConfigError(f"no metrics.json in {folder.as_posix()}; run a backtest first")
    doc = _read_json(metrics_path)
    validation = doc.get("validation")
    if not isinstance(validation, dict) and (folder / "validation.json").is_file():
        validation = _read_json(folder / "validation.json")
    validation = _dict(validation)
    config = _dict(doc.get("config"))
    reasons = validation.get("reasons")
    return build_payload(
        "explain",
        strategy=doc.get("strategy"),
        market=config.get("market"),
        timeframe=config.get("timeframe"),
        params=_dict(doc.get("params")),
        metrics=_dict(doc.get("metrics")),
        verdict=validation.get("verdict"),
        reasons=reasons if isinstance(reasons, list) else None,
        checks=_dict(validation.get("checks")),
    )


def explain_run(narrator: Narrator, reports_dir: Path, run_id: str) -> str | None:
    """Return a walkthrough of a backtest and its validation verdict, or ``None``.

    Args:
        narrator: From :func:`~kestrel.integrations.llm.build_narrator`.
        reports_dir: The reports folder.
        run_id: The run to explain.

    Returns:
        The walkthrough, or ``None`` (print :func:`plain_summary` instead).

    Raises:
        ConfigError: Invalid run id, or the run has no readable ``metrics.json``.
    """
    if not narrator.available:
        return None
    return narrator.narrate("explain", run_payload(run_dir(reports_dir, run_id)))


def strategy_payload(name: str) -> Payload:
    """Build the ``describe`` payload from a registered strategy's code and docstrings.

    Args:
        name: Registered strategy name.

    Returns:
        The allowlisted payload.

    Raises:
        ConfigError: ``name`` is not a registered strategy.
    """
    from kestrel.strategies import STRATEGIES  # lazy: pandas and friends

    cls = STRATEGIES.get(name)
    if cls is None:
        raise ConfigError(f"unknown strategy {name!r}; known: {', '.join(sorted(STRATEGIES))}")
    try:
        source = inspect.getsource(cls)
    except (OSError, TypeError):
        source = ""
    schema = cls.schema()
    properties = _dict(schema.get("properties"))
    return build_payload(
        "describe",
        strategy_doc={
            "name": cls.name,
            "description": cls.description,
            "docstring": inspect.getdoc(cls) or "",
            "params": properties,
            "source": source,
        },
    )


def describe_strategy(narrator: Narrator, name: str) -> str | None:
    """Return a draft ``docs/strategies.md`` section for strategy ``name``, or ``None``.

    Args:
        narrator: From :func:`~kestrel.integrations.llm.build_narrator`.
        name: Registered strategy name.

    Returns:
        Markdown for the owner to edit, or ``None``.

    Raises:
        ConfigError: ``name`` is not a registered strategy.
    """
    if not narrator.available:
        return None
    return narrator.narrate("describe", strategy_payload(name))


def _fmt(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.6g}"
    return "n/a" if value is None else str(value)


def plain_summary(payload: Payload) -> str:
    """Deterministic, non-AI text for a payload: the fallback when the narrative is ``None``.

    Args:
        payload: Any payload from :func:`~kestrel.integrations.payload.build_payload`.

    Returns:
        A few plain lines stating the figures as given.
    """
    data = payload.data
    lines: list[str] = []
    context = data.get("context", {})
    if context:
        lines.append(" ".join(f"{k}: {v}" for k, v in sorted(context.items())))
    metrics = data.get("metrics", {})
    if metrics:
        lines.append("; ".join(f"{k} {_fmt(v)}" for k, v in sorted(metrics.items())))
    validation = data.get("validation", {})
    if "verdict" in validation:
        lines.append(f"validation verdict: {validation['verdict']}")
    lines.extend(f"- {reason}" for reason in validation.get("reasons", []))
    for pos in data.get("positions", []):
        lines.append(
            f"{pos['symbol']}: weight {_fmt(pos.get('weight'))}, pnl {_fmt(pos.get('pnl'))}"
        )
    warnings = data.get("warnings", {})
    if warnings:
        lines.append("warnings: " + ", ".join(f"{k} x{v}" for k, v in sorted(warnings.items())))
    doc = data.get("strategy_doc", {})
    if doc:
        lines.append(f"{doc.get('name', '')}: {doc.get('description', '')}".strip(": "))
    return "\n".join(lines)
