"""Reporting: metrics (pure), ``metrics.json`` export, and the self-contained HTML report.

- :mod:`kestrel.reporting.metrics`: pure metric functions (owned by 02c).
- :mod:`kestrel.reporting.export`: ``metrics.json`` (schema 2) and the validation matching rule.
- :mod:`kestrel.reporting.html`: ``render_report``, ``write_run_report``, ``load_and_render``
  (``kestrel report --run-id``) and ``render_live_report``.

Only the pure metrics are imported here, so ``kestrel.backtest`` can use them without importing
the HTML or export modules (which import the backtester).
"""

from kestrel.reporting.metrics import compute_metrics, match_round_trips, trade_stats

__all__ = ["compute_metrics", "match_round_trips", "trade_stats"]
