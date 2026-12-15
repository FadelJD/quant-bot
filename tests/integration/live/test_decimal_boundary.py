"""D22, runner half: quantities and money stay ``Decimal`` from the broker to the store.

Spec 12 and 13: order quantities respect each market's lot step; the state store keeps what the
broker reported. The defect: floats crossed the execution boundary in several places.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from kestrel.execution.protocol import OrderRequest
from kestrel.live.kill_switch import request_halt
from kestrel.types import MarketMeta
from tests.unit.live.live_rig import RUN_ID, SYMBOLS, Rig, store_vs_broker

D = Decimal
LOT = D("0.001")
MONEY = {
    "orders": ("qty", "filled_qty", "avg_fill_price", "fee"),
    "fills": ("qty", "price", "fee"),
    "positions_snapshot": ("qty", "avg_cost", "market_value"),
    "equity": ("equity", "cash"),
}


def test_d22_runner_keeps_decimals_at_the_boundary(tmp_path: Path) -> None:
    meta = {
        s: MarketMeta(
            symbol=s, min_notional=10.0, lot_step=float(LOT), tick_size=0.01, taker_fee=0.001
        )
        for s in SYMBOLS
    }
    rig = Rig(tmp_path, meta=meta)
    held_when_sent: list[tuple[OrderRequest, Decimal]] = []

    def before_place(req: OrderRequest) -> None:
        held = {p.symbol: p.qty for p in rig.mock.get_positions()}
        held_when_sent.append((req, held.get(req.symbol, D(0))))

    rig.adapter.before_place = before_place
    try:
        rig.until_positions()
        rig.cycle(30)
        # Flatten too: a full exit must sell exactly what is held, off the lot grid or not.
        rig.mock.set_position(SYMBOLS[0], D("1.23456789"), 1)
        side = rig.side_store()
        request_halt(side, "exit", rig.clock.now())
        side.close()
        rig.cycle()

        sells = [(r, h) for r, h in held_when_sent if r.side == "sell"]
        buys = [r for r, _ in held_when_sent if r.side == "buy"]
        assert buys and sells
        for req, held in held_when_sent:
            assert isinstance(req.qty, Decimal), req
            assert req.qty > 0
            if req.side == "buy":
                assert req.qty % LOT == 0, req  # on the lot grid
            else:
                assert req.qty % LOT == 0 or req.qty == held, (req, held)  # or the exact exit
                assert req.qty <= held
        exits = [r for r, h in sells if r.qty == h and r.qty % LOT != 0]
        assert [r.symbol for r in exits] == [SYMBOLS[0]]
        assert exits[0].qty == D("1.23456789")

        # The store holds exactly what the broker reported: no float anywhere on the way.
        assert store_vs_broker(rig.runner.store, RUN_ID, rig.mock) == []
        snap = rig.runner.store.last_snapshot(RUN_ID)
        assert snap is not None and snap.positions == rig.broker() == {}
        assert snap.cash == rig.mock.cash and snap.equity == rig.mock.get_balance().equity
        for table, cols in MONEY.items():
            for col in cols:
                kinds = {r[0] for r in rig.raw(f"SELECT DISTINCT typeof({col}) FROM {table}")}
                assert kinds <= {"text", "null"}, (table, col, kinds)
        for (value,) in rig.raw("SELECT qty FROM fills"):
            assert "e" not in value.lower()  # plain decimal text, never exponent notation
    finally:
        rig.close()
