"""Re-run every "Done when" check of plan 02b (features and reference strategies).

Standard library plus kestrel (and its dependencies) only. No network: tools run through
``uv run --offline`` against the environment ``uv sync`` filled, and the backtests use the
synthetic fixtures. One line per check; exit 1 if any check fails. Run from the repo root:

    uv run python scripts/checks/02b.py            # everything (about a minute)
    uv run python scripts/checks/02b.py --fast     # skip mypy and the strategy-level audit
    uv run python scripts/checks/02b.py --only worked-examples   # one check (repeatable)

The worked examples in ``kestrel/features/indicators.py`` are checked three ways: this file's
pure-Python reference formulas (no pandas), the docstring tables, and the implementation must
agree to 1e-6.
"""

from __future__ import annotations

import argparse
import importlib.util
import inspect
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCRATCH: Path

OWNED = [
    "src/kestrel/features",
    "src/kestrel/strategies/__init__.py",
    "src/kestrel/strategies/base.py",
    "src/kestrel/strategies/sma_cross.py",
    "src/kestrel/strategies/boll_revert.py",
    "src/kestrel/_templates/strategy_template.py",
    "scripts/checks/02b.py",
]

FAMILIES = {
    "ret",
    "ret_log",
    "vol",
    "sma",
    "ema",
    "macd",
    "adx",
    "rsi",
    "boll",
    "zscore",
    "volz",
    "dollar_volume",
    "vol_regime",
    "trend_regime",
}
"""The 14 families plan 02b item 3 reviews."""

NAN = float("nan")


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def run(cmd: list[str], *, cwd: Path = ROOT) -> str:
    """Run a command; raise CheckError with the output tail on a non-zero exit."""
    env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8"}
    env.pop("VIRTUAL_ENV", None)
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
        check=False,
    )
    if proc.returncode != 0:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-4:])
        raise CheckError(f"`{' '.join(cmd[:5])}` exited {proc.returncode}: {tail}")
    return proc.stdout


def uv(*args: str) -> list[str]:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return [path, "run", "--frozen", "--offline", *args]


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


# --------------------------------------------------------------------------- data helpers


def random_frame(n: int = 700, seed: int = 7, start: str = "2020-01-01") -> Any:
    """Synthetic OHLCV with no flat stretches, daily UTC."""
    import numpy as np
    import pandas as pd

    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, n)))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.01, n)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.01, n)))
    volume = 1000 + np.abs(rng.normal(0, 300, n))
    idx = pd.date_range(start, periods=n, freq="D", tz="UTC", name="ts")
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume}, index=idx
    )


def close_enough(a: float, b: float, tol: float) -> bool:
    if math.isnan(a) or math.isnan(b):
        return math.isnan(a) and math.isnan(b)
    return abs(a - b) <= tol * max(1.0, abs(b))


# --------------------------------------------------------------------------- reference formulas
# Pure Python, written from the formulas in the docstrings, independent of pandas.


def ref_ret(c: list[float], n: int) -> list[float]:
    return [NAN if t < n else c[t] / c[t - n] - 1 for t in range(len(c))]


def ref_ret_log(c: list[float], n: int) -> list[float]:
    return [NAN if t < n else math.log(c[t] / c[t - n]) for t in range(len(c))]


def ref_vol(c: list[float], n: int, per_year: float) -> list[float]:
    r = [NAN] + [math.log(c[t] / c[t - 1]) for t in range(1, len(c))]
    return [
        NAN if t < n else statistics.stdev(r[t - n + 1 : t + 1]) * math.sqrt(per_year)
        for t in range(len(c))
    ]


def ref_sma(x: list[float], n: int) -> list[float]:
    return [NAN if t < n - 1 else sum(x[t - n + 1 : t + 1]) / n for t in range(len(x))]


def ref_ema(x: list[float], n: int) -> list[float]:
    alpha = 2 / (n + 1)
    out: list[float] = []
    prev: float | None = None
    first = next(i for i, v in enumerate(x) if v == v)
    for t, v in enumerate(x):
        if t < first:
            out.append(NAN)
            continue
        prev = v if prev is None else alpha * v + (1 - alpha) * prev
        out.append(prev if t >= first + n - 1 else NAN)
    return out


def ref_macd(c: list[float], f: int, s: int, g: int) -> list[list[float]]:
    ef, es = ref_ema(c, f), ref_ema(c, s)
    line = [a - b for a, b in zip(ef, es, strict=True)]
    sig = ref_ema(line, g)
    return [line, sig, [a - b for a, b in zip(line, sig, strict=True)]]


def ref_wilder(x: list[float], n: int) -> list[float]:
    out = [NAN] * len(x)
    valid = [i for i, v in enumerate(x) if v == v]
    if len(valid) < n:
        return out
    i0 = valid[0]
    s = sum(x[i0 : i0 + n]) / n
    out[i0 + n - 1] = s
    for t in range(i0 + n, len(x)):
        s = s + (x[t] - s) / n
        out[t] = s
    return out


def ref_adx(h: list[float], lo: list[float], c: list[float], n: int) -> list[float]:
    tr, pdm, mdm = [NAN], [NAN], [NAN]
    for t in range(1, len(c)):
        tr.append(max(h[t] - lo[t], abs(h[t] - c[t - 1]), abs(lo[t] - c[t - 1])))
        up, down = h[t] - h[t - 1], lo[t - 1] - lo[t]
        pdm.append(up if up > down and up > 0 else 0.0)
        mdm.append(down if down > up and down > 0 else 0.0)
    atr, sp, sm = ref_wilder(tr, n), ref_wilder(pdm, n), ref_wilder(mdm, n)
    dx: list[float] = []
    for a, p, m in zip(atr, sp, sm, strict=True):
        if a != a:
            dx.append(NAN)
            continue
        pdi = 100 * p / a if a > 0 else 0.0
        mdi = 100 * m / a if a > 0 else 0.0
        dx.append(100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi > 0 else 0.0)
    return ref_wilder(dx, n)


def ref_rsi(c: list[float], n: int) -> list[float]:
    gain = [NAN] + [max(c[t] - c[t - 1], 0.0) for t in range(1, len(c))]
    loss = [NAN] + [max(c[t - 1] - c[t], 0.0) for t in range(1, len(c))]
    out: list[float] = []
    for g, lo in zip(ref_wilder(gain, n), ref_wilder(loss, n), strict=True):
        if g != g:
            out.append(NAN)
        elif lo > 0:
            out.append(100 - 100 / (1 + g / lo))
        else:
            out.append(100.0 if g > 0 else 50.0)
    return out


def ref_boll(c: list[float], n: int, k: float) -> list[list[float]]:
    mid, up, low = [], [], []
    for t in range(len(c)):
        if t < n - 1:
            mid.append(NAN)
            up.append(NAN)
            low.append(NAN)
            continue
        w = c[t - n + 1 : t + 1]
        m, sd = sum(w) / n, statistics.pstdev(w)
        mid.append(m)
        up.append(m + k * sd)
        low.append(m - k * sd)
    return [mid, up, low]


def ref_z(x: list[float], n: int) -> list[float]:
    out: list[float] = []
    for t in range(len(x)):
        if t < n - 1:
            out.append(NAN)
            continue
        w = x[t - n + 1 : t + 1]
        sd = statistics.pstdev(w)
        out.append((x[t] - sum(w) / n) / sd if sd > 0 else NAN)
    return out


