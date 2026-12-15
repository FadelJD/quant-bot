"""``xs_rank`` training, decisions and persistence (spec 8, plan 05 lane B).

Spec 8: "train only on data strictly before the prediction timestamp, with an embargo gap equal to
the label horizon (20 bars) so labels never overlap the training window. Retrain on a fixed
cadence (default every 60 bars). Persist the model per fold under artifacts/models/." Also:
determinism, state round trip with the model reloaded, and D28 (the strategy deep-copies, before
and after training, so the engine's windowed re-runs start from a pristine copy).

Integration tier because the first construction imports LightGBM; each test stays fast with
hand-made feature frames for 2 to 3 symbols, 10 boosting rounds and 4 leaves. The checks that need
no model are in ``tests/unit/strategies/test_xs_rank.py``.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import math
import types
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from structlog.testing import capture_logs

from kestrel.errors import ConfigError
from kestrel.strategies.base import build_strategy, state_from_json, state_to_json
from kestrel.strategies.xs_rank import (
    BASE_FEATURES,
    FEATURE_COLS,
    MIN_SYMBOLS_PER_TS,
    MIN_TRAIN_SAMPLES,
    STATE_VERSION,
    XsRank,
    usable_rows,
)
from tests.unit.strategies.support import drive, last_ctx, xs_frames

FAST: dict[str, Any] = {
    "horizon": 5,
    "retrain_every": 5,
    "rebalance_every": 2,
    "top_k": 2,
    "min_train_bars": 50,
    "n_estimators": 10,
    "num_leaves": 4,
}
"""Small enough that a fit takes milliseconds."""


def build(model_dir: Path, **params: Any) -> XsRank:
    strat = build_strategy(
        "xs_rank", {**FAST, "model_dir": str(model_dir), **params}, universe="test_3"
    )
    assert isinstance(strat, XsRank)
    return strat


def trained(tmp_path: Path, **params: Any) -> tuple[XsRank, dict[str, pd.DataFrame]]:
    """A strategy that has trained once on 40 bars of 3 symbols (3 x 30 = 90 samples)."""
    strat = build(tmp_path / "models", **params)
    frames = xs_frames(40)
    assert strat.on_bar(last_ctx(frames))
    assert strat.train_count == 1
    return strat, frames


def predict(strat: XsRank, x: np.ndarray) -> np.ndarray:
    """The strategy's current model scoring ``x`` (it must have one)."""
    booster = strat._booster
    assert booster is not None
    return np.asarray(booster.predict(x, num_threads=1), dtype=float)


def model_rows(frames: dict[str, pd.DataFrame], row: int = -1) -> np.ndarray:
    return np.vstack([f[list(FEATURE_COLS)].iloc[row].to_numpy(float) for f in frames.values()])


# --------------------------------------------------------------------------- embargo


def test_embargo_on_the_constructed_100_bar_case(tmp_path: Path) -> None:
    """n = 100, h = 20, decision bar 99: rows 0..59 train (last label window [59, 79]), rows
    60..79 are embargoed (label known, but inside the last h bars), rows 80..99 have no label."""
    doc = usable_rows.__doc__ or ""
    for line in ("0..59    20..79", "60..79   80..99", "80..99   100..119"):
        assert line in doc
    frames = xs_frames(100)
    data = build(tmp_path, horizon=20).training_frame(last_ctx(frames))
    assert list(data.columns[:5]) == ["ts", "sym", "label_end", "y", "y_rank"]
    assert list(data.columns[5:]) == list(FEATURE_COLS)
    for sym, frame in frames.items():
        mine = data[data["sym"] == sym]
        rows = frame.index.get_indexer(pd.Index(mine["ts"]))
        assert rows.tolist() == list(range(60))
        ends = frame.index.get_indexer(pd.Index(mine["label_end"]))
        assert ends.tolist() == [r + 20 for r in rows]
        assert (
            99 - int(np.max(ends)) == 20
        )  # the embargo: h bars between the last label and the decision
        close = frame["close"].to_numpy()
        assert np.array_equal(mine["y"].to_numpy(), close[rows + 20] / close[rows] - 1.0)
        assert np.array_equal(
            mine[list(FEATURE_COLS)].to_numpy(), frame[list(FEATURE_COLS)].iloc[:60].to_numpy()
        )
    assert data.groupby("ts")["sym"].nunique().eq(3).all()
    ranks = data.groupby("ts")["y"].rank(pct=True)
    assert np.allclose(data["y_rank"].to_numpy(), ranks.to_numpy())
    assert data.sort_values(["ts", "sym"]).index.tolist() == data.index.tolist()


