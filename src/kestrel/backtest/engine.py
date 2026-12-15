"""The event-driven backtest engine.

Loop order for bar ``t`` of the merged calendar, stated once here and followed exactly by
:meth:`Backtester.run`:

1. **Fill** the orders queued at ``t-1`` at ``open[t]``: sells first, then buys, so cash from
   exits funds entries (fill rules in :mod:`kestrel.backtest.fills`).
2. **Mark** the book to market at ``close[t]`` and append the equity-curve point. A held symbol
   with no bar at ``t`` keeps its last close.
3. **Risk monitoring**: ``RiskEngine.on_equity``. A breach becomes a ``risk_breach`` event. When
   halts are enforced, ``risk_exit`` orders for every open position are queued for ``t+1`` on
   every bar while the halt lasts, and the risk layer vetoes new targets.
4. **Context**: build ``BarContext(t)`` from the symbols that are tradable at ``t``.
5. **Strategy**: ``strategy.on_bar(ctx)`` returns target weights.
6. **Risk** converts the targets to orders (sizing, limits, no-trade band).
7. **Queue** the orders for ``t+1``. Orders still queued after the last bar never fill.

``fill_at: this_close`` is a diagnostic only: step 7 fills at ``close[t]`` instead of queueing.
A warning is logged and the result carries a banner (:attr:`BacktestResult.banners`).

Warm-up (D18): a symbol is tradable at ``t`` when it has a bar at ``t`` and at least
``lookback + warmup_bars`` bars of its own history before ``t`` (``lookback`` is the largest
feature lookback of the strategy's ``requires``, at least 1). Until then it is absent from
``ctx.features``; one ``warmup`` event per symbol records when it became tradable. Bars with no
tradable symbol skip steps 4 to 7.

Speed (D05): the feature frames, the merged calendar and, per symbol, numpy arrays of open, high,
low, close and volume plus the integer row of each calendar bar (-1 when the symbol has no bar)
are built once per :class:`Backtester` and reused by every :meth:`Backtester.run`, windowed or
not. The loop indexes arrays only; ``ctx.features[symbol]`` is ``frame.iloc[:row + 1]``, a
zero-copy view built lazily for the symbols the strategy reads.

Determinism: symbols are always iterated in sorted order, the engine draws no random numbers, and
the result holds no wall-clock value, so two identical runs give identical ``result.json``.
"""

from __future__ import annotations

import copy
import json
import math
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path, PurePath
from typing import Any

import numpy as np
import pandas as pd

from kestrel.backtest.fills import PARTIAL_PARTICIPATION, FillModel, FillResult
from kestrel.backtest.portfolio import (
    Portfolio,
    normalise_curve,
    normalise_trades,
)
from kestrel.clock import ensure_utc
from kestrel.config import RunConfig
from kestrel.errors import ConfigError
from kestrel.features.builder import FeatureBuilder
from kestrel.logsetup import get_logger
from kestrel.reporting.metrics import (
    ROUND_TRIP_COLUMNS,
    compute_metrics,
    match_round_trips,
    normalise_round_trips,
)
from kestrel.risk.engine import RiskEngine
from kestrel.strategies.base import BarContext, Fill, Strategy, validate_targets
from kestrel.types import MarketMeta, OrderIntent, OrderReason, default_meta

log = get_logger(__name__)

RESULT_SCHEMA_VERSION = 1
"""Version of the ``result.json`` written by :meth:`BacktestResult.save`."""

REGIME_FEATURES: tuple[str, ...] = ("vol_regime_20_250", "trend_regime_200")
"""Regime labels the engine adds to every run for performance by regime."""

THIS_CLOSE_BANNER = (
    "fill_at=this_close: diagnostics only. Orders fill at the close of the bar that produced "
    "them, which no live run can do, so these numbers overstate what is achievable."
)

RESULT_FILES: tuple[str, ...] = (
    "equity.parquet",
    "trades.parquet",
    "round_trips.parquet",
    "events.jsonl",
    "result.json",
)
"""Files :meth:`BacktestResult.save` always writes (plus ``regimes.parquet`` when present)."""


def _empty_round_trips() -> pd.DataFrame:
    return normalise_round_trips(pd.DataFrame(columns=list(ROUND_TRIP_COLUMNS)))