def ref_vol_regime(c: list[float], n: int, m: int, per_year: float) -> list[float]:
    v = ref_vol(c, n, per_year)
    out: list[float] = []
    for t in range(len(c)):
        if t < n + m - 1:
            out.append(NAN)
            continue
        w = v[t - m + 1 : t + 1]
        rank = (sum(x < v[t] for x in w) + (sum(x == v[t] for x in w) + 1) / 2) / m
        out.append(0.0 if rank <= 1 / 3 + 1e-12 else 1.0 if rank <= 2 / 3 + 1e-12 else 2.0)
    return out


def ref_trend(c: list[float], n: int) -> list[float]:
    return [NAN if s != s else float(x > s) for x, s in zip(c, ref_sma(c, n), strict=True)]


def reference(name: str, f: Any, per_year: float) -> dict[str, list[float]]:
    """Reference columns for the worked-example feature ``name`` on frame ``f``."""
    c, h, lo, v = (list(map(float, f[k])) for k in ("close", "high", "low", "volume"))
    table: dict[str, Callable[[], dict[str, list[float]]]] = {
        "ret_2": lambda: {"ret_2": ref_ret(c, 2)},
        "ret_log_2": lambda: {"ret_log_2": ref_ret_log(c, 2)},
        "vol_3": lambda: {"vol_3": ref_vol(c, 3, per_year)},
        "sma_3": lambda: {"sma_3": ref_sma(c, 3)},
        "ema_3": lambda: {"ema_3": ref_ema(c, 3)},
        "macd_2_4_2": lambda: dict(
            zip(
                ["macd_2_4_2", "macd_2_4_2_signal", "macd_2_4_2_hist"],
                ref_macd(c, 2, 4, 2),
                strict=True,
            )
        ),
        "adx_3": lambda: {"adx_3": ref_adx(h, lo, c, 3)},
        "rsi_3": lambda: {"rsi_3": ref_rsi(c, 3)},
        "boll_3_2": lambda: dict(
            zip(
                ["boll_3_2_mid", "boll_3_2_upper", "boll_3_2_lower"], ref_boll(c, 3, 2), strict=True
            )
        ),
        "zscore_3": lambda: {"zscore_3": ref_z(c, 3)},
        "volz_3": lambda: {"volz_3": ref_z(v, 3)},
        "dollar_volume": lambda: {"dollar_volume": [a * b for a, b in zip(c, v, strict=True)]},
        "vol_regime_2_4": lambda: {
            "vol_2": ref_vol(c, 2, per_year),
            "vol_regime_2_4": ref_vol_regime(c, 2, 4, per_year),
        },
        "trend_regime_3": lambda: {"sma_3": ref_sma(c, 3), "trend_regime_3": ref_trend(c, 3)},
    }
    if name not in table:
        raise CheckError(f"no reference formula for worked example {name!r}")
    return table[name]()


# --------------------------------------------------------------------------- static checks


def check_ruff() -> str:
    run(uv("ruff", "check", *OWNED))
    run(uv("ruff", "format", "--check", *OWNED))
    return f"ruff check and ruff format --check clean on {len(OWNED)} owned paths"


def check_mypy() -> str:
    run(uv("mypy", "--strict"))
    run(uv("mypy", "--strict", "--platform", "win32"))
    run(uv("mypy", "--strict", "src/kestrel/_templates/strategy_template.py"))
    return "mypy --strict clean on the whole tree (linux and win32) and on the template"


def check_lint_imports() -> str:
    out = run(uv("lint-imports"))
    if "0 broken" not in out:
        raise CheckError("import-linter reports broken contracts")
    for contract in (
        "strategies never import execution or live KEPT",
        "numeric layers never import side-effect layers KEPT",
    ):
        if contract not in out:
            raise CheckError(f"contract not reported kept: {contract}")
    return "lint-imports: 'strategies never import execution or live' and numeric layers kept"


def check_static_ban() -> str:
    from kestrel.features import scan_package, scan_source

    found = scan_package()
    if found:
        raise CheckError("lookahead patterns in features/: " + "; ".join(found[:4]))
    planted = {
        "x.shift(-1)": "negative period",
        "x.shift(periods=-3)": "negative period",
        "x.diff(-1)": "negative period",
        "x.pct_change(-2)": "negative period",
        "x.rolling(5, center=True).mean()": "center=True",
        "x.bfill()": "bfill",
        "x.fillna(method='bfill')": "bfill",
        "x.interpolate()": "interpolate",
        "x - x.mean()": "full-series",
        "x / x.std()": "full-series",
        "x.rank(pct=True)": "full-series",
        "x.quantile(0.9)": "full-series",
        "np.std(x)": "full-series",
        "np.percentile(x, 90)": "full-series",
    }
    for src, needle in planted.items():
        hits = scan_source(src + "\n")
        if not any(needle in h for h in hits):
            raise CheckError(f"static scan missed {src!r}: {hits}")
    allowed = [
        "x.shift(1)",
        "x.diff()",
        "x.rolling(5, min_periods=5).mean()",
        "x.ewm(span=5, adjust=False).mean()",
        "x.expanding().max()",
        "wide.mean(axis=1)",
        "wide.rank(axis=1, pct=True)",
        "x.mean()  # causal-ok: test of the opt-out",
    ]
    for src in allowed:
        if scan_source(src + "\n"):
            raise CheckError(f"static scan flags causal code {src!r}: {scan_source(src)}")
    n_files = len(list((ROOT / "src/kestrel/features").glob("*.py")))
    return (
        f"no shift(-n)/center=True/bfill/full-series statistic in {n_files} features files; "
        f"{len(planted)} planted patterns caught, {len(allowed)} causal ones allowed"
    )


# --------------------------------------------------------------------------- registry


def check_registry_declarations() -> str:
    from kestrel.features import FEATURES, feature_table

    if set(FEATURES) != FAMILIES:
        raise CheckError(
            f"families differ from plan: extra {sorted(set(FEATURES) - FAMILIES)}, "
            f"missing {sorted(FAMILIES - set(FEATURES))}"
        )
    for fam, spec in FEATURES.items():
        p = spec.example
        if len(spec.param_names) != spec.n_params or len(p) != spec.n_params:
            raise CheckError(f"{fam}: param_names/example do not match n_params")
        if not spec.description or not callable(spec.lookback) or not callable(spec.outputs):
            raise CheckError(f"{fam}: missing description, lookback or outputs")
        lb = spec.lookback_for(p)
        outs = spec.outputs_for(p)
        if (
            not isinstance(lb, int)
            or lb < 1
            or not outs
            or not all(isinstance(o, str) for o in outs)
        ):
            raise CheckError(f"{fam}: lookback {lb!r} or outputs {outs!r} invalid")
    rows = feature_table()
    if [r["family"] for r in rows] != sorted(FAMILIES) or any(not r["outputs"] for r in rows):
        raise CheckError("feature_table() does not list every family with its outputs")
    json.dumps(rows)
    return f"{len(FEATURES)} families declare n_params, lookback, outputs, description; table ok"


def _families_with_params() -> list[tuple[str, tuple[float, ...]]]:
    """(family, params) pairs: each family's example and a small variant."""
    from kestrel.features import FEATURES

    small = {
        "ret": (3,),
        "ret_log": (3,),
        "vol": (5,),
        "sma": (5,),
        "ema": (5,),
        "macd": (3, 7, 4),
        "adx": (5,),
        "rsi": (5,),
        "boll": (7, 2.5),
        "zscore": (5,),
        "volz": (5,),
        "dollar_volume": (),
        "vol_regime": (5, 30),
        "trend_regime": (9,),
    }
    pairs = [(fam, spec.example) for fam, spec in sorted(FEATURES.items())]
    pairs += [(fam, tuple(map(float, small[fam]))) for fam in sorted(FEATURES)]
    return pairs


