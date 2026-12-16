"""The one path from run data to a language model: :func:`build_payload` and its allowlist.

The model sees aggregates only (spec section 15, plan 03e item 3): metrics, the validation verdict
with its reasons and headline checks, position symbols with weights and PnL, counts of warnings,
and, for ``strategies describe``, a strategy's own code and docstrings. Never keys, account ids,
order ids, configs, or the raw trade log.

Everything here is an allowlist: a field is copied only when its name is listed below **and** its
value has the expected shape (a finite number, a bool, a known enum value, a short identifier, or
length-capped text that has been through :func:`kestrel.logsetup.redact`). Anything else is
dropped, and its path is listed in :attr:`Payload.dropped` for review.

:class:`~kestrel.integrations.llm.Narrator` accepts a :class:`Payload` only, and a :class:`Payload`
can only be built here, so reviewing this module reviews the whole boundary.
"""

from __future__ import annotations

import json
import math
import numbers
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from kestrel.integrations.base import PURPOSES, Purpose
from kestrel.logsetup import is_secret_field, redact

# --------------------------------------------------------------------------- the allowlist

METRIC_FIELDS: frozenset[str] = frozenset(
    {
        # backtest metrics (kestrel.reporting.metrics.compute_metrics)
        "n_bars",
        "initial_equity",
        "final_equity",
        "total_return",
        "cagr",
        "volatility",
        "sharpe",
        "sortino",
        "max_drawdown",
        "max_drawdown_duration_bars",
        "calmar",
        "skew",
        "kurtosis",
        "n_trades",
        "n_round_trips",
        "hit_rate",
        "avg_win",
        "avg_loss",
        "profit_factor",
        "avg_bars_held",
        "turnover_annual",
        "exposure",
        "fees_paid",
        "slippage_paid",
        "fees_pct_of_gross_pnl",
        "clamped_shorts",
        # live daily and weekly report figures
        "equity",
        "cash",
        "pnl",
        "realised_pnl",
        "unrealised_pnl",
        "period_return",
        "daily_return",
        "weekly_return",
        "drawdown",
        "gross_exposure",
        "net_exposure",
        "n_positions",
        "n_fills",
        "n_orders",
        "n_cycles",
        "n_halts",
    }
)
"""Numeric metrics the model may see. Values must be finite numbers, bools or ``None``."""

METRIC_DATE_FIELDS: frozenset[str] = frozenset({"start", "end", "period_start", "period_end"})
"""Metric fields holding an ISO date or timestamp."""

VALIDATION_CHECK_FIELDS: frozenset[str] = frozenset(
    {
        "sharpe",
        "n_trades",
        "n_round_trips",
        "n_windows",
        "oos_is_ratio",
        "fraction_positive_oos",
        "dsr",
        "n_trials",
        "sharp_peak",
        "probability_of_ruin",
        "bootstrap_ci_low",
        "bootstrap_n_obs",
        "implausible",
        "memorisation",
        "lookahead_passed",
    }
)
"""Headline validation checks (schema version 2 ``checks``) the model may see."""

VALIDATION_ENUM_FIELDS: Mapping[str, frozenset[str]] = {
    "trials_source": frozenset({"cli", "sweep", "ledger", "default"}),
    "cost_stress_flag": frozenset({"ok", "caution", "fail"}),
}
VERDICTS: frozenset[str] = frozenset({"pass", "caution", "fail"})
MARKETS: frozenset[str] = frozenset({"crypto", "equities"})
TIMEFRAMES: frozenset[str] = frozenset({"1m", "5m", "15m", "1h", "4h", "1d"})

POSITION_FIELDS: tuple[str, ...] = ("symbol", "weight", "pnl")
"""Per position: the symbol, its portfolio weight and its PnL. Never quantities or order ids."""

PARAM_SCHEMA_FIELDS: tuple[str, ...] = ("type", "default", "minimum", "maximum", "description")
"""Per strategy parameter (``describe`` only)."""

TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {
        "purpose",
        "context",
        "params",
        "metrics",
        "validation",
        "positions",
        "warnings",
        "strategy_doc",
    }
)
"""Every key a payload document can hold at its top level."""

MAX_REASONS = 12
MAX_REASON_CHARS = 300
MAX_POSITIONS = 50
MAX_WARNING_KINDS = 20
MAX_PARAMS = 30
MAX_PARAM_STR = 24
MAX_DESCRIPTION_CHARS = 600
MAX_DOCSTRING_CHARS = 4_000
MAX_SOURCE_CHARS = 20_000

_IDENT = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-]{0,47}$")
_WARNING_KIND = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_SYMBOL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9./:_\-]{0,23}$")
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ][0-9:.]{2,15}(?:Z|[+\-]\d{2}:?\d{2})?)?$")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

_TOKEN = object()


# --------------------------------------------------------------------------- the payload


@dataclass(frozen=True)
class Payload:
    """Allowlisted, JSON-ready data for one model call. Build it with :func:`build_payload`.

    Attributes:
        purpose: What the call is for.
        body: Canonical JSON (sorted keys, compact): exactly what the provider receives.
        dropped: Paths of fields that were offered but not allowlisted, for review. Names only,
            never values.
    """

    purpose: Purpose
    body: str
    dropped: tuple[str, ...] = ()
    _token: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._token is not _TOKEN:
            raise TypeError("a Payload is built only by kestrel.integrations.payload.build_payload")

    @property
    def data(self) -> dict[str, Any]:
        """The payload document as a dict (a fresh copy)."""
        out: dict[str, Any] = json.loads(self.body)
        return out


# --------------------------------------------------------------------------- value filters


