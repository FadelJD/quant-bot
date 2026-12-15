"""``build_adapter`` (three adapters, none live), the Bitkub stub, and the protocol's value types.

Real CCXT and alpaca-py clients are built in ``tests/integration/execution/`` (importing ccxt costs
over a second); here the factory's choices and refusals are checked before any SDK is touched.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, get_args

import pytest

from kestrel.clock import SimClock
from kestrel.config import AdapterConfig, RunConfig, Secrets
from kestrel.errors import ConfigError
from kestrel.execution import build_adapter
from kestrel.execution import factory as factory_module
from kestrel.execution.alpaca_adapter import AlpacaAdapter
from kestrel.execution.bitkub_adapter import BitkubAdapter
from kestrel.execution.ccxt_adapter import CcxtAdapter
from kestrel.execution.mock_adapter import MockAdapter
from kestrel.execution.protocol import MarketAdapter, Order, OrderStatus
from tests.helpers import SIM_START, load_fixture_frames, scenario_path
from tests.unit.execution._doubles import PLACEHOLDER

MakeConfig = Callable[..., RunConfig]


def secrets(**values: str) -> Secrets:
    """Secrets with only ``values`` set; the environment and any ``.env`` are ignored."""
    names = (
        "APCA_API_KEY_ID",
        "APCA_API_SECRET_KEY",
        "KESTREL_CCXT_API_KEY",
        "KESTREL_CCXT_SECRET",
    )
    fields: dict[str, Any] = {n: None for n in names}
    fields.update(values)
    return Secrets(_env_file=None, **fields)


# --------------------------------------------------------------------------- build_adapter


def test_mock_adapter_from_frames(make_run_config: MakeConfig) -> None:
    cfg = make_run_config("fixtures_crypto")
    frames = load_fixture_frames("crypto", ["BTC/USDT"])
    adapter = build_adapter(cfg, secrets(), SimClock(SIM_START), frames=frames)
    assert isinstance(adapter, MockAdapter)
    assert adapter.market == "crypto"
    assert adapter.get_balance().cash == Decimal(str(cfg.backtest.initial_cash))
    assert adapter.get_quote("BTC/USDT").ts == SIM_START
    assert len(adapter.get_bars("BTC/USDT", "1d", SIM_START - timedelta(days=2), SIM_START)) == 3


def test_mock_adapter_with_an_explicit_price_feed(make_run_config: MakeConfig) -> None:
    cfg = make_run_config("synthetic")
    adapter = build_adapter(cfg, secrets(), SimClock(SIM_START), price_feed=lambda s, t: 42.0)
    assert isinstance(adapter, MockAdapter)
    assert adapter.get_quote("ANY/USDT").bid == Decimal(42) * Decimal("0.9998")


def test_mock_adapter_needs_prices(make_run_config: MakeConfig) -> None:
    with pytest.raises(ConfigError, match="the mock adapter needs prices"):
        build_adapter(make_run_config("synthetic"), secrets(), SimClock(SIM_START))


def test_mock_adapter_loads_the_configured_scenario(make_run_config: MakeConfig) -> None:
    cfg = make_run_config(
        "fixtures_crypto", adapter={"mock_scenario": str(scenario_path("reject_symbol"))}
    )
    frames = load_fixture_frames("crypto", ["ETH/USDT"])
    adapter = build_adapter(cfg, secrets(), SimClock(SIM_START), frames=frames)
    assert isinstance(adapter, MockAdapter)
    assert adapter.scenario.reject_symbols == ["ETH/USDT"]


def test_a_bad_scenario_path_is_a_config_error(make_run_config: MakeConfig, tmp_path: Path) -> None:
    cfg = make_run_config("synthetic", adapter={"mock_scenario": str(tmp_path / "missing.yaml")})
    with pytest.raises(ConfigError, match="cannot read mock scenario"):
        build_adapter(cfg, secrets(), SimClock(SIM_START), price_feed=lambda s, t: 1.0)


@pytest.mark.parametrize(
    ("present", "missing"),
    [
        ({}, "KESTREL_CCXT_API_KEY and KESTREL_CCXT_SECRET"),
        ({"KESTREL_CCXT_API_KEY": PLACEHOLDER}, "needs KESTREL_CCXT_SECRET "),
        ({"KESTREL_CCXT_SECRET": PLACEHOLDER}, "needs KESTREL_CCXT_API_KEY "),
    ],
)
def test_ccxt_adapter_needs_both_keys(
    make_run_config: MakeConfig, present: dict[str, str], missing: str
) -> None:
    cfg = make_run_config("synthetic", adapter={"kind": "ccxt"})
    with pytest.raises(ConfigError, match=missing) as info:
        build_adapter(cfg, secrets(**present), SimClock(SIM_START))
    assert PLACEHOLDER not in str(info.value)
    assert "testnet keys for binance" in str(info.value)


def test_ccxt_keys_must_belong_to_the_configured_exchange(make_run_config: MakeConfig) -> None:
    cfg = make_run_config("synthetic", adapter={"kind": "ccxt", "exchange": "binance"})
    keyed = secrets(
        KESTREL_CCXT_API_KEY=PLACEHOLDER,
        KESTREL_CCXT_SECRET=PLACEHOLDER,
        KESTREL_CCXT_EXCHANGE="bybit",
    )
    with pytest.raises(ConfigError, match="KESTREL_CCXT_EXCHANGE is 'bybit'"):
        build_adapter(cfg, keyed, SimClock(SIM_START))


@pytest.mark.parametrize("exchange", ["okx", "kraken"])
def test_ccxt_exchange_off_the_allowlist_is_refused_by_the_factory(
    make_run_config: MakeConfig, exchange: str
) -> None:
    cfg = make_run_config("synthetic", adapter={"kind": "ccxt", "exchange": exchange})
    keyed = secrets(KESTREL_CCXT_API_KEY=PLACEHOLDER, KESTREL_CCXT_SECRET=PLACEHOLDER)
    with pytest.raises(ConfigError, match="has no supported sandbox"):
        build_adapter(cfg, keyed, SimClock(SIM_START))


@pytest.mark.parametrize(
    ("present", "missing"),
    [
        ({}, "APCA_API_KEY_ID and APCA_API_SECRET_KEY"),
        ({"APCA_API_KEY_ID": PLACEHOLDER}, "needs APCA_API_SECRET_KEY "),
        ({"APCA_API_SECRET_KEY": PLACEHOLDER}, "needs APCA_API_KEY_ID "),
    ],
)
def test_alpaca_adapter_needs_both_keys(
    make_run_config: MakeConfig, present: dict[str, str], missing: str
) -> None:
    cfg = make_run_config("fixtures_equities", adapter={"kind": "alpaca"})
    with pytest.raises(ConfigError, match=missing) as info:
        build_adapter(cfg, secrets(**present), SimClock(SIM_START))
    assert "(paper keys)" in str(info.value)


def test_an_unknown_kind_is_refused(make_run_config: MakeConfig) -> None:
    cfg = make_run_config("synthetic")
    adapter_cfg = cfg.adapter.model_copy(update={"kind": "live"})
    broken = cfg.model_copy(update={"adapter": adapter_cfg})
    with pytest.raises(ConfigError, match="'live' is not one of mock, ccxt, alpaca"):
        build_adapter(broken, secrets(), SimClock(SIM_START))


def test_the_factory_offers_exactly_three_adapters() -> None:
    kinds = get_args(AdapterConfig.model_fields["kind"].annotation)
    assert set(kinds) == {"mock", "ccxt", "alpaca"}
    params = inspect.signature(build_adapter).parameters
    assert list(params) == ["cfg", "secrets", "clock", "frames", "price_feed"]


# --------------------------------------------------------------------------- Bitkub stub


def test_bitkub_stub_refuses_to_construct() -> None:
    """There is no Bitkub sandbox, so nothing here may trade (docs/handoff/05-setup.md)."""
    with pytest.raises(NotImplementedError, match="no sandbox") as info:
        BitkubAdapter()
    assert "v2 item" in str(info.value)
    assert "read-only" in str(info.value)


def test_bitkub_stub_documents_the_protocol_shape() -> None:
    assert BitkubAdapter.market == "crypto"
    assert BitkubAdapter.name == "bitkub:stub"
    protocol_methods = {
        name
        for name, value in vars(MarketAdapter).items()
        if callable(value) and not name.startswith("_")
    }
    assert protocol_methods <= set(vars(BitkubAdapter))
    for name in protocol_methods:
        assert inspect.signature(getattr(BitkubAdapter, name)).parameters.keys() == (
            inspect.signature(getattr(MarketAdapter, name)).parameters.keys()
        ), name


def test_bitkub_is_not_reachable_from_the_factory() -> None:
    assert "bitkub" not in inspect.getsource(factory_module).lower()


# --------------------------------------------------------------------------- protocol


@pytest.mark.parametrize(
    ("status", "terminal"),
    [
        ("new", False),
        ("open", False),
        ("partially_filled", False),
        ("filled", True),
        ("cancelled", True),
        ("rejected", True),
        ("expired", True),
    ],
)
def test_order_terminal_states(status: OrderStatus, terminal: bool) -> None:
    now = datetime(2025, 1, 1, tzinfo=UTC)
    order = Order("1", "kst-x", "BTC/USDT", "buy", Decimal(1), Decimal(0), None, status, now, now)
    assert order.terminal is terminal
    assert order.fee == Decimal(0)


def test_every_status_is_covered() -> None:
    assert set(get_args(OrderStatus)) == {
        "new",
        "open",
        "filled",
        "partially_filled",
        "cancelled",
        "rejected",
        "expired",
    }


@pytest.mark.parametrize("cls", [MockAdapter, CcxtAdapter, AlpacaAdapter, BitkubAdapter])
def test_every_adapter_has_the_protocol_methods(cls: type[Any]) -> None:
    for name, value in vars(MarketAdapter).items():
        if callable(value) and not name.startswith("_"):
            assert callable(getattr(cls, name, None)), f"{cls.__name__}.{name}"