def check_outputs_and_lookbacks() -> str:
    from kestrel.features import FEATURES, build_features, feature_name

    frame = random_frame(800)
    n_checked = 0
    for fam, params in _families_with_params():
        spec = FEATURES[fam]
        name = feature_name(fam, params)
        out = build_features(frame, [name], per_year=365.0)
        added = [c for c in out.columns if c not in frame.columns]
        if added != list(spec.outputs_for(params)):
            raise CheckError(f"{name}: adds {added}, declares {list(spec.outputs_for(params))}")
        lb = spec.lookback_for(params)
        for col in added:
            if not out[col].notna().any():
                raise CheckError(f"{name}: column {col} is all NaN on 800 rows")
            first = int(out[col].notna().to_numpy().argmax())
            if first + 1 > lb:
                raise CheckError(f"{name}.{col}: first valid row {first} but lookback {lb}")
            if not spec.recursive and first + 1 != lb:
                raise CheckError(
                    f"{name}.{col}: window feature valid from row {first}, lookback {lb}"
                )
            if out[col].iloc[first:].isna().any():
                raise CheckError(f"{name}.{col}: NaN after the first valid row")
        n_checked += 1
    return (
        f"{n_checked} (family, params) pairs: columns added == outputs(); window features valid "
        "exactly from lookback, recursive ones no later than lookback"
    )


def check_registry_rejects() -> str:
    from kestrel.features import (
        FEATURES,
        canonical_name,
        check_requires,
        lookback_of,
        parse_feature_name,
        register,
        resolve,
    )
    from kestrel.features.registry import FeatureSpec

    bad = {
        "sma": "takes 1 parameter",
        "sma_20_30": "takes 1 parameter",
        "boll_20": "takes 2 parameter",
        "sma_x": "non-numeric",
        "sma_20.0": "not canonical",
        "sma_020": "not canonical",
        "sma_0": "at least 1",
        "sma_2.5": "whole number",
        "boll_20_0": "positive",
        "vol_1": "at least 2",
        "macd_26_12_9": "less than slow",
        "smaa_20": "unknown feature",
    }
    for name, needle in bad.items():
        expect_config_error(lambda n=name: parse_feature_name(n), repr(name), needle)
    if canonical_name("macd") != "macd_12_26_9" or resolve(["macd", "sma_5"]) != [
        "macd_12_26_9",
        "sma_5",
    ]:
        raise CheckError("bare family name with defaults does not resolve canonically")
    if parse_feature_name("boll_20_2.5")[1] != (20.0, 2.5):
        raise CheckError("fractional Bollinger k not parsed")

    def noop(df: Any, p: tuple[float, ...], per_year: float) -> Any:
        return df

    before = dict(FEATURES)
    expect_config_error(
        lambda: register("sma", n_params=1, example=(5,), lookback=lambda p: 5, description="x")(
            noop
        ),
        "'sma'",
        "registered twice",
    )
    if before != FEATURES:
        raise CheckError("a rejected registration changed FEATURES")
    scratch: dict[str, FeatureSpec] = {}
    cases: list[tuple[dict[str, Any], str]] = [
        ({"n_params": 2, "param_names": ("n",), "example": (5, 6)}, "param_names"),
        ({"n_params": 1, "defaults": (5, 6), "example": (5,)}, "defaults"),
        ({"n_params": 1}, "example has 0"),
        ({"n_params": 1, "example": (5,), "description": " "}, "description is empty"),
    ]
    for kwargs, needle in cases:
        kw = {"lookback": lambda p: 1, "description": "d", **kwargs}
        expect_config_error(
            lambda kw=kw: register("fam_x", registry=scratch, **kw)(noop), "'fam_x'", needle
        )
    if scratch:
        raise CheckError("rejected registrations leaked into the scratch registry")
    # Dependency order and cycles, on a scratch registry.
    for fam, depends, lookback in (
        ("base", (), lambda p: int(p[0])),
        ("derived", ("base_{0}",), lambda p: int(p[0]) + 1),
        ("loop_a", ("loop_b_{0}",), lambda p: 1),
        ("loop_b", ("loop_a_{0}",), lambda p: 1),
    ):
        register(
            fam,
            n_params=1,
            example=(5,),
            lookback=lookback,
            depends=depends,
            description=fam,
            registry=scratch,
        )(noop)
    if resolve(["derived_7"], registry=scratch) != ["base_7", "derived_7"]:
        raise CheckError("resolve() does not put dependencies first")
    if lookback_of(["derived_7"], registry=scratch) != 8:
        raise CheckError("lookback_of() ignores the resolved list")
    expect_config_error(
        lambda: resolve(["loop_a_3"], registry=scratch), "cycle", "loop_a_3 -> loop_b_3 -> loop_a_3"
    )
    expect_config_error(
        lambda: check_requires(["sma_2O"], owner="strategy 'typo'"), "strategy 'typo'", "sma_2O"
    )
    return (
        f"{len(bad)} malformed names rejected naming the feature; duplicate and inconsistent "
        "registrations rejected naming the family; dependencies ordered; cycle reported"
    )


# --------------------------------------------------------------------------- causality


def check_causal_every_family() -> str:
    from kestrel.features import (
        FEATURES,
        add_cross_sectional,
        assert_causal,
        build_features,
        feature_fn,
        feature_name,
    )

    frame = random_frame(420)
    n = 0
    for fam, params in _families_with_params():
        assert_causal(feature_fn(feature_name(fam, params), per_year=365.0), frame, n_cuts=12)
        n += 1
    if n < 2 * len(FEATURES):
        raise CheckError("not every family was checked")
    # Cross-sectional ranks over symbols with different histories (a late listing included).
    frames = {
        "A": random_frame(300, seed=1),
        "B": random_frame(300, seed=2),
        "C": random_frame(200, seed=3, start="2020-04-10"),
    }

    def xs(fr: dict[str, Any]) -> dict[str, Any]:
        built = {s: build_features(f, ["ret_5", "vol_10"]) for s, f in fr.items()}
        add_cross_sectional(built, ["ret_5", "vol_10"])
        return {s: f[[c for c in f.columns if c.startswith("xs_")]] for s, f in built.items()}

    assert_causal(xs, frames, n_cuts=10)
    return f"assert_causal passes for all {len(FEATURES)} families x 2 parameter sets and xs ranks"


