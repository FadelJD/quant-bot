"""The kill switch: set ``HALTED`` with the reason, cancel open orders, flatten, notify.

Halting and flattening are separate on purpose (D13):

- :func:`request_halt` only sets the flag. ``kestrel halt`` and Telegram's ``/halt`` use it; it
  must be quick and safe on any thread or process. The running loop sees the flag at step 2 of
  its next cycle and flattens then.
- :meth:`KillSwitch.halt` sets the flag atomically (a second call, here or in another process,
  returns False and does nothing), notifies, and flattens unless the breach kind does not flatten
  (an adapter error streak halts and notifies only, spec section 11).
- :meth:`KillSwitch.flatten` cancels open orders on universe symbols and market-sells every
  universe position. Flatten orders use deterministic client ids derived from the halt's start
  time and symbol, ``kst-<strategy>-<symbol>-<halt time>-9000``, then ``-9001`` only once the
  previous one is terminal. Repeating a flatten (another cycle, a restart, another process)
  re-sends the same id, which the broker de-duplicates, so it can never double-sell.
- :func:`resume_halt` / :meth:`KillSwitch.resume` clear the flag only when the reason is typed
  back (case and spacing do not matter).
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from kestrel.clock import Clock, ensure_utc
from kestrel.errors import AdapterError
from kestrel.execution.money import to_decimal
from kestrel.execution.protocol import MarketAdapter, Order, OrderRequest
from kestrel.execution.safety import CLIENT_ID_PREFIX, client_order_id, client_order_id_matches
from kestrel.live.orders import fill_row, is_terminal, order_row, poll_orders
from kestrel.live.state import StateStore
from kestrel.logsetup import get_logger
from kestrel.notify.base import Alert, Notifier
from kestrel.risk.breach import Breach

log = get_logger(__name__)

FLATTEN_SEQ_BASE = 9000
"""First sequence number of flatten orders (signal orders use 0, 1, 2 ...)."""
FLATTEN_SEQ_MAX = 9999


def request_halt(store: StateStore, reason: str, now: datetime) -> bool:
    """Set the halt flag only (``kestrel halt``, Telegram ``/halt``); the loop flattens.

    Args:
        store: A writable store on the loop's database.
        reason: Why; typed back to resume.
        now: When (UTC).

    Returns:
        True when this call set the flag; False when a halt was already active.
    """
    ok = store.try_halt(reason, ensure_utc(now), kind="manual")
    log.critical("halt_requested", reason=reason, set=ok)
    return ok


def resume_halt(store: StateStore, confirmation: str) -> bool:
    """Clear the flag only when ``confirmation`` matches the active reason.

    The loop re-arms its risk limits at its next cycle (``RiskEngine.clear_halt``).

    Returns:
        Whether the store is now not halted.
    """
    ok = store.resume(confirmation)
    if ok:
        log.warning("resumed")
    else:
        log.warning("resume_refused")
    return ok


@dataclass
class FlattenResult:
    """What one flatten did: rows for the store and a short account."""

    orders: list[dict[str, Any]] = field(default_factory=list)
    fills: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    submitted: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        """Whether anything was cancelled, submitted or filled."""
        return bool(self.cancelled or self.submitted or self.fills)


class KillSwitch:
    """``halt(reason)`` writes the flag and flattens; ``flatten()`` sells every position once."""

    def __init__(
        self,
        adapter: MarketAdapter,
        store: StateStore,
        notifier: Notifier,
        clock: Clock,
        *,
        strategy: str,
        universe: Collection[str] | None = None,
        run_id: str | None = None,
        order_timeout_s: float = 60.0,
        poll_interval_s: float = 2.0,
    ) -> None:
        """Bind to one adapter, store and notifier.

        Args:
            adapter: The broker.
            store: The loop's state store (the flag is the cross-process guard).
            notifier: Where the halt alert goes.
            clock: Time source.
            strategy: Strategy name (part of the flatten client ids).
            universe: Symbols kestrel trades; only these are cancelled and flattened. None
                flattens every position the broker reports.
            run_id: Run the rows belong to when :meth:`halt` records them itself.
            order_timeout_s: Seconds to wait for a flatten order before cancelling it.
            poll_interval_s: Seconds between polls.
        """
        self.adapter = adapter
        self.store = store
        self.notifier = notifier
        self.clock = clock
        self.strategy = strategy
        self.universe = frozenset(universe) if universe is not None else None
        self.run_id = run_id or f"{strategy}-halt"
        self.order_timeout_s = order_timeout_s
        self.poll_interval_s = poll_interval_s
        self.flatten_count = 0
        """Flatten orders submitted by this object (a repeat of the same id is not counted)."""

    # ------------------------------------------------------------------ halt and resume

    def halt(
        self, reason: str | Breach, bar_ts: datetime | None = None, *, flatten: bool = True
    ) -> bool:
        """Set the flag, notify and (unless told not to, or the breach does not) flatten.

        Args:
            reason: A :class:`~kestrel.risk.breach.Breach` or a plain reason (a manual halt).
            bar_ts: Bar the flatten rows belong to.
            flatten: Flatten now and record the rows here. The runner passes False and flattens
                at step 2 of the cycle, so there is one flatten path for every halt.

        Returns:
            True when this call halted; False when a halt was already active (nothing is sent,
            except that a daily-loss halt escalates to one that needs a resume).
        """
        now = self.clock.now()
        if isinstance(reason, Breach):
            kind: str = reason.kind
            until_next_day = reason.until_next_day
            flattens = reason.flattens
            text = reason.reason
        else:
            kind, until_next_day, flattens, text = "manual", False, True, str(reason)
        if not self.store.try_halt(text, now, kind=kind, until_next_day=until_next_day):
            if not until_next_day and self.store.escalate_halt(text, now, kind=kind):
                log.critical("halt_escalated", reason=text, kind=kind)
                return False
            log.info("halt_already_active", reason=self.store.get_halt()["reason"])
            return False
        log.critical("halt", reason=text, kind=kind)
        body = f"reason: {text}\nkind: {kind}"
        if flattens:
            body += "\nopen orders are cancelled and every position is sold"
        else:
            body += "\npositions are kept (an adapter error streak halts without selling)"
        body += f"\nresume by typing the reason back: /resume {text}"
        self.notifier.send(Alert("halt", "kestrel halted", body, severity="critical"))
        if flatten and flattens:
            result = self.flatten(bar_ts)
            try:
                self.store.record_execution(
                    self.run_id,
                    orders=result.orders,
                    fills=result.fills,
                    events=result.events,
                    bar_ts=bar_ts,
                )
            except Exception as exc:  # noqa: BLE001 - the flatten itself already happened
                log.error("halt_record_failed", error=type(exc).__name__)
        return True

    def resume(self, confirmation: str) -> bool:
        """Clear the halt only if ``confirmation`` matches the halt reason."""
        return resume_halt(self.store, confirmation)

    # ------------------------------------------------------------------ flatten

    def _in_universe(self, symbol: str) -> bool:
        return self.universe is None or symbol in self.universe

    def _episode(self) -> datetime:
        since = self.store.get_halt().get("since")
        return ensure_utc(datetime.fromisoformat(str(since))) if since else self.clock.now()

    def flatten_client_id(
        self, symbol: str, episode: datetime, *, cancelled: Collection[str] = ()
    ) -> tuple[str, dict[str, Any] | None]:
        """The id for the next flatten order of ``symbol`` in the halt that began at ``episode``.

        The first id not yet used, or the stored one still open; a terminal one (or one in
        ``cancelled``, cancelled a moment ago) moves on to the next sequence number.

        Returns:
            ``(client id, stored row or None)``.
        """
        for n in range(FLATTEN_SEQ_BASE, FLATTEN_SEQ_MAX + 1):
            cid = client_order_id(self.strategy, symbol, episode, n)
            stored = self.store.order(cid)
            if stored is None:
                return cid, None
            done = is_terminal(str(stored["status"])) or any(
                client_order_id_matches(cid, c) for c in cancelled
            )
            if not done:
                return cid, stored
        raise AdapterError(  # pragma: no cover - 1 000 flatten orders for one symbol in one halt
            f"too many flatten attempts for {symbol}"
        )

    def flatten(self, bar_ts: datetime | None = None) -> FlattenResult:
        """Cancel open orders on universe symbols, market-sell every universe position, poll.

        Errors are collected, never raised: a halt must do as much as it can.

        Args:
            bar_ts: Bar the rows belong to.

        Returns:
            Rows for the store (the caller writes them) and what happened.
        """
        result = FlattenResult()
        now = self.clock.now()
        episode = self._episode()
        stored_open = self.store.open_orders()
        try:
            broker_open = self.adapter.get_open_orders()
        except AdapterError as exc:
            broker_open = []
            result.errors.append(f"get_open_orders: {exc}")
        for o in broker_open:
            ours = o.client_order_id.startswith(CLIENT_ID_PREFIX)
            if not (self._in_universe(o.symbol) or ours):
                continue
            try:
                self.adapter.cancel_order(o.order_id)
                final = self.adapter.get_order(o.order_id)
            except AdapterError as exc:
                result.errors.append(f"cancel {o.client_order_id}: {exc}")
                continue
            result.cancelled.append(o.client_order_id)
            match = next(
                (
                    r
                    for r in stored_open
                    if client_order_id_matches(r["client_order_id"], o.client_order_id)
                ),
                None,
            )
            if match is not None:
                cid = str(match["client_order_id"])
                result.orders.append(
                    order_row(
                        final,
                        client_order_id=cid,
                        reason=str(match.get("reason") or "signal"),
                        bar_ts=None,
                    )
                    | {"bar_ts": match["bar_ts"], "run_id": match["run_id"]}
                )
                fill = fill_row(
                    final,
                    client_order_id=cid,
                    reason=str(match.get("reason") or "signal"),
                    already_filled=match["filled_qty"],
                    already_fee=match["fee"],
                    bar_ts=bar_ts,
                )
                if fill is not None:
                    result.fills.append(fill)
        try:
            positions = [p for p in self.adapter.get_positions() if p.qty > 0]
        except AdapterError as exc:
            positions = []
            result.errors.append(f"get_positions: {exc}")
        submitted: list[tuple[str, Order, dict[str, Any] | None]] = []
        for p in sorted(positions, key=lambda x: x.symbol):
            if not self._in_universe(p.symbol):
                result.events.append(
                    {
                        "ts": now.isoformat(),
                        "type": "flatten_skipped",
                        "symbol": p.symbol,
                        "note": "not in the universe",
                    }
                )
                continue
            cid, stored = self.flatten_client_id(p.symbol, episode, cancelled=result.cancelled)
            try:
                if stored is not None and stored.get("order_id"):
                    order = self.adapter.get_order(str(stored["order_id"]))
                else:
                    order = self.adapter.place_order(
                        OrderRequest(p.symbol, "sell", to_decimal(p.qty), cid)
                    )
                    self.flatten_count += 1
            except AdapterError as exc:
                result.errors.append(f"flatten {p.symbol}: {exc}")
                continue
            result.submitted.append(cid)
            submitted.append((cid, order, stored))
        if submitted:
            outcome = poll_orders(
                self.adapter,
                self.clock,
                [o for _, o, _ in submitted],
                timeout_s=self.order_timeout_s,
                interval_s=self.poll_interval_s,
            )
            result.errors.extend(outcome.errors)
            for (cid, _, stored), final in zip(submitted, outcome.orders, strict=True):
                result.orders.append(
                    order_row(final, client_order_id=cid, reason="risk_exit", bar_ts=bar_ts)
                )
                fill = fill_row(
                    final,
                    client_order_id=cid,
                    reason="risk_exit",
                    already_filled=stored["filled_qty"] if stored else Decimal(0),
                    already_fee=stored["fee"] if stored else Decimal(0),
                    bar_ts=bar_ts,
                )
                if fill is not None:
                    result.fills.append(fill)
        for err in result.errors:
            log.error("halt_flatten_problem", error=err)
        result.events.append(
            {
                "ts": now.isoformat(),
                "type": "flatten",
                "halt_since": episode.isoformat(),
                "cancelled": result.cancelled,
                "submitted": result.submitted,
                "errors": result.errors,
            }
        )
        return result
