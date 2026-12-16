"""Contract suite (spec section 17): the same calls against the mocks in CI, the real paper venues
on the owner's machine.

``scripts/contract_check.py`` (plan 02e) is the harness: read-only calls, then one tiny order that
is made idempotently and cancelled (or sold back). Here it runs against ``MockAdapter`` and
against ``CcxtAdapter`` over an offline exchange double in every CI run. The ``contract`` tests run
it against Binance spot testnet and Alpaca paper; they are skipped unless
``KESTREL_INTEGRATION=1`` (``tests/conftest.py``) and never run in CI or by an agent::

    KESTREL_INTEGRATION=1 uv run pytest -m contract

Every adapter is built through ``build_adapter``, so the paper-only gate applies there too.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from types import ModuleType
from typing import Any

import pytest

from kestrel.clock import RealClock, SimClock
from kestrel.config import Secrets
from kestrel.execution import MarketAdapter, build_adapter
from kestrel.execution.ccxt_adapter import CcxtAdapter
from kestrel.execution.mock_adapter import MockAdapter
from kestrel.execution.safety import ALPACA_PAPER_URL, CCXT_SANDBOX_HOSTS
from tests.helpers import REPO_ROOT
from tests.unit.execution._doubles import PLACEHOLDER, FakeExchange

MakeMock = Callable[..., MockAdapter]
HARNESS = REPO_ROOT / "scripts" / "contract_check.py"


def harness() -> ModuleType:
    """Import ``scripts/contract_check.py`` (not a package) once per process."""
    name = "_kestrel_contract_check"
    module = sys.modules.get(name)
    if module is None:
        spec = importlib.util.spec_from_file_location(name, HARNESS)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return module


def _failures(results: list[Any]) -> list[str]:
    return [f"{r.name}: {r.detail}" for r in results if r.status == "FAIL"]


# --------------------------------------------------------------------------- CI: the mock suite


def test_contract_suite_against_the_mock_adapter(make_mock_adapter: MakeMock) -> None:
    adapter = make_mock_adapter("default")
    results = harness().run_contract(adapter, "XRP/USDT")
    assert _failures(results) == []
    names = [r.name for r in results]
    assert names[:8] == [
        "is_open",
        "next_open",
        "market_meta",
        "get_quote",
        "get_balance",
        "get_positions",
        "get_open_orders",
        "get_bars",
    ]
    assert "place_order again (idempotent)" in names and "sell back to flat" in names
    assert adapter.get_positions() == []  # sold back: the account ends flat


def test_contract_suite_against_ccxt_over_an_offline_exchange() -> None:
    fake = FakeExchange()
    adapter = CcxtAdapter(
        "binance", PLACEHOLDER, PLACEHOLDER, exchange=fake, clock=SimClock(datetime.now(tz=UTC))
    )
    results = harness().run_contract(adapter, "BTC/USDT")
    assert _failures(results) == []
    assert len(fake.created) == 1  # the repeated request found the resting order
    assert fake.created[0]["type"] == "limit"
    assert [o["status"] for o in fake.orders.values()] == ["canceled"]


def test_contract_suite_reports_a_failing_call() -> None:
    fake = FakeExchange()
    fake.raise_on["fetch_balance"] = RuntimeError("venue down")
    adapter = CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=fake)
    results = harness().run_contract(adapter, "BTC/USDT", place_order=False)
    assert [r.name for r in results if r.status == "FAIL"] == ["get_balance", "get_positions"]
    assert results[-1].status == "SKIP"


def test_contract_harness_stays_off_without_the_switch_and_the_keys(
    capsys: pytest.CaptureFixture[str],
) -> None:
    h = harness()
    none = Secrets(_env_file=None, KESTREL_CCXT_API_KEY=None, KESTREL_CCXT_SECRET=None)
    assert h.enabled("ccxt", {}, none) == (False, "KESTREL_INTEGRATION is not 1")
    on = {"KESTREL_INTEGRATION": "1"}
    ok, why = h.enabled("ccxt", on, none)
    assert not ok and why == "missing KESTREL_CCXT_API_KEY and KESTREL_CCXT_SECRET"
    assert h.enabled("okx", on, none) == (False, "unknown adapter 'okx'")
    keyed = Secrets(
        _env_file=None, KESTREL_CCXT_API_KEY=PLACEHOLDER, KESTREL_CCXT_SECRET=PLACEHOLDER
    )
    assert h.enabled("ccxt", on, keyed) == (True, "")
    assert h.main(["--adapter", "ccxt"]) == 0  # the switch is scrubbed here: SKIP, no call
    assert "SKIP (KESTREL_INTEGRATION is not 1); nothing was called" in capsys.readouterr().out


# --------------------------------------------------------------------------- owner: real paper


def _real_adapter(kind: str) -> MarketAdapter:
    h = harness()
    secrets = Secrets.load(REPO_ROOT / ".env")  # the environment wins over the file
    ok, why = h.enabled(kind, os.environ, secrets)
    if not ok:
        pytest.skip(f"contract {kind}: {why}")
    return build_adapter(h._config(kind, None), secrets, RealClock())


@pytest.mark.contract
def test_contract_binance_spot_testnet() -> None:
    adapter = _real_adapter("ccxt")
    assert isinstance(adapter, CcxtAdapter)
    hosts = {u.split("/")[2] for u in adapter.sandbox_urls}
    assert hosts <= set().union(*CCXT_SANDBOX_HOSTS.values())
    results = harness().run_contract(adapter, harness().DEFAULT_SYMBOL["ccxt"])
    assert _failures(results) == []


@pytest.mark.contract
def test_contract_alpaca_paper() -> None:
    adapter = _real_adapter("alpaca")
    assert adapter.name == "alpaca:paper"
    assert getattr(adapter, "base_url", None) == ALPACA_PAPER_URL
    results = harness().run_contract(adapter, harness().DEFAULT_SYMBOL["alpaca"])
    assert _failures(results) == []
