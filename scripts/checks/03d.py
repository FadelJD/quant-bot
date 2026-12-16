"""Re-run every "Done when" check of plan 03d (ML strategy ``xs_rank``).

Standard library plus kestrel (and its dependencies) only. No network: tools run through
``uv run --offline`` against environments ``uv sync`` fills from the local cache, and every
backtest uses the committed fixtures or the synthetic quickstart data. One line per check; exit 1
if any check fails. Run from the repo root:

    uv run python scripts/checks/03d.py            # everything (about a minute)
    uv run python scripts/checks/03d.py --fast     # skip mypy and the core-install smoke gate
    uv run python scripts/checks/03d.py --only embargo-constructed   # one check (repeatable)

The core-install checks build a second environment without the ``[ml]`` extra under a temporary
folder (``UV_PROJECT_ENVIRONMENT=<tmp> uv sync --frozen --offline``) and run the import checks
and ``scripts/smoke.py`` there.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCRATCH: Path

OWNED = ["src/kestrel/strategies/xs_rank.py", "scripts/checks/03d.py"]
SPEED_LIMIT_S = 30.0
"""Plan 03d item 6: a whole backtest of ``xs_rank`` on the fixtures, training included."""


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def expect(cond: bool, msg: str) -> None:
    if not cond:
        raise CheckError(msg)


def run(
    cmd: list[str], *, cwd: Path = ROOT, env: dict[str, str] | None = None, timeout: int = 900
) -> str:
    """Run a command; raise CheckError with the output tail on a non-zero exit."""
    full = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8", **(env or {})}
    full.pop("VIRTUAL_ENV", None)
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=full,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-6:])
        raise CheckError(f"`{' '.join(cmd[:6])}` exited {proc.returncode}: {tail}")
    return proc.stdout


def uv_path() -> str:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return path


def uv(*args: str) -> list[str]:
    return [uv_path(), "run", "--frozen", "--offline", *args]


def expect_config_error(fn: Callable[[], object], *needles: str) -> str:
    """Call ``fn``; it must raise ConfigError whose message contains every needle."""
    from kestrel.errors import ConfigError

    try:
        fn()
    except ConfigError as exc:
        msg = str(exc)
        missing = [n for n in needles if n not in msg]
        if missing:
            raise CheckError(f"ConfigError lacks {missing}: {msg}") from exc
        return msg
    raise CheckError(f"expected ConfigError mentioning {needles}")


# --------------------------------------------------------------------------- shared fixtures


def quickstart() -> tuple[Any, dict[str, Any], Path]:
    """Quickstart config (synthetic, 5 symbols, 2022-2025) switched to xs_rank, and its frames."""
    from kestrel.backtest.runner import load_frames
    from kestrel.config import install_templates, load_run_config

    project = SCRATCH / "project"
    if not (project / "configs" / "quickstart_synthetic.yaml").is_file():
        project.mkdir(parents=True, exist_ok=True)
        install_templates(project)
    cfg = load_run_config(project / "configs" / "quickstart_synthetic.yaml").with_strategy(
        "xs_rank"
    )
    return cfg, load_frames(cfg, root=project), project


_FEATS: dict[str, Any] = {}


def quickstart_features() -> tuple[Any, dict[str, Any], int]:
    """Feature frames the engine would build for xs_rank on the quickstart data, and warm-up."""
    from kestrel.features import FeatureBuilder
    from kestrel.strategies.xs_rank import CROSS_SECTIONAL

    cfg, frames, _ = quickstart()
    if "feats" not in _FEATS:
        _FEATS["feats"] = FeatureBuilder(per_year=cfg.annualisation).build(
            frames, _requires(), timeframe=cfg.timeframe, cross_sectional=list(CROSS_SECTIONAL)
        )
    warm = FeatureBuilder.warmup(_requires()) + 250
    return cfg, _FEATS["feats"], warm


def _requires() -> list[str]:
    from kestrel.strategies.xs_rank import BASE_FEATURES

    return list(BASE_FEATURES)


def build(**params: Any) -> Any:
    from kestrel.strategies.base import build_strategy

    params.setdefault("model_dir", str(SCRATCH / "models"))
    return build_strategy("xs_rank", params, timeframe="1d", universe="synthetic_5")


def drive(
    strategy: Any,
    feats: dict[str, Any],
    start: int,
    stop: int | None = None,
    on_step: Callable[[int, Any, dict[str, float]], None] | None = None,
) -> Any:
    """Call ``on_bar`` over the merged calendar like the engine; return a ts x symbol frame."""
    import pandas as pd

    from kestrel.strategies.base import BarContext, validate_targets

    calendar = sorted(set().union(*(set(f.index) for f in feats.values())))
    pos = {s: {t: i for i, t in enumerate(f.index)} for s, f in feats.items()}
    symbols = tuple(sorted(feats))
    stamps: list[Any] = []
    records: list[dict[str, float]] = []
    for i, ts in enumerate(calendar[start:stop], start=start):
        views = {s: feats[s].iloc[: pos[s][ts] + 1] for s in symbols if ts in pos[s]}
        ctx = BarContext(
            ts=ts.to_pydatetime(), features=views, positions={}, cash=1.0, equity=1.0, bar_index=i
        )
        targets = validate_targets(strategy.on_bar(ctx), symbols)
        if on_step is not None:
            on_step(i, ctx, targets)
        stamps.append(ts)
        records.append(targets)
    out = pd.DataFrame(records, index=pd.DatetimeIndex(stamps), columns=list(symbols), dtype=float)
    return out.fillna(0.0)


def constructed_frames(n: int, symbols: tuple[str, ...] = ("AAA", "BBB", "CCC")) -> dict[str, Any]:
    """Hand-made feature frames: ``n`` daily rows, every feature column finite, known closes."""
    import numpy as np
    import pandas as pd

    from kestrel.strategies.xs_rank import FEATURE_COLS

    idx = pd.date_range("2024-01-01", periods=n, freq="D", tz="UTC", name="ts")
    out: dict[str, Any] = {}
    for k, sym in enumerate(symbols):
        i = np.arange(n, dtype=float)
        close = 100.0 + 5.0 * k + i * (0.3 + 0.1 * k) + 2.0 * np.sin(i / (3.0 + k))
        data: dict[str, Any] = {
            "open": close,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": 1000.0 + i,
        }
        for j, col in enumerate(FEATURE_COLS):
            data[col] = np.cos(i / (2.0 + j) + k) + 0.01 * j
        out[sym] = pd.DataFrame(data, index=idx)
    return out


def ctx_for(frames: dict[str, Any], *, step: int = 0) -> Any:
    from kestrel.strategies.base import BarContext

    ts = max(f.index[-1] for f in frames.values())
    return BarContext(
        ts=ts.to_pydatetime(), features=frames, positions={}, cash=1.0, equity=1.0, bar_index=step
    )


@contextmanager
def predict_spy() -> Iterator[list[int]]:
    """Count ``lightgbm.Booster.predict`` calls and the rows of each."""
    import lightgbm
    import numpy as np

    calls: list[int] = []
    original = lightgbm.Booster.predict

    def spy(self: Any, data: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(int(np.asarray(data).shape[0]))
        return original(self, data, *args, **kwargs)

    lightgbm.Booster.predict = spy
    try:
        yield calls
    finally:
        lightgbm.Booster.predict = original


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --------------------------------------------------------------------------- static checks


def check_ruff() -> str:
    run(uv("ruff", "check", *OWNED))
    run(uv("ruff", "format", "--check", *OWNED))
    return f"ruff check and ruff format --check clean on {', '.join(OWNED)}"


def check_mypy() -> str:
    run(uv("mypy", "--strict"))
    run(uv("mypy", "--strict", "--platform", "win32"))
    return "mypy --strict: whole tree at zero errors (linux and win32)"


def check_lint_imports() -> str:
    out = run(uv("lint-imports"))
    expect("0 broken" in out, "import-linter reports broken contracts")
    for contract in (
        "strategies never import execution or live KEPT",
        "integrations never feed decisions KEPT",
    ):
        expect(contract in out, f"contract not reported kept: {contract}")
    return "lint-imports: 0 broken; strategies contracts kept"


# --------------------------------------------------------------------------- item 1: optional


_CORE_PROBE = r"""
import importlib.util, json, sys
import kestrel.strategies as ks
from kestrel.errors import ConfigError
from kestrel.strategies.xs_rank import XsRank
out = {
    "lightgbm_found": importlib.util.find_spec("lightgbm") is not None,
    "lightgbm_imported": "lightgbm" in sys.modules,
    "registered": "xs_rank" in ks.STRATEGIES,
    "available": XsRank.available(),
    "description": XsRank.description,
}
try:
    ks.build_strategy("xs_rank")
    out["error"] = None
