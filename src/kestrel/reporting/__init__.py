"""Reporting: metrics (pure), JSON export, and the self-contained HTML report.

Only the pure metrics are imported here, so ``kestrel.backtest`` can use them without importing
the HTML or export modules (which import the backtester).
"""

from kestrel.reporting.metrics import compute_metrics, match_round_trips, trade_stats

__all__ = ["compute_metrics", "match_round_trips", "trade_stats"]
