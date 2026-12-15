"""Event-driven backtester: decisions at bar close, fills at next open, realistic costs."""

from kestrel.backtest.engine import Backtester, BacktestResult
from kestrel.backtest.fills import FillModel, FillResult
from kestrel.backtest.meta import load_market_meta
from kestrel.backtest.portfolio import AccountingError, Portfolio, Trade

__all__ = [
    "AccountingError",
    "BacktestResult",
    "Backtester",
    "FillModel",
    "FillResult",
    "Portfolio",
    "Trade",
    "load_market_meta",
]