except ConfigError as exc:
    out["error"] = str(exc)
print(json.dumps(out))
"""


def _core_env() -> dict[str, str]:
    venv = SCRATCH / "venv-core"
    env = {"UV_PROJECT_ENVIRONMENT": str(venv)}
    if not (venv / "pyvenv.cfg").is_file():
        run([uv_path(), "sync", "--frozen", "--offline"], env=env)
    return env


def check_core_import() -> str:
    env = _core_env()
    out = run(
        [uv_path(), "run", "--frozen", "--offline", "--no-sync", "python", "-c", _CORE_PROBE],
        env=env,
    )
    got = json.loads(out.strip().splitlines()[-1])
    expect(not got["lightgbm_found"], f"core environment has lightgbm: {got}")
    expect(got["registered"], "xs_rank not registered on the core install")
    expect(not got["lightgbm_imported"], "importing kestrel.strategies imported lightgbm")
    expect(not got["available"], "XsRank.available() is True without lightgbm")
    expect(
        str(got["description"]).startswith("needs [ml]"),
        f"description does not start with 'needs [ml]': {got['description']!r}",
    )
    expect(
        got["error"] is not None and "install kestrel[ml]" in got["error"],
        f"constructing xs_rank without lightgbm: {got['error']!r}",
    )
    listed = run(
        [
            uv_path(),
            "run",
            "--frozen",
            "--offline",
            "--no-sync",
            "kestrel",
            "strategies",
            "list",
            "--json",
        ],
        env=env,
    )
    rows = json.loads(listed[listed.index("[") :])
    desc = {r["name"]: r["description"] for r in rows}.get("xs_rank", "")
    expect(desc.startswith("needs [ml]"), f"`kestrel strategies list --json` shows {desc!r}")
    return (
        "core install (no [ml]): kestrel.strategies imports without lightgbm, xs_rank listed as "
        "'needs [ml]', construction raises ConfigError 'install kestrel[ml]'"
    )


def check_core_smoke() -> str:
    env = _core_env()
    out = run(
        [
            uv_path(),
            "run",
            "--frozen",
            "--offline",
            "--no-sync",
            "python",
            str(ROOT / "scripts" / "smoke.py"),
        ],
        env=env,
    )
    expect("smoke: ok" in out, "smoke gate did not report ok on the core install")
    return "core install without [ml]: " + out.strip().splitlines()[-1]


def check_import_is_lazy() -> str:
    code = (
        "import sys, kestrel.strategies, kestrel.strategies.xs_rank as x; "
        "print('lightgbm' in sys.modules, x.ml_available())"
    )
    out = run(uv("python", "-c", code)).strip().splitlines()[-1]
    expect(out == "False True", f"with [ml] installed, import pulled in lightgbm: {out}")
    from kestrel.strategies.xs_rank import XsRank

    expect(XsRank.available(), "XsRank.available() is False with [ml] installed")
    expect(not XsRank.description.startswith("needs"), "description says 'needs' with [ml]")
    return "with [ml] installed, importing the strategy still does not import lightgbm"


def check_windows_wheel() -> str:
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    m = re.search(r'name = "lightgbm"\nversion = "([^"]+)"', lock)
    expect(m is not None, "lightgbm not in uv.lock")
    version = m.group(1) if m else ""
    wheel = re.search(rf"lightgbm-{re.escape(version)}-py3-none-win_amd64\.whl", lock)
    expect(wheel is not None, f"uv.lock has no win_amd64 wheel for lightgbm {version}")
    return f"uv.lock pins lightgbm {version} with a py3-none-win_amd64 wheel (CI windows confirms)"


# --------------------------------------------------------------------------- params, features


def check_params_schema() -> str:
    from kestrel.strategies.xs_rank import XsRank

    problems = XsRank.schema_problems()
    expect(not problems, f"schema problems: {problems}")
    props = XsRank.schema()["properties"]
    expect(len(props) == 10, f"expected 10 params, found {sorted(props)}")
    for name, prop in props.items():
        expect(bool(str(prop.get("description", "")).strip()), f"{name}: no description")
        if prop.get("type") in ("integer", "number"):
            expect("maximum" in prop or "exclusiveMaximum" in prop, f"{name}: no upper bound")
    expect("backtest.seed" in props["seed"]["description"], "seed does not mention backtest.seed")
    for bad in ({"horizon": 0}, {"top_k": 0}, {"seed": -1}, {"retrain_every": 10_000}, {"x": 1}):

        def make(b: dict[str, Any] = bad) -> object:
            return build(**b)

        expect_config_error(make, "invalid params for strategy 'xs_rank'")
    return f"{len(props)} params, each with a description and a range; bad values raise ConfigError"


def check_features_from_registry() -> str:
    from kestrel.features import cross_sectional_outputs, outputs_of
    from kestrel.strategies.xs_rank import BASE_FEATURES, CROSS_SECTIONAL, FEATURE_COLS, XsRank

    strat = build()
    expect(strat.requires == list(BASE_FEATURES), f"requires {strat.requires}")
    expect(
        set(BASE_FEATURES) == {"ret_5", "ret_20", "ret_60", "vol_20", "vol_60", "volz_20"},
        f"base features {BASE_FEATURES}",
    )
    expect(XsRank.cross_sectional == CROSS_SECTIONAL, "cross_sectional differs from the module")
    produced = set(outputs_of(list(BASE_FEATURES)))
    produced |= set(cross_sectional_outputs(list(CROSS_SECTIONAL)))
    expect(set(FEATURE_COLS) <= produced, f"not from the registry: {set(FEATURE_COLS) - produced}")
    for kind in ("xs_rank_", "xs_z_"):
        for col in ("ret_5", "ret_20", "ret_60", "vol_20", "vol_60"):
            expect(kind + col in FEATURE_COLS, f"missing {kind + col}")
    src = (ROOT / "src/kestrel/strategies/xs_rank.py").read_text(encoding="utf-8")
    calls = re.findall(r"\.(rolling|ewm|pct_change|shift|diff|expanding)\(", src)
    expect(not calls, f"xs_rank computes features itself: {calls}")
    _, feats, _ = quickstart_features()
    some = next(iter(feats.values()))
    expect(all(c in some.columns for c in FEATURE_COLS), "builder output lacks model inputs")
    return (
        f"{len(FEATURE_COLS)} model inputs: momentum 5/20/60, vol 20/60, volz_20 and their "
        "cross-sectional ranks and z-scores, all from the registry and builder"
    )


# --------------------------------------------------------------------------- item 2: embargo


def check_embargo_constructed() -> str:
    """The 100-bar case of the docstring, recomputed from the training set the strategy builds."""
    import numpy as np

    from kestrel.strategies.xs_rank import usable_rows

    doc = usable_rows.__doc__ or ""
    for line in (
        "0..59    20..79",
        "60..79   80..99",
        "80..99   100..119",
        "usable_rows(100, 20) == 60",
    ):
        expect(line in doc, f"docstring lacks the constructed case line {line!r}")
    expect(usable_rows(100, 20) == 60, f"usable_rows(100, 20) = {usable_rows(100, 20)}")
    expect(usable_rows(101, 20) == 61 and usable_rows(40, 20) == 0, "usable_rows edge cases")

    h, n = 20, 100
    frames = constructed_frames(n)
    strat = build(horizon=h)
    data = strat.training_frame(ctx_for(frames))
    decision = n - 1
    for sym, frame in frames.items():
        rows = frame.index.get_indexer(data.loc[data["sym"] == sym, "ts"])
        expect(list(rows) == list(range(60)), f"{sym}: training rows {rows[:3]}..{rows[-3:]}")
        close = frame["close"].to_numpy()
        want = close[rows + h] / close[rows] - 1.0
        got = data.loc[data["sym"] == sym, "y"].to_numpy()
        expect(np.array_equal(got, want), f"{sym}: labels are not close[i+h]/close[i]-1")
        ends = frame.index.get_indexer(data.loc[data["sym"] == sym, "label_end"])
        expect(list(ends) == [r + h for r in rows], f"{sym}: label_end is not row i+h")
        expect(int(ends.max()) == 79, f"{sym}: last label window ends at row {ends.max()}, not 79")
        expect(decision - int(ends.max()) == h, f"{sym}: gap to the decision bar is not h")
        expect(60 not in set(rows), f"{sym}: row 60 (window ends at 80, inside the embargo) used")
    ranks = data.groupby("ts")["y"].rank(pct=True).to_numpy()
    expect(np.allclose(data["y_rank"].to_numpy(), ranks), "y_rank is not the per-ts label rank")
    expect(set(data.groupby("ts")["sym"].nunique()) == {3}, "each ts should rank three symbols")

    # The same rule on random sizes: every label window ends h or more bars before the decision.
    rng = np.random.default_rng(3)
    for _ in range(25):
        hh = int(rng.integers(1, 30))
        nn = int(rng.integers(2 * hh, 2 * hh + 120))
        fr = constructed_frames(nn, ("A", "B"))
        d = build(horizon=hh).training_frame(ctx_for(fr))
        ends = fr["A"].index.get_indexer(d["label_end"])
        expect(len(d) == 2 * usable_rows(nn, hh), f"n={nn} h={hh}: {len(d)} samples")
        expect(len(d) == 0 or int(ends.max()) == nn - 1 - hh, f"n={nn} h={hh}: embargo off")
    return (
        "n=100, h=20: rows 0..59 train (last window [59, 79]), 60..79 embargoed, 80..99 unknown; "
        "labels close[i+20]/close[i]-1 ranked per ts; 25 random (n, h) cases hold"
    )


# --------------------------------------------------------------------------- items 4 to 6


def check_cadence_and_batched_predict() -> str:
    _, feats, warm = quickstart_features()
    strat = build(top_k=2, model_dir=str(SCRATCH / "cadence"))
    log: list[tuple[int, int, int, dict[str, float]]] = []

    def on_step(i: int, ctx: Any, targets: dict[str, float]) -> None:
        log.append((i - warm, strat.train_count, id(strat._booster), dict(targets)))

    with predict_spy() as calls:
        drive(strat, feats, warm, on_step=on_step)
    steps = len(log)
    trains = [s for k, (s, n, _, _) in enumerate(log) if n != (log[k - 1][1] if k else 0)]
    expect(trains == list(range(0, steps, 60)), f"retrains at steps {trains[:5]}")
    for k in range(1, steps):
        if log[k][1] == log[k - 1][1]:
            expect(log[k][2] == log[k - 1][2], f"model changed between retrains at step {k}")
    changes = [s for k, (s, _, _, t) in enumerate(log) if k and t != log[k - 1][3]]
    expect(all(s % 5 == 0 for s in changes), f"targets changed off the 5-bar cadence: {changes}")
    for s, _, _, t in log:
        expect(all(math.isclose(w, 0.5) for w in t.values()), f"step {s}: weights {t}")
        expect(len(t) == 2, f"step {s}: {len(t)} names held with top_k=2")
    rebalances = math.ceil(steps / 5)
    expect(len(calls) == rebalances, f"{len(calls)} predict calls for {rebalances} rebalances")
    expect(set(calls) == {5}, f"rows per predict call: {sorted(set(calls))}")
    files = sorted((SCRATCH / "cadence").rglob("fold_*.txt"))
    expect(len(files) == len(trains), f"{len(files)} booster files for {len(trains)} retrains")
    return (
        f"{steps} bars: {len(trains)} retrains every 60 bars (model frozen between), targets move "
        f"only on the 5-bar cadence, {len(calls)} batched predicts x 5 symbols"
    )


def _det_backtest(model_dir: Path, seed: int = 42) -> tuple[dict[str, str], float, Any]:
    from kestrel.backtest.engine import Backtester

    cfg, frames, _ = quickstart()
    strat = build(seed=seed, model_dir=str(model_dir))
    strat.bind_run("determinism")
    bt = Backtester(cfg, strat, frames, run_id="determinism")
    res = bt.run()
    files = {p.name: sha(p) for p in sorted((model_dir / "determinism").glob("fold_*.txt"))}
    return files, float(res.equity_curve["equity"].iloc[-1]), bt


_DET_SCRIPT = r"""
import hashlib, json, logging, sys
from pathlib import Path
logging.disable(logging.CRITICAL)
import structlog
structlog.configure(logger_factory=structlog.ReturnLoggerFactory())
from kestrel.backtest.engine import Backtester
from kestrel.backtest.runner import load_frames
from kestrel.config import load_run_config
from kestrel.strategies.base import build_strategy
project, out = Path(sys.argv[1]), Path(sys.argv[2])
cfg = load_run_config(project / "configs/quickstart_synthetic.yaml").with_strategy("xs_rank")
s = build_strategy("xs_rank", {"model_dir": str(out)}, timeframe="1d", universe="synthetic_5")
s.bind_run("determinism")
res = Backtester(cfg, s, load_frames(cfg, root=project), run_id="determinism").run()
files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
         for p in sorted((out / "determinism").glob("fold_*.txt"))}