def jsonable(obj: object) -> Any:
    """Convert ``obj`` to plain JSON values: non-finite floats become ``None``.

    Dicts get string keys, tuples become lists, numpy scalars become Python numbers, datetimes
    become ISO 8601 strings, paths become POSIX strings and dataclasses become dicts. Anything
    else becomes ``str(obj)``.
    """
    if obj is None or isinstance(obj, bool | str):
        return obj
    if isinstance(obj, int | np.integer):
        return int(obj)
    if isinstance(obj, float | np.floating):
        v = float(obj)
        return v if math.isfinite(v) else None
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, Mapping):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [jsonable(v) for v in obj]
    if isinstance(obj, datetime | date):
        return obj.isoformat()
    if isinstance(obj, PurePath):
        return obj.as_posix()
    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: jsonable(getattr(obj, f.name)) for f in fields(obj)}
    return str(obj)


def _dumps(obj: object, *, indent: int | None = 2) -> str:
    return json.dumps(
        jsonable(obj),
        indent=indent,
        sort_keys=True,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ": ") if indent is not None else (",", ":"),
    )


def _normalise_regimes(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.astype("float64")
    idx = pd.DatetimeIndex(pd.to_datetime(out.index, utc=True)).as_unit("ns")
    out.index = idx
    out.index.name = "ts"
    return out


@dataclass
class BacktestResult:
    """Everything a backtest produces, enough to render a report or feed validation.

    The first ten fields are frozen (``docs/CONTRACTS.md``); ``round_trips`` and ``banners`` were
    added by plan 02c with defaults. ``features`` is not persisted by :meth:`save`.
    """

    run_id: str
    strategy: str
    params: dict[str, Any]
    equity_curve: pd.DataFrame
    trades: pd.DataFrame
    metrics: dict[str, Any]
    config: dict[str, Any]
    events: list[dict[str, Any]] = field(default_factory=list)
    regimes: pd.DataFrame | None = None
    features: dict[str, pd.DataFrame] = field(default_factory=dict)
    round_trips: pd.DataFrame = field(default_factory=_empty_round_trips)
    """FIFO round trips (D03); the Monte Carlo input of the validation layer."""
    banners: list[str] = field(default_factory=list)
    """Warnings a report must show above the numbers (e.g. the ``this_close`` diagnostic)."""

    @property
    def returns(self) -> pd.Series:
        """Per-bar simple returns of equity."""
        return self.equity_curve["equity"].pct_change().dropna()

    def to_json(self) -> str:
        """The ``result.json`` document: stable keys, no wall-clock value, finite floats only."""
        payload = {
            "schema_version": RESULT_SCHEMA_VERSION,
            "run_id": self.run_id,
            "strategy": self.strategy,
            "params": self.params,
            "metrics": self.metrics,
            "config": self.config,
            "banners": self.banners,
            "n_events": len(self.events),
            "n_trades": len(self.trades),
            "n_round_trips": len(self.round_trips),
        }
        return _dumps(payload) + "\n"

    def save(self, directory: Path | str) -> Path:
        """Write the result to ``directory`` so :meth:`load` can restore it.

        Writes ``equity.parquet``, ``trades.parquet``, ``round_trips.parquet``, ``events.jsonl``,
        ``result.json`` and, when there are regimes, ``regimes.parquet``. Feature frames are not
        saved (they are rebuilt from the data).

        Args:
            directory: Target folder; created if missing.

        Returns:
            The folder.
        """
        out = Path(directory)
        out.mkdir(parents=True, exist_ok=True)
        normalise_curve(self.equity_curve).to_parquet(out / "equity.parquet")
        normalise_trades(self.trades).to_parquet(out / "trades.parquet", index=False)
        normalise_round_trips(self.round_trips).to_parquet(out / "round_trips.parquet", index=False)
        regimes_path = out / "regimes.parquet"
        if self.regimes is not None:
            _normalise_regimes(self.regimes).to_parquet(regimes_path)
        elif regimes_path.exists():
            regimes_path.unlink()
        lines = "".join(_dumps(e, indent=None) + "\n" for e in self.events)
        (out / "events.jsonl").write_text(lines, encoding="utf-8", newline="\n")
        (out / "result.json").write_text(self.to_json(), encoding="utf-8", newline="\n")
        return out

    @classmethod
    def load(cls, directory: Path | str) -> BacktestResult:
        """Restore a result written by :meth:`save` (``features`` comes back empty).

        Args:
            directory: Folder written by :meth:`save`.

        Returns:
            The result.

        Raises:
            ConfigError: If a file is missing or ``result.json`` has another schema version.
        """
        src = Path(directory)
        for name in RESULT_FILES:
            if name != "round_trips.parquet" and not (src / name).is_file():
                raise ConfigError(f"{src}: missing {name}; not a saved backtest result")
        payload = json.loads((src / "result.json").read_text(encoding="utf-8"))
        if payload.get("schema_version") != RESULT_SCHEMA_VERSION:
            raise ConfigError(
                f"{src / 'result.json'}: schema_version {payload.get('schema_version')!r} is not "
                f"{RESULT_SCHEMA_VERSION}"
            )
        curve = normalise_curve(pd.read_parquet(src / "equity.parquet"))
        trades = normalise_trades(pd.read_parquet(src / "trades.parquet"))
        rt_path = src / "round_trips.parquet"
        round_trips = (
            normalise_round_trips(pd.read_parquet(rt_path))
            if rt_path.is_file()
            else match_round_trips(trades, pd.DatetimeIndex(curve.index))
        )
        regimes_path = src / "regimes.parquet"
        regimes = (
            _normalise_regimes(pd.read_parquet(regimes_path)) if regimes_path.is_file() else None
        )
        text = (src / "events.jsonl").read_text(encoding="utf-8")
        events = [json.loads(line) for line in text.splitlines() if line.strip()]
        return cls(
            run_id=str(payload["run_id"]),
            strategy=str(payload["strategy"]),
            params=dict(payload["params"]),
            equity_curve=curve,
            trades=trades,
            metrics=dict(payload["metrics"]),
            config=dict(payload["config"]),
            events=events,
            regimes=regimes,
            features={},
            round_trips=round_trips,
            banners=[str(b) for b in payload.get("banners", [])],
        )


# --------------------------------------------------------------------------- prepared data


@dataclass(frozen=True)
class _Prepared:
    """Everything built once per backtester and shared by every run."""

    feats: dict[str, pd.DataFrame]
    calendar: pd.DatetimeIndex
    stamps: list[datetime]
    iso: list[str]
    symbols: tuple[str, ...]
    """Symbols with data, sorted."""
    pos: dict[str, np.ndarray]
    """Calendar index -> row in the symbol's own frame, -1 when it has no bar."""
    open: dict[str, np.ndarray]
    high: dict[str, np.ndarray]
    low: dict[str, np.ndarray]
    close: dict[str, np.ndarray]
    volume: dict[str, np.ndarray]
    """Own-row OHLCV arrays (float64), indexed by ``pos``."""
    regimes: dict[str, dict[str, np.ndarray]]
    """Regime name -> symbol -> own-row values."""
    vols: dict[str, np.ndarray] | None
    """Own-row realised volatility for ``vol_target`` sizing, else ``None``."""
    present: list[tuple[str, ...]]
    tradable: list[tuple[str, ...]]
    tradable_set: list[frozenset[str]]
    tradable_from: dict[str, int | None]
    bars_required: int


class _FeatureView(Mapping[str, pd.DataFrame]):
    """``ctx.features``: tradable symbols -> feature frame up to and including bar ``t``.

    Each frame is ``frame.iloc[:row + 1]``, a view that copies nothing, built on first access.
    """

    __slots__ = ("_cache", "_frames", "_keys", "_keyset", "_pos", "_t")

    def __init__(
        self,
        frames: Mapping[str, pd.DataFrame],
        pos: Mapping[str, np.ndarray],
        t: int,
        keys: tuple[str, ...],
        keyset: frozenset[str],
    ) -> None:
        self._frames = frames
        self._pos = pos
        self._t = t
        self._keys = keys
        self._keyset = keyset
        self._cache: dict[str, pd.DataFrame] = {}

    def __getitem__(self, symbol: str) -> pd.DataFrame:
        view = self._cache.get(symbol)
        if view is None:
            if symbol not in self._keyset:
                raise KeyError(symbol)
            view = self._frames[symbol].iloc[: int(self._pos[symbol][self._t]) + 1]
            self._cache[symbol] = view
        return view

    def __iter__(self) -> Iterator[str]:
        return iter(self._keys)

    def __len__(self) -> int:
        return len(self._keys)

    def __contains__(self, key: object) -> bool:
        return key in self._keyset


@dataclass(frozen=True)
class _Queued:
    """An order waiting for the next bar's open."""

    ts_signal: datetime
    order: OrderIntent


def _majority(values: list[float]) -> float:
    """Most common non-NaN value; the smallest one on a tie; NaN when there is none."""
    counts = Counter(v for v in values if v == v)
    if not counts:
        return float("nan")
    best = max(counts.values())
    return min(v for v, c in counts.items() if c == best)


def _scalar_fields(obj: object) -> dict[str, Any]:
    """JSON scalars (and lists of them) from a dataclass or plain object, for an event."""
    if is_dataclass(obj) and not isinstance(obj, type):
        raw = {f.name: getattr(obj, f.name) for f in fields(obj)}
    else:
        raw = dict(getattr(obj, "__dict__", {}))
    out: dict[str, Any] = {}
    for k, v in sorted(raw.items()):
        if isinstance(v, bool | int | float | str):
            out[k] = jsonable(v)
        elif isinstance(v, list | tuple) and all(
            isinstance(x, bool | int | float | str) for x in v
        ):
            out[k] = jsonable(list(v))
    return out


def _bound(value: object, *, end: bool) -> pd.Timestamp:
    """A window bound as a UTC timestamp; a plain date covers the whole day."""
    if isinstance(value, datetime):
        return pd.Timestamp(ensure_utc(value))
    if isinstance(value, date):
        hms = (23, 59, 59) if end else (0, 0, 0)
        return pd.Timestamp(datetime(value.year, value.month, value.day, *hms, tzinfo=UTC))
    raise ConfigError(f"backtest window bound must be a date or a UTC datetime, got {value!r}")


def _snapshot(obj: object) -> object | None:
    """A deep copy to restore pristine state for later runs, or ``None`` if it cannot be copied."""
    try:
        return copy.deepcopy(obj)
    except (TypeError, copy.Error, RecursionError):
        return None


class Backtester:
    """Run one strategy over a universe of frames under one config.

    The prepared data (features, calendar, arrays) is built on the first :meth:`run` and reused by
    every later one, so walk-forward and sensitivity re-runs over windows cost only the loop.
    Each run starts from pristine strategy and risk state: the first run uses the objects passed
    in, later runs deep copies of them taken at construction, and :attr:`strategy` and
    :attr:`risk` always refer to the objects the latest run used.
    """

    def __init__(
        self,
        cfg: RunConfig,
        strategy: Strategy,
        frames: dict[str, pd.DataFrame],
        *,
        meta: dict[str, MarketMeta] | None = None,
        risk: RiskEngine | None = None,
        enforce_halts: bool = False,
        run_id: str = "backtest",
        strict: bool = True,
    ) -> None:
        """Create a backtester.

        Args:
            cfg: Run config.
            strategy: An instantiated strategy.
            frames: Symbol -> canonical OHLCV frame (UTC ``DatetimeIndex``).
            meta: Symbol -> market metadata; per-market defaults for any symbol not given.
            risk: Risk engine; a fresh one from ``cfg.risk`` if omitted.
            enforce_halts: If True, risk halts flatten and stop trading as in a live run. If
                False (default for research), breaches are recorded as events only. Also on when
                ``cfg.risk.backtest_halts`` is ``enforce``.
            run_id: Identifier used in the result.
            strict: Check the accounting invariants of :mod:`kestrel.backtest.portfolio` on every
                bar and fill (on by default).
        """
        if not frames:
            raise ConfigError("backtest needs at least one symbol with data")
        self.cfg = cfg
        self.strategy = strategy
        # Strategies that persist artefacts per run (xs_rank's models) learn the run id before the
        # snapshot below, so windowed re-runs built from the snapshot keep the binding.
        bind = getattr(strategy, "bind_run", None)
        if callable(bind):
            bind(run_id)
        self.frames = frames
        self.symbols = tuple(sorted(frames))
        given = dict(meta or {})
        self.meta: dict[str, MarketMeta] = {
            s: given.get(s) or default_meta(s, cfg.market) for s in self.symbols
        }
        self.meta.update({s: m for s, m in sorted(given.items()) if s not in self.meta})
        self.risk = risk or RiskEngine(cfg.risk, initial_equity=cfg.backtest.initial_cash)
        self.enforce_halts = enforce_halts or cfg.risk.backtest_halts == "enforce"
        self.run_id = run_id
        self.strict = strict
        self.fill_model = FillModel(
            cfg.backtest.fees, cfg.backtest.slippage, cfg.backtest.max_participation
        )
        self.events: list[dict[str, Any]] = []
        self._strategy_template = _snapshot(strategy)
        self._strategy_state = strategy.state()
        self._risk_template = copy.deepcopy(self.risk)
        self._runs = 0
        self._prepared: _Prepared | None = None

    # ------------------------------------------------------------------ preparation

    def _requires(self) -> list[str]:
        names = [*self.strategy.requires, *REGIME_FEATURES]
        if self.cfg.risk.sizing == "vol_target":
            names.append(self._vol_column())
        return list(dict.fromkeys(names))

    def _vol_column(self) -> str:
        return f"vol_{self.cfg.risk.vol_lookback}"

    def bars_required(self) -> int:
        """Bars of a symbol's own history needed before it is tradable (D18)."""
        lookback = max(FeatureBuilder.warmup(self.strategy.requires), 1)
        return lookback + max(int(self.strategy.warmup_bars()), 0)

    def prepare(self) -> pd.DatetimeIndex:
        """Build (once) the features, calendar and arrays; return the merged calendar."""
        return self._prepare().calendar

    def _prepare(self) -> _Prepared:
        if self._prepared is None:
            self._prepared = self._build()
        return self._prepared

    def _build(self) -> _Prepared:
        frames: dict[str, pd.DataFrame] = {}
        for sym in self.symbols:
            frame = self.frames[sym]
            if frame.empty:
                continue
            idx = frame.index
            if not isinstance(idx, pd.DatetimeIndex) or idx.tz is None:
                raise ConfigError(f"{sym}: bars need a timezone-aware DatetimeIndex")
            if not idx.is_monotonic_increasing or not idx.is_unique:
                raise ConfigError(f"{sym}: bar timestamps must be unique and increasing")
            missing = [c for c in ("open", "high", "low", "close", "volume") if c not in frame]
            if missing:
                raise ConfigError(f"{sym}: frame is missing columns {missing}")
            if str(idx.tz) != "UTC":
                frame = frame.tz_convert("UTC")
            frames[sym] = frame
        if not frames:
            raise ConfigError("backtest needs at least one symbol with data")
        cross = list(self.strategy.cross_sectional) or None
        built = FeatureBuilder(per_year=self.cfg.annualisation).build(
            frames, self._requires(), timeframe=self.cfg.timeframe, cross_sectional=cross
        )
        symbols = tuple(sorted(built))
        feats = {s: built[s] for s in symbols}
        calendar = pd.DatetimeIndex(feats[symbols[0]].index)
        for sym in symbols[1:]:
            calendar = calendar.union(pd.DatetimeIndex(feats[sym].index))
        calendar = calendar.tz_convert("UTC")
        n = len(calendar)
        need = self.bars_required()
        vol_col = self._vol_column() if self.cfg.risk.sizing == "vol_target" else None
        pos: dict[str, np.ndarray] = {}
        cols: dict[str, dict[str, np.ndarray]] = {c: {} for c in ("o", "h", "l", "c", "v")}
        regimes: dict[str, dict[str, np.ndarray]] = {name: {} for name in REGIME_FEATURES}
        vols: dict[str, np.ndarray] = {}
        for sym in symbols:
            f = feats[sym]
            p = np.full(n, -1, dtype=np.int64)
            p[calendar.get_indexer(f.index)] = np.arange(len(f), dtype=np.int64)
            pos[sym] = p
            for key, col in zip(
                ("o", "h", "l", "c", "v"), ("open", "high", "low", "close", "volume"), strict=True
            ):
                cols[key][sym] = f[col].to_numpy(dtype=np.float64)
            for name in REGIME_FEATURES:
                if name in f.columns:
                    regimes[name][sym] = f[name].to_numpy(dtype=np.float64)
            if vol_col is not None and vol_col in f.columns:
                vols[sym] = f[vol_col].to_numpy(dtype=np.float64)
        matrix = np.vstack([pos[s] for s in symbols])
        present: list[tuple[str, ...]] = []
        tradable: list[tuple[str, ...]] = []
        for t in range(n):
            column = matrix[:, t]
            present.append(tuple(symbols[j] for j in np.flatnonzero(column >= 0)))
            tradable.append(tuple(symbols[j] for j in np.flatnonzero(column >= need)))
        tradable_from: dict[str, int | None] = {}
        for sym in self.symbols:
            if sym not in pos:
                tradable_from[sym] = None
                continue
            hits = np.flatnonzero(pos[sym] >= need)
            tradable_from[sym] = int(hits[0]) if len(hits) else None
        stamps = list(calendar.to_pydatetime())
        return _Prepared(
            feats=feats,
            calendar=calendar,
            stamps=stamps,
            iso=[s.isoformat() for s in stamps],
            symbols=symbols,
            pos=pos,
            open=cols["o"],
            high=cols["h"],
            low=cols["l"],
            close=cols["c"],
            volume=cols["v"],
            regimes={k: v for k, v in regimes.items() if v},
            vols=vols if vol_col is not None else None,
            present=present,
            tradable=tradable,
            tradable_set=[frozenset(x) for x in tradable],
            tradable_from=tradable_from,
            bars_required=need,
        )

    def _fresh_state(self) -> tuple[Strategy, RiskEngine]:
        """Strategy and risk engine in their pristine state for a new run."""
        if self._runs > 0:
            if isinstance(self._strategy_template, Strategy):
                self.strategy = copy.deepcopy(self._strategy_template)
            else:
                log.warning(
                    "strategy_not_copyable",
                    note="restoring the initial state() only; keep strategies deep-copyable",
                )
                self.strategy.load_state(copy.deepcopy(self._strategy_state))
            self.risk = copy.deepcopy(self._risk_template)
        self._runs += 1
        return self.strategy, self.risk

    # ------------------------------------------------------------------ main loop

    def run(
        self,
        start: date | datetime | None = None,
        end: date | datetime | None = None,
    ) -> BacktestResult:
        """Run the backtest over ``[start, end]`` and return the result.

        Args:
            start: First bar to include (a date means its 00:00 UTC); ``backtest.start`` if
                omitted.
            end: Last bar to include (a date means the whole day); ``backtest.end`` if omitted.

        Returns:
            The :class:`BacktestResult`. The book starts flat with ``backtest.initial_cash`` at
            ``start``; history before ``start`` counts toward each symbol's warm-up.

        Raises:
            ConfigError: No bars in the window, bad frames, or invalid strategy targets.
            AccountingError: A strict accounting invariant failed.
        """
        cfg = self.cfg
        prep = self._prepare()
        lo = _bound(cfg.backtest.start_ts if start is None else start, end=False)
        hi = _bound(cfg.backtest.end_ts if end is None else end, end=True)
        i0 = int(prep.calendar.searchsorted(lo, side="left"))
        i1 = int(prep.calendar.searchsorted(hi, side="right"))
        if i0 >= i1:
            raise ConfigError("no bars inside the backtest window")
        strategy, risk = self._fresh_state()
        this_close = cfg.backtest.fill_at == "this_close"
        banners: list[str] = []
        if this_close:
            log.warning(
                "fill_at_this_close", note="diagnostics only; fills at the decision bar's close"
            )
            banners.append(THIS_CLOSE_BANNER)
        events: list[dict[str, Any]] = []
        self.events = events
        for sym in self.symbols:
            tf = prep.tradable_from.get(sym)
            events.append(
                {
                    "ts": prep.iso[tf] if tf is not None else None,
                    "type": "warmup",
                    "symbol": sym,
                    "bars_required": prep.bars_required,
                }
            )
        portfolio = Portfolio(cfg.backtest.initial_cash, strict=self.strict)
        record_equity = getattr(risk, "record_equity", None)
        pending: list[_Queued] = []
        last_close: dict[str, float] = {}
        halts: list[dict[str, Any]] = []
        regime_ts: list[datetime] = []
        regime_rows: list[list[float]] = []
        regime_names = sorted(prep.regimes)
        clamped = 0

        for t in range(i0, i1):
            ts = prep.stamps[t]
            present = prep.present[t]

            # 1. Fill the orders queued at t-1 at this bar's open.
            if pending:
                self._execute(pending, t, prep.open, portfolio, strategy, events)
                pending = []

            # 2. Mark to market at this bar's close.
            for sym in present:
                last_close[sym] = float(prep.close[sym][prep.pos[sym][t]])
            equity = portfolio.mark(ts, last_close)

            # 3. Risk monitoring.
            breach = risk.on_equity(ts, equity)
            if callable(record_equity):
                record_equity(equity)
            if breach:
                reason = str(breach)
                halts.append({"ts": prep.iso[t], "reason": reason})
                events.append({"ts": prep.iso[t], "type": "risk_breach", "reason": reason})
                if self.enforce_halts:
                    log.warning("risk_halt", reason=reason, ts=prep.iso[t], run_id=self.run_id)
                else:
                    risk.clear_halt()
            if self.enforce_halts and risk.halt.halted:
                exits = risk.flatten_orders(portfolio.qtys(), last_close)
                if exits and this_close:
                    queued = [_Queued(ts, o) for o in exits]
                    self._execute(queued, t, prep.close, portfolio, strategy, events)
                else:
                    pending.extend(_Queued(ts, o) for o in exits)

            # 4. Context from the symbols tradable at t.
            tradable = prep.tradable[t]
            if not tradable:
                continue
            regimes = {
                sym: {
                    name: float(prep.regimes[name][sym][prep.pos[sym][t]])
                    for name in regime_names
                    if sym in prep.regimes[name]
                }
                for sym in tradable
            }
            regime_ts.append(ts)
            regime_rows.append(
                [_majority([r[n] for r in regimes.values() if n in r]) for n in regime_names]
            )
            ctx = BarContext(
                ts=ts,
                features=_FeatureView(prep.feats, prep.pos, t, tradable, prep.tradable_set[t]),
                positions=portfolio.views(last_close),
                cash=portfolio.cash,
                equity=equity,
                regimes=regimes,
                bar_index=t - i0,
            )

            # 5. Strategy targets.
            targets = validate_targets(strategy.on_bar(ctx), self.symbols)
            clamped += sum(1 for w in targets.values() if w < 0)
            off = sorted(s for s in targets if s not in prep.tradable_set[t])
            if off:
                events.append({"ts": prep.iso[t], "type": "untradable_target", "symbols": off})
                targets = {s: w for s, w in targets.items() if s in prep.tradable_set[t]}

            # 6. Risk converts targets to orders.
            held = portfolio.qtys()
            vols = (
                {s: float(prep.vols[s][prep.pos[s][t]]) for s in tradable if s in prep.vols}
                if prep.vols is not None
                else None
            )
            orders, report = risk.targets_to_orders(
                targets,
                equity=equity,
                positions=held,
                prices={s: last_close[s] for s in present},
                meta=self.meta,
                vols=vols,
                reason="signal",
            )
            if (
                getattr(report, "dropped_small", 0)
                or getattr(report, "dropped_excess", 0)
                or getattr(report, "scaled_gross", False)
            ):
                events.append({"ts": prep.iso[t], "type": "limits", **_scalar_fields(report)})
            orders = [replace(o, reason=_reason(o, held.get(o.symbol, 0.0))) for o in orders]

            # 7. Queue for t+1 (or fill now under the this_close diagnostic).
            if this_close:
                queued = [_Queued(ts, o) for o in orders]
                self._execute(queued, t, prep.close, portfolio, strategy, events)
            else:
                pending.extend(_Queued(ts, o) for o in orders)

        if pending:
            events.append(
                {"ts": prep.iso[i1 - 1], "type": "unfilled_at_end", "n_orders": len(pending)}
            )
        if self.strict:
            portfolio.verify()
        curve = portfolio.equity_curve()
        trades = portfolio.trade_log()
        round_trips = match_round_trips(trades, pd.DatetimeIndex(curve.index))
        regimes_df = (
            _normalise_regimes(
                pd.DataFrame(regime_rows, columns=regime_names, index=pd.DatetimeIndex(regime_ts))
            )
            if regime_rows and regime_names
            else None
        )
        metrics = compute_metrics(
            curve,
            trades,
            per_year=cfg.annualisation,
            initial_cash=cfg.backtest.initial_cash,
            gross_buys=portfolio.gross_buys,
            gross_sells=portfolio.gross_sells,
            fees_paid=portfolio.fees_paid,
            slippage_paid=portfolio.slippage_paid,
            clamped_shorts=clamped,
            regimes=regimes_df,
            round_trips=round_trips,
        )
        metrics["halts"] = halts
        metrics["fill_at"] = cfg.backtest.fill_at
        metrics["participation_basis"] = cfg.backtest.participation_basis
        return BacktestResult(
            run_id=self.run_id,
            strategy=strategy.name,
            params=strategy.params.model_dump(mode="json"),
            equity_curve=curve,
            trades=trades,
            metrics=jsonable(metrics),
            config=cfg.model_dump(mode="json"),
            events=jsonable(events),
            regimes=regimes_df,
            features=dict(prep.feats),
            round_trips=round_trips,
            banners=banners,
        )

    # ------------------------------------------------------------------ execution

    def _execute(
        self,
        queued: list[_Queued],
        t: int,
        prices: Mapping[str, np.ndarray],
        portfolio: Portfolio,
        strategy: Strategy,
        events: list[dict[str, Any]],
    ) -> None:
        """Fill ``queued`` against bar ``t`` at ``prices`` (open, or close for the diagnostic).

        Sells go first so their cash funds the buys; within a side the risk layer's order is
        kept. A buy the cash cannot cover is scaled down (event ``cash_cap``), never silently
        dropped; every unfilled remainder is cancelled and recorded, never carried.
        """
        prep = self._prepare()
        iso = prep.iso[t]
        ts_fill = prep.stamps[t]
        prev_basis = self.cfg.backtest.participation_basis == "prev_bar"
        ordered = [q for q in queued if q.order.side == "sell"]
        ordered += [q for q in queued if q.order.side == "buy"]
        for q in ordered:
            order = q.order
            sym = order.symbol
            rows = prep.pos.get(sym)
            row = int(rows[t]) if rows is not None else -1
            if row < 0:
                events.append(
                    {
                        "ts": iso,
                        "type": "no_bar",
                        "symbol": sym,
                        "side": order.side,
                        "qty": order.qty,
                    }
                )
                continue
            ref = float(prices[sym][row])
            basis_row = row - 1 if prev_basis else row
            if basis_row >= 0:
                volume = float(prep.volume[sym][basis_row])
                dollar_volume = float(prep.close[sym][basis_row]) * volume
            else:
                volume = dollar_volume = 0.0
            meta = self.meta.get(sym) or default_meta(sym, self.cfg.market)
            full_exit = False
            if order.side == "sell":
                held = portfolio.positions[sym].qty if sym in portfolio.positions else 0.0
                if held <= 0:
                    events.append({"ts": iso, "type": "nothing_to_sell", "symbol": sym})
                    continue
                full_exit = order.qty >= held * (1.0 - 1e-9)
                if full_exit:
                    order = replace(order, qty=held)
            result = self.fill_model.fill(
                order,
                ref_price=ref,
                bar_volume=volume,
                bar_dollar_volume=dollar_volume,
                meta=meta,
                full_exit=full_exit,
            )
            if not result.filled:
                events.append(
                    {
                        "ts": iso,
                        "type": "order_cancelled",
                        "symbol": sym,
                        "side": order.side,
                        "qty": order.qty,
                        "reason": result.reason,
                    }
                )
                continue
            if result.reason == PARTIAL_PARTICIPATION:
                events.append(
                    {
                        "ts": iso,
                        "type": "partial_fill",
                        "symbol": sym,
                        "side": order.side,
                        "requested_qty": order.qty,
                        "filled_qty": result.qty,
                        "cancelled_qty": result.cancelled_qty,
                        "reason": result.reason,
                    }
                )
            if order.side == "buy" and result.qty * result.price + result.fee > portfolio.cash:
                capped = self._cash_cap(order, result, ref, volume, dollar_volume, meta, portfolio)
                events.append(
                    {
                        "ts": iso,
                        "type": "cash_cap",
                        "symbol": sym,
                        "requested_qty": result.qty,
                        "filled_qty": capped.qty,
                        "cash": portfolio.cash,
                    }
                )
                if not capped.filled:
                    continue
                result = capped
            trade = portfolio.apply_fill(
                ts_signal=q.ts_signal,
                ts_fill=ts_fill,
                symbol=sym,
                side=order.side,
                qty=result.qty,
                price=result.price,
                fee=result.fee,
                slippage_cost=result.slippage_cost,
                reason=order.reason,
            )
            strategy.on_fill(
                Fill(
                    trade.ts_fill,
                    trade.symbol,
                    trade.side,
                    trade.qty,
                    trade.price,
                    trade.fee,
                    trade.reason,
                )
            )

    def _cash_cap(
        self,
        order: OrderIntent,
        result: FillResult,
        ref: float,
        volume: float,
        dollar_volume: float,
        meta: MarketMeta,
        portfolio: Portfolio,
    ) -> FillResult:
        """Largest lot-rounded buy the cash covers, fees included (may fill nothing)."""
        cash = max(portfolio.cash, 0.0)
        qty = meta.round_qty(cash / (result.price * (1.0 + self.fill_model.fee_rate)))
        for _ in range(3):
            if qty <= 0:
                break
            trial = self.fill_model.fill(
                replace(order, qty=qty),
                ref_price=ref,
                bar_volume=volume,
                bar_dollar_volume=dollar_volume,
                meta=meta,
            )
            if not trial.filled or trial.qty * trial.price + trial.fee <= cash:
                return replace(trial, cancelled_qty=order.qty - trial.qty, reason="cash_cap")
            step = meta.lot_step if meta.lot_step > 0 else qty * 1e-9
            qty = meta.round_qty(qty - step)
        return FillResult(0.0, ref, 0.0, 0.0, order.qty, "cash_cap")


def _reason(order: OrderIntent, held_qty: float) -> OrderReason:
    """Trade reason: ``signal`` opens or closes a position, ``rebalance`` adjusts one.

    Orders the risk layer labelled ``risk_exit`` (or the reserved ``eod_flat``) keep their label.
    """
    if order.reason != "signal":
        return order.reason
    if order.side == "buy":
        return "rebalance" if held_qty > 0 else "signal"
    return "signal" if order.qty >= held_qty * (1.0 - 1e-9) else "rebalance"
