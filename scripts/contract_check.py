"""Contract check against the real paper endpoints. For the owner's machine only, never CI.

Runs only when ``KESTREL_INTEGRATION=1`` and the adapter's paper or testnet keys are present in
the environment or ``.env``. Without them it prints why it skipped and exits 0, touching nothing.
Every adapter is built through ``kestrel.execution.build_adapter``, so the paper-only safety gate
applies exactly as in ``kestrel run``; there is no way to point this script at a live endpoint.

What it does, printing one PASS, FAIL or SKIP line per call:

1. Read-only calls: ``is_open``, ``next_open``, ``market_meta``, ``get_quote``, ``get_balance``,
   ``get_positions``, ``get_open_orders``, ``get_bars``.
2. One tiny order:
   - ccxt (testnet): a limit buy far below the market (half the bid) so it rests, then the same
     request again (must return the same order: idempotency), ``get_order``, ``get_open_orders``
     contains it, ``cancel_order``, and ``get_order`` reports it cancelled.
   - alpaca (paper): a market buy worth about $2 (equities only while the market is open), the
     same request again (same order), poll until terminal, cancel if still open, then sell the
     filled quantity back so the paper account ends flat.

Usage. PowerShell:

    $env:KESTREL_INTEGRATION = "1"
    uv run python scripts/contract_check.py --adapter ccxt
    uv run python scripts/contract_check.py --adapter alpaca --symbol AAPL

bash:

    export KESTREL_INTEGRATION=1
    uv run python scripts/contract_check.py --adapter ccxt
    uv run python scripts/contract_check.py --adapter alpaca --symbol AAPL

Wave 5 wraps :func:`run_contract` as the ``contract`` pytest marker. Owner: plan 02e.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_UP, Decimal
from pathlib import Path

from kestrel.clock import RealClock
from kestrel.config import RunConfig, Secrets, load_run_config, template_dir
from kestrel.errors import KestrelError
from kestrel.execution import (
    MarketAdapter,
    Order,
    OrderRequest,
    build_adapter,
    client_order_id,
    to_decimal,
)

KEYS: Mapping[str, tuple[str, str]] = {
    "ccxt": ("kestrel_ccxt_api_key", "kestrel_ccxt_secret"),
    "alpaca": ("apca_api_key_id", "apca_api_secret_key"),
}
DEFAULT_CONFIG: Mapping[str, str] = {"ccxt": "paper_crypto.yaml", "alpaca": "paper_equities.yaml"}
DEFAULT_SYMBOL: Mapping[str, str] = {"ccxt": "BTC/USDT", "alpaca": "AAPL"}
ALPACA_ORDER_USD = Decimal(2)
POLL_SECONDS = 30


@dataclass(frozen=True)
class Result:
    """One contract call's outcome."""

    name: str
    status: str  # PASS, FAIL or SKIP
    detail: str


def enabled(kind: str, env: Mapping[str, str], secrets: Secrets) -> tuple[bool, str]:
    """Whether the contract check may run for ``kind``, and why not when it may not.

    Args:
        kind: ``ccxt`` or ``alpaca``.
        env: Process environment.
        secrets: Loaded secrets (presence only is read).

    Returns:
        ``(True, "")`` or ``(False, reason)``.
    """
    if env.get("KESTREL_INTEGRATION") != "1":
        return False, "KESTREL_INTEGRATION is not 1"
    if kind not in KEYS:
        return False, f"unknown adapter {kind!r}"
    missing = [name.upper() for name in KEYS[kind] if not secrets.has(name)]
    if missing:
        return False, f"missing {' and '.join(missing)}"
    return True, ""


def _check(results: list[Result], name: str, fn: Callable[[], str]) -> bool:
    try:
        detail = fn()
    except (KestrelError, AssertionError) as exc:
        results.append(Result(name, "FAIL", f"{type(exc).__name__}: {exc}"))
        return False
    results.append(Result(name, "PASS", detail))
    return True


def _order_line(o: Order) -> str:
    return f"{o.order_id} {o.status} filled {o.filled_qty}/{o.qty}"


def run_contract(adapter: MarketAdapter, symbol: str, *, place_order: bool = True) -> list[Result]:
    """Run the read-only calls and, optionally, the tiny-order round trip.

    Args:
        adapter: A paper or sandbox adapter from :func:`kestrel.execution.build_adapter`.
        symbol: Liquid symbol to quote and trade.
        place_order: Whether to place the tiny order.

    Returns:
        One result per call.
    """
    results: list[Result] = []
    now = datetime.now(tz=UTC)
    _check(results, "is_open", lambda: f"{adapter.is_open(now)}")
    _check(results, "next_open", lambda: adapter.next_open(now).isoformat())
    _check(results, "market_meta", lambda: repr(adapter.market_meta(symbol)))
    _check(results, "get_quote", lambda: repr(adapter.get_quote(symbol)))
    _check(results, "get_balance", lambda: repr(adapter.get_balance()))
    _check(results, "get_positions", lambda: f"{len(adapter.get_positions())} positions")
    _check(results, "get_open_orders", lambda: f"{len(adapter.get_open_orders())} open orders")
    _check(
        results,
        "get_bars",
        lambda: f"{len(adapter.get_bars(symbol, '1d', now - timedelta(days=10), now))} bars",
    )
    if not place_order:
        results.append(Result("order", "SKIP", "--no-order given"))
        return results
    if adapter.name.startswith("ccxt:"):
        _ccxt_round_trip(adapter, symbol, results)
    else:
        _alpaca_round_trip(adapter, symbol, results)
    return results