@pytest.mark.parametrize(("n", "h"), [(41, 20), (30, 1), (57, 7), (26, 13)])
def test_every_label_window_ends_h_bars_before_the_decision(tmp_path: Path, n: int, h: int) -> None:
    frames = xs_frames(n, ("A", "B"))
    data = build(tmp_path, horizon=h).training_frame(last_ctx(frames))
    assert len(data) == 2 * usable_rows(n, h)
    if len(data):
        ends = frames["A"].index.get_indexer(pd.Index(data["label_end"]))
        assert int(np.max(ends)) == n - 1 - h


def test_the_pool_adds_only_newly_usable_rows(tmp_path: Path) -> None:
    strat = build(tmp_path, horizon=5)
    first = strat.training_frame(last_ctx(xs_frames(30)))
    second = strat.training_frame(last_ctx(xs_frames(37)))
    assert len(first) == 3 * 20 and len(second) == 3 * 27
    assert not second.duplicated(["ts", "sym"]).any()
    pd.testing.assert_frame_equal(
        second.iloc[: len(first)].drop(columns="y_rank"), first.drop(columns="y_rank")
    )


def test_timestamps_with_one_labelled_symbol_are_dropped(tmp_path: Path) -> None:
    """``B`` lists 20 bars after ``A``: only timestamps where both have a label train."""
    assert MIN_SYMBOLS_PER_TS == 2
    frames = {"A": xs_frames(60, ("A",))["A"], "B": xs_frames(40, ("B",), start=20)["B"]}
    data = build(tmp_path, horizon=5).training_frame(last_ctx(frames))
    assert data["ts"].min() == frames["B"].index[0]
    assert data.groupby("ts")["sym"].nunique().eq(2).all()
    assert len(data) == 2 * usable_rows(40, 5)


def test_rows_with_a_nan_feature_or_label_do_not_train(tmp_path: Path) -> None:
    frames = xs_frames(40)
    frames["AAA"].loc[frames["AAA"].index[3], "ret_5"] = np.nan
    frames["BBB"].loc[frames["BBB"].index[12], "close"] = np.nan  # label of rows 7 and 12
    data = build(tmp_path, horizon=5).training_frame(last_ctx(frames))
    a = frames["AAA"].index.get_indexer(pd.Index(data.loc[data["sym"] == "AAA", "ts"]))
    b = frames["BBB"].index.get_indexer(pd.Index(data.loc[data["sym"] == "BBB", "ts"]))
    assert 3 not in a and len(a) == 29
    assert 7 not in b and 12 not in b and len(b) == 28
    assert np.isfinite(data[list(FEATURE_COLS)].to_numpy()).all()


def test_a_symbol_without_a_usable_row_adds_nothing_and_is_not_retried(tmp_path: Path) -> None:
    frames = xs_frames(40, ("AAA", "BBB", "DDD"))
    frames["DDD"]["ret_5"] = np.nan  # no complete feature row anywhere
    strat = build(tmp_path, horizon=5)
    data = strat.training_frame(last_ctx(frames))
    assert set(data["sym"]) == {"AAA", "BBB"} and len(data) == 2 * 30
    again = strat.training_frame(last_ctx(frames))
    pd.testing.assert_frame_equal(again, data)  # the pool is not extended twice


def test_an_empty_universe_gives_an_empty_training_set(tmp_path: Path) -> None:
    data = build(tmp_path).training_frame(last_ctx(xs_frames(5)))
    assert data.empty
    assert list(data.columns) == ["ts", "sym", "label_end", "y", "y_rank", *FEATURE_COLS]


# --------------------------------------------------------------------------- params and inputs


def test_requires_and_warmup_of_an_instance(tmp_path: Path) -> None:
    strat = build(tmp_path)
    assert strat.requires == list(BASE_FEATURES)
    assert strat.warmup_bars() == 50  # min_train_bars
    assert build_strategy("xs_rank", {"model_dir": str(tmp_path)}).warmup_bars() == 250


# --------------------------------------------------------------------------- run folder


