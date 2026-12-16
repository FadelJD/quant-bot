"""D31: ``LiveRunner.rehearse`` keeps ``xs_rank``'s model files in the rehearsal's own folder.

A rehearsal keeps its store, cache, heartbeat and reports out of the project (I5). ``xs_rank``
writes boosters to its ``model_dir`` parameter (``artifacts/models`` by default, relative to the
working folder), so a direct library call must point that at ``<rehearsal root>/models`` too.
Integration tier: building ``xs_rank`` imports LightGBM.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from kestrel.live.runner import LiveRunner
from tests.unit.live.live_rig import START, RecordingNotifier, live_config, live_frames

XS_RANK = {  # small and fast; trains on the first decision bar (as in the 7-day runs)
    "horizon": 5,
    "retrain_every": 10,
    "rebalance_every": 2,
    "n_estimators": 30,
    "min_train_bars": 100,
    "top_k": 2,
}


def test_d31_rehearse_keeps_xs_rank_models_in_its_own_folder(tmp_path: Path) -> None:
    project = Path.cwd()  # the test's own working folder, empty, outside tmp_path
    assert list(project.iterdir()) == []
    cfg = live_config(tmp_path / "config", strategy="xs_rank", timeframe="4h", params=XS_RANK)
    assert "model_dir" not in cfg.strategy.params  # the default: artifacts/models, relative
    workdir = tmp_path / "rehearsal"
    summary = LiveRunner.rehearse(
        cfg,
        start=START,
        duration=timedelta(days=1),
        frames=live_frames("4h", history=420),
        notifier=RecordingNotifier(),
        workdir=workdir,
    )
    assert summary["cycles"] == 6 and summary["orders"] > 0  # it trained a model and traded
    assert summary["positions_match"] and summary["orders_match"]
    assert not (project / "artifacts").exists()
    assert list(project.iterdir()) == []
    # The boosters and their sidecars went to the rehearsal's own folder.
    boosters = sorted((workdir / "models").rglob("fold_*.txt"))
    assert boosters and all(b.with_suffix(".json").is_file() for b in boosters)
    assert cfg.strategy.params == XS_RANK  # the caller's config is left as it was