def check_causal_negative_controls() -> str:
    import numpy as np
    import pandas as pd

    from kestrel.errors import KestrelError
    from kestrel.features import (
        CausalityError,
        Mismatch,
        assert_causal,
        compare_overlap,
        find_lookahead,
    )

    frame = random_frame(120)
    gappy = frame.copy()
    gappy.loc[gappy.index[40:45], "close"] = np.nan
    leaks: dict[str, tuple[Callable[[Any], Any], Any]] = {
        "shift(-1)": (lambda f: f["close"].shift(-1), frame),
        "centred rolling": (lambda f: f["close"].rolling(5, center=True).mean(), frame),
        "backfill": (lambda f: f["close"].bfill(), gappy),
        "full-series z-score": (
            lambda f: (f["close"] - f["close"].mean()) / f["close"].std(),
            frame,
        ),
        "last-row peek": (lambda f: f["close"] / f["close"].iloc[-1], frame),
        "future max": (lambda f: f["close"][::-1].cummax()[::-1], frame),
    }
    for label, (fn, data) in leaks.items():
        try:
            assert_causal(fn, data, n_cuts=60)
        except CausalityError as exc:
            if not isinstance(exc, KestrelError) or not isinstance(exc.mismatch, Mismatch):
                raise CheckError(f"{label}: CausalityError lacks its Mismatch") from exc
            continue
        raise CheckError(f"assert_causal missed a planted leak: {label}")
    # First mismatch timestamp: shift(-1) at cut 50 shows at row 50.
    cut = frame.index[50]
    mm = find_lookahead(lambda f: f["close"].shift(-1), frame, cuts=[50], perturb=False)
    if mm is None or mm.ts != cut or mm.cut != cut or mm.mode != "truncate":
        raise CheckError(f"first mismatch not at the cut row: {mm}")
    # The perturbation pass on its own: rows after the cut scaled, earlier rows must not move.
    moved = frame.copy()
    moved.loc[moved.index > cut, "close"] *= 1.37
    mm_p = compare_overlap(
        frame["close"] + frame["close"].shift(-1),
        moved["close"] + moved["close"].shift(-1),
        cut,
        mode="perturb",
    )
    if mm_p is None or mm_p.ts != cut or mm_p.mode != "perturb":
        raise CheckError(f"perturbation comparison did not flag the cut row: {mm_p}")
    if compare_overlap(frame["close"].shift(1), moved["close"].shift(1), cut) is not None:
        raise CheckError("compare_overlap flagged a causal series")
    # Dict inputs and outputs: one symbol reading another's next bar (03a's audit shape).
    frames = {"A": random_frame(80, seed=1), "B": random_frame(80, seed=2)}

    def cross_leak(fr: dict[str, Any]) -> Any:
        return pd.DataFrame({"A": fr["A"]["close"] / fr["B"]["close"].shift(-1)})

    mm2 = find_lookahead(cross_leak, frames, n_cuts=5)
    if mm2 is None or mm2.column != "A":
        raise CheckError(f"cross-symbol leak not reported on column A: {mm2}")
    return (
        f"{len(leaks)} planted leaks raise CausalityError; first_mismatch_ts at the cut; dict form"
    )


def check_exports_stable() -> str:
    import kestrel.features as feats
    from kestrel.features import FeatureBuilder, assert_causal, build_features, find_lookahead

    sig = inspect.signature(assert_causal)
    want = ["fn", "frame", "cuts", "n_cuts", "min_rows", "perturb", "rtol", "atol"]
    if list(sig.parameters) != want or list(inspect.signature(find_lookahead).parameters) != want:
        raise CheckError(f"assert_causal/find_lookahead signature changed: {sig}")
    for name in (
        "assert_causal",
        "find_lookahead",
        "compare_overlap",
        "feature_fn",
        "Mismatch",
        "CausalityError",
        "scan_source",
        "scan_package",
    ):
        if name not in feats.__all__:
            raise CheckError(f"kestrel.features does not export {name}")
    b = inspect.signature(FeatureBuilder.build).parameters
    if list(b) != ["self", "frames", "requires", "timeframe", "cross_sectional"] or (
        b["cross_sectional"].default is not None
    ):
        raise CheckError("FeatureBuilder.build signature changed")
    if list(inspect.signature(build_features).parameters) != ["frame", "requires", "per_year"]:
        raise CheckError("build_features signature changed")
    if "per_year" not in inspect.signature(FeatureBuilder).parameters:
        raise CheckError("FeatureBuilder(per_year=...) changed")
    return "assert_causal, find_lookahead and the builder API keep their published signatures"


# --------------------------------------------------------------------------- indicators


WORKED = re.compile(
    r"Worked example: ``(?P<name>[a-z_0-9.]+)`` on :func:`worked_frame`"
    r"(?:, per_year=(?P<per_year>\d+))?::\n\n(?P<table>(?: {4}.*\n?)+)"
)


def check_worked_examples() -> str:
    from kestrel.features import FEATURES, build_features, worked_frame
    from kestrel.features.registry import parse_feature_name

    frame = worked_frame()
    if len(frame) != 10:
        raise CheckError("worked_frame() is not 10 rows")
    n_values = 0
    for fam, spec in sorted(FEATURES.items()):
        doc = inspect.getdoc(spec.fn) or ""
        if "Formula" not in doc or "Lookback" not in doc:
            raise CheckError(f"{fam}: docstring lacks the formula or the lookback")
        matches = list(WORKED.finditer(doc + "\n"))
        if len(matches) != 1:
            raise CheckError(f"{fam}: expected one worked example, found {len(matches)}")
        m = matches[0]
        name, per_year = m["name"], float(m["per_year"] or 365)
        if parse_feature_name(name)[0].family != fam:
            raise CheckError(f"{fam}: worked example uses {name}")
        lines = [ln.split() for ln in m["table"].strip("\n").splitlines()]
        header, rows = lines[0], lines[1:]
        if header[0] != "row" or len(rows) != 10:
            raise CheckError(f"{fam}: worked table needs a header and 10 rows")
        ref = reference(name, frame, per_year)
        outputs = set(spec.outputs_for(parse_feature_name(name)[1]))
        if not outputs <= set(header):
            raise CheckError(f"{fam}: worked table lacks outputs {sorted(outputs - set(header))}")
        for j, col in enumerate(header[1:], start=1):
            impl = build_features(frame, [name], per_year=per_year)
            doc_vals = [float(r[j]) for r in rows]
            if col in frame.columns:
                truth = list(map(float, frame[col]))
                if not all(close_enough(a, b, 1e-9) for a, b in zip(doc_vals, truth, strict=True)):
                    raise CheckError(f"{fam}: input column {col} differs from worked_frame()")
                continue
            if col not in ref:
                raise CheckError(f"{fam}: no reference for column {col}")
            if col not in outputs:  # an intermediate shown for the hand check, e.g. vol_2
                impl = build_features(frame, [col], per_year=per_year)
            got = list(map(float, impl[col]))
            for t in range(10):
                if not close_enough(doc_vals[t], ref[col][t], 1e-6):
                    raise CheckError(
                        f"{fam}: docstring {col}[{t}]={doc_vals[t]} but the formula gives "
                        f"{ref[col][t]}"
                    )
                if not close_enough(got[t], ref[col][t], 1e-9):
                    raise CheckError(
                        f"{fam}: implementation {col}[{t}]={got[t]} but the formula gives "
                        f"{ref[col][t]}"
                    )
                n_values += 1
    # The same formulas on a long random frame (recursive seeds and windows well exercised).
    frame = random_frame(400)
    c, h, lo, v = (list(map(float, frame[k])) for k in ("close", "high", "low", "volume"))
    long_ref: dict[str, dict[str, list[float]]] = {
        "ret_20": {"ret_20": ref_ret(c, 20)},
        "ret_log_20": {"ret_log_20": ref_ret_log(c, 20)},
        "vol_20": {"vol_20": ref_vol(c, 20, 252)},
        "sma_50": {"sma_50": ref_sma(c, 50)},
        "ema_20": {"ema_20": ref_ema(c, 20)},
        "macd_12_26_9": dict(
            zip(
                ["macd_12_26_9", "macd_12_26_9_signal", "macd_12_26_9_hist"],
                ref_macd(c, 12, 26, 9),
                strict=True,
            )
        ),
        "adx_14": {"adx_14": ref_adx(h, lo, c, 14)},
        "rsi_14": {"rsi_14": ref_rsi(c, 14)},
        "boll_20_2": dict(
            zip(
                ["boll_20_2_mid", "boll_20_2_upper", "boll_20_2_lower"],
                ref_boll(c, 20, 2),
                strict=True,
            )
        ),
        "zscore_20": {"zscore_20": ref_z(c, 20)},
        "volz_20": {"volz_20": ref_z(v, 20)},
        "dollar_volume": {"dollar_volume": [a * b for a, b in zip(c, v, strict=True)]},
        "vol_regime_20_60": {"vol_regime_20_60": ref_vol_regime(c, 20, 60, 252)},
        "trend_regime_200": {"trend_regime_200": ref_trend(c, 200)},
    }
    for name in long_ref:
        out = build_features(frame, [name], per_year=252.0)
        for col, ref_vals in long_ref[name].items():
            got = list(map(float, out[col]))
            bad = [t for t in range(len(got)) if not close_enough(got[t], ref_vals[t], 1e-8)]
            if bad:
                t = bad[0]
                raise CheckError(f"{name}.{col}[{t}] = {got[t]}, formula gives {ref_vals[t]}")
    return (
        f"{len(FEATURES)} families: formula + lookback + worked 10-row example; {n_values} worked "
        f"values match formula and code; {len(long_ref)} features match on 400 rows"
    )