def _ccxt_round_trip(adapter: MarketAdapter, symbol: str, results: list[Result]) -> None:
    meta = adapter.market_meta(symbol)
    quote = adapter.get_quote(symbol)
    price = to_decimal(quote.bid / 2, meta.tick_size)
    notional = to_decimal(meta.min_notional) * Decimal("1.5")
    qty = to_decimal(notional / price, meta.lot_step, rounding=ROUND_UP)
    cid = client_order_id("contract", symbol, datetime.now(tz=UTC), 0)
    req = OrderRequest(symbol, "buy", qty, cid, order_type="limit", limit_price=price)
    placed: list[Order] = []

    def place() -> str:
        placed.append(adapter.place_order(req))
        return _order_line(placed[0])

    if not _check(results, "place_order (resting limit)", place):
        return
    first = placed[0]

    def again() -> str:
        second = adapter.place_order(req)
        assert second.order_id == first.order_id, f"second order {second.order_id}"
        return f"same order {second.order_id}"

    _check(results, "place_order again (idempotent)", again)
    _check(results, "get_order", lambda: _order_line(adapter.get_order(first.order_id)))

    def listed() -> str:
        ids = {o.order_id for o in adapter.get_open_orders()}
        assert first.order_id in ids, "resting order not among open orders"
        return f"{first.order_id} is open"

    _check(results, "get_open_orders contains it", listed)

    def cancel() -> str:
        adapter.cancel_order(first.order_id)
        after = adapter.get_order(first.order_id)
        assert after.status == "cancelled", f"status {after.status}"
        return _order_line(after)

    _check(results, "cancel_order", cancel)


def _alpaca_round_trip(adapter: MarketAdapter, symbol: str, results: list[Result]) -> None:
    if not adapter.is_open(datetime.now(tz=UTC)):
        results.append(Result("order", "SKIP", "market closed; rerun during regular hours"))
        return
    meta = adapter.market_meta(symbol)
    quote = adapter.get_quote(symbol)
    qty = to_decimal(ALPACA_ORDER_USD / quote.ask, meta.lot_step)
    if qty <= 0:
        results.append(Result("order", "SKIP", f"{symbol} is not fractionable; pick another"))
        return
    cid = client_order_id("contract", symbol, datetime.now(tz=UTC), 0)
    req = OrderRequest(symbol, "buy", qty, cid)
    placed: list[Order] = []

    def place() -> str:
        placed.append(adapter.place_order(req))
        return _order_line(placed[0])

    if not _check(results, "place_order (tiny market buy)", place):
        return
    first = placed[0]

    def again() -> str:
        second = adapter.place_order(req)
        assert second.order_id == first.order_id, f"second order {second.order_id}"
        return f"same order {second.order_id}"

    _check(results, "place_order again (idempotent)", again)
    final: list[Order] = [first]

    def settle() -> str:
        deadline = time.monotonic() + POLL_SECONDS
        current = adapter.get_order(first.order_id)
        while not current.terminal and time.monotonic() < deadline:
            time.sleep(1)
            current = adapter.get_order(first.order_id)
        if not current.terminal:
            adapter.cancel_order(first.order_id)
            current = adapter.get_order(first.order_id)
        final[0] = current
        return _order_line(current)

    _check(results, "get_order until terminal (cancel if open)", settle)
    filled = final[0].filled_qty
    if filled > 0:
        back = OrderRequest(symbol, "sell", filled, cid + "-flat")
        _check(results, "sell back to flat", lambda: _order_line(adapter.place_order(back)))


def _config(kind: str, path: Path | None) -> RunConfig:
    cfg = load_run_config(path or template_dir() / DEFAULT_CONFIG[kind])
    cfg.adapter.kind = kind  # type: ignore[assignment]  # validated on assignment
    return cfg


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--adapter", choices=sorted(KEYS), required=True)
    parser.add_argument("--config", type=Path, help="run config (default: packaged paper config)")
    parser.add_argument("--symbol", help="symbol to quote and trade")
    parser.add_argument("--no-order", action="store_true", help="read-only calls only")
    args = parser.parse_args(argv)
    secrets = Secrets.load()
    ok, why = enabled(args.adapter, os.environ, secrets)
    if not ok:
        print(f"contract_check: SKIP ({why}); nothing was called")
        return 0
    try:
        cfg = _config(args.adapter, args.config)
        adapter = build_adapter(cfg, secrets, RealClock())
    except KestrelError as exc:
        print(f"FAIL  build_adapter: {exc}")
        return 1
    print(f"contract_check: {adapter.name} ({cfg.market})")
    symbol = args.symbol or DEFAULT_SYMBOL[args.adapter]
    results = run_contract(adapter, symbol, place_order=not args.no_order)
    for r in results:
        print(f"{r.status:5} {r.name}: {r.detail}")
    failed = [r for r in results if r.status == "FAIL"]
    print(f"contract_check: {'FAIL' if failed else 'ok'} ({len(results)} calls)")
    return 1 if failed else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