def test_default_run_folder_names_universe_timeframe_and_params(tmp_path: Path) -> None:
    a = build(tmp_path)
    assert a.run_id.startswith("xs_rank-test_3-1d-") and len(a.run_id.rsplit("-", 1)[1]) == 8
    assert a.run_dir == tmp_path / a.run_id
    assert build(tmp_path).run_id == a.run_id
    assert build(tmp_path, seed=7).run_id != a.run_id
    bare = build_strategy("xs_rank", {**FAST, "model_dir": str(tmp_path)})
    assert isinstance(bare, XsRank) and bare.run_id.startswith("xs_rank-universe-1d-")


def test_bind_run_cleans_the_run_id(tmp_path: Path) -> None:
    strat = build(tmp_path)
    strat.bind_run("sma/crypto 2024:01")
    assert strat.run_id == "sma_crypto_2024_01"
    assert strat.run_dir == tmp_path / "sma_crypto_2024_01"
    strat.bind_run(".hidden.")
    assert strat.run_id == "hidden"
    with pytest.raises(ConfigError, match="empty after cleaning"):
        strat.bind_run("///")


# --------------------------------------------------------------------------- D28


def test_d28_xs_rank_deep_copies_after_construction(tmp_path: Path) -> None:
    strat = build(tmp_path)
    assert not any(isinstance(v, types.ModuleType) for v in vars(strat).values())
    clone = copy.deepcopy(strat)
    assert isinstance(clone, XsRank) and clone is not strat
    assert clone.state() == strat.state() and clone.run_id == strat.run_id
    frames = xs_frames(40)
    assert clone.on_bar(last_ctx(frames)) and clone.train_count == 1
    assert strat.train_count == 0 and strat.state()["step"] == 0  # the original is untouched


def test_d28_xs_rank_deep_copies_after_training(tmp_path: Path) -> None:
    """The engine deep-copies a strategy for every windowed re-run; a trained one must copy too,
    with its model, and the copy must decide exactly as the original would."""
    strat, frames = trained(tmp_path)
    assert not any(isinstance(v, types.ModuleType) for v in vars(strat).values())
    clone = copy.deepcopy(strat)
    assert clone.model_file == strat.model_file and clone.state() == strat.state()
    x = model_rows(frames)
    assert np.array_equal(predict(clone, x), predict(strat, x))
    more = xs_frames(52)
    a = drive(strat, more, 40)
    b = drive(clone, more, 40)
    pd.testing.assert_frame_equal(a, b)
    assert clone.train_count == strat.train_count >= 2


# --------------------------------------------------------------------------- decisions


def test_too_few_samples_give_no_targets_and_one_warning(tmp_path: Path) -> None:
    strat = build(tmp_path, horizon=20)
    short = xs_frames(60, ("A", "B"))  # 2 x usable_rows(60, 20) = 40 < 50 samples
    assert usable_rows(60, 20) * 2 < MIN_TRAIN_SAMPLES
    with capture_logs() as logs:
        assert strat.on_bar(last_ctx(short)) == {}
        assert strat.on_bar(last_ctx(short)) == {}
    warned = [e for e in logs if e["event"] == "xs_rank_too_few_samples"]
    assert len(warned) == 1
    assert warned[0]["samples"] == 40 and warned[0]["needed"] == 50
    assert strat.train_count == 0 and strat.model_file is None
    assert not tmp_path.exists() or not any(tmp_path.rglob("fold_*"))


def test_no_symbols_give_no_targets(tmp_path: Path) -> None:
    strat = build(tmp_path)
    ctx = last_ctx(xs_frames(40))
    empty = dataclasses.replace(ctx, features={})
    assert strat.on_bar(empty) == {}


def test_holds_the_top_k_each_at_one_over_k(tmp_path: Path) -> None:
    strat, frames = trained(tmp_path, top_k=2)
    scores = dict(zip(frames, predict(strat, model_rows(frames)), strict=True))
    best = sorted(scores, key=lambda s: (-scores[s], s))[:2]
    assert strat.state()["current"] == dict.fromkeys(best, 0.5)


def test_a_book_smaller_than_top_k_keeps_the_rest_in_cash(tmp_path: Path) -> None:
    strat, _ = trained(tmp_path, top_k=5)
    current = strat.state()["current"]
    assert set(current) == {"AAA", "BBB", "CCC"} and set(current.values()) == {0.2}
    assert math.fsum(current.values()) == pytest.approx(0.6)