def check_per_year() -> str:
    import numpy as np

    from kestrel.backtest.engine import Backtester
    from kestrel.config import load_run_config, template_dir
    from kestrel.features import build_features
    from kestrel.strategies.base import BarContext, Strategy, StrategyParams

    frame = random_frame(200)
    a = build_features(frame, ["vol_20"], per_year=365.0)["vol_20"]
    b = build_features(frame, ["vol_20"], per_year=252.0)["vol_20"]
    ratio = (b / a).dropna().to_numpy()
    if not np.allclose(ratio, math.sqrt(252 / 365), rtol=1e-12):
        raise CheckError("vol does not scale with sqrt(per_year)")
    tagged = frame.copy()
    tagged.attrs["per_year"] = 1.0
    c = build_features(tagged, ["vol_20"], per_year=252.0)["vol_20"]
    if not np.allclose(c.dropna().to_numpy(), b.dropna().to_numpy(), rtol=0, atol=0):
        raise CheckError("vol reads frame.attrs instead of the explicit per_year")
    src = (ROOT / "src/kestrel/features/indicators.py").read_text(encoding="utf-8")
    if ".attrs" in src:
        raise CheckError("indicators.py still reads frame.attrs")

    # End to end: the engine annualises with the market's factor (252 for daily equities).
    class NeedsVol(Strategy):
        name = "check_needs_vol"
        Params = StrategyParams
        description = "check fixture"

        @property
        def requires(self) -> list[str]:
            return ["vol_20"]

        def on_bar(self, ctx: BarContext) -> dict[str, float]:
            return {}

    cfg = load_run_config(template_dir() / "quickstart_synthetic.yaml")
    cfg.market = "equities"
    cfg.backtest.start = frame.index[0].date()
    cfg.backtest.end = frame.index[-1].date()
    res = Backtester(cfg, NeedsVol(StrategyParams()), {"X": frame}).run()
    got = res.features["X"]["vol_20"].dropna().to_numpy()
    if cfg.annualisation != 252 or not np.allclose(got, b.dropna().to_numpy(), rtol=1e-12):
        raise CheckError(f"engine vol_20 not annualised with {cfg.annualisation}")
    return "vol scales with sqrt(per_year); frame.attrs ignored; engine passes 252 for equities 1d"


# --------------------------------------------------------------------------- builder


def _assert_same(a: Any, b: Any, label: str) -> None:
    import numpy as np

    if list(a.columns) != list(b.columns) or not a.index.equals(b.index):
        raise CheckError(f"{label}: columns or index differ")
    for col in a.columns:
        x, y = a[col].to_numpy(), b[col].to_numpy()
        if x.dtype.kind in "fiub":
            if not np.allclose(
                x.astype(float), y.astype(float), rtol=1e-9, atol=1e-12, equal_nan=True
            ):
                raise CheckError(f"{label}: column {col} differs from a fresh build")
        elif not (x == y).all():
            raise CheckError(f"{label}: column {col} differs from a fresh build")


def check_builder_cache() -> str:
    from kestrel.features import FeatureBuilder, build_features

    window = [
        "sma_20",
        "vol_20",
        "zscore_20",
        "boll_20_2",
        "vol_regime_10_40",
        "trend_regime_50",
        "ret_5",
        "ret_log_5",
        "volz_20",
        "dollar_volume",
    ]
    full = random_frame(600)
    full["symbol"] = "X"  # a text column, as real frames have
    fb = FeatureBuilder(per_year=365.0)
    first = fb.build({"X": full.iloc[:599]}, window, timeframe="1d")
    again = fb.build({"X": full.iloc[:599]}, window, timeframe="1d")
    if fb.hits != 1 or fb.misses != 1 or again["X"] is not first["X"]:
        raise CheckError(f"second build of the same frame is not a cache hit: {fb.stats}")
    # One new bar: incremental append, equal to a fresh build.
    one = fb.build({"X": full}, window, timeframe="1d")["X"]
    if fb.incremental != 1 or fb.misses != 1:
        raise CheckError(f"one new bar did not take the incremental path: {fb.stats}")
    _assert_same(one, build_features(full, window, per_year=365.0), "append 1 bar")
    # Sliding window (start moves forward) plus one bar, then three bars at once.
    fb2 = FeatureBuilder(per_year=365.0)
    fb2.build({"X": full.iloc[:500]}, window, timeframe="1d")
    slid = fb2.build({"X": full.iloc[1:501]}, window, timeframe="1d")["X"]
    _assert_same(slid, build_features(full.iloc[1:501], window, per_year=365.0), "sliding window")
    three = fb2.build({"X": full.iloc[1:504]}, window, timeframe="1d")["X"]
    _assert_same(three, build_features(full.iloc[1:504], window, per_year=365.0), "append 3 bars")
    if fb2.incremental != 2:
        raise CheckError(f"sliding window and 3-bar append not incremental: {fb2.stats}")
    # A revised bar (same shape, different close) is a miss, not a stale hit or an append.
    revised = full.iloc[1:505].copy()
    revised.iloc[300, revised.columns.get_loc("close")] *= 1.01
    rev = fb2.build({"X": revised}, window, timeframe="1d")["X"]
    _assert_same(rev, build_features(revised, window, per_year=365.0), "revised bar")
    if fb2.incremental != 2:
        raise CheckError("a revised bar was appended incrementally")
    same_shape = full.iloc[:599].copy()
    same_shape.iloc[-1, same_shape.columns.get_loc("close")] *= 1.05
    hits_before = fb.hits
    fb.build({"X": same_shape}, window, timeframe="1d")
    if fb.hits != hits_before:
        raise CheckError("a revised last bar with the same n_rows and last_ts hit the cache")
    # Recursive smoothers are never appended incrementally.
    fb3 = FeatureBuilder(per_year=365.0)
    fb3.build({"X": full.iloc[:599]}, ["rsi_14", "sma_20"], timeframe="1d")
    rec = fb3.build({"X": full}, ["rsi_14", "sma_20"], timeframe="1d")["X"]
    if fb3.incremental != 0 or fb3.misses != 2:
        raise CheckError(f"a recursive feature list was appended: {fb3.stats}")
    _assert_same(rec, build_features(full, ["rsi_14", "sma_20"], per_year=365.0), "recursive")
    # Size cap and clear().
    fb4 = FeatureBuilder(per_year=365.0, max_entries=3)
    fb4.build({f"S{i}": random_frame(100, seed=i) for i in range(5)}, ["sma_5"], timeframe="1d")
    if len(fb4) != 3 or fb4.evictions != 2:
        raise CheckError(f"size cap not enforced: {fb4.stats}")
    fb4.clear()
    misses = fb4.misses
    fb4.build({"S4": random_frame(100, seed=4)}, ["sma_5"], timeframe="1d")
    if len(fb4) != 1 or fb4.misses != misses + 1:
        raise CheckError("clear() did not empty the cache")
    # Cross-sectional build is cached and matches a fresh computation.
    fb5 = FeatureBuilder(per_year=365.0)
    frames = {s: random_frame(150, seed=i) for i, s in enumerate("ABC")}
    x1 = fb5.build(frames, ["ret_5"], timeframe="1d", cross_sectional=["ret_5"])
    x2 = fb5.build(frames, ["ret_5"], timeframe="1d", cross_sectional=["ret_5"])
    for s in frames:
        _assert_same(x1[s], x2[s], f"xs cache {s}")
        if "xs_rank_ret_5" not in x1[s].columns:
            raise CheckError("cross-sectional columns missing")
    return (
        "hit on repeat; 1-bar, 3-bar and sliding appends equal fresh builds; revised bars and "
        "recursive lists rebuild; size cap evicts LRU; clear() empties; xs cached"
    )