print(json.dumps({"files": files, "equity": float(res.equity_curve["equity"].iloc[-1])}))
"""


def check_determinism() -> str:
    a_files, a_eq, bt = _det_backtest(SCRATCH / "det-a")
    _DIAG["bt"] = bt
    _, _, project = quickstart()
    script = SCRATCH / "det_run.py"
    script.write_text(_DET_SCRIPT, encoding="utf-8")
    out = run([sys.executable, str(script), str(project), str(SCRATCH / "det-b")])
    other = json.loads(out.strip().splitlines()[-1])
    expect(len(a_files) >= 10, f"only {len(a_files)} models trained")
    expect(other["files"] == a_files, "booster text differs between two runs with the same seed")
    expect(other["equity"] == a_eq, f"final equity differs: {a_eq} vs {other['equity']}")
    c_files, _, _ = _det_backtest(SCRATCH / "det-c", seed=7)
    first = sorted(a_files)[0]
    expect(c_files.get(first) != a_files[first], "seed 7 gave the same booster as seed 42")
    text = (SCRATCH / "det-a" / "determinism" / first).read_text(encoding="utf-8")
    for needle in ("[seed: 42]", "[deterministic: 1]", "[force_col_wise: 1]", "[num_threads: 1]"):
        expect(needle in text, f"booster text lacks {needle}")
    return (
        f"{len(a_files)} boosters byte-identical across two processes with seed 42 (and equal "
        "equity); seed 7 differs; deterministic, force_col_wise, num_threads=1 in the text"
    )


_SPEED_SCRIPT = r"""
import json, logging, sys, time
from pathlib import Path
logging.disable(logging.CRITICAL)
import structlog
structlog.configure(logger_factory=structlog.ReturnLoggerFactory())
from kestrel.backtest.runner import load_frames, run_backtest, run_id_for
from kestrel.config import parse_run_config
from kestrel.strategies.base import build_strategy
root = Path(sys.argv[1])
cases = [
    ("crypto", "fixtures_crypto_5", "2024-01-01", "fixtures"),
    ("equities", "fixtures_equities_10", "2024-01-01", "fixtures"),
    ("crypto", "synthetic_5", "2022-01-01", "synthetic"),
]
for market, universe, start, source in cases:
    data = {"source": source}
    if source == "fixtures":
        data.update(fixtures_dir=str(root / "tests/fixtures"), allow_gaps=True)
    cfg = parse_run_config({
        "market": market, "timeframe": "1d", "universe": universe,
        "universe_dir": str(root / "configs/universes"), "data": data,
        "strategy": {"name": "xs_rank"},
        "backtest": {"start": start, "end": "2025-12-31"},
    })
    frames = load_frames(cfg, root=Path.cwd())
    t0 = time.perf_counter()
    s = build_strategy("xs_rank", {}, timeframe=cfg.timeframe, universe=cfg.universe)
    s.bind_run(run_id_for(cfg, s.name))
    res = run_backtest(cfg, strategy=s, frames=frames, root=Path.cwd())
    print(json.dumps({
        "universe": universe, "seconds": time.perf_counter() - t0, "symbols": len(frames),
        "bars": int(res.metrics["n_bars"]), "fills": int(res.metrics["n_trades"]),
        "trains": s.train_count, "run_dir": str(s.run_dir), "run_id": res.run_id,
        "horizon": s.params.horizon,
    }))
