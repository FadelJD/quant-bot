"""``xs_rank`` as a user runs it: the default parameters on the committed fixtures, and an install
without the ``[ml]`` extra (plan 05 lane B: "trains under 30 s, missing-extra message").

Spec 8: "Persist the model per fold under artifacts/models/".
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from kestrel.backtest.runner import load_frames, run_backtest, run_id_for
from kestrel.strategies.base import build_strategy
from kestrel.strategies.xs_rank import FEATURE_COLS, XsRank
from tests.helpers import make_run_config

TRAIN_LIMIT_S = 30.0


@pytest.mark.parametrize("preset", ["fixtures_crypto", "fixtures_equities"])
def test_default_xs_rank_backtests_the_fixtures_in_under_30_s(
    preset: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = make_run_config(preset, strategy={"name": "xs_rank"})
    frames = load_frames(cfg)
    strat = build_strategy("xs_rank", {}, timeframe=cfg.timeframe, universe=cfg.universe)
    assert isinstance(strat, XsRank)
    started = time.perf_counter()
    result = run_backtest(cfg, strategy=strat, frames=frames)
    seconds = time.perf_counter() - started
    assert seconds < TRAIN_LIMIT_S, f"{preset}: {seconds:.1f} s"
    assert strat.train_count >= 2 and int(result.metrics["n_trades"]) > 0
    # One booster and one JSON sidecar per fold, under artifacts/models/<run_id>/.
    folder = Path("artifacts/models") / run_id_for(cfg, "xs_rank")
    assert strat.run_dir == folder
    texts = sorted(folder.glob("fold_*.txt"))
    sidecars = sorted(folder.glob("fold_*.json"))
    assert len(texts) == len(sidecars) == strat.train_count
    for k, path in enumerate(sidecars, start=1):
        meta = json.loads(path.read_text(encoding="utf-8"))
        assert meta["fold"] == k and meta["features"] == list(FEATURE_COLS)
        assert meta["horizon"] == meta["embargo_bars"] == 20
        assert meta["n_samples"] >= 50


_CORE_PROBE = r"""
import json, sys
sys.modules["lightgbm"] = None  # as on an install without the [ml] extra
import kestrel.strategies as ks
from kestrel.errors import ConfigError
from kestrel.strategies.xs_rank import XsRank, ml_available
out = {
    "registered": "xs_rank" in ks.STRATEGIES,
    "available": XsRank.available(),
    "ml_available": ml_available(),
    "description": XsRank.description,
}
try:
    ks.build_strategy("xs_rank")
    out["error"] = None
except ConfigError as exc:
    out["error"] = str(exc)
print(json.dumps(out))
"""

_LAZY_PROBE = r"""
import json, sys
import kestrel.strategies
import kestrel.strategies.xs_rank as xs
print(json.dumps({"imported": "lightgbm" in sys.modules, "available": xs.ml_available()}))
"""


def _probe(code: str) -> dict[str, object]:
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    result: dict[str, object] = json.loads(proc.stdout.strip().splitlines()[-1])
    return result


def test_without_the_ml_extra_xs_rank_is_listed_and_names_the_extra() -> None:
    got = _probe(_CORE_PROBE)
    assert got["registered"] is True
    assert got["available"] is False and got["ml_available"] is False
    assert str(got["description"]).startswith("needs [ml]: ")
    error = str(got["error"])
    assert error.startswith("strategy xs_rank needs LightGBM: install kestrel[ml]")
    assert "pip install 'kestrel[ml]'" in error


def test_importing_the_strategies_never_imports_lightgbm() -> None:
    got = _probe(_LAZY_PROBE)
    assert got == {"imported": False, "available": True}