def test_a_symbol_with_a_nan_feature_is_not_scored(tmp_path: Path) -> None:
    frames = xs_frames(40)
    frames["BBB"].loc[frames["BBB"].index[-1], "xs_z_vol_60"] = np.nan
    strat = build(tmp_path / "m", top_k=3)
    targets = strat.on_bar(last_ctx(frames))
    assert set(targets) == {"AAA", "CCC"}
    assert all(w == pytest.approx(1 / 3) for w in targets.values())


def test_a_rebalance_with_nothing_to_score_holds_cash(tmp_path: Path) -> None:
    strat, _ = trained(tmp_path, rebalance_every=1)
    frames = xs_frames(41)
    for frame in frames.values():
        frame.loc[frame.index[-1], "vol_60"] = np.nan
    assert strat.on_bar(last_ctx(frames)) == {}
    assert strat.state()["current"] == {}


def test_an_empty_frame_is_not_scored(tmp_path: Path) -> None:
    strat, _ = trained(tmp_path, top_k=3, rebalance_every=1)
    frames = xs_frames(41)
    frames["CCC"] = frames["CCC"].iloc[:0]
    assert set(strat.on_bar(last_ctx(frames))) == {"AAA", "BBB"}


def test_missing_model_inputs_are_a_config_error_naming_them(tmp_path: Path) -> None:
    frames = xs_frames(40, ("A", "B"))
    frames["A"] = frames["A"].drop(columns=["xs_z_vol_60"])
    with pytest.raises(ConfigError, match="'A' lacks \\['xs_z_vol_60'\\]") as err:
        build(tmp_path).on_bar(last_ctx(frames))
    assert "cross_sectional=" in str(err.value)
    # At scoring time too: a trained model asked to score a frame without its inputs.
    strat, _ = trained(tmp_path / "t", rebalance_every=1)
    frames = xs_frames(41)
    frames["BBB"] = frames["BBB"].drop(columns=["volz_20"])
    with pytest.raises(ConfigError, match="'BBB' lacks \\['volz_20'\\]"):
        strat.on_bar(last_ctx(frames))


def test_retrains_and_rebalances_on_cadence(tmp_path: Path) -> None:
    """retrain_every 5, rebalance_every 2: models at steps 0, 5, 10; books at 0, 2, 4, ...;
    the model is frozen between retrains and the book between rebalances."""
    strat = build(tmp_path, top_k=1)
    frames = xs_frames(45)
    log: list[tuple[int, int, int, dict[str, float]]] = []

    def record(i: int, ctx: Any, targets: dict[str, float]) -> None:
        log.append((i - 30, strat.train_count, id(strat._booster), targets))

    drive(strat, frames, 30, on_step=record)
    trains = [step for k, (step, n, _, _) in enumerate(log) if n != (log[k - 1][1] if k else 0)]
    assert trains == [0, 5, 10]
    for k in range(1, len(log)):
        if log[k][1] == log[k - 1][1]:
            assert log[k][2] == log[k - 1][2], "model changed between retrains"
        if log[k][0] % 2:
            assert log[k][3] == log[k - 1][3], "book changed between rebalances"
    assert all(t and set(t.values()) == {1.0} for *_, t in log)
    state = strat.state()
    assert (state["step"], state["last_train_step"], state["last_rebalance_step"]) == (15, 10, 14)


def test_cadence_counts_decision_bars_not_bar_index(tmp_path: Path) -> None:
    a = build(tmp_path / "a")
    b = build(tmp_path / "b")
    frames = xs_frames(36)
    ctx = last_ctx(frames, step=0)
    shifted = dataclasses.replace(ctx, bar_index=999)
    assert a.on_bar(ctx) == b.on_bar(shifted)
    assert a.state()["step"] == b.state()["step"] == 1


# --------------------------------------------------------------------------- persistence