def check_cross_sectional() -> str:
    import pandas as pd

    from kestrel.features import add_cross_sectional

    idx = pd.date_range("2024-01-01", periods=3, freq="D", tz="UTC")
    frames = {
        "A": pd.DataFrame({"m": [1.0, 5.0, 2.0]}, index=idx),
        "B": pd.DataFrame({"m": [3.0, 4.0, 2.0]}, index=idx),
        "C": pd.DataFrame({"m": [2.0, float("nan")]}, index=idx[[0, 2]]),
    }
    add_cross_sectional(frames, ["m"])
    want_rank = {"A": [1 / 3, 1.0, 0.75], "B": [1.0, 0.5, 0.75], "C": [2 / 3, NAN]}
    want_z = {"A": [-1.224745, 1.0, NAN], "B": [1.224745, -1.0, NAN], "C": [0.0, NAN]}
    for s in frames:
        r = list(map(float, frames[s]["xs_rank_m"]))
        z = list(map(float, frames[s]["xs_z_m"]))
        if not all(close_enough(a, b, 1e-6) for a, b in zip(r, want_rank[s], strict=True)):
            raise CheckError(f"xs_rank for {s}: {r} want {want_rank[s]}")
        if not all(close_enough(a, b, 1e-6) for a, b in zip(z, want_z[s], strict=True)):
            raise CheckError(f"xs_z for {s}: {z} want {want_z[s]}")
    # NaN excluded, not ranked last; a lone valid symbol gets no rank.
    one = pd.date_range("2024-01-01", periods=1, freq="D", tz="UTC")
    f2 = {
        "A": pd.DataFrame({"m": [1.0]}, index=one),
        "B": pd.DataFrame({"m": [float("nan")]}, index=one),
        "C": pd.DataFrame({"m": [2.0]}, index=one),
    }
    add_cross_sectional(f2, ["m"])
    ranks = {s: float(f["xs_rank_m"].iloc[0]) for s, f in f2.items()}
    if ranks["A"] != 0.5 or ranks["C"] != 1.0 or not math.isnan(ranks["B"]):
        raise CheckError(f"NaN input not excluded from the rank: {ranks}")
    f3 = {"A": pd.DataFrame({"m": [1.0]}, index=one), "B": pd.DataFrame({"m": [NAN]}, index=one)}
    add_cross_sectional(f3, ["m"])
    if not math.isnan(float(f3["A"]["xs_rank_m"].iloc[0])):
        raise CheckError("a single valid symbol was ranked")
    return "docstring example reproduced; NaN inputs excluded (not ranked last); one symbol -> NaN"


# --------------------------------------------------------------------------- strategy contract


def check_validate_targets() -> str:
    import numpy as np

    from kestrel.strategies.base import validate_targets

    uni = ("A", "B", "C")
    bad: list[tuple[dict[str, Any], str]] = [
        ({"Z": 0.1}, "outside the universe"),
        ({"A": float("nan")}, "non-finite"),
        ({"A": float("inf")}, "non-finite"),
        ({"A": float("-inf")}, "non-finite"),
        ({"A": "0.5"}, "non-numeric"),
        ({"A": True}, "non-numeric"),
        ({"A": None}, "non-numeric"),
        ({"A": 0.7, "B": 0.5}, "sum to 1.2000 > 1"),
        ({"A": 0.7, "B": 0.5, "C": -0.4}, "sum to 1.2000 > 1"),
    ]
    for targets, needle in bad:
        expect_config_error(lambda t=targets: validate_targets(t, uni), needle)
    out = validate_targets({"A": 0.6, "B": -0.5, "C": np.float32(0.25)}, uni)
    if out != {"A": 0.6, "B": -0.5, "C": 0.25} or not all(type(v) is float for v in out.values()):
        raise CheckError(f"valid targets changed: {out}")
    validate_targets({"A": 0.5, "B": 0.5 + 1e-12}, uni)
    return f"{len(bad)} bad outputs raise ConfigError; negative weights pass through as floats"


def check_requires_at_construction() -> str:
    from kestrel.strategies.base import Strategy, StrategyParams, build_strategy

    class Typo(Strategy):
        name = "check_typo"

        @property
        def requires(self) -> list[str]:
            return ["sma_20", "rsi_1O"]

    expect_config_error(lambda: Typo(StrategyParams()), "strategy 'check_typo'", "rsi_1O")

    class BadXs(Strategy):
        name = "check_bad_xs"
        cross_sectional = ("ret_60",)

        @property
        def requires(self) -> list[str]:
            return ["ret_20"]

    expect_config_error(lambda: BadXs(StrategyParams()), "strategy 'check_bad_xs'", "ret_60")
    expect_config_error(lambda: build_strategy("sma_cross", {"fast": 30, "slow": 20}), "fast")
    expect_config_error(lambda: build_strategy("sma_cross", {"fast": 1}), "fast")
    expect_config_error(lambda: build_strategy("sma_cross", {"slow": 401}), "slow")
    expect_config_error(lambda: build_strategy("sma_cross", {"speed": 3}), "speed")
    expect_config_error(
        lambda: build_strategy("boll_revert", {"weight_per_position": 0.5}), "exceeds 1"
    )
    sma = build_strategy("sma_cross")
    if sma.requires != ["sma_20", "sma_50"]:
        raise CheckError(f"sma_cross defaults: {sma.requires}")
    br = build_strategy("boll_revert", {"k": 2.5})
    if br.requires != ["boll_20_2.5", "rsi_14", "vol_regime_20_250"]:
        raise CheckError(f"boll_revert requires: {br.requires}")
    off = build_strategy("boll_revert", {"disable_in_high_vol": False})
    if off.requires != ["boll_20_2", "rsi_14"]:
        raise CheckError(f"boll_revert without the regime filter still requires it: {off.requires}")
    doc = inspect.getdoc(Strategy) or ""
    if "deterministic" not in doc:
        raise CheckError("Strategy docstring does not state that on_bar is deterministic")
    return "typo and missing xs column fail at construction naming the strategy; params validated"


def check_schema() -> str:
    from kestrel.strategies import STRATEGIES

    for name in ("sma_cross", "boll_revert"):
        cls = STRATEGIES[name]
        schema = cls.schema()
        json.dumps(schema)
        if schema.get("title") != name or not schema.get("description"):
            raise CheckError(f"{name}: schema lacks its title or description")
        problems = cls.schema_problems()
        if problems:
            raise CheckError("; ".join(problems))
        props = schema["properties"]
        if any("default" not in p for p in props.values()):
            raise CheckError(f"{name}: a param has no default")
    sma = STRATEGIES["sma_cross"].schema()["properties"]
    want = {"fast": (2, 200, 20), "slow": (3, 400, 50)}
    for k, (lo, hi, default) in want.items():
        got = (sma[k].get("minimum"), sma[k].get("maximum"), sma[k].get("default"))
        if got != (lo, hi, default):
            raise CheckError(f"sma_cross.{k} range/default {got}, plan says {(lo, hi, default)}")
    others = {
        n: len(c.schema_problems())
        for n, c in STRATEGIES.items()
        if n not in ("sma_cross", "boll_revert")
    }
    for n in STRATEGIES:
        json.dumps(STRATEGIES[n].schema())
    return (
        "sma_cross and boll_revert schemas: title, description, default and range per param "
        f"(other strategies' gaps, not 02b's: {others})"
    )