def _number(value: object) -> int | float | bool | None:
    """A finite number or bool, else ``None`` (also for non-numbers)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real | Decimal):
        f = float(value)
        return round(f, 6) if math.isfinite(f) else None
    return None


def _is_number(value: object) -> bool:
    """Whether ``value`` is a number, a bool or ``None`` (non-finite numbers become ``null``)."""
    return value is None or isinstance(value, bool | numbers.Real | Decimal)


def _iso(value: object) -> str | None:
    if isinstance(value, datetime | date):
        value = value.isoformat()
    if isinstance(value, str) and len(value) <= 40 and _ISO.match(value):
        return value
    return None


def _text(value: object, limit: int, *, keep_newlines: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    text = _CONTROL.sub(" ", value.replace("\r\n", "\n"))
    if not keep_newlines:
        text = " ".join(text.split())
    text = redact(text).strip()
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    return text


def _key_name(key: object) -> str:
    """The key as a field name, or ``<invalid key>`` (also for secret-looking names)."""
    if isinstance(key, str) and _IDENT.match(key) and not is_secret_field(key):
        return key
    return "<invalid key>"


_DROP = object()


def _schema_value(name: str, value: object) -> object:
    """The allowlisted form of one JSON-schema field of a strategy parameter, or ``_DROP``."""
    if name in ("minimum", "maximum", "default") and _number(value) is not None:
        return _number(value)
    if name in ("type", "default") and isinstance(value, str) and _IDENT.match(value):
        return value
    if name == "default" and value is None:
        return None
    if name == "description":
        text = _text(value, MAX_REASON_CHARS)
        return _DROP if text is None else text
    return _DROP


class _Builder:
    def __init__(self) -> None:
        self.dropped: list[str] = []

    def drop(self, path: str) -> None:
        self.dropped.append(path)

    def numbers(
        self, raw: Mapping[str, Any], allowed: frozenset[str], prefix: str
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in raw.items():
            name = _key_name(key)
            if name in allowed and _is_number(value):
                out[name] = _number(value)
            elif name in METRIC_DATE_FIELDS and prefix == "metrics" and _iso(value):
                out[name] = _iso(value)
            else:
                self.drop(f"{prefix}.{name}")
        return out

    def params(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in raw.items():
            name = _key_name(key)
            if len(out) >= MAX_PARAMS or name == "<invalid key>":
                self.drop(f"params.{name}")
            elif _number(value) is not None:
                out[name] = _number(value)
            elif isinstance(value, str) and len(value) <= MAX_PARAM_STR and _IDENT.match(value):
                out[name] = value
            else:
                self.drop(f"params.{name}")
        return out

    def positions(self, raw: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for i, pos in enumerate(raw):
            if len(out) >= MAX_POSITIONS or not isinstance(pos, Mapping):
                self.drop(f"positions[{i}]")
                continue
            symbol = pos.get("symbol")
            if not isinstance(symbol, str) or not _SYMBOL.match(symbol):
                self.drop(f"positions[{i}]")
                continue
            row: dict[str, Any] = {"symbol": symbol}
            for key, value in pos.items():
                name = _key_name(key)
                if name == "symbol":
                    continue
                if name in POSITION_FIELDS and _is_number(value) and not isinstance(value, bool):
                    row[name] = _number(value)
                else:
                    self.drop(f"positions[{i}].{name}")
            out.append(row)
        return out

    def warnings(self, raw: Mapping[str, Any]) -> dict[str, int]:
        out: dict[str, int] = {}
        for key, value in raw.items():
            ok_key = isinstance(key, str) and _WARNING_KIND.match(key)
            ok_value = isinstance(value, numbers.Integral) and not isinstance(value, bool)
            if ok_key and ok_value and int(value) >= 0 and len(out) < MAX_WARNING_KINDS:
                out[str(key)] = int(value)
            else:
                self.drop(f"warnings.{_key_name(key)}")
        return out

    def validation(
        self,
        verdict: object,
        reasons: Iterable[object] | None,
        checks: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if verdict is not None:
            if verdict in VERDICTS:
                out["verdict"] = verdict
            else:
                self.drop("validation.verdict")
        if reasons is not None:
            kept: list[str] = []
            for i, reason in enumerate(reasons):
                text = _text(reason, MAX_REASON_CHARS)
                if text and len(kept) < MAX_REASONS:
                    kept.append(text)
                else:
                    self.drop(f"validation.reasons[{i}]")
            if kept:
                out["reasons"] = kept
        if checks is not None:
            kept_checks: dict[str, Any] = {}
            for key, value in checks.items():
                name = _key_name(key)
                if name in VALIDATION_CHECK_FIELDS and _is_number(value):
                    kept_checks[name] = _number(value)
                elif name in VALIDATION_ENUM_FIELDS and value in VALIDATION_ENUM_FIELDS[name]:
                    kept_checks[name] = value
                else:
                    self.drop(f"validation.checks.{name}")
            if kept_checks:
                out["checks"] = kept_checks
        return out

    def strategy_doc(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        limits = {
            "description": MAX_DESCRIPTION_CHARS,
            "docstring": MAX_DOCSTRING_CHARS,
            "source": MAX_SOURCE_CHARS,
        }
        for key, value in raw.items():
            name = _key_name(key)
            if name == "name" and isinstance(value, str) and _IDENT.match(value):
                out["name"] = value
            elif name in limits and _text(value, limits[name], keep_newlines=True) is not None:
                out[name] = _text(value, limits[name], keep_newlines=True)
            elif name == "params" and isinstance(value, Mapping):
                out["params"] = self._param_schema(value)
            else:
                self.drop(f"strategy_doc.{name}")
        return out

    def _param_schema(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, spec in raw.items():
            name = _key_name(key)
            if name == "<invalid key>" or not isinstance(spec, Mapping) or len(out) >= MAX_PARAMS:
                self.drop(f"strategy_doc.params.{name}")
                continue
            row: dict[str, Any] = {}
            for field_name, value in spec.items():
                fname = _key_name(field_name)
                kept = _schema_value(fname, value)
                if fname in PARAM_SCHEMA_FIELDS and kept is not _DROP:
                    row[fname] = kept
                else:
                    self.drop(f"strategy_doc.params.{name}.{fname}")
            out[name] = row
        return out


# --------------------------------------------------------------------------- the one builder


def build_payload(
    purpose: Purpose,
    *,
    strategy: str | None = None,
    market: str | None = None,
    timeframe: str | None = None,
    period_start: datetime | date | str | None = None,
    period_end: datetime | date | str | None = None,
    params: Mapping[str, Any] | None = None,
    metrics: Mapping[str, Any] | None = None,
    verdict: str | None = None,
    reasons: Iterable[object] | None = None,
    checks: Mapping[str, Any] | None = None,
    positions: Iterable[Mapping[str, Any]] | None = None,
    warnings: Mapping[str, Any] | None = None,
    strategy_doc: Mapping[str, Any] | None = None,
) -> Payload:
    """Copy the allowlisted fields of run data into a :class:`Payload`.

    Every argument is optional; fields that fail the allowlist are dropped (see
    :attr:`Payload.dropped`), never passed through.

    Args:
        purpose: ``daily``, ``weekly``, ``explain`` or ``describe``.
        strategy: Strategy name (an identifier).
        market: ``crypto`` or ``equities``.
        timeframe: One of the configured bar timeframes.
        period_start: Start of the reported period (ISO date or timestamp).
        period_end: End of the reported period.
        params: Strategy parameters; scalar numbers, bools and identifiers only.
        metrics: Metric name to number; only :data:`METRIC_FIELDS` (and the ISO dates in
            :data:`METRIC_DATE_FIELDS`) are kept.
        verdict: Validation verdict, ``pass``, ``caution`` or ``fail``.
        reasons: The verdict's reasons; redacted and length-capped text.
        checks: Validation ``checks``; only :data:`VALIDATION_CHECK_FIELDS` and the enums in
            :data:`VALIDATION_ENUM_FIELDS` are kept.
        positions: Mappings with :data:`POSITION_FIELDS`; anything else in a row is dropped.
        warnings: Warning kind (``stale_data``) to count.
        strategy_doc: ``name``, ``description``, ``docstring``, ``source`` and ``params`` (a JSON
            schema ``properties`` map) of a strategy, for ``describe``.

    Returns:
        The payload: canonical JSON plus the list of dropped paths.

    Raises:
        ValueError: ``purpose`` is not one of :data:`~kestrel.integrations.base.PURPOSES`.
    """
    if purpose not in PURPOSES:
        raise ValueError(f"unknown purpose {purpose!r}; expected one of {PURPOSES}")
    b = _Builder()
    doc: dict[str, Any] = {"purpose": purpose}

    context: dict[str, Any] = {}
    if strategy is not None:
        if isinstance(strategy, str) and _IDENT.match(strategy):
            context["strategy"] = strategy
        else:
            b.drop("context.strategy")
    for name, value, allowed in (("market", market, MARKETS), ("timeframe", timeframe, TIMEFRAMES)):
        if value is not None:
            if value in allowed:
                context[name] = value
            else:
                b.drop(f"context.{name}")
    for name, when in (("period_start", period_start), ("period_end", period_end)):
        if when is not None:
            iso = _iso(when)
            if iso:
                context[name] = iso
            else:
                b.drop(f"context.{name}")
    if context:
        doc["context"] = context

    sections: dict[str, Any] = {
        "params": b.params(params) if params is not None else None,
        "metrics": b.numbers(metrics, METRIC_FIELDS, "metrics") if metrics is not None else None,
        "validation": b.validation(verdict, reasons, checks),
        "positions": b.positions(positions) if positions is not None else None,
        "warnings": b.warnings(warnings) if warnings is not None else None,
        "strategy_doc": b.strategy_doc(strategy_doc) if strategy_doc is not None else None,
    }
    doc.update({k: v for k, v in sections.items() if v})
    body = json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return Payload(purpose, body, tuple(b.dropped), _TOKEN)
