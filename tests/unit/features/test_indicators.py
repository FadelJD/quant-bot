"""Feature families against hand-computed numbers (``docs/SPEC.md`` section 7, plan 05 lane B).

Spec 17: "Each feature matches a hand-computed reference on a 10-row frame". Every family is
checked three ways:

- its 10-row worked example on ``worked_frame()`` (the tables below, computed by hand from the
  formula; the same numbers are printed in each family's docstring and in
  ``docs/handoff/02b.md``);
- the docstring table itself, so the documentation cannot drift from the code;
- an independent pure-Python formula (``reference.py``) on a longer random frame, so recursions
  and windows are exercised past the first few rows.
"""

from __future__ import annotations

import inspect
import math
import re

import numpy as np
import pandas as pd
import pytest

from kestrel.errors import ConfigError
from kestrel.features import (
    FEATURES,
    build_features,
    feature_name,
    lookback_of,
    outputs_of,
    parse_feature_name,
    worked_frame,
)
from kestrel.features.registry import is_recursive
from tests.unit.features import reference as ref

NAN = float("nan")

# fmt: off
WORKED: dict[str, tuple[float, dict[str, list[float]]]] = {
    # Hand check, row 2: (10.0 + 10.5 + 10.2) / 3 = 10.233333.
    "sma_3": (365, {
        "sma_3": [NAN, NAN, 10.233333, 10.5, 10.8,
                  11.1, 11.033333, 10.866667, 11.033333, 11.266667],
    }),
    # Row 2: 10.2 / 10.0 - 1 = 0.02; row 4: 11.4 / 10.2 - 1 = 0.117647.
    "ret_2": (365, {
        "ret_2": [NAN, NAN, 0.02, 0.028571, 0.117647,
                  0.027778, -0.070175, -0.018018, 0.09434, 0.036697],
    }),
    # Row 2: ln(10.2 / 10.0) = 0.019803.
    "ret_log_2": (365, {
        "ret_log_2": [NAN, NAN, 0.019803, 0.028171, 0.111226,
                      0.027399, -0.072759, -0.018182, 0.090151, 0.03604],
    }),
    # Sample std of r_{t-2..t} (r = one-bar log return) times sqrt(365); first at row 3.
    "vol_3": (365, {
        "vol_3": [NAN, NAN, NAN, 0.907588, 0.933631,
                  0.908062, 1.014759, 0.732989, 1.057724, 0.851879],
    }),
    # alpha = 2 / 4 = 0.5: e0 = 10, e1 = 10.25, e2 = 0.5 * 10.2 + 0.5 * 10.25 = 10.225.
    "ema_3": (365, {
        "ema_3": [NAN, NAN, 10.225, 10.5125, 10.95625,
                  11.028125, 10.814062, 10.857031, 11.228516, 11.264258],
    }),
    # line = ema_2 - ema_4 from row 3; signal = ema_2 of the line from row 4; hist = line - signal.
    "macd_2_4_2": (365, {
        "macd_2_4_2": [NAN, NAN, NAN, 0.174815, 0.314272,
                       0.178357, -0.029721, 0.016589, 0.208094, 0.110903],
        "macd_2_4_2_signal": [NAN, NAN, NAN, NAN, 0.267786,
                              0.208167, 0.049575, 0.027584, 0.147924, 0.123243],
        "macd_2_4_2_hist": [NAN, NAN, NAN, NAN, 0.046486,
                            -0.02981, -0.079296, -0.010995, 0.06017, -0.01234],
    }),
    # Wilder smoothing of +DM, -DM and true range (seeded with a 3-value mean), DX, ADX = W(DX).
    "adx_3": (365, {
        "adx_3": [NAN, NAN, NAN, NAN, NAN,
                  86.315789, 61.133603, 44.345479, 51.611567, 56.455626],
    }),
    # Row 3: gains 0.5, 0, 0.6 and losses 0, 0.3, 0 -> G = 1.1 / 3, L = 0.3 / 3,
    # RSI = 100 - 100 / (1 + 1.1 / 0.3) = 78.571429.
    "rsi_3": (365, {
        "rsi_3": [NAN, NAN, NAN, 78.571429, 86.956522,
                  67.226891, 42.895442, 56.926188, 76.841533, 59.235202],
    }),
    # Mid = sma_3; bands = mid +/- 2 * population std of the last 3 closes.
    "boll_3_2": (365, {
        "boll_3_2_mid": [NAN, NAN, 10.233333, 10.5, 10.8,
                         11.1, 11.033333, 10.866667, 11.033333, 11.266667],
        "boll_3_2_upper": [NAN, NAN, 10.644294, 10.989898, 11.779796,
                           11.589898, 11.6933, 11.277628, 11.87132, 11.840155],
        "boll_3_2_lower": [NAN, NAN, 9.822372, 10.010102, 9.820204,
                           10.610102, 10.373367, 10.455706, 10.195346, 10.693178],
    }),
    # Row 5: closes 10.8, 11.4, 11.1 have mean 11.1, so the z-score is exactly 0.
    "zscore_3": (365, {
        "zscore_3": [NAN, NAN, -0.162221, 1.224745, 1.224745,
                     0.0, -1.313198, 0.162221, 1.352447, 0.116248],
    }),
    # Row 5: volumes 1500, 1100, 1300 have mean 1300, so the z-score is exactly 0.
    "volz_3": (365, {
        "volz_3": [NAN, NAN, -1.069045, 1.224745, -0.267261,
                   0.0, -1.162476, 0.950255, 1.042337, -1.319824],
    }),
    # close * volume: row 0 is 10.0 * 1000 = 10000.
    "dollar_volume": (365, {
        "dollar_volume": [10000.0, 12600.0, 9180.0, 16200.0, 12540.0,
                          14430.0, 10070.0, 15260.0, 18560.0, 11865.0],
    }),
    # Row 5: vol_2 over rows 2..5 is 1.050719, 1.163768, 0.041760, 1.090676; 1.090676 has 2 below,
    # 1 equal: q = (2 + 1) / 4 = 0.75 > 2/3 -> 2. Row 6: q = (1 + 1) / 4 = 0.5 -> 1.
    "vol_regime_2_4": (365, {
        "vol_2": [NAN, NAN, 1.050719, 1.163768, 0.04176,
                  1.090676, 0.262388, 0.999684, 0.46382, 1.194822],
        "vol_regime_2_4": [NAN, NAN, NAN, NAN, NAN,
                           2.0, 1.0, 2.0, 1.0, 2.0],
    }),
    # Row 5: close 11.1 equals sma_3 11.1, so it is not above: 0.
    "trend_regime_3": (365, {
        "sma_3": [NAN, NAN, 10.233333, 10.5, 10.8,
                  11.1, 11.033333, 10.866667, 11.033333, 11.266667],
        "trend_regime_3": [NAN, NAN, 0.0, 1.0, 1.0,
                           0.0, 0.0, 1.0, 1.0, 1.0],
    }),
}
# fmt: on
"""Feature name -> (bars per year, {column: the 10 hand-computed values, 6 decimals})."""

