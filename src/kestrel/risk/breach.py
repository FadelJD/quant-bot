"""``Breach``: a hard limit that fired, as a value callers read by field instead of parsing text."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Self, get_args

from kestrel.clock import ensure_utc

BreachKind = Literal["daily_loss", "drawdown", "adapter_errors", "manual"]
"""What fired: the daily-loss limit, the drawdown limit, the adapter error streak, or a person."""

BREACH_KINDS: tuple[BreachKind, ...] = get_args(BreachKind)

_FLATTENS: frozenset[BreachKind] = frozenset({"daily_loss", "drawdown", "manual"})
"""Kinds whose halt flattens the book (spec section 11); an adapter error streak halts only."""


@dataclass(frozen=True)
class Breach(str):
    """A hard limit that fired at ``ts``.

    It is a frozen dataclass and also a ``str`` whose value is ``reason``: ``str(breach)`` is the
    human-readable reason, the value is always truthy, and code written for the old
    ``str | None`` return of ``RiskEngine.on_equity`` keeps working unchanged. New code reads the
    fields and never parses the text.

    Attributes:
        kind: One of :data:`BREACH_KINDS`.
        reason: Human-readable reason, never empty.
        ts: When the limit fired (UTC).
        until_next_day: True when the halt lifts by itself at the next day rollover (daily loss);
            False when it needs an explicit resume.
    """

    kind: BreachKind
    reason: str
    ts: datetime
    until_next_day: bool = False

    def __new__(
        cls, kind: BreachKind, reason: str, ts: datetime, until_next_day: bool = False
    ) -> Self:
        """Build the string part from ``reason``; the dataclass ``__init__`` sets the fields."""
        if kind not in BREACH_KINDS:
            raise ValueError(f"unknown breach kind {kind!r}; expected one of {BREACH_KINDS}")
        if not reason:
            raise ValueError("a breach needs a non-empty reason")
        return super().__new__(cls, reason)

    def __post_init__(self) -> None:
        """Normalise ``ts`` to UTC."""
        object.__setattr__(self, "ts", ensure_utc(self.ts))

    def __str__(self) -> str:
        """The human-readable reason."""
        return self.reason

    def __bool__(self) -> bool:
        """Always true, so ``if breach:`` reads naturally."""
        return True

    def __reduce__(self) -> tuple[type[Breach], tuple[BreachKind, str, datetime, bool]]:
        """Pickle and copy by fields (``str`` would otherwise rebuild from the reason alone)."""
        return (type(self), (self.kind, self.reason, self.ts, self.until_next_day))

    @property
    def flattens(self) -> bool:
        """Whether this halt flattens the book: every kind except an adapter error streak."""
        return self.kind in _FLATTENS

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready form."""
        return {
            "kind": self.kind,
            "reason": self.reason,
            "ts": self.ts.isoformat(),
            "until_next_day": self.until_next_day,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Breach:
        """Inverse of :meth:`to_dict`."""
        return cls(
            d["kind"],
            str(d["reason"]),
            datetime.fromisoformat(str(d["ts"])),
            bool(d.get("until_next_day", False)),
        )