# --------------------------------------------------------------------------- strategy behaviour


def _ctx(rows: dict[str, dict[str, float]], i: int) -> Any:
    import pandas as pd

    from kestrel.strategies.base import BarContext

    ts = pd.Timestamp("2024-01-01", tz="UTC") + pd.Timedelta(days=i)
    feats = {s: pd.DataFrame([r], index=pd.DatetimeIndex([ts], name="ts")) for s, r in rows.items()}
    return BarContext(
        ts=ts.to_pydatetime(), features=feats, positions={}, cash=0.0, equity=1.0, bar_index=i
    )


def check_sma_cross_behaviour() -> str:
    from kestrel.strategies.base import build_strategy

    s = build_strategy("sma_cross", {"fast": 2, "slow": 3, "max_positions": 2})
    rows = {
        "A": {"close": 1.0, "sma_2": 10.5, "sma_3": 10.0},  # long, spread 5%
        "B": {"close": 1.0, "sma_2": 10.0, "sma_3": 10.0},  # tie: no position
        "C": {"close": 1.0, "sma_2": NAN, "sma_3": 10.0},  # NaN: no position
        "D": {"close": 1.0, "sma_2": 9.0, "sma_3": 10.0},  # below: no position
        "E": {"close": 1.0, "sma_2": 12.0, "sma_3": 10.0},  # long, spread 20%
        "F": {"close": 1.0, "sma_2": 10.1, "sma_3": 10.0},  # long, spread 1%: dropped by the cap
    }
    got = s.on_bar(_ctx(rows, 0))
    if got != {"A": 0.5, "E": 0.5}:
        raise CheckError(f"sma_cross targets {got}, want A and E at 0.5")
    one = s.on_bar(_ctx({"A": rows["A"], "B": rows["B"]}, 1))
    if one != {"A": 1.0}:
        raise CheckError(f"single long should get weight 1: {one}")
    if s.on_bar(_ctx({"B": rows["B"], "C": rows["C"]}, 2)) != {}:
        raise CheckError("ties and NaNs produced a position")
    return "long only when fast > slow; ties and NaNs flat; equal weight; cap keeps widest spreads"


def check_boll_revert_behaviour() -> str:
    from kestrel.strategies.base import build_strategy, state_from_json, state_to_json

    p = {"max_hold_bars": 3, "max_positions": 2, "weight_per_position": 0.5}
    entry = {
        "close": 90.0,
        "boll_20_2_lower": 95.0,
        "boll_20_2_mid": 100.0,
        "rsi_14": 20.0,
        "vol_regime_20_250": 0.0,
    }
    hold = {**entry, "close": 96.0, "rsi_14": 40.0}  # between bands, no entry signal
    s = build_strategy("boll_revert", p)
    seq: list[dict[str, float]] = [entry, hold, hold, hold, hold]
    targets = []
    counters = []
    for i, row in enumerate(seq):
        targets.append(s.on_bar(_ctx({"A": row}, i)))
        counters.append(s.state()["held"].get("A"))
    if [bool(t) for t in targets] != [True, True, True, False, False] or counters[:3] != [0, 1, 2]:
        raise CheckError(f"time exit wrong (entry bar must be bar 0): {targets} {counters}")
    # Time exit and a fresh entry signal on the same bar resolve to flat; re-entry next bar.
    s = build_strategy("boll_revert", p)
    seq = [entry, hold, hold, entry, entry]
    got = [s.on_bar(_ctx({"A": row}, i)) for i, row in enumerate(seq)]
    if [bool(t) for t in got] != [True, True, True, False, True]:
        raise CheckError(f"exit + entry on one bar did not resolve to flat: {got}")
    # Mid-band exit.
    s = build_strategy("boll_revert", p)
    got = [s.on_bar(_ctx({"A": r}, i)) for i, r in enumerate([entry, {**hold, "close": 100.0}])]
    if got[1]:
        raise CheckError("close at the mid band did not exit")
    # Regime filter: high (2) and unknown (NaN) block entries; mid (1) allows; filter off ignores.
    for regime, allowed in ((2.0, False), (NAN, False), (1.0, True), (0.0, True)):
        s = build_strategy("boll_revert", p)
        if bool(s.on_bar(_ctx({"A": {**entry, "vol_regime_20_250": regime}}, 0))) != allowed:
            raise CheckError(f"regime {regime}: entry allowed should be {allowed}")
    s = build_strategy("boll_revert", {**p, "disable_in_high_vol": False})
    if not s.on_bar(_ctx({"A": {**entry, "vol_regime_20_250": 2.0}}, 0)):
        raise CheckError("filter off still blocked a high-vol entry")
    # Cap: lowest RSI first.
    s = build_strategy("boll_revert", p)
    rows = {
        "A": {**entry, "rsi_14": 25.0},
        "B": {**entry, "rsi_14": 10.0},
        "C": {**entry, "rsi_14": 15.0},
    }
    if set(s.on_bar(_ctx(rows, 0))) != {"B", "C"}:
        raise CheckError("cap did not keep the lowest-RSI candidates")
    # A held symbol without a bar is dropped.
    if s.on_bar(_ctx({"C": hold}, 1)) != {"C": 0.5} or set(s.state()["held"]) != {"C"}:
        raise CheckError("a held symbol missing from ctx.features was kept")
    # JSON round trip mid-sequence: the restored copy continues identically.
    s = build_strategy("boll_revert", p)
    s.on_bar(_ctx({"A": entry, "B": hold}, 0))
    text = state_to_json(s)
    clone = build_strategy("boll_revert", p)
    state_from_json(clone, text)
    for i, row in enumerate([hold, entry, hold, hold], start=1):
        if s.on_bar(_ctx({"A": row, "B": entry}, i)) != clone.on_bar(
            _ctx({"A": row, "B": entry}, i)
        ):
            raise CheckError("restored boll_revert diverged")
    expect_config_error(lambda: clone.load_state({"held": {"A": -1}}), "bad counter")
    return (
        "entry bar not held (N=3 -> targets on 3 bars); exit+entry -> flat; mid exit; "
        "high/unknown regime blocks; lowest RSI first; state round-trips"
    )


def _drive(strategy: Any, feats: dict[str, Any], start: int = 0, stop: int | None = None) -> Any:
    """Run ``strategy.on_bar`` over the merged calendar like the engine does; return targets."""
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
        stamps.append(ts)
        records.append(validate_targets(strategy.on_bar(ctx), symbols))
    out = pd.DataFrame(records, index=pd.DatetimeIndex(stamps), columns=list(symbols), dtype=float)
    return out.fillna(0.0)


def _quickstart_project() -> tuple[Any, Path]:
    from kestrel.config import install_templates, load_run_config

    project = SCRATCH / "project"
    if not project.exists():
        project.mkdir()
        install_templates(project)
    return load_run_config(project / "configs/quickstart_synthetic.yaml"), project