SMALL: dict[str, str] = {
    "ret": "ret_5",
    "ret_log": "ret_log_5",
    "vol": "vol_10",
    "sma": "sma_10",
    "ema": "ema_10",
    "macd": "macd_5_13_4",
    "adx": "adx_7",
    "rsi": "rsi_7",
    "boll": "boll_10_2.5",
    "zscore": "zscore_10",
    "volz": "volz_10",
    "dollar_volume": "dollar_volume",
    "vol_regime": "vol_regime_5_20",
    "trend_regime": "trend_regime_30",
}
"""One non-default parameter set per family for the longer-frame checks."""


def random_ohlcv(n: int = 160, seed: int = 11) -> pd.DataFrame:
    """A daily random walk with no flat stretches (so every formula branch is non-trivial)."""
    rng = np.random.default_rng(seed)
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.02, n)))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) * (1.0 + np.abs(rng.normal(0.0, 0.01, n)))
    low = np.minimum(open_, close) * (1.0 - np.abs(rng.normal(0.0, 0.01, n)))
    volume = 1000.0 + np.abs(rng.normal(0.0, 300.0, n))
    index = pd.date_range("2023-01-01", periods=n, freq="D", tz="UTC", name="ts")
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume}, index=index
    )


def as_lists(frame: pd.DataFrame) -> dict[str, list[float]]:
    return {c: [float(v) for v in frame[c]] for c in ("open", "high", "low", "close", "volume")}


