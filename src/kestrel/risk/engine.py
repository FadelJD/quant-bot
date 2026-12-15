"""RiskEngine: explicit monitoring state, idempotent halts, and the targets-to-orders pipeline.

The engine has veto power. It is the only component allowed to flatten the book, which it does
by returning ``risk_exit`` orders; the caller (backtester or live runner) executes them. The
engine never executes anything itself.

Monitoring state is explicit: ``peak_equity``, ``sod_equity``, ``sod_date`` and ``last_equity``.
``on_equity`` rolls the day over when the mark's date differs from ``sod_date`` (UTC by default,
or the market's session zone, see :func:`session_tz_for`); the new day's start-of-day equity is
the last equity seen before the rollover. A daily-loss halt lifts at that rollover; every other
halt needs an explicit :meth:`RiskEngine.clear_halt`.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from kestrel.clock import ensure_utc
from kestrel.config import RiskConfig
from kestrel.errors import ConfigError, DataError
from kestrel.risk.breach import BREACH_KINDS, Breach, BreachKind
from kestrel.risk.limits import LimitReport, apply_limits
from kestrel.types import MarketMeta, OrderIntent

STATE_SCHEMA_VERSION = 1
"""Version of the :meth:`RiskEngine.state` dictionary."""

EQUITIES_SESSION_TZ = "America/New_York"
"""Zone whose calendar date is the US equities trading day (regular and extended hours)."""


def session_tz_for(market: str) -> str | None:
    """The zone a market's trading day follows: New York for equities, None (UTC) otherwise.

    Pass it as ``RiskEngine(..., session_tz=session_tz_for(cfg.market))`` for a session rollover.
    """
    return EQUITIES_SESSION_TZ if market == "equities" else None


@dataclass(frozen=True)
class HaltState:
    """Whether trading is halted, why, and which kind of breach caused it."""

    halted: bool
    reason: str = ""
    since: datetime | None = None
    until_next_day: bool = False
    kind: BreachKind | None = None

    @property
    def active(self) -> bool:
        """Alias for ``halted``."""
        return self.halted


def _finite(value: float, what: str) -> float:
    """``value`` as a float, or :class:`DataError` when it is not a finite number."""
    out = float(value)
    if not math.isfinite(out):
        raise DataError(f"{what} is not a finite number: {value!r}")
    return out


def _kind(value: object) -> BreachKind | None:
    for k in BREACH_KINDS:
        if value == k:
            return k
    if value is None:
        return None
    raise ValueError(f"unknown breach kind in risk state: {value!r}")


class RiskEngine:
    """Sizing, limits and halts for one run, used identically by the backtester and the live loop.

    Attributes:
        cfg: Risk config.
        session_tz: Zone of the trading day, or None for UTC.
        peak_equity: Highest equity seen (restarted by a resume, see :meth:`clear_halt`).
        sod_equity: Start-of-day equity: the last equity seen before the current day began.
        sod_date: The current trading day, or None before the first mark.
        last_equity: The latest equity seen.
        consecutive_adapter_errors: Current adapter error streak.
        stale_skips: Bars skipped as stale (maintained by the caller).
        breaches: ``(ts, reason)`` of every halt, oldest first (read by the backtester).
        breach_log: The same halts as :class:`Breach` values.
        clamped_shorts: Negative target weights clamped to zero so far.
    """

    def __init__(
        self, cfg: RiskConfig, *, initial_equity: float, session_tz: str | None = None
    ) -> None:
        """Create an engine whose peak, start-of-day and last equity start at ``initial_equity``.

        Args:
            cfg: Risk config.
            initial_equity: Equity before the first mark (the first day's start-of-day equity).
            session_tz: IANA zone whose calendar date defines the trading day (for example
                :data:`EQUITIES_SESSION_TZ`); None rolls the day over at midnight UTC.

        Raises:
            ConfigError: If ``session_tz`` is not a known zone.
            DataError: If ``initial_equity`` is not a finite number (a NaN peak would switch the
                drawdown limit off for the whole run).
        """
        self.cfg = cfg
        self.session_tz = session_tz
        try:
            self._zone = ZoneInfo(session_tz) if session_tz else None
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ConfigError(f"unknown session time zone {session_tz!r}") from exc
        start = _finite(initial_equity, "initial equity")
        self.peak_equity = start
        self.sod_equity = start
        self.sod_date: date | None = None
        self.last_equity = start
        self._halt = HaltState(False)
        self.consecutive_adapter_errors = 0
        self.stale_skips = 0
        self.breaches: list[tuple[datetime, str]] = []
        self.breach_log: list[Breach] = []
        self.clamped_shorts = 0

    # ------------------------------------------------------------------ config views

    @property
    def enforce_backtest_halts(self) -> bool:
        """Whether a backtest should flatten and stop on a breach (``risk.backtest_halts``).

        ``record`` (the default) turns breaches into events and keeps trading; ``enforce``
        behaves as the live loop does.
        """
        return self.cfg.backtest_halts == "enforce"

    def required_features(self) -> list[str]:
        """Features whose last value the caller must pass as ``vols`` (``vol_target`` only)."""
        return [f"vol_{self.cfg.vol_lookback}"] if self.cfg.sizing == "vol_target" else []

    def day_of(self, ts: datetime) -> date:
        """The trading day ``ts`` belongs to: its UTC date, or its date in ``session_tz``."""
        t = ensure_utc(ts)
        return (t.astimezone(self._zone) if self._zone is not None else t).date()

    # ------------------------------------------------------------------ halt state

    @property
    def halt(self) -> HaltState:
        """Current halt state."""
        return self._halt

    def _trip(self, breach: Breach) -> bool:
        """Halt with ``breach``. Returns True if this changed the state.

        Already halted: nothing changes, so a second breach never produces a second set of flatten
        orders. The one exception is an escalation: a halt that would lift by itself at the next
        day (daily loss) becomes one that needs an explicit resume when such a breach arrives.
        """
        if self._halt.halted and not (self._halt.until_next_day and not breach.until_next_day):
            return False
        self._halt = HaltState(True, breach.reason, breach.ts, breach.until_next_day, breach.kind)
        self.breaches.append((breach.ts, breach.reason))
        self.breach_log.append(breach)
        return True

    def set_halt(
        self,
        reason: str,
        ts: datetime,
        *,
        until_next_day: bool = False,
        kind: BreachKind = "manual",
    ) -> bool:
        """Halt. Returns True if this call changed the state (so flattening happens once).

        Args:
            reason: Human-readable reason (the kind's name when empty).
            ts: When (UTC).
            until_next_day: Lift by itself at the next day rollover.
            kind: Breach kind to record.
        """
        return self._trip(Breach(kind, reason or kind, ts, until_next_day))

    def manual_halt(self, reason: str, ts: datetime) -> Breach | None:
        """A person's halt (``kestrel halt``, ``/halt``): the breach, or None if already halted.

        The caller flattens (see :meth:`flatten_orders`) only when a breach comes back.
        """
        breach = Breach("manual", reason or "manual halt", ts)
        return breach if self._trip(breach) else None

    def clear_halt(self) -> None:
        """Resume trading (the backtester in ``record`` mode, or the owner's resume).

        A resume re-arms the equity limits that are still breached at the latest equity, from that
        equity: the drawdown peak and the start-of-day equity restart there. Without this, a
        resume while still below a limit would halt again on the next mark and could never take
        effect. Limits that are not breached keep their reference. The adapter error streak
        restarts at zero. Does nothing when not halted.
        """
        if not self._halt.halted:
            return
        eq = self.last_equity
        if self.peak_equity > 0 and eq / self.peak_equity - 1.0 <= -self.cfg.max_drawdown:
            self.peak_equity = eq
        if self.sod_equity > 0 and eq / self.sod_equity - 1.0 <= -self.cfg.max_daily_loss:
            self.sod_equity = eq
        self.consecutive_adapter_errors = 0
        self._halt = HaltState(False)

    def flatten_orders(
        self, positions: Mapping[str, float], prices: Mapping[str, float]
    ) -> list[OrderIntent]:
        """``risk_exit`` market sells for every open long position.

        Nothing to sell returns an empty list. A position without a usable reference price is
        still sold, with ``est_price`` 0.0: a halt never leaves a position open for want of a
        price. The engine never executes these; the caller does, once per halt (act only when
        :meth:`on_equity`, :meth:`on_adapter_error` or :meth:`manual_halt` returns a breach).

        Args:
            positions: Symbol -> current quantity.
            prices: Symbol -> reference price (last close).

        Returns:
            One sell per open position, sorted by symbol.
        """
        out: list[OrderIntent] = []
        for s, q in sorted(positions.items()):
            if q > 0:
                p = prices.get(s)
                est = float(p) if p is not None and math.isfinite(p) and p > 0 else 0.0
                out.append(OrderIntent(s, "sell", float(q), est, "risk_exit"))
        return out

    # ------------------------------------------------------------------ monitoring

    def on_equity(self, ts: datetime, equity: float) -> Breach | None:
        """Mark equity at ``ts``; return a breach if this mark halts trading.

        Rolls the day over first when ``ts`` falls on a new trading day: start-of-day equity
        becomes the last equity seen before this mark, and a daily-loss halt lifts. Then updates
        the peak and checks the limits, drawdown first: a drawdown halt needs an explicit
        resume, a daily-loss halt lifts at the next rollover. While halted, a further breach
        returns None (one halt, one set of flatten orders) unless it escalates a daily-loss halt
        to one that needs a resume.

        Args:
            ts: Mark time (timezone-aware).
            equity: Equity at ``ts``.

        Returns:
            The breach that halted trading on this mark, or None.

        Raises:
            DataError: If ``equity`` is not a finite number (the state is left untouched).
        """
        t = ensure_utc(ts)
        eq = float(equity)
        if not math.isfinite(eq):
            raise DataError(f"equity at {t.isoformat()} is not a finite number: {equity!r}")
        day = self.day_of(t)
        if day != self.sod_date:
            self.sod_date = day
            self.sod_equity = self.last_equity
            if self._halt.halted and self._halt.until_next_day:
                self._halt = HaltState(False)
        self.peak_equity = max(self.peak_equity, eq)
        self.last_equity = eq
        return self._check_limits(t, eq)

    def _check_limits(self, t: datetime, eq: float) -> Breach | None:
        cfg = self.cfg
        if self.peak_equity > 0 and eq / self.peak_equity - 1.0 <= -cfg.max_drawdown:
            dd = eq / self.peak_equity - 1.0
            breach = Breach("drawdown", f"drawdown {dd:.2%} exceeds {cfg.max_drawdown:.0%}", t)
            return breach if self._trip(breach) else None
        if self.sod_equity > 0 and eq / self.sod_equity - 1.0 <= -cfg.max_daily_loss:
            loss = eq / self.sod_equity - 1.0
            breach = Breach(
                "daily_loss",
                f"daily loss {loss:.2%} exceeds {cfg.max_daily_loss:.0%}",
                t,
                until_next_day=True,
            )
            return breach if self._trip(breach) else None
        return None

    def record_equity(self, equity: float) -> None:
        """Set the latest equity without checking limits (seeding after a start or restart).

        :meth:`on_equity` already records every mark, so calling this right after it is harmless.

        Raises:
            DataError: If ``equity`` is not a finite number (the state is left untouched).
        """
        self.last_equity = _finite(equity, "recorded equity")

    def on_adapter_error(self, ts: datetime) -> Breach | None:
        """Count a consecutive adapter error; return a breach when the streak reaches the limit.

        The breach's ``flattens`` is False: the spec halts and notifies on an error streak.
        """
        self.consecutive_adapter_errors += 1
        n = self.consecutive_adapter_errors
        if n < self.cfg.max_consecutive_adapter_errors:
            return None
        breach = Breach("adapter_errors", f"{n} consecutive adapter errors", ts)
        return breach if self._trip(breach) else None

    def on_adapter_ok(self) -> None:
        """Reset the adapter error streak."""
        self.consecutive_adapter_errors = 0

    def is_stale(self, last_bar_ts: datetime, now: datetime, bar_seconds: int) -> bool:
        """Whether the newest bar is older than ``stale_data_bars`` bar lengths (default 2).

        Bar timestamps are open times, so a bar's data is as fresh as its close at
        ``last_bar_ts + bar_seconds``; the bar is stale when that close is more than
        ``stale_data_bars * bar_seconds`` before ``now``.
        """
        age = (ensure_utc(now) - ensure_utc(last_bar_ts)).total_seconds() - bar_seconds
        return age > self.cfg.stale_data_bars * bar_seconds

    # ------------------------------------------------------------------ orders

    def targets_to_orders(
        self,
        targets: Mapping[str, float],
        *,
        equity: float,
        positions: Mapping[str, float],
        prices: Mapping[str, float],
        meta: Mapping[str, MarketMeta],
        vols: Mapping[str, float] | None = None,
        reason: str = "signal",
    ) -> tuple[list[OrderIntent], LimitReport]:
        """Run the limits pipeline (:func:`kestrel.risk.limits.apply_limits`); empty while halted.

        Args:
            targets: Strategy target weights.
            equity: Current equity.
            positions: Symbol -> current quantity.
            prices: Symbol -> reference price (last close).
            meta: Symbol -> market metadata.
            vols: Annualised realised volatility per symbol, for ``vol_target`` sizing.
            reason: Order reason label.

        Returns:
            The approved orders and the report of what the limits changed.
        """
        if self._halt.halted:
            report = LimitReport()
            report.notes.append(f"halted: {self._halt.reason}")
            return [], report
        orders, report = apply_limits(
            targets,
            equity=equity,
            positions=positions,
            prices=prices,
            meta=meta,
            cfg=self.cfg,
            reason=reason,
            vols=vols,
        )
        self.clamped_shorts += report.clamped_shorts
        return orders, report

    # ------------------------------------------------------------------ persistence

    def state(self) -> dict[str, Any]:
        """The monitoring and halt state as JSON-ready data (see :meth:`load_state`)."""
        h = self._halt
        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "peak_equity": self.peak_equity,
            "sod_equity": self.sod_equity,
            "sod_date": self.sod_date.isoformat() if self.sod_date else None,
            "last_equity": self.last_equity,
            "halt": {
                "halted": h.halted,
                "kind": h.kind,
                "reason": h.reason,
                "since": h.since.isoformat() if h.since else None,
                "until_next_day": h.until_next_day,
            },
            "consecutive_adapter_errors": self.consecutive_adapter_errors,
            "stale_skips": self.stale_skips,
            "clamped_shorts": self.clamped_shorts,
            "breaches": [b.to_dict() for b in self.breach_log],
        }

    def load_state(self, state: Mapping[str, Any]) -> None:
        """Restore what :meth:`state` returned, so a restart keeps peak and start-of-day equity.

        Args:
            state: A dictionary from :meth:`state`, possibly through JSON.

        Raises:
            ValueError: If the schema version is not :data:`STATE_SCHEMA_VERSION`, or a field is
                missing or malformed (an equity that is not finite included). Nothing is changed
                in that case.
        """
        version = state.get("schema_version")
        if version != STATE_SCHEMA_VERSION:
            raise ValueError(f"risk state schema_version {version!r} is not {STATE_SCHEMA_VERSION}")
        # Parse every field before changing anything, so a bad one leaves the engine as it was.
        try:
            h = state.get("halt") or {}
            since = h.get("since")
            halt = (
                HaltState(
                    True,
                    str(h.get("reason", "")),
                    ensure_utc(datetime.fromisoformat(str(since))) if since else None,
                    bool(h.get("until_next_day", False)),
                    _kind(h.get("kind")),
                )
                if h.get("halted")
                else HaltState(False)
            )
            sod_date = state.get("sod_date")
            day = date.fromisoformat(str(sod_date)) if sod_date else None
            log = [Breach.from_dict(dict(b)) for b in state.get("breaches", [])]
            peak, sod, last = (
                float(state[k]) for k in ("peak_equity", "sod_equity", "last_equity")
            )
            streak, skips, shorts = (
                int(state.get(k, 0))
                for k in ("consecutive_adapter_errors", "stale_skips", "clamped_shorts")
            )
        except (KeyError, TypeError, ValueError, AttributeError, ConfigError) as exc:
            raise ValueError(f"malformed risk state: {exc}") from exc
        if not all(math.isfinite(v) for v in (peak, sod, last)):
            raise ValueError(f"risk state equity is not finite: {peak}, {sod}, {last}")
        self.peak_equity, self.sod_equity, self.last_equity = peak, sod, last
        self.sod_date = day
        self._halt = halt
        self.consecutive_adapter_errors = streak
        self.stale_skips = skips
        self.clamped_shorts = shorts
        self.breach_log = log
        self.breaches = [(b.ts, b.reason) for b in log]
