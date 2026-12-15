"""``metrics.json``: the machine-readable twin of the report, and the validation helpers.

Schema version 2 (plan 03c item 9). Every key below is always present; values that do not apply are
``null``. Keys are written sorted, with two-space indentation, ASCII only, LF line endings and a
trailing newline, so two exports of the same run are byte-identical on every platform.

=====================  ==========================================================================
Key                    Value
=====================  ==========================================================================
``schema_version``     ``2`` (version 1, the skeleton's, had unrounded floats and the validation's
                       ``generated_at``).
``run_id``             The backtest's run id.
``strategy``           Strategy name.
``market``             ``"crypto"`` or ``"equities"`` (from the run config), else ``null``.
``timeframe``          Bar size such as ``"1d"`` (from the run config), else ``null``.
``params``             The strategy parameters the run used.
``metrics``            The backtest metrics (:func:`kestrel.reporting.metrics.compute_metrics`).
``banners``            Diagnostic notices the report shows above the numbers.
``verdict``            ``"pass"``, ``"caution"`` or ``"fail"`` when a validation of this run is
                       attached, else ``null``.
``provisional``        ``true`` when ``verdict`` is ``null``: the numbers are not validated.
``validation``         The validation result (schema 2, ``docs/CONTRACTS.md``) without its
                       wall-clock ``generated_at``, or ``null``.
``validation_note``    Why a supplied validation was not attached (it belongs to another run),
                       else ``null``.
``config``             The full run config.
``n_events``           Engine events recorded (``events.jsonl``).
``n_trades``           Fills in the trade log.
``n_round_trips``      FIFO round trips.
=====================  ==========================================================================

Number rules: every float is rounded to 12 significant digits (golden files then compare within
1e-9), NaN and infinity are written as ``null``, numpy scalars become plain numbers, timestamps
become ISO 8601 strings and paths POSIX strings.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path, PurePath
from typing import Any, Protocol, runtime_checkable

import numpy as np
import pandas as pd

from kestrel.backtest.engine import BacktestResult
from kestrel.config import parse_run_config
from kestrel.errors import KestrelError

METRICS_SCHEMA_VERSION = 2
"""Version of the ``metrics.json`` document described in the module docstring."""

SCHEMA_VERSION = METRICS_SCHEMA_VERSION
"""Old name of :data:`METRICS_SCHEMA_VERSION`, kept for existing imports."""

SIGNIFICANT_DIGITS = 12
"""Floats in ``metrics.json`` keep this many significant digits."""

WALL_CLOCK_KEYS: tuple[str, ...] = ("generated_at",)
"""Validation keys that hold wall-clock time; never exported, never rendered (D24)."""


@runtime_checkable
class SupportsToJson(Protocol):
    """Anything with a ``to_json()`` returning a JSON document (``ValidationReport`` does)."""

    def to_json(self) -> str:
        """The object as a JSON string."""
        ...


ValidationInput = Mapping[str, Any] | SupportsToJson | None
"""What the report and the export accept as a validation: a dict, a report object, or nothing."""


# --------------------------------------------------------------------------- JSON cleaning


def round_sig(value: float, digits: int = SIGNIFICANT_DIGITS) -> float | None:
    """``value`` rounded to ``digits`` significant digits; ``None`` when not finite.

    Example: ``round_sig(0.1 + 0.2)`` is ``0.3``; ``round_sig(float("nan"))`` is ``None``.
    """
    v = float(value)
    if not math.isfinite(v):
        return None
    out = float(f"{v:.{digits}g}")
    return 0.0 if out == 0 else out


def clean_json(obj: object, digits: int = SIGNIFICANT_DIGITS) -> Any:
    """Convert ``obj`` to plain JSON values with rounded, finite floats.

    Mappings get string keys, tuples and arrays become lists, numpy scalars become Python numbers,
    timestamps become ISO 8601 strings, paths POSIX strings; anything else becomes ``str(obj)``.

    Args:
        obj: Any nested structure.
        digits: Significant digits kept for floats.

    Returns:
        A structure ``json.dumps(..., allow_nan=False)`` accepts.
    """
    if obj is None or isinstance(obj, str):
        return obj
    if isinstance(obj, bool | np.bool_):
        return bool(obj)
    if isinstance(obj, int | np.integer):
        return int(obj)
    if isinstance(obj, float | np.floating):
        return round_sig(float(obj), digits)
    if isinstance(obj, Mapping):
        return {str(k): clean_json(v, digits) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [clean_json(v, digits) for v in obj]
    if isinstance(obj, np.ndarray):
        return [clean_json(v, digits) for v in obj.tolist()]
    if isinstance(obj, pd.Timestamp) or obj is pd.NaT:
        return None if pd.isna(obj) else obj.isoformat()
    if isinstance(obj, datetime | date):
        return obj.isoformat()
    if isinstance(obj, PurePath):
        return obj.as_posix()
    return str(obj)


def dumps_stable(obj: object, *, digits: int = SIGNIFICANT_DIGITS) -> str:
    """Deterministic JSON text: cleaned values, sorted keys, indent 2, ASCII, trailing newline."""
    return (
        json.dumps(
            clean_json(obj, digits),
            indent=2,
            sort_keys=True,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ": "),
        )
        + "\n"
    )


# --------------------------------------------------------------------------- validation helpers


def as_validation_dict(validation: ValidationInput) -> dict[str, Any] | None:
    """Normalise a validation input to a plain dict (``None`` stays ``None``).

    Args:
        validation: A ``validation.json`` dict, an object with ``to_json()`` (for example
            ``ValidationReport``), or ``None``.

    Returns:
        A new dict, or ``None``.

    Raises:
        KestrelError: If the input is neither a mapping nor JSON that decodes to an object.
    """
    if validation is None:
        return None
    if isinstance(validation, Mapping):
        return dict(validation)
    if isinstance(validation, SupportsToJson):
        doc = json.loads(validation.to_json())
        if isinstance(doc, dict):
            return doc
    raise KestrelError(f"validation must be a dict or have to_json(); got {type(validation)!r}")


def config_fingerprint_of(result: BacktestResult) -> str | None:
    """:meth:`RunConfig.fingerprint` of the config a result carries; ``None`` if it is partial."""
    try:
        return parse_run_config(dict(result.config), source="result.config").fingerprint()
    except (KestrelError, ValueError, TypeError):
        return None


def match_validation(
    result: BacktestResult, validation: ValidationInput
) -> tuple[dict[str, Any] | None, str | None]:
    """Attach a validation to a result only when it belongs to that run.

    A validation belongs to the run when its ``run_id`` equals the result's, or when both config
    fingerprints are known and equal, and the strategy names agree. A verdict computed for other
    parameters must never vouch for these numbers (spec section 10), so a mismatch is dropped.

    Args:
        result: The backtest result.
        validation: The candidate validation (see :func:`as_validation_dict`).

    Returns:
        ``(validation dict, None)`` when it belongs to the run, ``(None, reason)`` when it does
        not, and ``(None, None)`` when there was none.
    """
    doc = as_validation_dict(validation)
    if doc is None:
        return None, None
    v_run = str(doc.get("run_id") or "")
    v_strategy = str(doc.get("strategy") or result.strategy)
    v_fp = doc.get("config_fingerprint")
    same_run = v_run == result.run_id
    same_config = False
    if not same_run and isinstance(v_fp, str) and v_fp:
        same_config = config_fingerprint_of(result) == v_fp
    if v_strategy == result.strategy and (same_run or same_config):
        return doc, None
    fp_note = f", config {v_fp[:12]}" if isinstance(v_fp, str) and v_fp else ""
    reason = (
        f"the supplied validation belongs to run {v_run or '(unnamed)'} "
        f"({v_strategy}{fp_note}), not to this run ({result.run_id}), so it was not attached"
    )
    return None, reason


def strip_wall_clock(doc: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of a validation document without its wall-clock keys (D24)."""
    return {k: v for k, v in doc.items() if k not in WALL_CLOCK_KEYS}


