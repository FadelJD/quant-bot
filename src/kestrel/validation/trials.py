"""How many variants were tried, for the deflated Sharpe (I1).

``n_trials`` comes from, in priority order:

1. ``cli``: a number given explicitly (``kestrel validate --n-trials``, or
   ``validation.n_trials`` in the config).
2. ``sweep``: the size of the parameter grid tuned in the walk-forward.
3. ``ledger``: :meth:`kestrel.ledger.RunLedger.trials_for`, the distinct parameter sets ever run
   for the strategy (any data). The validation records its own full-period run and any tuned
   grid candidates *before* reading, so the count includes them and a second identical run reads
   the same number.
4. ``default``: 1.

The trial ledger exists so the deflated Sharpe reads the real number of variants instead of
trusting a flag: when the ledger counts more trials than a flag or grid states, the ledger's count
is used (source ``ledger``) and a warning is logged.

``sharpe_variance`` is the ledger's variance of per-bar Sharpe across its trials when it holds at
least :data:`MIN_LEDGER_TRIALS` of them, else ``None`` (the deflated Sharpe then uses the
estimator variance).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from kestrel.ledger import RunLedger, params_hash
from kestrel.logsetup import get_logger
from kestrel.validation.schema import Trials, TrialsSource

log = get_logger(__name__)

MIN_LEDGER_TRIALS = 5
"""Trials the ledger needs before its Sharpe variance replaces the estimator variance."""

SOURCE_TEXT: dict[str, str] = {
    "cli": "given explicitly",
    "sweep": "the size of the tuned parameter grid",
    "ledger": "from the trial ledger",
    "default": "no trial count known, assumed 1",
}
"""How a reason sentence names each source."""


def ledger_knows(ledger: RunLedger, strategy: str, params: Mapping[str, Any]) -> bool:
    """Whether the ledger already holds a run of this parameter set.

    The :class:`~kestrel.ledger.RunLedger` protocol cannot answer this; a ledger that also offers
    ``list_runs(strategy)`` (:class:`~kestrel.ledger.SqliteRunLedger`) is asked. Any other ledger
    is assumed not to know the parameters, so the run is recorded (a repeated row never adds a
    trial).

    Args:
        ledger: The trial ledger.
        strategy: Strategy name.
        params: Parameter set.

    Returns:
        True when a recorded run has the same :func:`kestrel.ledger.params_hash`.
    """
    list_runs = getattr(ledger, "list_runs", None)
    if not callable(list_runs):
        return False
    wanted = params_hash(params)
    return any(
        isinstance(row, Mapping) and row.get("params_hash") == wanted for row in list_runs(strategy)
    )


def resolve_trials(
    strategy: str,
    *,
    cli: int | None = None,
    grid_size: int | None = None,
    ledger: RunLedger | None = None,
) -> Trials:
    """Decide ``n_trials`` and where it came from.

    Args:
        strategy: Strategy name (the ledger key).
        cli: An explicit count (CLI flag or ``validation.n_trials``).
        grid_size: Number of candidates in the tuned parameter grid.
        ledger: The trial ledger, when the caller keeps one; read with ``trials_for(strategy)``
            without a data fingerprint (the larger, stricter count).

    Returns:
        The ``trials`` section: ``n_trials`` (at least 1), ``source`` and ``sharpe_variance``.
    """
    source: TrialsSource = "default"
    n = 1
    if cli is not None and cli >= 1:
        source, n = "cli", int(cli)
    elif grid_size is not None and grid_size >= 1:
        source, n = "sweep", int(grid_size)
    variance: float | None = None
    if ledger is not None:
        recorded = int(ledger.trials_for(strategy))
        if source == "default" and recorded >= 1:
            source, n = "ledger", recorded
        elif recorded > n:
            log.warning(
                "n_trials_understated",
                stated=n,
                stated_source=source,
                ledger=recorded,
                note="the trial ledger counts more variants; using the ledger",
            )
            source, n = "ledger", recorded
        if recorded >= MIN_LEDGER_TRIALS:
            raw = ledger.sharpe_variance(strategy)
            variance = float(raw) if raw is not None and raw > 0 else None
    log.info("validation_trials", n_trials=n, source=source, sharpe_variance=variance)
    return {"n_trials": n, "source": source, "sharpe_variance": variance}
