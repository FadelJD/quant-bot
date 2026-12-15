"""``xs_rank``: LightGBM cross-sectional ranker, retrained on a fixed cadence behind an embargo.

Needs the optional ``[ml]`` extra (LightGBM). Importing this module never imports LightGBM, so
``import kestrel.strategies`` works on the core install; constructing :class:`XsRank` without
the extra raises ``ConfigError`` ("install kestrel[ml]"), and the strategy's ``description``
starts with ``needs [ml]`` so ``kestrel strategies list`` shows it.

How it decides, at every decision bar (one :meth:`XsRank.on_bar` call):

1. **Retrain** on the first decision bar and then every ``retrain_every`` decision bars. The
   training set holds only samples whose label window ends at least ``horizon`` bars before the
   decision bar (the embargo; the arithmetic is written out on a constructed case in
   :func:`usable_rows`). Labels are ranked across symbols per timestamp. Between retrains the
   model is frozen.
2. **Rebalance** on the first decision bar with a model and then every ``rebalance_every``
   decision bars: score every symbol with one batched ``predict``, drop symbols with a NaN
   feature, hold the ``top_k`` best at ``1 / top_k`` each. In between, hold the current book.

Cadence counts the strategy's own decision bars (``on_bar`` calls), which live in
:meth:`XsRank.state`, so a restarted live run keeps its cadence. ``ctx.bar_index`` is not used.

Every model is saved as LightGBM booster text plus a JSON sidecar under
``<model_dir>/<run_id>/`` (see :meth:`XsRank.bind_run`); :meth:`XsRank.load_state` reloads the
latest booster so a restarted run does not start blind.

Seeds: ``seed`` here seeds LightGBM only. It is a second seed source next to ``backtest.seed``
(which seeds the validation layer's resampling; the engine draws no random numbers). The two are
independent: ``backtest.seed`` never reaches the model. The same data with the same ``seed``
gives byte-identical booster text (``deterministic=True``, ``num_threads=1``,
``force_col_wise=True``).
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import importlib.util
import json
import math
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import Field

from kestrel.errors import ConfigError
from kestrel.logsetup import get_logger
from kestrel.strategies.base import BarContext, Strategy, StrategyParams, register_strategy

log = get_logger(__name__)

ML_EXTRA = "ml"
"""The optional dependency group ``xs_rank`` needs: ``pip install 'kestrel[ml]'``."""

MIN_TRAIN_SAMPLES = 50
"""Fewest ranked samples a model is trained on; below it ``on_bar`` returns no targets."""

MIN_SYMBOLS_PER_TS = 2
"""Fewest labelled symbols at a timestamp for its labels to be ranked (one symbol has no rank)."""

STATE_VERSION = 1
"""Version of the :meth:`XsRank.state` layout."""

BASE_FEATURES: tuple[str, ...] = ("ret_5", "ret_20", "ret_60", "vol_20", "vol_60", "volz_20")
"""Per-symbol registry features: momentum (5, 20, 60), volatility (20, 60), volume z-score."""

CROSS_SECTIONAL: tuple[str, ...] = ("ret_5", "ret_20", "ret_60", "vol_20", "vol_60")
"""Momentum and volatility columns the feature builder ranks and z-scores across symbols."""

FEATURE_COLS: tuple[str, ...] = (
    *BASE_FEATURES,
    *(f"xs_rank_{c}" for c in CROSS_SECTIONAL),
    *(f"xs_z_{c}" for c in CROSS_SECTIONAL),
)
"""Model inputs, in order. All come from the feature registry and builder; none is computed here."""

_DESCRIPTION = (
    "LightGBM regressor predicts the cross-sectional rank of the next-horizon return from "
    "momentum, volatility and volume features; retrains every retrain_every bars behind an "
    "embargo equal to the horizon; holds the top-k at equal weight, rebalancing on a fixed "
    "cadence."
)

_SAFE_ID = re.compile(r"[^A-Za-z0-9._-]+")


def ml_available() -> bool:
    """Whether LightGBM (the ``[ml]`` extra) is installed. Never imports it.

    Returns:
        True when ``lightgbm`` can be found on the import path.
    """
    try:
        return importlib.util.find_spec("lightgbm") is not None
    except (ImportError, ValueError):  # a broken or half-removed install
        return False


def _lightgbm() -> Any:
    """Import LightGBM, or raise the ``ConfigError`` that names the extra."""
    try:
        return importlib.import_module("lightgbm")
    except ImportError as exc:
        raise ConfigError(
            f"strategy xs_rank needs LightGBM: install kestrel[{ML_EXTRA}] "
            f"(pip install 'kestrel[{ML_EXTRA}]'); import failed: {exc}"
        ) from exc


def usable_rows(n_rows: int, horizon: int) -> int:
    """How many leading rows of a symbol's frame may train a model at its last row.

    The decision bar is row ``n - 1`` (the frame ends at ``ctx.ts``). With horizon ``h``, the
    sample at row ``i`` has the label ``close[i + h] / close[i] - 1``, whose window is
    ``[i, i + h]``. The sample is usable only when ``i + h <= (n - 1) - h``: its label window
    ends at least ``h`` bars before the decision bar (the embargo). So rows ``0 .. n - 1 - 2h``
    are usable, ``max(n - 2h, 0)`` of them.

    Constructed case, checked by hand and by ``scripts/checks/03d.py``: ``n = 100`` bars (rows
    ``0 .. 99``), decision bar ``99``, ``h = 20``::

        rows     label window ends at   status at decision bar 99
        0..59    20..79                 usable: ends 20 or more bars before bar 99
        60..79   80..99                 embargoed: the label is known but ends inside the
                                        last h bars before the decision
        80..99   100..119               unknown: needs closes after bar 99

        usable_rows(100, 20) == 60      last usable row 59, window [59, 79], 99 - 79 = 20 = h

    The prediction made at bar 99 has the label window ``[99, 119]``; the closest training label
    window ends at bar 79, so the two are ``h`` bars apart and never overlap.

    Args:
        n_rows: Rows in the symbol's frame up to and including the decision bar.
        horizon: Label horizon ``h`` in bars (also the embargo).

    Returns:
        The number of usable leading rows (0 when ``n_rows <= 2 * horizon``).
    """
    return max(int(n_rows) - 2 * int(horizon), 0)


def rank_ic(ts: np.ndarray, predicted: np.ndarray, realised: np.ndarray) -> list[float]:
    """Spearman rank correlation between predictions and outcomes at each timestamp.

    Ranks are taken across symbols within one timestamp (ties averaged); a timestamp whose
    predictions or outcomes are all equal has no correlation and is skipped.

    Args:
        ts: Timestamp of each sample.
        predicted: Model score of each sample.
        realised: Realised label of each sample.

    Returns:
        One correlation per timestamp with at least two distinct predictions and outcomes, in
        timestamp order.
    """
    df = pd.DataFrame({"ts": ts, "p": predicted, "r": realised})
    if df.empty:
        return []
    by = df.groupby("ts", sort=True)
    rp = by["p"].rank()
    rr = by["r"].rank()
    dp = rp - rp.groupby(df["ts"]).transform("mean")
    dr = rr - rr.groupby(df["ts"]).transform("mean")
    num = (dp * dr).groupby(df["ts"], sort=True).sum().to_numpy(dtype=float)
    sp = (dp * dp).groupby(df["ts"], sort=True).sum().to_numpy(dtype=float)
    sr = (dr * dr).groupby(df["ts"], sort=True).sum().to_numpy(dtype=float)
    den = np.sqrt(sp * sr)
    ok = den > 1e-12
    return [float(a) / float(b) for a, b in zip(num[ok], den[ok], strict=True)]


def _iso(value: Any) -> str:
    """ISO 8601 text of a timestamp; a naive value (numpy ``datetime64``) is read as UTC."""
    ts = pd.Timestamp(value)
    return str((ts.tz_localize("UTC") if ts.tzinfo is None else ts).isoformat())


def _check_columns(sym: str, frame: pd.DataFrame) -> None:
    missing = [c for c in ("close", *FEATURE_COLS) if c not in frame.columns]
    if missing:
        raise ConfigError(
            f"xs_rank: feature frame for {sym!r} lacks {missing}; build features with "
            f"requires={list(BASE_FEATURES)} and cross_sectional={list(CROSS_SECTIONAL)}"
        )


class XsRankParams(StrategyParams):
    """Parameters for :class:`XsRank`."""

    horizon: int = Field(
        default=20,
        ge=1,
        le=120,
        description=(
            "Label horizon in bars; also the embargo between the last training label and the "
            "decision bar"
        ),
    )
    retrain_every: int = Field(
        default=60,
        ge=5,
        le=1000,
        description="Retrain cadence in decision bars; the model is frozen in between",
    )
    rebalance_every: int = Field(
        default=5,
        ge=1,
        le=250,
        description="Rebalance cadence in decision bars (5 = weekly on daily bars)",
    )
    top_k: int = Field(
        default=5,
        ge=1,
        le=100,
        description="Hold the top-k predicted names, each at weight 1/top_k (the rest is cash)",
    )
    min_train_bars: int = Field(
        default=250,
        ge=50,
        le=5000,
        description="Bars of history each symbol needs (after feature warm-up) before it trades",
    )
    n_estimators: int = Field(default=200, ge=10, le=2000, description="Boosting rounds per model")
    learning_rate: float = Field(
        default=0.05, gt=0, le=1, description="Shrinkage applied to each boosting round"
    )
    num_leaves: int = Field(default=15, ge=2, le=255, description="Maximum leaves per tree")
    seed: int = Field(
        default=42,
        ge=0,
        le=2_147_483_647,
        description=(
            "LightGBM seed; a second seed source next to backtest.seed, which does not reach "
            "the model"
        ),
    )
    model_dir: str = Field(
        default="artifacts/models",
        min_length=1,
        max_length=260,
        description="Folder for booster files; each run writes to <model_dir>/<run_id>/",
    )


@register_strategy
class XsRank(Strategy):
    """Predict the cross-sectional rank of the next-``horizon`` return; hold the top-k.

    Training set at a retrain bar: for every symbol in ``ctx.features``, rows ``0 ..
    usable_rows(n, h) - 1`` of its frame (see :func:`usable_rows` for the embargo arithmetic and
    the constructed 100-bar case), label ``close[i + h] / close[i] - 1``, dropping rows with a NaN
    feature or label. Labels are then ranked per timestamp across the symbols labelled there
    (percentile rank, ties averaged; timestamps with fewer than :data:`MIN_SYMBOLS_PER_TS`
    symbols are dropped), and the model regresses that rank on :data:`FEATURE_COLS`.

    The samples are kept in one cached frame keyed by ``(ts, symbol)`` and extended at each
    retrain with only the rows that became usable since the previous one; ranking and sorting the
    cached frame is the only per-retrain work over all samples.

    Failure behaviour: fewer than :data:`MIN_TRAIN_SAMPLES` ranked samples means no model and no
    targets (logged once). A symbol with a NaN feature on the decision bar is not scored.
    """

    name = "xs_rank"
    Params = XsRankParams
    description = _DESCRIPTION if ml_available() else f"needs [{ML_EXTRA}]: {_DESCRIPTION}"
    cross_sectional = CROSS_SECTIONAL
    extra: ClassVar[str] = ML_EXTRA
    params: XsRankParams

    def __init__(self, params: XsRankParams, *, timeframe: str = "1d", universe: str = "") -> None:
        """Create the strategy.

        Raises:
            ConfigError: LightGBM is not installed (the message says ``install kestrel[ml]``),
                or ``requires`` do not match the feature registry.
        """
        _lightgbm()  # fail fast with the install hint; the module is never stored (see _lgb)
        super().__init__(params, timeframe=timeframe, universe=universe)
        self._run_id = self._default_run_id()
        self._booster: Any | None = None
        self._step = 0
        self._last_train_step: int | None = None
        self._last_rebalance_step: int | None = None
        self._current: dict[str, float] = {}
        self._fold = 0
        self._model_file: str | None = None
        self._pool: pd.DataFrame | None = None
        self._pool_through: dict[str, pd.Timestamp] = {}
        self._train_frame: pd.DataFrame | None = None
        self._diagnostics: dict[tuple[int, int], dict[str, Any]] = {}
        self._logged: set[str] = set()
        self.train_count = 0

    # ------------------------------------------------------------------ identity

    @classmethod
    def available(cls) -> bool:
        """Whether the ``[ml]`` extra is installed, so the strategy can be constructed."""
        return ml_available()

    @property
    def requires(self) -> list[str]:
        """Momentum, volatility and volume features from the registry."""
        return list(BASE_FEATURES)

    def warmup_bars(self) -> int:
        """Bars of history each symbol needs before it trades (``min_train_bars``)."""
        return self.params.min_train_bars

    @property
    def run_id(self) -> str:
        """Run id naming the model folder ``<model_dir>/<run_id>/``."""
        return self._run_id

    @property
    def run_dir(self) -> Path:
        """Folder this run's booster files and JSON sidecars go to."""
        return Path(self.params.model_dir) / self._run_id

    @property
    def model_file(self) -> str | None:
        """Path of the booster in use, or ``None`` before the first model."""
        return self._model_file

    def bind_run(self, run_id: str) -> None:
        """Name the model folder after the caller's run id (the engine's or the live loop's).

        Without a call, the folder is ``xs_rank-<universe>-<timeframe>-<params digest>``.

        Args:
            run_id: Run id; characters outside ``[A-Za-z0-9._-]`` become ``_``.

        Raises:
            ConfigError: ``run_id`` is empty after cleaning.
        """
        clean = _SAFE_ID.sub("_", run_id).strip("._")
        if not clean:
            raise ConfigError(f"xs_rank: run id {run_id!r} is empty after cleaning")
        self._run_id = clean

    def _default_run_id(self) -> str:
        payload = json.dumps(self.params.model_dump(mode="json"), sort_keys=True)
        key = f"{payload}|{self.timeframe}|{self.universe}"
        digest = hashlib.sha256(key.encode()).hexdigest()[:8]
        universe = _SAFE_ID.sub("_", self.universe).strip("._") or "universe"
        return f"{self.name}-{universe}-{_SAFE_ID.sub('_', self.timeframe)}-{digest}"

    def _log_once(self, key: str, event: str, **fields: Any) -> None:
        if key in self._logged:
            return
        self._logged.add(key)
        log.warning(event, strategy=self.name, **fields)

    # ------------------------------------------------------------------ training set

    def _extend_pool(self, features: Mapping[str, pd.DataFrame]) -> None:
        """Append the rows that became usable since the last retrain to the cached sample pool.

        A row enters the pool once, at the first retrain where it is usable (:func:`usable_rows`),
        and stays: a later decision bar is further away, so the embargo still holds.
        """
        h = self.params.horizon
        cols = list(FEATURE_COLS)
        pieces: list[pd.DataFrame] = []
        for sym in sorted(features):
            frame = features[sym]
            k = usable_rows(len(frame), h)
            if k == 0:
                continue
            _check_columns(sym, frame)
            idx = pd.DatetimeIndex(frame.index)
            last = self._pool_through.get(sym)
            start = 0 if last is None else int(idx.searchsorted(last, side="right"))
            if start >= k:
                continue
            close = frame["close"].to_numpy(dtype=float)
            rows = np.arange(start, k)
            with np.errstate(divide="ignore", invalid="ignore"):
                label = close[rows + h] / close[rows] - 1.0
            x = frame[cols].iloc[start:k].to_numpy(dtype=float)
            keep = np.isfinite(label) & np.isfinite(x).all(axis=1)
            self._pool_through[sym] = idx[k - 1]
            if not keep.any():
                continue
            piece = pd.DataFrame(x[keep], columns=cols)
            piece.insert(0, "ts", idx[rows[keep]])
            piece.insert(1, "sym", sym)
            piece.insert(2, "label_end", idx[rows[keep] + h])
            piece.insert(3, "y", label[keep])
            pieces.append(piece)
        if not pieces:
            return
        frames = [self._pool, *pieces] if self._pool is not None else pieces
        pool = pd.concat(frames, ignore_index=True)
        self._pool = pool.sort_values(["ts", "sym"], kind="stable", ignore_index=True)

    def training_frame(self, ctx: BarContext) -> pd.DataFrame:
        """The ranked training set for a model trained at ``ctx`` (extends the cached pool).

        Args:
            ctx: The decision bar's context.

        Returns:
            Columns ``ts``, ``sym``, ``label_end``, ``y`` (raw label), ``y_rank`` (the target,
            ranked across symbols per ``ts``) and :data:`FEATURE_COLS`, sorted by ``(ts, sym)``.
        """
        self._extend_pool(ctx.features)
        pool = self._pool
        if pool is None or pool.empty:
            empty = pd.DataFrame(columns=["ts", "sym", "label_end", "y", "y_rank", *FEATURE_COLS])
            return empty
        size = pool.groupby("ts", sort=False)["y"].transform("size")
        data = pool[size.to_numpy() >= MIN_SYMBOLS_PER_TS].copy()
        data.insert(4, "y_rank", data.groupby("ts", sort=False)["y"].rank(pct=True))
        return data.reset_index(drop=True)

    # ------------------------------------------------------------------ training

    @property
    def _lgb(self) -> Any:
        """The LightGBM module, looked up on use.

        Never stored on the instance: a module cannot be deep-copied, and the engine deep-copies
        a strategy to give every windowed re-run a pristine one (D28).
        """
        return _lightgbm()

    def _lgb_params(self) -> dict[str, Any]:
        p = self.params
        return {
            "objective": "regression",
            "learning_rate": p.learning_rate,
            "num_leaves": p.num_leaves,
            "seed": p.seed,
            "deterministic": True,
            "force_col_wise": True,
            "num_threads": 1,
            "verbosity": -1,
        }

    def _fit(self, x: np.ndarray, y: np.ndarray) -> Any:
        lgb = self._lgb
        data = lgb.Dataset(x, label=y, feature_name=list(FEATURE_COLS), params={"verbosity": -1})
        return lgb.train(self._lgb_params(), data, num_boost_round=self.params.n_estimators)

    def _train(self, ctx: BarContext) -> bool:
        """Fit a new model on the embargoed training set; False when there are too few samples."""
        data = self.training_frame(ctx)
        if len(data) < MIN_TRAIN_SAMPLES:
            self._log_once(
                "too_few_samples",
                "xs_rank_too_few_samples",
                samples=len(data),
                needed=MIN_TRAIN_SAMPLES,
                ts=_iso(ctx.ts),
                note="no model, no targets until enough labelled history exists",
            )
            return False
        x = data[list(FEATURE_COLS)].to_numpy(dtype=float)
        booster = self._fit(x, data["y_rank"].to_numpy(dtype=float))
        self._booster = booster
        self._train_frame = data
        self._fold += 1
        self.train_count += 1
        self._model_file = self._persist(booster, data, ctx)
        return True

    def _persist(self, booster: Any, data: pd.DataFrame, ctx: BarContext) -> str | None:
        """Write the booster text and its JSON sidecar; return the booster path or ``None``."""
        stem = f"fold_{self._fold:03d}_{pd.Timestamp(ctx.ts).strftime('%Y%m%dT%H%M%SZ')}"
        out = self.run_dir
        text = booster.model_to_string()
        meta = {
            "strategy": self.name,
            "run_id": self._run_id,
            "fold": self._fold,
            "decision_ts": _iso(ctx.ts),
            "train_start": _iso(data["ts"].iloc[0]),
            "train_end": _iso(data["ts"].iloc[-1]),
            "label_end": _iso(data["label_end"].max()),
            "horizon": self.params.horizon,
            "embargo_bars": self.params.horizon,
            "features": list(FEATURE_COLS),
            "n_samples": len(data),
            "n_timestamps": int(data["ts"].nunique()),
            "symbols": sorted(str(s) for s in data["sym"].unique()),
            "lightgbm_params": self._lgb_params(),
            "num_boost_round": self.params.n_estimators,
            "lightgbm_version": str(getattr(self._lgb, "__version__", "")),
            "booster_file": f"{stem}.txt",
            "booster_sha256": hashlib.sha256(text.encode()).hexdigest(),
        }
        try:
            out.mkdir(parents=True, exist_ok=True)
            path = out / f"{stem}.txt"
            with path.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            with (out / f"{stem}.json").open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(meta, indent=2, sort_keys=True) + "\n")
        except OSError as exc:
            self._log_once(
                "persist_failed",
                "xs_rank_persist_failed",
                folder=str(out),
                error=str(exc),
                note="the model stays in memory; a restart will retrain instead of reloading",
            )
            return None
        return str(path)

    def _load_booster(self, path: Path) -> Any:
        text = path.read_text(encoding="utf-8")
        return self._lgb.Booster(model_str=text)

    # ------------------------------------------------------------------ decisions

    def _scores(self, features: Mapping[str, pd.DataFrame]) -> dict[str, float]:
        """Score every symbol with a complete feature row, in one batched ``predict``."""
        cols = list(FEATURE_COLS)
        names: list[str] = []
        rows: list[np.ndarray] = []
        for sym in sorted(features):
            frame = features[sym]
            if frame.empty:
                continue
            _check_columns(sym, frame)
            row = frame[cols].iloc[-1:].to_numpy(dtype=float)[0]
            if not np.isfinite(row).all():
                continue
            names.append(sym)
            rows.append(row)
        if not names or self._booster is None:
            return {}
        pred = self._booster.predict(np.vstack(rows), num_threads=1)
        return {sym: float(v) for sym, v in zip(names, np.asarray(pred, dtype=float), strict=True)}

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        """Retrain on cadence, rebalance on cadence, otherwise hold the current book."""
        step = self._step
        self._step += 1
        p = self.params
        due_train = (
            self._booster is None
            or self._last_train_step is None
            or step - self._last_train_step >= p.retrain_every
        )
        if due_train and self._train(ctx):
            self._last_train_step = step
        if self._booster is None:
            return {}
        due_rebalance = (
            self._last_rebalance_step is None
            or step - self._last_rebalance_step >= p.rebalance_every
        )
        if not due_rebalance:
            return dict(self._current)
        scores = self._scores(ctx.features)
        top = sorted(scores, key=lambda s: (-scores[s], s))[: p.top_k]
        self._current = dict.fromkeys(top, 1.0 / p.top_k)
        self._last_rebalance_step = step
        return dict(self._current)

    # ------------------------------------------------------------------ diagnostics

    def diagnostics(self, n_splits: int = 5) -> dict[str, Any]:
        """Purged k-fold out-of-fold rank IC on the latest model's training set.

        The training set's timestamps are split with ``validation.purged_kfold(n_timestamps,
        n_splits, label_horizon=horizon)`` (contiguous folds; training timestamps whose label
        window overlaps the test fold are purged; an embargo of ``horizon`` timestamps follows
        each test fold). A model with the strategy's own settings is fitted on each training
        part and scores the test part. A fold's rank IC is the mean, over its test timestamps,
        of the Spearman correlation between predicted and realised label across symbols. A mean
        near zero is the honest result on data without a planted signal.

        Args:
            n_splits: Number of purged folds (at least 2).

        Returns:
            A JSON-ready dict: ``method``, ``model_fold``, ``n_splits``, ``label_horizon``,
            ``embargo``, ``n_samples``, ``n_timestamps``, ``folds`` (one entry per fold with
            ``fold``, ``test_start``, ``test_end``, ``n_train``, ``n_test``,
            ``n_test_timestamps``, ``rank_ic``) and ``mean_rank_ic``. ``reason`` explains an
            empty ``folds`` list. Results are cached per model and ``n_splits``.
        """
        from kestrel.validation.purged_cv import purged_kfold

        h = self.params.horizon
        base: dict[str, Any] = {
            "method": "purged_kfold",
            "model_fold": self._fold,
            "n_splits": n_splits,
            "label_horizon": h,
            "embargo": h,
            "n_samples": 0,
            "n_timestamps": 0,
            "folds": [],
            "mean_rank_ic": None,
        }
        data = self._train_frame
        if data is None or data.empty:
            return {**base, "reason": "no model trained in this process yet"}
        key = (self._fold, n_splits)
        cached = self._diagnostics.get(key)
        if cached is not None:
            return copy.deepcopy(cached)
        stamps = data["ts"].to_numpy(dtype="datetime64[ns]")
        uniq = np.unique(stamps)
        base.update(n_samples=len(data), n_timestamps=len(uniq))
        try:
            splits = purged_kfold(len(uniq), n_splits, label_horizon=h)
        except ValueError as exc:
            return {**base, "reason": str(exc)}
        code = np.searchsorted(uniq, stamps)
        x = data[list(FEATURE_COLS)].to_numpy(dtype=float)
        target = data["y_rank"].to_numpy(dtype=float)
        realised = data["y"].to_numpy(dtype=float)
        folds: list[dict[str, Any]] = []
        for k, (train_idx, test_idx) in enumerate(splits, start=1):
            train = np.isin(code, train_idx)
            test = np.isin(code, test_idx)
            entry: dict[str, Any] = {
                "fold": k,
                "test_start": _iso(uniq[int(test_idx[0])]),
                "test_end": _iso(uniq[int(test_idx[-1])]),
                "n_train": int(train.sum()),
                "n_test": int(test.sum()),
                "n_test_timestamps": len(test_idx),
                "rank_ic": None,
            }
            if train.sum() >= MIN_TRAIN_SAMPLES and test.any():
                model = self._fit(x[train], target[train])
                pred = np.asarray(model.predict(x[test], num_threads=1), dtype=float)
                ics = rank_ic(stamps[test], pred, realised[test])
                entry["rank_ic"] = float(np.mean(ics)) if ics else None
            folds.append(entry)
        ics_all = [f["rank_ic"] for f in folds if f["rank_ic"] is not None]
        result = {
            **base,
            "folds": folds,
            "mean_rank_ic": float(np.mean(ics_all)) if ics_all else None,
        }
        self._diagnostics[key] = result
        return copy.deepcopy(result)

    # ------------------------------------------------------------------ state

    def state(self) -> dict[str, Any]:
        """Cadence counters, the current book, the fold count and the booster path.

        The training pool is not saved: the next retrain rebuilds it from ``ctx.features``.
        """
        return {
            "version": STATE_VERSION,
            "step": self._step,
            "last_train_step": self._last_train_step,
            "last_rebalance_step": self._last_rebalance_step,
            "current": dict(self._current),
            "fold": self._fold,
            "model_file": self._model_file,
        }

    def load_state(self, s: dict[str, Any]) -> None:
        """Restore counters and the book, and reload the latest booster from ``model_file``.

        A missing or unreadable booster file is logged; the strategy then retrains on its next
        bar instead of trading without a model.

        Raises:
            ConfigError: The state is malformed (unknown version, negative or non-integer
                counters, a book that is not an object, weights outside ``[0, 1]`` or summing
                above 1).
        """

        def opt_int(key: str) -> int | None:
            v = s.get(key)
            if v is None:
                return None
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ConfigError(f"xs_rank state: {key} must be a whole number >= 0, got {v!r}")
            return v

        version = s.get("version", STATE_VERSION)
        if version != STATE_VERSION:
            raise ConfigError(f"xs_rank state: version {version!r}, expected {STATE_VERSION}")
        book = s.get("current")
        if book is None:
            book = {}
        if not isinstance(book, dict):
            raise ConfigError(f"xs_rank state: 'current' must be an object, got {book!r}")
        current: dict[str, float] = {}
        for sym, w in book.items():
            ok = isinstance(w, int | float) and not isinstance(w, bool)
            wf = float(w) if ok else math.nan
            if not math.isfinite(wf) or not 0.0 <= wf <= 1.0:
                raise ConfigError(f"xs_rank state: weight for {sym!r} is {w!r}")
            current[str(sym)] = wf
        if math.fsum(current.values()) > 1.0 + 1e-9:
            raise ConfigError("xs_rank state: weights sum above 1")
        # Validate every counter before assigning any: a rejected state changes nothing.
        step = opt_int("step") or 0
        last_train_step = opt_int("last_train_step")
        last_rebalance_step = opt_int("last_rebalance_step")
        fold = opt_int("fold") or 0
        self._step = step
        self._last_train_step = last_train_step
        self._last_rebalance_step = last_rebalance_step
        self._current = current
        self._fold = fold
        self._booster = None
        self._model_file = None
        self._pool = None
        self._pool_through = {}
        self._train_frame = None
        self._diagnostics = {}
        model_file = s.get("model_file")
        if not model_file:
            return
        try:
            self._booster = self._load_booster(Path(str(model_file)))
            self._model_file = str(model_file)
        except (OSError, ValueError, self._lgb.basic.LightGBMError) as exc:
            log.warning(
                "xs_rank_model_reload_failed",
                strategy=self.name,
                model_file=str(model_file),
                error=str(exc),
                note="retraining on the next bar",
            )
