"""Build the configured market adapter: mock, CCXT sandbox or Alpaca paper.

``adapter.kind`` in the run config chooses among exactly three adapters, none of them live: there
is no flag, environment variable or field that selects a live endpoint. Keys come from
:class:`~kestrel.config.Secrets` (the environment) and are never logged; a missing key is a
readable :class:`~kestrel.errors.ConfigError` naming the variable.
"""

from __future__ import annotations

from collections.abc import Mapping

import pandas as pd

from kestrel.clock import Clock
from kestrel.config import RunConfig, Secrets
from kestrel.errors import ConfigError
from kestrel.execution.mock_adapter import BarPriceFeed, MockAdapter, PriceFeed, Scenario
from kestrel.execution.protocol import MarketAdapter


def build_adapter(
    cfg: RunConfig,
    secrets: Secrets,
    clock: Clock,
    *,
    frames: Mapping[str, pd.DataFrame] | None = None,
    price_feed: PriceFeed | None = None,
) -> MarketAdapter:
    """Return the adapter ``cfg.adapter.kind`` names, gated to paper or sandbox endpoints.

    Args:
        cfg: Run config (``adapter``, ``market``, ``backtest.initial_cash``, ``timeframe``).
        secrets: Keys from the environment.
        clock: Time source shared with the live loop.
        frames: For the mock: bars served by ``get_bars`` and, without ``price_feed``, priced by
            :class:`~kestrel.execution.mock_adapter.BarPriceFeed`.
        price_feed: For the mock: an explicit ``(symbol, ts) -> price`` feed.

    Returns:
        The adapter.

    Raises:
        ConfigError: When keys are missing, the mock has no prices, ``KESTREL_CCXT_EXCHANGE``
            disagrees with ``adapter.exchange``, or the safety gate refuses the endpoint.

    Example:
        ``build_adapter(cfg, Secrets.load(), RealClock())`` with ``adapter.kind: ccxt`` returns a
        :class:`~kestrel.execution.ccxt_adapter.CcxtAdapter` on the Binance spot testnet.
    """
    kind = cfg.adapter.kind
    if kind == "mock":
        return _mock(cfg, clock, frames, price_feed)
    if kind == "ccxt":
        return _ccxt(cfg, secrets, clock)
    if kind == "alpaca":
        return _alpaca(cfg, secrets, clock)
    raise ConfigError(f"adapter.kind {kind!r} is not one of mock, ccxt, alpaca")


def _mock(
    cfg: RunConfig,
    clock: Clock,
    frames: Mapping[str, pd.DataFrame] | None,
    price_feed: PriceFeed | None,
) -> MockAdapter:
    if price_feed is None:
        if frames is None:
            raise ConfigError(
                "the mock adapter needs prices: pass frames= (priced by BarPriceFeed) or "
                "price_feed="
            )
        price_feed = BarPriceFeed(frames, bar_seconds=cfg.bar_seconds)
    scenario = Scenario.from_yaml(cfg.adapter.mock_scenario) if cfg.adapter.mock_scenario else None
    return MockAdapter(
        market=cfg.market,
        clock=clock,
        price_feed=price_feed,
        bars=dict(frames) if frames is not None else None,
        initial_cash=cfg.backtest.initial_cash,
        scenario=scenario,
    )


def _ccxt(cfg: RunConfig, secrets: Secrets, clock: Clock) -> MarketAdapter:
    from kestrel.execution.ccxt_adapter import CcxtAdapter

    key, secret = secrets.kestrel_ccxt_api_key, secrets.kestrel_ccxt_secret
    if key is None or secret is None:
        missing = [
            name
            for name, value in (("KESTREL_CCXT_API_KEY", key), ("KESTREL_CCXT_SECRET", secret))
            if value is None
        ]
        raise ConfigError(
            f"the ccxt adapter needs {' and '.join(missing)} (testnet keys for "
            f"{cfg.adapter.exchange}) in the environment or .env; names are in .env.example"
        )
    exchange = cfg.adapter.exchange
    if (
        "kestrel_ccxt_exchange" in secrets.model_fields_set
        and secrets.kestrel_ccxt_exchange != exchange
    ):
        raise ConfigError(
            f"KESTREL_CCXT_EXCHANGE is {secrets.kestrel_ccxt_exchange!r} but the config's "
            f"adapter.exchange is {exchange!r}; the keys must belong to the configured exchange"
        )
    return CcxtAdapter(exchange, key.get_secret_value(), secret.get_secret_value(), clock=clock)


def _alpaca(cfg: RunConfig, secrets: Secrets, clock: Clock) -> MarketAdapter:
    from kestrel.execution.alpaca_adapter import AlpacaAdapter

    key, secret = secrets.apca_api_key_id, secrets.apca_api_secret_key
    if key is None or secret is None:
        missing = [
            name
            for name, value in (("APCA_API_KEY_ID", key), ("APCA_API_SECRET_KEY", secret))
            if value is None
        ]
        raise ConfigError(
            f"the alpaca adapter needs {' and '.join(missing)} (paper keys) in the environment "
            "or .env; names are in .env.example"
        )
    return AlpacaAdapter(
        key.get_secret_value(), secret.get_secret_value(), market=cfg.market, clock=clock
    )