def test_each_model_is_saved_with_a_json_sidecar(tmp_path: Path) -> None:
    strat, frames = trained(tmp_path, horizon=5)
    strat.bind_run("unit")  # later folds go to <model_dir>/unit/
    drive(strat, xs_frames(46), 40)
    folder = tmp_path / "models" / "unit"
    texts = sorted(folder.glob("fold_*.txt"))
    assert [p.name[:8] for p in texts] == ["fold_002"]
    assert strat.model_file == str(texts[-1])
    meta = json.loads(texts[-1].with_suffix(".json").read_text(encoding="utf-8"))
    assert meta["fold"] == 2 and meta["run_id"] == "unit" and meta["strategy"] == "xs_rank"
    assert meta["horizon"] == meta["embargo_bars"] == 5
    assert meta["features"] == list(FEATURE_COLS)
    assert meta["symbols"] == ["AAA", "BBB", "CCC"]
    assert meta["n_samples"] == 3 * usable_rows(45, 5) and meta["n_timestamps"] == 35
    assert meta["booster_file"] == texts[-1].name
    assert meta["booster_sha256"] == hashlib.sha256(texts[-1].read_bytes()).hexdigest()
    assert meta["lightgbm_params"]["seed"] == 42 and meta["num_boost_round"] == 10
    decision = pd.Timestamp(meta["decision_ts"])
    assert decision == frames["AAA"].index[0] + pd.Timedelta(days=44)
    assert (decision - pd.Timestamp(meta["label_end"])).days == 5  # the embargo, in bars
    assert pd.Timestamp(meta["train_end"]) < pd.Timestamp(meta["label_end"]) < decision
    first_fold = sorted((tmp_path / "models").glob("xs_rank-*/fold_001_*.txt"))
    assert len(first_fold) == 1


def test_a_model_that_cannot_be_saved_stays_in_memory(tmp_path: Path) -> None:
    blocker = tmp_path / "not_a_folder"
    blocker.write_text("a file where the model folder should be", encoding="utf-8")
    strat = build(blocker, top_k=1)
    with capture_logs() as logs:
        drive(strat, xs_frames(42), 30)
    failed = [e for e in logs if e["event"] == "xs_rank_persist_failed"]
    assert len(failed) == 1 and strat.train_count == 3
    assert strat.model_file is None and strat.state()["model_file"] is None


def test_same_seed_and_data_give_byte_identical_boosters(tmp_path: Path) -> None:
    a, _ = trained(tmp_path / "a")
    b, _ = trained(tmp_path / "b")
    assert a.model_file and b.model_file
    text_a = Path(a.model_file).read_bytes()
    assert text_a == Path(b.model_file).read_bytes()
    for needle in ("seed: 42", "deterministic: 1", "num_threads: 1", "force_col_wise: 1"):
        assert f"[{needle}]".encode() in text_a


# --------------------------------------------------------------------------- state


def test_state_round_trips_and_reloads_the_model(tmp_path: Path) -> None:
    strat, frames = trained(tmp_path)
    text = state_to_json(strat)
    state = json.loads(text)
    assert state["version"] == STATE_VERSION and state["model_file"] == strat.model_file
    restored = build(tmp_path / "models")
    state_from_json(restored, text)
    assert restored.state() == strat.state()
    x = model_rows(frames)
    assert np.array_equal(predict(restored, x), predict(strat, x))
    more = xs_frames(53)
    pd.testing.assert_frame_equal(drive(strat, more, 40), drive(restored, more, 40))


def test_state_without_a_model_restores_counters_only(tmp_path: Path) -> None:
    strat = build(tmp_path)
    strat.load_state({"step": 7, "last_train_step": 5, "current": {"A": 0.5}, "fold": 2})
    state = strat.state()
    assert (state["step"], state["last_train_step"], state["last_rebalance_step"]) == (7, 5, None)
    assert state["current"] == {"A": 0.5} and state["fold"] == 2 and state["model_file"] is None
    strat.load_state({})
    assert strat.state()["step"] == 0 and strat.state()["current"] == {}


@pytest.mark.parametrize("problem", ["missing", "corrupt"])
def test_an_unreadable_model_is_logged_and_retrained(tmp_path: Path, problem: str) -> None:
    strat, _ = trained(tmp_path)
    state = strat.state()
    if problem == "missing":
        state["model_file"] = str(tmp_path / "nope" / "fold_009.txt")
    else:
        bad = tmp_path / "corrupt.txt"
        bad.write_text("not a LightGBM model\n", encoding="utf-8")
        state["model_file"] = str(bad)
    restored = build(tmp_path / "other")
    with capture_logs() as logs:
        restored.load_state(state)
    assert [e["event"] for e in logs] == ["xs_rank_model_reload_failed"]
    assert restored.model_file is None
    assert restored.on_bar(last_ctx(xs_frames(41)))  # retrains instead of trading blind
    assert restored.train_count == 1