def assert_values(got: pd.Series, want: list[float], *, tol: float, label: str) -> None:
    values = [float(v) for v in got]
    assert len(values) == len(want), label
    for t, (a, b) in enumerate(zip(values, want, strict=True)):
        if math.isnan(b):
            assert math.isnan(a), f"{label}[{t}] = {a}, expected NaN"
        else:
            assert a == pytest.approx(b, rel=tol, abs=tol), f"{label}[{t}] = {a}, expected {b}"


# --------------------------------------------------------------------------- worked examples


def test_worked_frame_is_the_fixed_10_row_daily_frame() -> None:
    frame = worked_frame()
    assert len(frame) == 10
    assert list(frame.columns) == ["open", "high", "low", "close", "volume"]
    assert str(pd.DatetimeIndex(frame.index).tz) == "UTC"
    assert frame["close"].tolist() == [10.0, 10.5, 10.2, 10.8, 11.4, 11.1, 10.6, 10.9, 11.6, 11.3]


def test_every_registered_family_has_a_hand_computed_example() -> None:
    families = {parse_feature_name(name)[0].family for name in WORKED}
    assert families == set(FEATURES)
    assert len(FEATURES) == 14


@pytest.mark.parametrize("name", sorted(WORKED))
def test_worked_example_matches_the_hand_computed_values(name: str) -> None:
    per_year, columns = WORKED[name]
    out = build_features(worked_frame(), [name], per_year=per_year)
    spec, params = parse_feature_name(name)
    assert set(spec.outputs_for(params)) <= set(columns)
    for col, want in columns.items():
        # An intermediate shown for the hand check (vol_2, sma_3) is its own feature.
        got = out[col] if col in out else build_features(worked_frame(), [col])[col]
        assert_values(got, want, tol=1e-6, label=f"{name}:{col}")


_DOC_TABLE = re.compile(
    r"Worked example: ``(?P<name>[a-z_0-9.]+)`` on :func:`worked_frame`"
    r"(?:, per_year=(?P<per_year>\d+))?::\n\n(?P<table>(?: {4}.*\n?)+)"
)


@pytest.mark.parametrize("family", sorted(FEATURES))
def test_docstring_worked_table_shows_the_hand_computed_values(family: str) -> None:
    doc = (inspect.getdoc(FEATURES[family].fn) or "") + "\n"
    assert "Formula" in doc and "Lookback" in doc
    matches = list(_DOC_TABLE.finditer(doc))
    assert len(matches) == 1, f"{family}: one worked example expected"
    match = matches[0]
    name = match["name"]
    per_year, columns = WORKED[name]
    assert float(match["per_year"] or 365) == per_year
    rows = [line.split() for line in match["table"].strip("\n").splitlines()]
    header, body = rows[0], rows[1:]
    assert header[0] == "row" and len(body) == 10
    frame = worked_frame()
    for j, col in enumerate(header[1:], start=1):
        printed = [float(r[j]) for r in body]
        if col in frame.columns:
            assert printed == pytest.approx(frame[col].tolist(), abs=1e-6)
            continue
        assert_values(pd.Series(printed), columns[col], tol=1e-6, label=f"doc {name}:{col}")


