"""The causality guard on every feature family, and the guard itself on planted leaks.

``docs/SPEC.md`` section 7: "a test shifts the input and asserts no change in earlier rows".

Here each family runs at small parameters with the truncation pass (spec 17's unit test). The
sweep at each family's example parameters, with the perturbation pass as well (later rows scaled
instead of removed), longer frames and more cuts, is in
``tests/integration/strategies/test_pipeline_causality.py``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from kestrel.errors import KestrelError
from kestrel.features import (
    FEATURES,
    CausalityError,
    Mismatch,
    add_cross_sectional,
    assert_causal,
    build_features,
    compare_overlap,
    feature_fn,
    find_lookahead,
    outputs_of,
    parse_feature_name,
    scan_package,
    scan_source,
)
from kestrel.features.causality import PERTURB_FACTOR
from tests.unit.features.test_indicators import random_ohlcv

SMALL_CAUSAL: dict[str, str] = {
    "ret": "ret_3",
    "ret_log": "ret_log_3",
    "vol": "vol_4",
    "sma": "sma_4",
    "ema": "ema_4",
    "macd": "macd_3_6_3",
    "adx": "adx_3",
    "rsi": "rsi_3",
    "boll": "boll_4_2.5",
    "zscore": "zscore_4",
    "volz": "volz_4",
    "dollar_volume": "dollar_volume",
    "vol_regime": "vol_regime_3_6",
    "trend_regime": "trend_regime_6",
}


def test_every_family_is_in_the_causality_sweep() -> None:
    assert set(SMALL_CAUSAL) == set(FEATURES)
    assert all(parse_feature_name(n)[0].family == f for f, n in SMALL_CAUSAL.items())


@pytest.mark.parametrize("family", sorted(SMALL_CAUSAL))
def test_family_is_causal(family: str) -> None:
    """Spec 17: truncate the input after a cut; every earlier output row is unchanged."""
    name = SMALL_CAUSAL[family]
    frame = random_ohlcv(n=30, seed=3)
    # Cuts at rows 0, 10, 19 and 28: inside and after every small lookback.
    assert_causal(feature_fn(name, per_year=365.0), frame, n_cuts=4, perturb=False)


def test_cross_sectional_ranks_are_causal_with_a_late_listing() -> None:
    frames = {
        "A": random_ohlcv(n=24, seed=1),
        "B": random_ohlcv(n=24, seed=2),
        "C": random_ohlcv(n=24, seed=3).iloc[8:],  # listed 8 bars later
    }

    def ranked(fr: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
        built = {s: build_features(f, ["ret_3"]) for s, f in fr.items()}
        add_cross_sectional(built, ["ret_3"])
        return {s: f.filter(like="xs_") for s, f in built.items()}

    assert_causal(ranked, frames, n_cuts=3, perturb=False)


def test_feature_fn_returns_only_the_output_columns() -> None:
    fn = feature_fn(["macd_3_6_3", "sma_4"])
    out = fn(random_ohlcv(n=30))
    assert list(out.columns) == outputs_of(["macd_3_6_3", "sma_4"])
    assert list(feature_fn("dollar_volume")(random_ohlcv(n=5)).columns) == ["dollar_volume"]


# --------------------------------------------------------------------------- planted leaks


def _gappy() -> pd.DataFrame:
    frame = random_ohlcv(n=60)
    frame.loc[frame.index[18:24], "close"] = np.nan  # the default cut at row 19 falls inside
    return frame


LEAKS: dict[str, tuple[Callable[[pd.DataFrame], Any], Callable[[], pd.DataFrame]]] = {
    "shift(-1)": (lambda f: f["close"].shift(-1), lambda: random_ohlcv(n=60)),
    "centred rolling mean": (
        lambda f: f["close"].rolling(5, center=True).mean(),
        lambda: random_ohlcv(n=60),
    ),
    "backfill": (lambda f: f["close"].bfill(), _gappy),
    "full-series z-score": (
        lambda f: (f["close"] - f["close"].mean()) / f["close"].std(),
        lambda: random_ohlcv(n=60),
    ),
    "last-row peek": (lambda f: f["close"] / f["close"].iloc[-1], lambda: random_ohlcv(n=60)),
    "reverse cummax": (lambda f: f["close"][::-1].cummax()[::-1], lambda: random_ohlcv(n=60)),
}


@pytest.mark.parametrize("label", sorted(LEAKS))
def test_guard_catches_a_planted_leak(label: str) -> None:
    fn, data = LEAKS[label]
    with pytest.raises(CausalityError) as err:
        assert_causal(fn, data(), n_cuts=4, perturb=False)
    assert isinstance(err.value, KestrelError)
    assert isinstance(err.value.mismatch, Mismatch)
    assert str(err.value) == err.value.mismatch.as_text()


def test_first_mismatch_is_reported_at_the_cut_row() -> None:
    frame = random_ohlcv(n=60)
    cut = frame.index[30]
    found = find_lookahead(lambda f: f["close"].shift(-1), frame, cuts=[30], perturb=False)
    assert found is not None
    assert (found.ts, found.cut, found.mode, found.key, found.column) == (
        cut,
        cut,
        "truncate",
        "",
        "",
    )
    assert found.full == pytest.approx(float(frame["close"].iloc[31]))
    assert found.recomputed is not None and np.isnan(found.recomputed)
    text = found.as_text()
    assert text.startswith("lookahead: <series> at ")
    assert "were removed" in text


def test_perturbation_finds_a_leak_and_names_the_mode() -> None:
    frame = random_ohlcv(n=60)
    cut = frame.index[30]
    moved = frame.copy()
    moved.loc[moved.index > cut, "close"] *= PERTURB_FACTOR
    leak = compare_overlap(
        frame["close"] + frame["close"].shift(-1),
        moved["close"] + moved["close"].shift(-1),
        cut,
        mode="perturb",
    )
    assert leak is not None and leak.ts == cut and leak.mode == "perturb"
    assert "were perturbed" in leak.as_text()
    causal = compare_overlap(frame["close"].shift(1), moved["close"].shift(1), cut)
    assert causal is None


def test_earliest_affected_row_is_reported() -> None:
    """A two-bar leak changes the row before the cut too; that row is the one reported."""
    frame = random_ohlcv(n=40)
    found = find_lookahead(lambda f: f["close"].shift(-2), frame, cuts=[10])
    assert found is not None and found.ts == frame.index[9] and found.cut == frame.index[10]


def test_guard_reports_a_cross_symbol_leak_by_column() -> None:
    frames = {"A": random_ohlcv(n=40, seed=1), "B": random_ohlcv(n=40, seed=2)}

    def leak(fr: dict[str, pd.DataFrame]) -> pd.DataFrame:
        return pd.DataFrame({"A": fr["A"]["close"] / fr["B"]["close"].shift(-1)})

    found = find_lookahead(leak, frames, n_cuts=5, perturb=False)
    assert found is not None and found.column == "A" and found.key == ""


def test_guard_names_the_symbol_for_dict_outputs() -> None:
    frames = {"A": random_ohlcv(n=30, seed=1), "B": random_ohlcv(n=30, seed=2)}

    def per_symbol(fr: dict[str, pd.DataFrame]) -> dict[str, pd.Series]:
        return {"A": fr["A"]["close"].shift(1), "B": fr["B"]["close"].shift(-1)}

    found = find_lookahead(per_symbol, frames, n_cuts=4, perturb=False)
    assert found is not None and found.key == "B"
    assert found.as_text().startswith("lookahead: B.")


def test_guard_accepts_explicit_timestamp_cuts() -> None:
    frame = random_ohlcv(n=30)
    cuts: list[Any] = [frame.index[5], np.int64(12), 20]
    assert find_lookahead(lambda f: f["close"].diff(), frame, cuts=cuts, perturb=False) is None
    leak = find_lookahead(lambda f: f["close"].diff(-1), frame, cuts=cuts, perturb=False)
    assert leak is not None and leak.cut == frame.index[5]


def test_guard_needs_two_rows() -> None:
    one = random_ohlcv(n=1)
    assert find_lookahead(lambda f: f["close"].shift(-1), one) is None
    assert find_lookahead(lambda f: f, {}) is None


def test_default_cuts_start_at_min_rows() -> None:
    frame = random_ohlcv(n=30)
    seen: list[int] = []

    def spy(f: pd.DataFrame) -> pd.Series:
        seen.append(len(f))
        return f["close"]

    assert_causal(spy, frame, n_cuts=3, min_rows=10, perturb=False)
    # One full call, then one per cut at rows 9, 18 and 28 (the second-last row).
    assert seen == [30, 10, 19, 29]


# --------------------------------------------------------------------------- compare_overlap


def _frame(values: dict[str, list[Any]], start: int = 0) -> pd.DataFrame:
    n = len(next(iter(values.values())))
    index = pd.date_range("2024-01-01", periods=n, freq="D", tz="UTC") + pd.Timedelta(days=start)
    return pd.DataFrame(values, index=index)


def test_compare_overlap_reports_a_missing_column_or_key() -> None:
    a = _frame({"x": [1.0, 2.0, 3.0], "y": [1.0, 1.0, 1.0]})
    b = _frame({"x": [1.0, 2.0, 3.0]})
    cut = a.index[1]
    missing_col = compare_overlap(a, b, cut)
    assert missing_col is not None and missing_col.column == "y" and missing_col.full is None
    missing_key = compare_overlap({"A": a, "B": a}, {"A": a}, cut)
    assert missing_key is not None and missing_key.key == "B" and missing_key.column == ""
    assert compare_overlap({"A": a}, {"A": a.iloc[2:]}, a.index[0]) is not None


def test_compare_overlap_reports_a_row_present_on_one_side() -> None:
    a = _frame({"x": [1.0, 2.0, 3.0]})
    found = compare_overlap(a, a.drop(a.index[1]), a.index[2])
    assert found is not None and found.ts == a.index[1] and found.recomputed is None


def test_compare_overlap_tolerances_and_nans() -> None:
    a = _frame({"x": [1.0, np.nan, 3.0]})
    close = _frame({"x": [1.0 + 1e-13, np.nan, 3.0]})
    assert compare_overlap(a, close, a.index[2]) is None
    far = _frame({"x": [1.0, 2.0, 3.0]})
    found = compare_overlap(a, far, a.index[2])
    assert found is not None and found.ts == a.index[1]
    assert compare_overlap(a, far, a.index[2], rtol=0.0, atol=10.0) is not None  # NaN vs number


def test_compare_overlap_on_text_columns() -> None:
    a = _frame({"s": ["a", "b", None]})
    assert compare_overlap(a, _frame({"s": ["a", "b", None]}), a.index[2]) is None
    found = compare_overlap(a, _frame({"s": ["a", "c", None]}), a.index[2])
    assert found is not None and (found.full, found.recomputed) == ("b", "c")


def test_compare_overlap_keeps_a_mismatch_when_a_later_key_agrees() -> None:
    a = _frame({"x": [1.0, 2.0]})
    found = compare_overlap({"A": a, "B": a}, {"A": a * 2, "B": a}, a.index[1])
    assert found is not None and found.key == "A"
    # A key on one side only, with no rows up to the cut, is not a mismatch.
    late = _frame({"x": [1.0]}, start=5)
    assert compare_overlap({"A": a, "L": late}, {"A": a}, a.index[1]) is None


def test_guard_with_a_cut_at_the_last_row_and_text_only_frames() -> None:
    frame = random_ohlcv(n=10)
    assert find_lookahead(lambda f: f["close"].shift(1), frame, cuts=[9]) is None
    text = _frame({"s": list("abcdef")})
    assert find_lookahead(lambda f: f["s"], text, cuts=[2]) is None
    found = find_lookahead(lambda f: f["s"].shift(-1), text, cuts=[2])
    assert found is not None and found.ts == text.index[2]


def test_compare_overlap_ignores_rows_after_the_cut() -> None:
    a = _frame({"x": [1.0, 2.0, 3.0]})
    b = _frame({"x": [1.0, 2.0, 99.0]})
    assert compare_overlap(a, b, a.index[1]) is None
    assert compare_overlap(a, b, a.index[0] - pd.Timedelta(days=1)) is None


def test_compare_overlap_keeps_the_earliest_of_several_mismatches() -> None:
    a = _frame({"x": [1.0, 2.0, 3.0], "y": [1.0, 2.0, 3.0]})
    b = _frame({"x": [1.0, 2.0, 0.0], "y": [1.0, 0.0, 0.0]})
    found = compare_overlap({"K": a, "L": a}, {"K": b, "L": a.iloc[1:]}, a.index[2])
    assert found is not None and found.ts == a.index[0] and found.key == "L"


# --------------------------------------------------------------------------- static ban


def test_features_package_has_no_lookahead_pattern() -> None:
    assert scan_package() == []


@pytest.mark.parametrize(
    ("source", "needle"),
    [
        ("x.shift(-1)", "negative period"),
        ("x.shift(periods=-3)", "negative period"),
        ("x.shift(-n)", "negative period"),
        ("x.diff(-1)", "negative period"),
        ("x.pct_change(-2)", "negative period"),
        ("x.rolling(5, center=True).mean()", "center=True"),
        ("x.bfill()", ".bfill"),
        ("x.backfill()", ".backfill"),
        ("x.fillna(method='bfill')", "method='bfill'"),
        ("x.interpolate()", ".interpolate"),
        ("x - x.mean()", "full-series"),
        ("x / x.std()", "full-series"),
        ("x.rank(pct=True)", "full-series"),
        ("x.quantile(0.9)", "full-series"),
        ("np.std(x)", "np.std() over a whole array"),
        ("numpy.percentile(x, 90)", "np.percentile()"),
    ],
)
def test_static_scan_flags_a_lookahead_pattern(source: str, needle: str) -> None:
    found = scan_source(source + "\n", filename="planted.py")
    assert found and found[0].startswith("planted.py:1: ")
    assert any(needle in f for f in found), found


@pytest.mark.parametrize(
    "source",
    [
        "x.shift(1)",
        "x.shift(periods=2)",
        "x.diff()",
        "x.pct_change(1)",
        "x.rolling(5, min_periods=5).mean()",
        "x.rolling(5, center=False).mean()",
        "x.ewm(span=5, adjust=False).mean()",
        "x.expanding().max()",
        "wide.mean(axis=1)",
        "wide.rank(axis='columns', pct=True)",
        "x.mean()  # causal-ok: test of the opt-out",
        "x.ffill()",
    ],
)
def test_static_scan_allows_causal_code(source: str) -> None:
    assert scan_source(source + "\n") == []


def test_static_scan_reports_lines_in_order(tmp_path: Path) -> None:
    code = "a = x.shift(1)\nb = x.bfill()\nc = x.shift(-1)\n"
    assert [f.split(":")[1] for f in scan_source(code)] == ["2", "3"]
    path = tmp_path / "leaky.py"
    path.write_text(code, encoding="utf-8")
    found = scan_package([path])
    assert [f.split(":", 1)[0] for f in found] == ["leaky.py", "leaky.py"]