@pytest.mark.parametrize(
    ("state", "needle"),
    [
        ({"version": 2}, "version 2, expected 1"),
        ({"step": -1}, "step must be a whole number >= 0"),
        ({"step": True}, "step must be a whole number"),
        ({"last_train_step": 1.5}, "last_train_step must be a whole number"),
        ({"fold": "3"}, "fold must be a whole number"),
        ({"current": {"A": 2.0}}, "weight for 'A' is 2.0"),
        ({"current": {"A": -0.1}}, "weight for 'A' is -0.1"),
        ({"current": {"A": "x"}}, "weight for 'A' is 'x'"),
        ({"current": {"A": math.nan}}, "weight for 'A' is nan"),
        ({"current": {"A": 0.6, "B": 0.6}}, "weights sum above 1"),
        ({"current": [["A", 0.5]]}, "'current' must be an object"),
        ({"current": "A"}, "'current' must be an object"),
    ],
)
def test_malformed_state_is_a_config_error(
    tmp_path: Path, state: dict[str, Any], needle: str
) -> None:
    """``load_state`` documents a ``ConfigError`` for any malformed state."""
    with pytest.raises(ConfigError, match="xs_rank state") as err:
        build(tmp_path).load_state(state)
    assert needle in str(err.value)


@pytest.mark.parametrize(
    "bad",
    [{"fold": "3"}, {"last_rebalance_step": -1}, {"current": {"AAA": 2.0}}, {"version": 0}],
)
def test_a_rejected_state_leaves_the_strategy_as_it_was(
    tmp_path: Path, bad: dict[str, Any]
) -> None:
    """The live runner logs an unreadable strategy state and carries on without it, so a state
    that ``load_state`` rejects must change nothing: no mix of saved and current counters."""
    strat, frames = trained(tmp_path)
    before = strat.state()
    saved = {
        "version": STATE_VERSION,
        "step": 40,
        "last_train_step": 35,
        "last_rebalance_step": 38,
        "current": {"AAA": 0.5},
        "fold": 9,
        "model_file": None,
        **bad,
    }
    with pytest.raises(ConfigError, match="xs_rank state"):
        strat.load_state(saved)
    assert strat.state() == before
    assert strat.model_file is not None and predict(strat, model_rows(frames)).size == 3


# --------------------------------------------------------------------------- diagnostics


def test_diagnostics_before_any_model(tmp_path: Path) -> None:
    diag = build(tmp_path).diagnostics()
    assert diag["folds"] == [] and diag["mean_rank_ic"] is None
    assert diag["reason"] == "no model trained in this process yet"
    assert (diag["method"], diag["label_horizon"], diag["embargo"]) == ("purged_kfold", 5, 5)


def test_diagnostics_report_purged_folds(tmp_path: Path) -> None:
    strat = build(tmp_path, horizon=3)
    strat.on_bar(last_ctx(xs_frames(96)))
    diag = strat.diagnostics(n_splits=3)
    json.dumps(diag, allow_nan=False)
    assert diag["n_timestamps"] == usable_rows(96, 3) and diag["n_samples"] == 3 * 90
    assert [f["fold"] for f in diag["folds"]] == [1, 2, 3]
    starts = [f["test_start"] for f in diag["folds"]]
    assert starts == sorted(starts)
    for fold in diag["folds"]:
        assert fold["n_test"] == 3 * fold["n_test_timestamps"]
        assert fold["n_train"] + fold["n_test"] <= diag["n_samples"]
    ics = [f["rank_ic"] for f in diag["folds"] if f["rank_ic"] is not None]
    assert ics and all(-1.0 <= v <= 1.0 for v in ics)
    assert diag["mean_rank_ic"] == pytest.approx(float(np.mean(ics)))
    # Cached per model: the same answer, as a copy the caller may change.
    diag["folds"].clear()
    assert len(strat.diagnostics(n_splits=3)["folds"]) == 3


def test_diagnostics_leave_a_fold_too_small_to_fit_without_an_ic(tmp_path: Path) -> None:
    """60 samples over 5 folds: no training part reaches 50 samples, so no fold is scored."""
    strat = build(tmp_path, horizon=5)
    frames = xs_frames(40, ("A", "B"))
    assert strat.on_bar(last_ctx(frames))
    diag = strat.diagnostics(n_splits=5)
    assert diag["n_samples"] == 60 and len(diag["folds"]) == 5
    assert all(f["rank_ic"] is None for f in diag["folds"])
    assert diag["mean_rank_ic"] is None and "reason" not in diag


def test_diagnostics_explain_an_impossible_split(tmp_path: Path) -> None:
    strat, _ = trained(tmp_path)
    diag = strat.diagnostics(n_splits=1)
    assert diag["folds"] == [] and diag["reason"]
