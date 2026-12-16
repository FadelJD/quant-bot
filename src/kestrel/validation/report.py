"""The validation report: schema version 2, stable keys, and the run gate's lookup.

:class:`ValidationReport` holds exactly the fields of
:class:`kestrel.validation.schema.ValidationResult`, so :meth:`ValidationReport.to_json` writes a
document that :func:`kestrel.validation.schema.check_validation_result` accepts.

Determinism (D24): ``generated_at`` is the only wall-clock value. :meth:`ValidationReport.payload`
and :meth:`ValidationReport.payload_hash` leave it out, so two identical runs give the same
payload and the same hash whatever the time.

The run gate (:func:`latest_verdict`) only trusts a report whose ``config_fingerprint`` matches
the config about to run, so an old ``pass`` never vouches for changed parameters.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd

from kestrel.errors import ConfigError
from kestrel.logsetup import get_logger
from kestrel.validation.schema import (
    VALIDATION_SCHEMA_VERSION,
    Bootstrap,
    Checks,
    CostStress,
    DeflatedSharpe,
    LookaheadAudit,
    Memorisation,
    MonteCarlo,
    Sensitivity,
    Trials,
    ValidationResult,
    WalkForward,
    check_validation_result,
)
from kestrel.validation.trials import SOURCE_TEXT

log = get_logger(__name__)

SCHEMA_VERSION = VALIDATION_SCHEMA_VERSION
"""Version written by :class:`ValidationReport` (2)."""

REPORT_FILE_NAME = "validation.json"
"""File name the CLI writes next to each run's report."""

WALL_CLOCK_FIELDS: tuple[str, ...] = ("generated_at",)
"""Fields excluded from :meth:`ValidationReport.payload` (D24)."""


def utc_now_iso() -> str:
    """Current UTC time as an ISO 8601 string (the default ``generated_at``)."""
    return datetime.now(tz=UTC).isoformat()


def jsonable(obj: object) -> Any:
    """Plain JSON value: numpy scalars to Python, non-finite floats to ``None``, tuples to lists.

    Args:
        obj: Any nesting of mappings, sequences, numbers, strings, timestamps.

    Returns:
        A value ``json.dumps(..., allow_nan=False)`` accepts.
    """
    if obj is None or isinstance(obj, bool | str):
        return obj
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, int | np.integer):
        return int(obj)
    if isinstance(obj, float | np.floating):
        value = float(obj)
        return value if math.isfinite(value) else None
    if isinstance(obj, pd.Timestamp | datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple | np.ndarray):
        return [jsonable(v) for v in obj]
    return str(obj)