# --------------------------------------------------------------------------- reference formulas


@pytest.mark.parametrize("family", sorted(SMALL))
def test_family_matches_its_formula_on_160_random_bars(family: str) -> None:
    name = SMALL[family]
    frame = random_ohlcv()
    out = build_features(frame, [name], per_year=252.0)
    want = ref.reference_columns(name, as_lists(frame), 252.0)
    assert list(want) == list(outputs_of([name]))
    for col, values in want.items():
        assert_values(out[col], values, tol=1e-9, label=f"{name}:{col}")


@pytest.mark.parametrize(
    "name", ["ret_1", "ret_5", "ret_20", "ret_log_1", "ret_log_5", "ret_log_20", "vol_20", "vol_60"]
)
def test_spec_return_and_volatility_horizons(name: str) -> None:
    """Spec 7: returns at 1, 5 and 20 bars; volatility at 20 and 60 bars, annualised."""
    frame = random_ohlcv(n=90)
    out = build_features(frame, [name], per_year=365.0)
    want = ref.reference_columns(name, as_lists(frame), 365.0)[name]
    assert_values(out[name], want, tol=1e-9, label=name)


# --------------------------------------------------------------------------- declarations


@pytest.mark.parametrize(
    ("name", "lookback"),
    [
        ("ret_20", 21),
        ("ret_log_5", 6),
        ("vol_20", 21),
        ("sma_50", 50),
        ("ema_20", 60),
        ("macd_12_26_9", 3 * 26 + 3 * 9),
        ("adx_14", 70),
        ("rsi_14", 57),
        ("boll_20_2", 20),
        ("zscore_20", 20),
        ("volz_20", 20),
        ("dollar_volume", 1),
        ("vol_regime_20_250", 270),
        ("trend_regime_200", 200),
    ],
)
def test_declared_lookback(name: str, lookback: int) -> None:
    """The lookbacks each docstring states (02b handoff table)."""
    assert lookback_of([name]) == lookback


@pytest.mark.parametrize("family", sorted(SMALL))
def test_family_adds_exactly_its_outputs_and_is_valid_from_its_lookback(family: str) -> None:
    name = SMALL[family]
    spec, params = parse_feature_name(name)
    frame = random_ohlcv()
    out = build_features(frame, [name], per_year=365.0)
    added = [c for c in out.columns if c not in frame.columns]
    assert added == list(spec.outputs_for(params))
    lookback = spec.lookback_for(params)
    for col in added:
        valid = out[col].notna().to_numpy()
        first = int(np.argmax(valid))
        assert valid.any() and valid[first:].all(), f"{col}: NaN after its first value"
        if spec.recursive:
            assert first + 1 <= lookback, f"{col}: first value at row {first}, lookback {lookback}"
        else:
            assert first + 1 == lookback, f"{col}: first value at row {first}, lookback {lookback}"


def test_only_the_smoothers_are_recursive() -> None:
    recursive = {fam for fam, spec in FEATURES.items() if spec.recursive}
    assert recursive == {"ema", "macd", "adx", "rsi"}
    assert is_recursive(["sma_5", "rsi_14"]) and not is_recursive(["sma_5", "boll_20_2"])


@pytest.mark.parametrize(
    ("name", "needle"),
    [
        ("vol_1", "at least 2"),
        ("vol_regime_1_20", "at least 2"),
        ("vol_regime_5_2", "at least 3"),
        ("macd_26_12_9", "less than slow"),
        ("macd_12_12_9", "less than slow"),
        ("boll_1_2", "at least 2"),
        ("boll_20_0", "positive"),
        ("zscore_1", "at least 2"),
        ("volz_1", "at least 2"),
    ],
)
def test_family_parameter_checks(name: str, needle: str) -> None:
    with pytest.raises(ConfigError, match=re.escape(needle)) as err:
        build_features(random_ohlcv(n=30), [name])
    assert repr(name) in str(err.value)