def check_strategies_on_fixtures() -> str:
    from kestrel.backtest.runner import load_frames, run_backtest
    from kestrel.features import FeatureBuilder
    from kestrel.reporting.export import write_metrics_json
    from kestrel.strategies.base import build_strategy, state_from_json, state_to_json

    base, project = _quickstart_project()
    lines = []
    for name in ("sma_cross", "boll_revert"):
        cfg = base.with_strategy(name)
        frames = load_frames(cfg, root=project)
        res = run_backtest(cfg, frames=frames, root=project)
        out = write_metrics_json(res, project / "reports" / res.run_id / "metrics.json")
        n_trades = int(res.metrics.get("n_trades", 0))
        if not out.is_file() or n_trades <= 0:
            raise CheckError(f"{name}: backtest on the fixtures made {n_trades} trades")
        # Restart mid-run from JSON state: the restored strategy continues identically.
        strat = build_strategy(name, cfg.strategy.params)
        feats = FeatureBuilder(per_year=cfg.annualisation).build(
            frames, strat.requires, timeframe=cfg.timeframe
        )
        warm = FeatureBuilder.warmup(strat.requires) + strat.warmup_bars()
        n_bars = len(set().union(*(set(f.index) for f in feats.values())))
        half = (warm + n_bars) // 2
        a = build_strategy(name, cfg.strategy.params)
        first = _drive(a, feats, warm, half)
        b = build_strategy(name, cfg.strategy.params)
        state_from_json(b, state_to_json(a))
        rest_a = _drive(a, feats, half)
        rest_b = _drive(b, feats, half)
        if not rest_a.equals(rest_b):
            raise CheckError(f"{name}: strategy restored from JSON state diverged")
        whole = _drive(build_strategy(name, cfg.strategy.params), feats, warm)
        joined = first.combine_first(rest_a).reindex(whole.index).fillna(0.0)
        if not joined.equals(whole.reindex(columns=joined.columns)):
            raise CheckError(f"{name}: split run differs from one uninterrupted run")
        held = (whole > 0).any(axis=1).sum()
        lines.append(f"{name} {n_trades} trades, {held} bars invested")
    return "quickstart fixtures: " + "; ".join(lines) + "; JSON state restart identical"


def check_strategy_level_audit() -> str:
    from kestrel.features import FeatureBuilder, assert_causal
    from kestrel.strategies.base import build_strategy

    base, project = _quickstart_project()
    from kestrel.backtest.runner import load_frames

    done = []
    for name in ("sma_cross", "boll_revert"):
        cfg = base.with_strategy(name)
        frames = {s: f.iloc[-700:] for s, f in load_frames(cfg, root=project).items()}
        probe = build_strategy(name, cfg.strategy.params)
        warm = FeatureBuilder.warmup(probe.requires) + probe.warmup_bars()

        def targets(fr: dict[str, Any], name: str = name, cfg: Any = cfg, warm: int = warm) -> Any:
            strat = build_strategy(name, cfg.strategy.params)
            feats = FeatureBuilder(per_year=cfg.annualisation).build(
                fr, strat.requires, timeframe=cfg.timeframe
            )
            return _drive(strat, feats, warm)

        assert_causal(targets, frames, n_cuts=3, min_rows=warm + 50)
        done.append(name)
    return f"targets of {', '.join(done)} unchanged when later bars are removed or perturbed"


def check_template() -> str:
    from kestrel.strategies import STRATEGIES
    from kestrel.strategies.base import Strategy, build_strategy, state_from_json, state_to_json

    path = ROOT / "src/kestrel/_templates/strategy_template.py"
    text = path.read_text(encoding="utf-8")
    code = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if len(code) > 45 or text.count("#") < 5:
        raise CheckError(f"template is {len(code)} non-blank lines with {text.count('#')} comments")
    spec = importlib.util.spec_from_file_location("kestrel_check_strategy_template", path)
    if spec is None or spec.loader is None:
        raise CheckError("template cannot be imported")
    before = set(STRATEGIES)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
        added = set(STRATEGIES) - before
        if len(added) != 1:
            raise CheckError(f"template registered {sorted(added)}")
        name = added.pop()
        cls = STRATEGIES[name]
        if not issubclass(cls, Strategy) or cls.schema_problems():
            raise CheckError(f"template schema problems: {cls.schema_problems()}")
        strat = build_strategy(name)
        cfg, project = _quickstart_project()
        from kestrel.backtest.runner import load_frames
        from kestrel.features import FeatureBuilder

        frames = load_frames(cfg, root=project)
        feats = FeatureBuilder(per_year=cfg.annualisation).build(
            frames, strat.requires, timeframe=cfg.timeframe
        )
        targets = _drive(strat, feats, FeatureBuilder.warmup(strat.requires), None)
        if not (targets.to_numpy() > 0).any():
            raise CheckError("template strategy never invested on the fixtures")
        state_from_json(strat, state_to_json(strat))
    finally:
        for n in set(STRATEGIES) - before:
            del STRATEGIES[n]
    return f"template: {len(code)} code lines, registers, schema complete, runs on the fixtures"


def check_package_imports_xs_rank() -> str:
    import dataclasses

    from kestrel.strategies import STRATEGIES
    from kestrel.strategies.base import BarContext, Fill, PositionView

    if {"sma_cross", "boll_revert", "xs_rank"} - set(STRATEGIES):
        raise CheckError(f"registered strategies: {sorted(STRATEGIES)}")
    frozen = {
        BarContext: ["ts", "features", "positions", "cash", "equity", "regimes", "bar_index"],
        Fill: ["ts", "symbol", "side", "qty", "price", "fee", "reason"],
        PositionView: ["symbol", "qty", "avg_cost", "market_value"],
    }
    for cls, fields in frozen.items():
        if [f.name for f in dataclasses.fields(cls)] != fields:
            raise CheckError(f"{cls.__name__} fields changed")
    return (
        "strategies package registers sma_cross, boll_revert, xs_rank; contract dataclasses intact"
    )


CHECKS: tuple[tuple[str, Callable[[], str], bool], ...] = (
    # (name, function, slow)
    ("ruff", check_ruff, False),
    ("mypy", check_mypy, True),
    ("lint-imports", check_lint_imports, False),
    ("static-ban", check_static_ban, False),
    ("registry-declarations", check_registry_declarations, False),
    ("outputs-and-lookbacks", check_outputs_and_lookbacks, False),
    ("registry-rejects", check_registry_rejects, False),
    ("causal-every-family", check_causal_every_family, False),
    ("causal-negative-controls", check_causal_negative_controls, False),
    ("exports-stable", check_exports_stable, False),
    ("worked-examples", check_worked_examples, False),
    ("per-year", check_per_year, False),
    ("builder-cache", check_builder_cache, False),
    ("cross-sectional", check_cross_sectional, False),
    ("validate-targets", check_validate_targets, False),
    ("requires-at-construction", check_requires_at_construction, False),
    ("schema", check_schema, False),
    ("sma-cross", check_sma_cross_behaviour, False),
    ("boll-revert", check_boll_revert_behaviour, False),
    ("strategies-on-fixtures", check_strategies_on_fixtures, False),
    ("strategy-level-audit", check_strategy_level_audit, True),
    ("template", check_template, False),
    ("package", check_package_imports_xs_rank, False),
)


def main(argv: list[str] | None = None) -> int:
    global SCRATCH
    parser = argparse.ArgumentParser(description="plan 02b done-when checks")
    parser.add_argument("--fast", action="store_true", help="skip mypy and the strategy audit")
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
    with tempfile.TemporaryDirectory(prefix=f"kestrel-check02b-{stamp}-") as tmp:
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
        print(f"checks/02b: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/02b: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