@dataclass
class ValidationReport:
    """The verdict and every check behind it (``validation.json``, schema version 2).

    Field for field the :class:`~kestrel.validation.schema.ValidationResult` shape; see
    ``docs/CONTRACTS.md`` for the meaning of each one.
    """

    schema_version: int
    run_id: str
    strategy: str
    market: str
    config_fingerprint: str
    params: dict[str, Any]
    quick: bool
    verdict: str
    reasons: list[str]
    checks: Checks
    walk_forward: WalkForward
    sensitivity: Sensitivity
    monte_carlo: MonteCarlo
    bootstrap: Bootstrap
    deflated_sharpe: DeflatedSharpe
    memorisation: Memorisation
    trials: Trials
    cost_stress: CostStress
    lookahead_audit: LookaheadAudit
    generated_at: str = field(default_factory=utc_now_iso)

    # ------------------------------------------------------------------ serialisation

    def to_dict(self) -> ValidationResult:
        """The whole document as plain JSON values (finite floats or ``None``)."""
        raw = {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "strategy": self.strategy,
            "market": self.market,
            "config_fingerprint": self.config_fingerprint,
            "params": self.params,
            "quick": self.quick,
            "verdict": self.verdict,
            "reasons": self.reasons,
            "checks": self.checks,
            "walk_forward": self.walk_forward,
            "sensitivity": self.sensitivity,
            "monte_carlo": self.monte_carlo,
            "bootstrap": self.bootstrap,
            "deflated_sharpe": self.deflated_sharpe,
            "memorisation": self.memorisation,
            "trials": self.trials,
            "cost_stress": self.cost_stress,
            "lookahead_audit": self.lookahead_audit,
            "generated_at": self.generated_at,
        }
        return cast(ValidationResult, jsonable(raw))

    def to_json(self) -> str:
        """Stable JSON of the whole document: sorted keys, two-space indent, no NaN."""
        return json.dumps(self.to_dict(), indent=2, sort_keys=True, allow_nan=False)

    def payload(self) -> dict[str, Any]:
        """The document without wall-clock fields: what determinism and hashes compare (D24)."""
        doc: dict[str, Any] = dict(self.to_dict())
        for key in WALL_CLOCK_FIELDS:
            doc.pop(key, None)
        return doc

    def payload_json(self) -> str:
        """Canonical JSON of :meth:`payload`: sorted keys, no whitespace, ASCII only."""
        return json.dumps(
            self.payload(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )

    def payload_hash(self) -> str:
        """SHA-256 hex digest of :meth:`payload_json`; equal for two identical runs."""
        return hashlib.sha256(self.payload_json().encode("ascii")).hexdigest()

    def trials_text(self) -> str:
        """One line naming the trial count and its source, for the CLI to print (plan item 4).

        Example: ``"n_trials 9 (from the trial ledger)"``.
        """
        source = self.trials["source"]
        text = f"n_trials {self.trials['n_trials']} ({SOURCE_TEXT.get(source, source)}"
        if self.trials["sharpe_variance"] is not None:
            text += f"; Sharpe variance {self.trials['sharpe_variance']:.6g} from the ledger"
        return text + ")"

    def problems(self) -> list[str]:
        """Schema problems of :meth:`to_dict` (empty when it matches schema version 2)."""
        return check_validation_result(self.to_dict())

    def save(self, path: Path | str) -> Path:
        """Write the report as UTF-8 JSON with Unix line endings.

        Args:
            path: Target file, usually ``reports/<run_id>/validation.json``; folders are created.

        Returns:
            The path written.

        Raises:
            ConfigError: If the report does not match the frozen schema (a bug, never written).
        """
        problems = self.problems()
        if problems:
            raise ConfigError("validation report does not match schema 2: " + "; ".join(problems))
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.to_json() + "\n", encoding="utf-8", newline="\n")
        return out

    @classmethod
    def from_dict(cls, doc: object, *, source: str = "<dict>") -> ValidationReport:
        """Build a report from a decoded ``validation.json``.

        Args:
            doc: The decoded document.
            source: Where it came from, for error messages.

        Returns:
            The report.

        Raises:
            ConfigError: If the document does not match schema version 2.
        """
        problems = check_validation_result(doc)
        if problems:
            raise ConfigError(
                f"{source}: not a schema {SCHEMA_VERSION} validation report: "
                + "; ".join(problems[:5])
            )
        data = cast(ValidationResult, doc)
        return cls(
            schema_version=data["schema_version"],
            run_id=data["run_id"],
            strategy=data["strategy"],
            market=data["market"],
            config_fingerprint=data["config_fingerprint"],
            params=dict(data["params"]),
            quick=data["quick"],
            verdict=data["verdict"],
            reasons=list(data["reasons"]),
            checks=data["checks"],
            walk_forward=data["walk_forward"],
            sensitivity=data["sensitivity"],
            monte_carlo=data["monte_carlo"],
            bootstrap=data["bootstrap"],
            deflated_sharpe=data["deflated_sharpe"],
            memorisation=data["memorisation"],
            trials=data["trials"],
            cost_stress=data["cost_stress"],
            lookahead_audit=data["lookahead_audit"],
            generated_at=data["generated_at"],
        )

    @classmethod
    def load(cls, path: Path | str) -> ValidationReport:
        """Read a report written by :meth:`save`.

        Args:
            path: The ``validation.json`` file.

        Returns:
            The report.

        Raises:
            ConfigError: If the file is unreadable, not JSON, or not schema version 2 (a schema 1
                file from before wave 3 is refused rather than half-read).
        """
        p = Path(path)
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"{p}: unreadable validation report: {exc}") from exc
        return cls.from_dict(doc, source=str(p))


def latest_verdict(
    strategy: str, market: str, reports_dir: Path, config_fingerprint: str
) -> ValidationReport | None:
    """Newest validation report for this strategy, market and exact config.

    Searches ``reports_dir`` recursively for ``validation.json``. A report counts only when its
    ``strategy``, ``market`` and ``config_fingerprint`` all match, so a ``pass`` recorded with
    other parameters (or any other config change) never vouches for this run. Files that cannot
    be read or do not match schema version 2 are skipped with a warning. The newest is the one
    with the latest ``generated_at``; ties go to the path that sorts last.

    Args:
        strategy: Strategy name.
        market: ``crypto`` or ``equities``.
        reports_dir: Folder holding ``<run_id>/validation.json`` files.
        config_fingerprint: :meth:`kestrel.config.RunConfig.fingerprint` of the config to run.

    Returns:
        The newest matching report, or ``None`` when there is none.
    """
    root = Path(reports_dir)
    if not root.is_dir():
        return None
    best: tuple[datetime, str, ValidationReport] | None = None
    for path in sorted(root.rglob(REPORT_FILE_NAME)):
        try:
            report = ValidationReport.load(path)
        except ConfigError as exc:
            log.warning("validation_report_skipped", path=str(path), reason=str(exc))
            continue
        if (
            report.strategy != strategy
            or report.market != market
            or report.config_fingerprint != config_fingerprint
        ):
            continue
        stamp = _parse_stamp(report.generated_at)
        key = (stamp, str(path))
        if best is None or key > (best[0], best[1]):
            best = (stamp, str(path), report)
    return best[2] if best is not None else None


def _parse_stamp(value: str) -> datetime:
    """``generated_at`` as an aware datetime; unparsable values sort first."""
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=UTC)