"""


def check_speed_and_persistence() -> str:
    """A scratch script backtests xs_rank on the fixtures from a clean folder (default params)."""
    import pandas as pd

    from kestrel.strategies.xs_rank import FEATURE_COLS

    work = SCRATCH / "speed"
    work.mkdir()
    script = SCRATCH / "speed_run.py"
    script.write_text(_SPEED_SCRIPT, encoding="utf-8")
    out = run([sys.executable, str(script), str(ROOT)], cwd=work)
    rows = [json.loads(line) for line in out.strip().splitlines() if line.startswith("{")]
    expect(len(rows) == 3, f"speed script printed {len(rows)} results")
    parts = []
    for r in rows:
        expect(r["seconds"] < SPEED_LIMIT_S, f"{r['universe']}: {r['seconds']:.1f}s")
        expect(r["fills"] > 0 and r["trains"] > 0, f"{r['universe']}: {r}")
        expect(r["run_dir"] == str(Path("artifacts/models") / r["run_id"]), f"run dir {r}")
        folder = work / r["run_dir"]
        txts = sorted(folder.glob("fold_*.txt"))
        jsons = sorted(folder.glob("fold_*.json"))
        expect(len(txts) == len(jsons) == r["trains"], f"{folder}: {len(txts)}/{len(jsons)} files")
        calendar = pd.DatetimeIndex(sorted({ts for f in _fixture_index(r["universe"]) for ts in f}))
        for k, meta_path in enumerate(jsons, start=1):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            for key in (
                "fold",
                "train_start",
                "train_end",
                "label_end",
                "embargo_bars",
                "features",
                "n_samples",
                "decision_ts",
                "booster_file",
            ):
                expect(key in meta, f"{meta_path.name}: no {key}")
            expect(meta["fold"] == k, f"{meta_path.name}: fold {meta['fold']}")
            expect(meta["features"] == list(FEATURE_COLS), f"{meta_path.name}: feature list")
            expect(meta["n_samples"] >= 50, f"{meta_path.name}: {meta['n_samples']} samples")
            expect(meta["embargo_bars"] == r["horizon"], f"{meta_path.name}: embargo")
            booster = folder / meta["booster_file"]
            expect(sha(booster) == meta["booster_sha256"], f"{booster.name}: sha256 mismatch")
            gap = calendar.get_loc(pd.Timestamp(meta["decision_ts"])) - calendar.get_loc(
                pd.Timestamp(meta["label_end"])
            )
            expect(gap >= r["horizon"], f"{meta_path.name}: label ends {gap} bars before")
        parts.append(
            f"{r['universe']} {r['symbols']}x{r['bars']} {r['seconds']:.1f}s {r['trains']} models"
        )
    return "under 30 s, files under artifacts/models/<run_id>/: " + "; ".join(parts)


def _fixture_index(universe: str) -> list[Any]:
    import pandas as pd

    if universe == "synthetic_5":
        _, frames, _ = quickstart()
        return [f.index for f in frames.values()]
    folder = ROOT / "tests/fixtures" / ("crypto" if "crypto" in universe else "equities")
    return [pd.read_parquet(p).index for p in sorted(folder.glob("*_1d.parquet"))]


# --------------------------------------------------------------------------- items 7 to 9


def check_restart_reloads_model() -> str:
    import numpy as np
    from structlog.testing import capture_logs

    from kestrel.strategies.base import state_from_json, state_to_json

    _, feats, warm = quickstart_features()
    n_bars = len(next(iter(feats.values())))
    half = warm + 150  # mid-way between the 3rd and 4th retrain
    a = build(top_k=2, model_dir=str(SCRATCH / "restart-a"))
    a.bind_run("restart")
    first = drive(a, feats, warm, half)
    text = state_to_json(a)
    b = build(top_k=2, model_dir=str(SCRATCH / "restart-b"))
    b.bind_run("restart")
    state_from_json(b, text)
    expect(b.model_file == a.model_file and b.model_file, "booster path not restored")
    x = np.vstack([f.iloc[half - 1][list(_model_cols())].to_numpy(float) for f in feats.values()])
    expect(np.array_equal(a._booster.predict(x), b._booster.predict(x)), "reloaded model differs")
    rest_a = drive(a, feats, half)
    rest_b = drive(b, feats, half)
    expect(rest_a.equals(rest_b), "restarted strategy diverged from the uninterrupted one")
    whole = drive(build(top_k=2, model_dir=str(SCRATCH / "restart-c")), feats, warm)
    joined = first.combine_first(rest_a).reindex(whole.index).fillna(0.0)
    expect(
        joined.equals(whole.reindex(columns=joined.columns)),
        "split run differs from one uninterrupted run",
    )
    after = sorted((SCRATCH / "restart-b" / "restart").glob("fold_*.txt"))
    expect(len(after) >= 2, f"only {len(after)} retrains after the restart")
    for path in after:
        twin = SCRATCH / "restart-a" / "restart" / path.name
        expect(
            twin.is_file() and sha(twin) == sha(path),
            f"{path.name}: model after the restart (pool rebuilt) differs",
        )

    # A missing booster file: logged, no crash, the next bar retrains instead of trading blind.
    blind = build(top_k=2, model_dir=str(SCRATCH / "restart-d"))
    state = json.loads(text)
    state["model_file"] = str(SCRATCH / "nope" / "fold_009.txt")
    with capture_logs() as logs:
        blind.load_state(state)
    expect(any(e["event"] == "xs_rank_model_reload_failed" for e in logs), "no reload warning")
    expect(blind.model_file is None, "missing booster left a model_file")
    targets = drive(blind, feats, half, half + 1)
    expect(blind.train_count == 1 and targets.to_numpy().sum() > 0, "did not retrain on restart")
    expect_config_error(lambda: build().load_state({"step": -1}), "step")
    expect_config_error(lambda: build().load_state({"current": {"A": 2.0}}), "weight")
    return (
        f"restart at bar {half - warm} of {n_bars - warm}: booster reloaded from file "
        "(identical predictions), targets and the next model identical to an uninterrupted run; "
        "a missing file logs and retrains"
    )


def _model_cols() -> tuple[str, ...]:
    from kestrel.strategies.xs_rank import FEATURE_COLS

    return FEATURE_COLS


_DIAG: dict[str, Any] = {}


def check_diagnostics() -> str:
    import numpy as np

    import kestrel.validation.purged_cv as pcv
    from kestrel.strategies.xs_rank import rank_ic

    a = rank_ic(
        np.array([0, 0, 0, 1, 1, 1]),
        np.array([1.0, 2, 3, 3, 2, 1]),
        np.array([10.0, 20, 30, 10, 20, 30]),
    )
    expect(a == [1.0, -1.0], f"rank_ic sanity {a}")
    expect(
        rank_ic(np.array([0, 0]), np.array([1.0, 1.0]), np.array([1.0, 2.0])) == [],
        "a constant prediction must give no IC",
    )
    bt = _DIAG.get("bt")
    if bt is None:
        _, _, bt = _det_backtest(SCRATCH / "diag")
    strat = bt.strategy
    seen: list[tuple[Any, ...]] = []
    original = pcv.purged_kfold

    def spy(n: int, k: int, *, label_horizon: int, embargo: int | None = None) -> Any:
        seen.append((n, k, label_horizon, embargo))
        return original(n, k, label_horizon=label_horizon, embargo=embargo)

    pcv.purged_kfold = spy  # type: ignore[assignment]
    try:
        diag = strat.diagnostics()
    finally:
        pcv.purged_kfold = original  # type: ignore[assignment]
    json.dumps(diag, allow_nan=False)
    h = strat.params.horizon
    expect(seen == [(diag["n_timestamps"], 5, h, None)], f"purged_kfold called as {seen}")
    folds = diag["folds"]
    expect(len(folds) == 5, f"{len(folds)} folds")
    ics = [f["rank_ic"] for f in folds]
    expect(all(v is not None and math.isfinite(v) for v in ics), f"fold ICs {ics}")
    mean = diag["mean_rank_ic"]
    expect(abs(mean) < 0.15, f"mean rank IC {mean:.3f} is far from zero on synthetic data")
    starts = [f["test_start"] for f in folds]
    expect(starts == sorted(starts), "test folds are not in time order")
    for train, test in original(diag["n_timestamps"], 5, label_horizon=h):
        t0, t1 = int(test[0]), int(test[-1])
        bad = train[(train + h >= t0) & (train <= t1 + h)]
        expect(len(bad) == 0, f"fold [{t0}, {t1}]: unpurged training timestamps {bad[:3]}")
    expect(strat.diagnostics() == diag, "diagnostics not stable on a second call")
    return (
        f"purged_kfold(n={diag['n_timestamps']}, 5, label_horizon={h}) fold rank ICs "
        f"{', '.join(f'{v:+.3f}' for v in ics)}; mean {mean:+.3f} (near zero, as expected)"
    )


def check_failure_behaviour() -> str:
    import numpy as np
    from structlog.testing import capture_logs

    strat = build(horizon=20, top_k=3)
    short = constructed_frames(60, ("A", "B"))  # 2 x usable_rows(60, 20) = 40 < 50 samples
    with capture_logs() as logs:
        t1 = strat.on_bar(ctx_for(short))
        t2 = strat.on_bar(ctx_for(short))
    expect(t1 == {} and t2 == {}, f"too few samples gave targets {t1} {t2}")
    warned = [e for e in logs if e["event"] == "xs_rank_too_few_samples"]
    expect(len(warned) == 1, f"too-few-samples logged {len(warned)} times, want once")

    frames = constructed_frames(120, ("A", "B", "C"))
    frames["B"].loc[frames["B"].index[-1], "ret_20"] = np.nan
    strat = build(horizon=20, top_k=3)
    targets = strat.on_bar(ctx_for(frames))
    expect(strat.train_count == 1, "no model on 120 bars x 3 symbols")
    expect(set(targets) == {"A", "C"}, f"NaN feature symbol scored: {targets}")
    expect(all(math.isclose(w, 1 / 3) for w in targets.values()), f"weights {targets}")
    missing = constructed_frames(120, ("A", "B"))
    missing["A"] = missing["A"].drop(columns=["xs_z_vol_60"])
    expect_config_error(lambda: build().on_bar(ctx_for(missing)), "xs_z_vol_60")
    return (
        "too few samples: no targets, one warning; a NaN feature drops only that symbol; "
        "a frame without the model inputs is a ConfigError naming them"
    )


# --------------------------------------------------------------------------- runner

CHECKS: tuple[tuple[str, Callable[[], str], bool], ...] = (
    # (name, function, slow)
    ("ruff", check_ruff, False),
    ("mypy", check_mypy, True),
    ("lint-imports", check_lint_imports, False),
    ("core-import", check_core_import, False),
    ("core-smoke", check_core_smoke, True),
    ("import-is-lazy", check_import_is_lazy, False),
    ("windows-wheel", check_windows_wheel, False),
    ("params-schema", check_params_schema, False),
    ("features-from-registry", check_features_from_registry, False),
    ("embargo-constructed", check_embargo_constructed, False),
    ("cadence-and-batched-predict", check_cadence_and_batched_predict, False),
    ("determinism", check_determinism, False),
    ("speed-and-persistence", check_speed_and_persistence, False),
    ("restart-reloads-model", check_restart_reloads_model, False),
    ("diagnostics", check_diagnostics, False),
    ("failure-behaviour", check_failure_behaviour, False),
)


def main(argv: list[str] | None = None) -> int:
    global SCRATCH
    parser = argparse.ArgumentParser(description="plan 03d done-when checks")
    parser.add_argument("--fast", action="store_true", help="skip mypy and the core smoke gate")
    parser.add_argument("--only", action="append", default=[], help="run only this check")
    args = parser.parse_args(argv)
    unknown = sorted(set(args.only) - {name for name, _, _ in CHECKS})
    if unknown:
        parser.error(f"unknown check(s) {unknown}")
    failed: list[str] = []
    started = time.perf_counter()
    import logging

    logging.disable(logging.CRITICAL)
    try:
        import structlog

        structlog.configure(logger_factory=structlog.ReturnLoggerFactory())
    except ImportError:  # pragma: no cover - structlog is a kestrel dependency
        pass
    stamp = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%S")
    with tempfile.TemporaryDirectory(
        prefix=f"kestrel-check03d-{stamp}-", ignore_cleanup_errors=True
    ) as tmp:
        SCRATCH = Path(tmp)
        for name, fn, slow in CHECKS:
            if args.only and name not in args.only:
                continue
            if slow and args.fast:
                print(f"SKIP  {name} (--fast)")
                continue
            t0 = time.perf_counter()
            try:
                detail, ok = fn(), True
            except CheckError as exc:
                detail, ok = str(exc), False
            except Exception as exc:  # noqa: BLE001 - any crash is a failed check
                detail, ok = f"{type(exc).__name__}: {exc}", False
                traceback.print_exc()
            print(
                f"{'PASS' if ok else 'FAIL':5} {name}: {detail} [{time.perf_counter() - t0:.1f}s]",
                flush=True,
            )
            if not ok:
                failed.append(name)
    total = time.perf_counter() - started
    if failed:
        print(f"checks/03d: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/03d: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