# --------------------------------------------------------------------------- edge behaviour


def _flat(n: int = 40, price: float = 50_000.1, volume: float = 7.3) -> pd.DataFrame:
    index = pd.date_range("2024-01-01", periods=n, freq="D", tz="UTC", name="ts")
    return pd.DataFrame(
        {"open": price, "high": price, "low": price, "close": price, "volume": volume}, index=index
    )


def test_flat_prices_give_neutral_or_undefined_values() -> None:
    """RSI 50 (no gains, no losses), no trend, zero volatility; z-scores undefined (std 0)."""
    names = ["rsi_3", "adx_3", "vol_5", "zscore_5", "volz_5", "boll_5_2", "trend_regime_5"]
    last = build_features(_flat(), names, per_year=365.0).iloc[-1]
    assert last["rsi_3"] == 50.0
    assert last["adx_3"] == 0.0
    assert last["vol_5"] == 0.0
    assert math.isnan(last["zscore_5"]) and math.isnan(last["volz_5"])
    assert last["boll_5_2_upper"] == last["boll_5_2_mid"] == last["boll_5_2_lower"] == 50_000.1
    assert last["trend_regime_5"] == 0.0


def test_rsi_is_100_when_every_bar_rises() -> None:
    frame = _flat(20)
    frame["close"] = np.linspace(10.0, 20.0, 20)
    assert build_features(frame, ["rsi_5"])["rsi_5"].dropna().eq(100.0).all()


def test_trend_regime_is_one_only_strictly_above_the_sma() -> None:
    frame = _flat(6, price=10.0)
    frame["close"] = [10.0, 10.0, 10.0, 11.0, 9.0, 10.0]
    got = build_features(frame, ["trend_regime_3"])["trend_regime_3"].tolist()
    # sma_3: nan nan 10 10.333 10 10 -> close above it only on row 3.
    assert all(math.isnan(v) for v in got[:2])
    assert got[2:] == [0.0, 1.0, 0.0, 0.0]


def test_volatility_is_annualised_with_the_given_bars_per_year() -> None:
    frame = random_ohlcv(n=80)
    crypto = build_features(frame, ["vol_20"], per_year=365.0)["vol_20"].dropna()
    stocks = build_features(frame, ["vol_20"], per_year=252.0)["vol_20"].dropna()
    assert np.allclose(stocks / crypto, math.sqrt(252.0 / 365.0), rtol=1e-12)
    # The regime is a rank of the volatility, so the factor never moves it.
    a = build_features(frame, ["vol_regime_5_20"], per_year=365.0)["vol_regime_5_20"]
    b = build_features(frame, ["vol_regime_5_20"], per_year=252.0)["vol_regime_5_20"]
    assert a.equals(b)


def test_features_ignore_frame_attrs() -> None:
    """``per_year`` is an explicit argument; pandas drops ``attrs`` on some operations."""
    frame = random_ohlcv(n=40)
    tagged = frame.copy()
    tagged.attrs["per_year"] = 1.0
    a = build_features(frame, ["vol_10"], per_year=252.0)["vol_10"]
    b = build_features(tagged, ["vol_10"], per_year=252.0)["vol_10"]
    assert a.equals(b)


def test_ema_settles_within_its_lookback() -> None:
    """Docstring: after ``3n`` rows the seed's weight is below 2% of the start's distance."""
    frame = random_ohlcv(n=200)
    n = 10
    lookback = lookback_of([feature_name("ema", (n,))])
    full = build_features(frame, ["ema_10"])["ema_10"]
    late = build_features(frame.iloc[-lookback:], ["ema_10"])["ema_10"]
    seed_gap = abs(float(frame["close"].iloc[-lookback]) - float(full.iloc[-lookback]))
    assert abs(float(late.iloc[-1]) - float(full.iloc[-1])) <= 0.02 * seed_gap + 1e-12
