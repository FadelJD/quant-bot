"""Trial ledger and run provenance (I1, I7).

Every backtest, sweep point and validation is recorded so the deflated Sharpe can read the real
number of variants tried instead of trusting a flag. Plan 01 fixes the :class:`RunLedger`
protocol below; plan 02g adds the SQLite implementation in this module, and plans 03a and 04a call
it. The protocol is frozen after wave 1: additive changes only (see ``docs/CONTRACTS.md``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, Protocol

RunKind = Literal["backtest", "sweep", "validation", "paper"]
"""What produced a ledger row."""


class RunLedger(Protocol):
    """Records runs and answers "how many variants of this strategy were tried?"."""

    def record_run(
        self,
        kind: RunKind,
        strategy: str,
        params: Mapping[str, Any],
        config_fingerprint: str,
        metrics: Mapping[str, Any],
        *,
        data_fingerprint: str | None = None,
        verdict: str | None = None,
    ) -> str:
        """Record one run and return its ledger run id.

        Args:
            kind: What produced the run.
            strategy: Strategy name.
            params: The strategy parameters used; hashed to count distinct trials.
            config_fingerprint: :meth:`kestrel.config.RunConfig.fingerprint` of the run config.
            metrics: Headline metrics; ``sharpe`` is read when present.
            data_fingerprint: Fingerprint of the data manifest the run used, when known.
            verdict: Validation verdict (``pass``, ``caution`` or ``fail``) for validation runs.

        Returns:
            The id of the recorded row.
        """
        ...

    def trials_for(self, strategy: str, data_fingerprint: str | None = None) -> int:
        """Number of distinct parameter sets ever run for ``strategy``.

        Args:
            strategy: Strategy name.
            data_fingerprint: Restrict the count to runs on this data, when given.

        Returns:
            The honest ``n_trials`` for the deflated Sharpe; 0 when nothing was recorded.
        """
        ...

    def sharpe_variance(self, strategy: str) -> float | None:
        """Variance of per-bar Sharpe across the recorded trials of ``strategy``.

        Returns:
            The variance, or ``None`` with fewer than two trials.
        """
        ...

    def provenance(
        self, config_fingerprint: str | None = None, data_fingerprint: str | None = None
    ) -> dict[str, Any]:
        """Run provenance for ``run.json`` (I7).

        Args:
            config_fingerprint: Included as given.
            data_fingerprint: Included as given.

        Returns:
            kestrel version, git SHA and dirty flag (``None`` outside a checkout), Python version,
            platform, ``uv.lock`` hash when present, and the two fingerprints.
        """
        ...