# --------------------------------------------------------------------------- metrics.json


def metrics_payload(result: BacktestResult, validation: ValidationInput = None) -> dict[str, Any]:
    """The ``metrics.json`` document (schema in the module docstring), already cleaned.

    Args:
        result: The backtest result.
        validation: Its validation, if any; dropped (with ``validation_note``) when it belongs
            to another run.

    Returns:
        A JSON-ready dict.
    """
    doc, note = match_validation(result, validation)
    verdict = doc.get("verdict") if doc is not None else None
    payload: dict[str, Any] = {
        "schema_version": METRICS_SCHEMA_VERSION,
        "run_id": result.run_id,
        "strategy": result.strategy,
        "market": result.config.get("market"),
        "timeframe": result.config.get("timeframe"),
        "params": result.params,
        "metrics": result.metrics,
        "banners": list(result.banners),
        "verdict": verdict if verdict in ("pass", "caution", "fail") else None,
        "provisional": verdict not in ("pass", "caution", "fail"),
        "validation": strip_wall_clock(doc) if doc is not None else None,
        "validation_note": note,
        "config": result.config,
        "n_events": len(result.events),
        "n_trades": len(result.trades),
        "n_round_trips": len(result.round_trips),
    }
    cleaned: dict[str, Any] = clean_json(payload)
    return cleaned


def write_metrics_json(
    result: BacktestResult, path: Path, validation: ValidationInput = None
) -> Path:
    """Write ``metrics.json`` deterministically (see the module docstring).

    Args:
        result: The backtest result.
        path: Target file; parent folders are created.
        validation: Its validation, if any.

    Returns:
        ``path``.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    text = dumps_stable(metrics_payload(result, validation))
    path.write_bytes(text.encode("ascii"))
    return path
