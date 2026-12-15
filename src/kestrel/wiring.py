"""Composition root: the only code that constructs kestrel's objects for the CLI.

Every ``build_*`` function takes the resolved :class:`~kestrel.config.RunConfig`, the loaded
:class:`~kestrel.config.Secrets` and a :class:`~kestrel.clock.Clock`, and returns a ready object.
The workflow functions below them (:func:`backtest`, :func:`validate`, :func:`sweep`,
:func:`rehearse`, :func:`build_runner`, :func:`doctor_report`, ...) put those objects together
for one CLI command and return plain results for :mod:`kestrel.cli` to print. Nothing here prints,
parses command-line arguments or keeps state between calls.

Paper only: :func:`build_adapter` delegates to the execution factory, which refuses every
non-paper endpoint; :func:`rehearse` never builds a real adapter at all; :func:`run_gate` refuses
a paper run without a full validation verdict for the exact config, or with a ``fail`` verdict
unless the owner overrides it (logged at CRITICAL).

Heavy modules (pandas, the engine, validation, the live loop, integrations) are imported inside
the functions that need them, so ``kestrel --help`` stays fast.
"""

from __future__ import annotations

import csv
import hashlib
import html
import json
import os
import platform
import re
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from kestrel import __version__
from kestrel.errors import ConfigError, DataError, KestrelError
from kestrel.logsetup import get_logger

if TYPE_CHECKING:
    import httpx
    import pandas as pd

    from kestrel.backtest.engine import BacktestResult
    from kestrel.clock import Clock
    from kestrel.config import RunConfig, Secrets
    from kestrel.data.fetchers import BarSource
    from kestrel.data.service import DataService
    from kestrel.data.universe import Universe
    from kestrel.execution.protocol import MarketAdapter
    from kestrel.integrations.llm import Narrator
    from kestrel.integrations.news import NewsSource
    from kestrel.ledger import SqliteRunLedger
    from kestrel.live.runner import LiveRunner
    from kestrel.live.state import StateStore
    from kestrel.notify.base import Notifier
    from kestrel.risk.engine import RiskEngine
    from kestrel.strategies.base import Strategy
    from kestrel.types import MarketMeta
    from kestrel.validation.report import ValidationReport

log = get_logger(__name__)

STATE_DB = "kestrel.db"
"""State store file inside ``live.state_dir``."""

LEDGER_DB = "ledger.db"
"""Trial ledger file inside ``live.state_dir`` (02g's default path is ``state/ledger.db``)."""

DOCTOR_FILE = Path("reports") / "doctor.json"
"""Where ``kestrel init`` writes its doctor report, relative to the project folder."""

PROBE_TIMEOUT_S = 5.0
"""Timeout of each paper-endpoint reachability probe in ``kestrel doctor``."""

SWEEP_MAX_POINTS = 5_000
"""Largest grid ``kestrel sweep`` accepts (a typo in a range should not start a week of work)."""

REHEARSAL_HISTORY_MARGIN = 50
"""Extra bars of synthetic history generated before a rehearsal's start."""

_DURATION = re.compile(r"^\s*(\d+)\s*([mhdw])\s*$", re.IGNORECASE)
_DURATION_UNITS = {"m": 60, "h": 3_600, "d": 86_400, "w": 604_800}
_AXIS = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.+)$")


# --------------------------------------------------------------------------- config and basics


def load_secrets(env_file: Path | str | None = ".env") -> Secrets:
    """Read the environment (and ``.env``) once; values stay ``SecretStr`` and never print.

    Args:
        env_file: The dotenv file to read besides the process environment.

    Returns:
        The secrets.
    """
    from kestrel.config import Secrets

    return Secrets.load(env_file)


def build_clock() -> Clock:
    """The wall clock (timezone-aware UTC). Checks pass a ``SimClock`` instead.

    Returns:
        A :class:`~kestrel.clock.RealClock`.
    """
    from kestrel.clock import RealClock

    return RealClock()


def strategy_names() -> list[str]:
    """Registered strategy names, sorted.

    Returns:
        The names in :data:`kestrel.strategies.STRATEGIES`.
    """
    from kestrel.strategies import STRATEGIES

    return sorted(STRATEGIES)


def _check_strategy(name: str) -> None:
    names = strategy_names()
    if name not in names:
        raise ConfigError(f"unknown strategy {name!r}; registered: {', '.join(names)}")


def resolve_config(
    path: Path | str,
    *,
    strategy: str | None = None,
    start: date | None = None,
    end: date | None = None,
    enforce_halts: bool = False,
) -> RunConfig:
    """Load a run config and apply the command-line overrides (D04).

    ``strategy`` selects ``strategy.params_by_name[strategy]`` (or ``params`` when it names the
    configured strategy), else the strategy's own defaults; another strategy's parameters are
    never reused. Without ``strategy`` the configured strategy is resolved the same way, so a
    template that only fills ``params_by_name`` runs with those parameters. Every command, the
    validation verdict and the run gate see the same resolved config, so they share
    :meth:`~kestrel.config.RunConfig.fingerprint`.

    Args:
        path: The YAML file.
        strategy: ``--strategy``.
        start: ``--from`` (backtest window start).
        end: ``--to`` (backtest window end).
        enforce_halts: ``--enforce-halts``: sets ``risk.backtest_halts: enforce`` so the choice
            shows in the printed config (02d).

    Returns:
        The resolved, validated config.

    Raises:
        ConfigError: Missing file, invalid YAML or field, unknown strategy, or an empty window.
    """
    from kestrel.config import load_run_config, parse_run_config

    cfg = load_run_config(path)
    name = strategy or cfg.strategy.name
    _check_strategy(name)
    cfg = cfg.with_strategy(name)
    if start is None and end is None and not enforce_halts:
        return cfg
    raw = cfg.model_dump(mode="python")
    if start is not None:
        raw["backtest"]["start"] = start
    if end is not None:
        raw["backtest"]["end"] = end
    if enforce_halts:
        raw["risk"]["backtest_halts"] = "enforce"
    return parse_run_config(raw, source=str(path))


def config_problems(path: Path | str) -> list[str]:
    """Everything wrong with one run config, for ``kestrel config validate``.

    Loads the file, resolves the configured strategy and every ``params_by_name`` block, checks
    each block against its strategy's parameter model, and checks that the universe loads.

    Args:
        path: The YAML file.

    Returns:
        One line per problem; empty when the config is usable.
    """
    from kestrel.config import load_run_config
    from kestrel.data.universe import load_universe
    from kestrel.strategies import STRATEGIES

    try:
        cfg = load_run_config(path)
    except KestrelError as exc:
        return [str(exc)]
    problems: list[str] = []
    names = sorted({cfg.strategy.name, *cfg.strategy.params_by_name})
    for name in names:
        cls = STRATEGIES.get(name)
        if cls is None:
            problems.append(
                f"strategy {name!r} is not registered ({', '.join(sorted(STRATEGIES))})"
            )
            continue
        try:
            cls.Params.model_validate(cfg.strategy.params_for(name))
        except ValueError as exc:
            first = str(exc).splitlines()
            problems.append(f"strategy {name}: invalid params: {' '.join(first[:3])}")
    try:
        load_universe(cfg.universe, cfg.universe_dir)
    except KestrelError as exc:
        problems.append(f"universe {cfg.universe!r}: {exc}")
    return problems


def ai_available(config_path: Path | str | None, secrets: Secrets | None = None) -> bool:
    """Whether the AI narrative is on for this config (spec 15: absent otherwise).

    The CLI registers ``explain`` and ``strategies describe`` only when this is true. With no
    config the integrations are off (03e). Never raises and never calls out.

    Args:
        config_path: The ``--config`` file, if any.
        secrets: Loaded secrets (read from ``.env`` when omitted).

    Returns:
        True when the config enables the AI narrative and its provider key is present.
    """
    if config_path is None:
        return False
    try:
        from kestrel.config import load_run_config
        from kestrel.integrations import available

        cfg = load_run_config(config_path)
        return available(cfg.integrations, secrets or load_secrets()).ai
    except Exception:  # noqa: BLE001 - absent means absent: a broken config is "not available"
        return False


def parse_duration(text: str) -> timedelta:
    """Parse a rehearsal length such as ``7d``, ``36h``, ``90m`` or ``2w``.

    Args:
        text: The ``--rehearse`` value.

    Returns:
        The length.

    Raises:
        ConfigError: When the text is not ``<positive integer><m|h|d|w>``.
    """
    m = _DURATION.match(text)
    if m is None or int(m.group(1)) <= 0:
        raise ConfigError(
            f"--rehearse {text!r}: expected a length such as 7d, 36h, 90m or 2w (a positive "
            "whole number and a unit)"
        )
    return timedelta(seconds=int(m.group(1)) * _DURATION_UNITS[m.group(2).lower()])


def parse_date(text: str, option: str) -> date:
    """Parse an ISO date given on the command line.

    Args:
        text: ``YYYY-MM-DD`` (a full ISO timestamp is accepted; its date is used).
        option: The option name, for the error message.

    Returns:
        The date.

    Raises:
        ConfigError: When the text is not an ISO date.
    """
    try:
        return datetime.fromisoformat(text.strip()).date()
    except ValueError as exc:
        raise ConfigError(f"{option} {text!r} is not an ISO date (YYYY-MM-DD)") from exc


def utc_midnight(d: date) -> datetime:
    """Midnight UTC at the start of ``d``.

    Args:
        d: A date.

    Returns:
        The timezone-aware datetime.
    """
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def utc_end_of_day(d: date) -> datetime:
    """The last second of ``d`` in UTC (an inclusive window end).

    Args:
        d: A date.

    Returns:
        The timezone-aware datetime.
    """
    return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=UTC)


def configure_logs(
    log_dir: Path | None, *, debug: bool = False, console_level: str = "INFO"
) -> None:
    """Logs to stderr (never stdout, D26) and, with ``log_dir``, to daily JSON-lines files.

    The file gets INFO and above (DEBUG with ``debug``); the console gets ``console_level``.
    An unwritable log folder falls back to stderr only.

    Args:
        log_dir: Folder for ``kestrel-YYYY-MM-DD.jsonl``; ``None`` for no files.
        debug: DEBUG everywhere.
        console_level: Minimum level shown on stderr.
    """
    import logging

    from kestrel.logsetup import configure_logging

    level = "DEBUG" if debug else "INFO"
    try:
        configure_logging(log_dir, level=level, console=True)
    except OSError:
        configure_logging(None, level=level, console=True)
    threshold = logging.getLevelName(console_level.upper())
    for handler in logging.getLogger().handlers:
        if type(handler) is logging.StreamHandler:
            handler.setLevel(threshold if isinstance(threshold, int) else logging.INFO)


def log_crash(exc: BaseException, *, console: bool = False) -> None:
    """Log an unexpected exception once, at CRITICAL, with the redacted traceback.

    The record goes to the log file; the console gets it only with ``console`` (``--debug``),
    so the CLI's default error output stays one line without a traceback.

    Args:
        exc: The exception.
        console: Also show it on stderr.
    """
    import logging

    from kestrel.logsetup import log_unhandled

    streams = [h for h in logging.getLogger().handlers if type(h) is logging.StreamHandler]
    levels = [h.level for h in streams]
    if not console:
        for handler in streams:
            handler.setLevel(logging.CRITICAL + 1)
    try:
        log_unhandled(exc)
    finally:
        for handler, level in zip(streams, levels, strict=True):
            handler.setLevel(level)


def state_dir_for(config: Path | str | None, state_dir: Path | str | None) -> Path:
    """The state folder a command reads: ``--state-dir``, else the config's, else ``state``.

    Args:
        config: ``--config``, if given.
        state_dir: ``--state-dir``, if given.

    Returns:
        The folder.
    """
    from kestrel.config import load_run_config

    if state_dir is not None:
        return Path(state_dir)
    if config is not None:
        return Path(load_run_config(config).live.state_dir)
    return Path("state")


def reports_dir_for(config: Path | str | None, reports_dir: Path | str | None) -> Path:
    """The reports folder: ``--reports-dir``, else the config's ``reports_dir``, else ``reports``.

    Args:
        config: ``--config``, if given.
        reports_dir: ``--reports-dir``, if given.

    Returns:
        The folder.
    """
    from kestrel.config import load_run_config

    if reports_dir is not None:
        return Path(reports_dir)
    if config is not None:
        return Path(load_run_config(config).reports_dir)
    return Path("reports")


def state_db(state_dir: Path | str) -> Path:
    """The state store file inside a state folder.

    Args:
        state_dir: ``live.state_dir`` or ``--state-dir``.

    Returns:
        ``<state_dir>/kestrel.db``.
    """
    return Path(state_dir) / STATE_DB


# --------------------------------------------------------------------------- builders


def build_universe(cfg: RunConfig, secrets: Secrets, clock: Clock) -> Universe:
    """The config's universe, read from ``universe_dir`` (relative to the working directory).

    Args:
        cfg: Resolved run config.
        secrets: Unused; every builder takes the same three arguments.
        clock: Unused.

    Returns:
        The universe.

    Raises:
        ConfigError: Unknown universe or a malformed file.
    """
    from kestrel.data.universe import load_universe

    return load_universe(cfg.universe, cfg.universe_dir)


def _alpaca_key(secrets: Secrets) -> tuple[str, str] | None:
    if secrets.apca_api_key_id is None or secrets.apca_api_secret_key is None:
        return None
    return (
        secrets.apca_api_key_id.get_secret_value(),
        secrets.apca_api_secret_key.get_secret_value(),
    )


class _CacheOnlySource:
    """A bar source that never fetches: ``data check`` reads the cache and nothing else."""

    def __init__(self, name: str, market: str) -> None:
        self.name = name
        self.market = market

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        raise DataError(
            f"{symbol} {timeframe} is not in the cache and this command does not fetch; "
            "run `kestrel data fetch` first"
        )


def build_data_service(
    cfg: RunConfig,
    secrets: Secrets,
    clock: Clock,
    *,
    purpose: Literal["research", "live"] = "research",
    cache_only: bool = False,
) -> DataService:
    """The cached, validated data layer for the config's ``data`` section and market (D10).

    Args:
        cfg: Resolved run config.
        secrets: Alpaca keys for ``data.source: alpaca``.
        clock: Unused (the service stamps the manifest with the wall clock itself).
        purpose: ``live`` for the paper loop (refuses research-only sources such as yfinance).
        cache_only: Read the configured cache without building the network source; a missing
            series is a :class:`~kestrel.errors.DataError` (``kestrel data check``).

    Returns:
        The service.

    Raises:
        ConfigError: A source that does not serve the market, or a missing key.
    """
    from kestrel.data.cache import Manifest, ParquetCache
    from kestrel.data.service import DataService

    if cache_only:
        cache = ParquetCache(
            cfg.data.cache_dir, Manifest(cfg.data.manifest_path), cfg.data.max_partition_mb
        )
        return DataService(
            _CacheOnlySource(cfg.data.source, cfg.market),
            cache,
            allow_gaps=cfg.data.allow_gaps,
            market=cfg.market,
            purpose="research",
            cross_check_tolerance=cfg.data.cross_check_tolerance,
        )
    return DataService.from_config(
        cfg.data, cfg.market, alpaca_key=_alpaca_key(secrets), purpose=purpose
    )


def build_bar_source(cfg: RunConfig, secrets: Secrets, clock: Clock, name: str) -> BarSource:
    """A bare second source for the cross-source check (I10), e.g. ``kraken`` or ``synthetic``.

    Args:
        cfg: Resolved run config (market, exchange, rate limit, fixtures folder).
        secrets: Alpaca keys when ``name`` is ``alpaca``.
        clock: Unused.
        name: Source name or CCXT exchange id.

    Returns:
        The source (uncached).

    Raises:
        ConfigError: Unknown source, wrong market, or a missing key.
    """
    from kestrel.data.fetchers import make_source

    return make_source(
        name,
        cfg.market,
        exchange=cfg.data.exchange,
        rate_per_second=cfg.data.rate_limit_per_second,
        alpaca_key=_alpaca_key(secrets),
        fixtures_dir=cfg.data.fixtures_dir,
    )


def build_strategy(
    cfg: RunConfig,
    secrets: Secrets,
    clock: Clock,
    *,
    params: Mapping[str, Any] | None = None,
) -> Strategy:
    """The configured strategy with its resolved parameters.

    Args:
        cfg: Resolved run config (:func:`resolve_config`).
        secrets: Unused.
        clock: Unused (strategies never see the clock).
        params: Replaces ``strategy.params`` (a sweep point).

    Returns:
        The strategy.

    Raises:
        ConfigError: Invalid parameters, or ``xs_rank`` without the ``[ml]`` extra.
    """
    from kestrel.strategies.base import build_strategy as make

    return make(
        cfg.strategy.name,
        dict(cfg.strategy.params if params is None else params),
        timeframe=cfg.timeframe,
        universe=cfg.universe,
    )


def build_risk(cfg: RunConfig, secrets: Secrets, clock: Clock) -> RiskEngine:
    """The risk engine for the config, starting from ``backtest.initial_cash``.

    Args:
        cfg: Resolved run config.
        secrets: Unused.
        clock: Unused.

    Returns:
        A :class:`~kestrel.risk.engine.RiskEngine` in the market's session time zone.
    """
    from kestrel.risk import RiskEngine, session_tz_for

    return RiskEngine(
        cfg.risk, initial_equity=cfg.backtest.initial_cash, session_tz=session_tz_for(cfg.market)
    )


def build_adapter(
    cfg: RunConfig,
    secrets: Secrets,
    clock: Clock,
    *,
    frames: Mapping[str, pd.DataFrame] | None = None,
) -> MarketAdapter:
    """The configured broker, gated to paper or sandbox endpoints (02e's factory).

    ``adapter.kind: mock`` is priced by a ``BarPriceFeed`` over ``frames`` loaded once (D25);
    nothing is fetched per quote.

    Args:
        cfg: Resolved run config.
        secrets: Broker keys from the environment.
        clock: Clock shared with the loop.
        frames: Bars for the mock adapter.

    Returns:
        The adapter.

    Raises:
        ConfigError: Missing keys, a mock without frames, or an endpoint the safety gate
            refuses.
    """
    from kestrel.execution.factory import build_adapter as factory

    return factory(cfg, secrets, clock, frames=frames)


def build_notifier(cfg: RunConfig, secrets: Secrets, clock: Clock) -> Notifier:
    """The notifier ``notify.kind`` names (Telegram only with both values set; else null).

    Args:
        cfg: Resolved run config.
        secrets: Telegram token and chat id (presence only here).
        clock: Clock for the per-type rate limiter.

    Returns:
        A notifier whose ``send`` never raises.
    """
    from kestrel.notify.telegram import build_notifier as make

    return make(cfg.notify, secrets, clock=clock)


def build_ledger(cfg: RunConfig, secrets: Secrets, clock: Clock) -> SqliteRunLedger:
    """The trial ledger at ``<live.state_dir>/ledger.db`` (I1); created on its first record.

    Args:
        cfg: Resolved run config.
        secrets: Unused.
        clock: Source of each row's ``started_at``.

    Returns:
        The ledger.
    """
    from kestrel.ledger import SqliteRunLedger

    return SqliteRunLedger(Path(cfg.live.state_dir) / LEDGER_DB, clock=clock)


def ledger_at(state_dir: Path | str, clock: Clock) -> SqliteRunLedger:
    """The trial ledger in a state folder, for ``kestrel trials`` without a config.

    Args:
        state_dir: The folder holding ``ledger.db``.
        clock: Source of ``started_at``.

    Returns:
        The ledger (reads never create the file).
    """
    from kestrel.ledger import SqliteRunLedger

    return SqliteRunLedger(Path(state_dir) / LEDGER_DB, clock=clock)


def build_store(
    cfg: RunConfig,
    secrets: Secrets,
    clock: Clock,
    *,
    mode: Literal["create", "existing", "readonly"] = "create",
    config_key: str = "default",
) -> StateStore:
    """The state store at ``<live.state_dir>/kestrel.db``.

    Args:
        cfg: Resolved run config.
        secrets: Unused.
        clock: Unused.
        mode: ``create`` (the paper loop), ``existing`` (halt, resume) or ``readonly`` (every
            read command; D06: a missing file is an error and nothing is created).
        config_key: Identifies the config that writes the halt flag.

    Returns:
        The store.
    """
    return store_at(cfg.live.state_dir, mode=mode, config_key=config_key)


def store_at(
    state_dir: Path | str,
    *,
    mode: Literal["create", "existing", "readonly"] = "readonly",
    config_key: str = "default",
) -> StateStore:
    """Open the state store in a state folder (``kestrel state``, ``halt``, ``resume``).

    Args:
        state_dir: The folder holding ``kestrel.db``.
        mode: Open mode; read commands use ``readonly``, ``halt`` and ``resume`` ``existing``.
        config_key: Identifies the config that writes the halt flag.

    Returns:
        The store.

    Raises:
        ConfigError: The file is missing (``existing`` and ``readonly`` create nothing).
    """
    from kestrel.live.state import StateStore

    return StateStore(state_db(state_dir), config_key=config_key, mode=mode)


def build_narrator(
    cfg: RunConfig,
    secrets: Secrets,
    clock: Clock,
    *,
    store: StateStore | None = None,
    notifier: Notifier | None = None,
) -> Narrator:
    """The AI narrator; every call returns ``None`` when the integration is absent (03e).

    Args:
        cfg: Resolved run config (``integrations.llm``).
        secrets: Provider keys.
        clock: Budget month and timestamps.
        store: The writable state store that counts tokens; without one no call is made.
        notifier: Receives ``budget_80pct``.

    Returns:
        The narrator.
    """
    from kestrel.integrations.llm import build_narrator as make

    return make(
        cfg.integrations.llm,
        secrets,
        store,
        clock=clock,
        notifier=notifier,
        effort=cfg.integrations.llm.effort,
    )


def build_news_source(cfg: RunConfig, secrets: Secrets, clock: Clock) -> NewsSource | None:
    """Headlines for report context, or ``None`` when the integration is absent.

    Args:
        cfg: Resolved run config (``integrations.news``, ``data.cache_dir``).
        secrets: The news key.
        clock: The cache's UTC day.

    Returns:
        The cached source, or ``None``.
    """
    from kestrel.integrations.news import build_news_source as make

    return make(
        cfg.integrations.news, secrets, cache_dir=Path(cfg.data.cache_dir) / "news", clock=clock
    )


LiveReportRenderer = Callable[[Any, str, Path, str], Path]


def build_live_report_renderer(
    cfg: RunConfig, secrets: Secrets, clock: Clock, *, notifier: Notifier | None = None
) -> LiveReportRenderer | None:
    """The weekly report renderer with the AI narrative and headlines, when they are on.

    ``kestrel.live`` may not import ``kestrel.integrations`` (import-linter), so the narrative
    reaches the weekly report through this callable. ``None`` (the default renderer) when no
    integration is available.

    Args:
        cfg: Resolved run config.
        secrets: Provider keys.
        clock: Clock for the narrator and the news cache.
        notifier: Receives ``budget_80pct``.

    Returns:
        ``(store, run_id, out_path, display_tz) -> Path``, or ``None``.
    """
    from kestrel.integrations import available

    if not available(cfg.integrations, secrets).any:
        return None

    def render(store: Any, run_id: str, out_path: Path, display_tz: str) -> Path:
        from kestrel.integrations.narratives import narrate_report
        from kestrel.integrations.news import headlines_for_report
        from kestrel.reporting.html import render_live_report

        narrator = build_narrator(cfg, secrets, clock, store=store, notifier=notifier)
        summary = store.equity_summary()
        metrics = {
            "final_equity": summary.get("equity"),
            "max_drawdown": summary.get("drawdown"),
        }
        narrative = narrate_report(
            narrator,
            "weekly",
            metrics=metrics,
            strategy=cfg.strategy.name,
            market=cfg.market,
            timeframe=cfg.timeframe,
        )
        universe = build_universe(cfg, secrets, clock)
        news = build_news_source(cfg, secrets, clock)
        headlines = headlines_for_report(
            news, universe.symbols, cfg.integrations.news.max_headlines
        )
        return render_live_report(
            store,
            run_id,
            out_path,
            display_tz,
            narrative=narrative,
            headlines=[(h.title, h.source, h.url) for h in headlines] or None,
        )

    return render


def paper_run_id(cfg: RunConfig) -> str:
    """Stable id of the paper run for this config (a restart continues it).

    Args:
        cfg: Resolved run config.

    Returns:
        ``<strategy>-<market>-paper-<adapter kind>``.
    """
    return f"{cfg.strategy.name}-{cfg.market}-paper-{cfg.adapter.kind}"


def live_history_window(cfg: RunConfig, strategy: Strategy) -> int:
    """Bars of history the live loop keeps per symbol (as :class:`LiveRunner` computes it).

    Args:
        cfg: Resolved run config.
        strategy: The strategy that will run.

    Returns:
        The window in bars.
    """
    from kestrel.features import FeatureBuilder
    from kestrel.live.parity import engine_requires

    required = max(FeatureBuilder.warmup(strategy.requires), 1) + max(strategy.warmup_bars(), 0)
    return max(400, FeatureBuilder.warmup(engine_requires(cfg, strategy)) + 100, required + 100)


def _calendar_span(cfg: RunConfig, bars: int) -> timedelta:
    """Calendar time that holds at least ``bars`` bars of the config's market and timeframe."""
    factor = 1.0
    if cfg.market == "equities":
        factor = 1.6 if cfg.timeframe == "1d" else 6.0
    return timedelta(seconds=int(cfg.bar_seconds * bars * factor))


def load_live_frames(
    cfg: RunConfig, secrets: Secrets, clock: Clock, *, data: DataService, strategy: Strategy
) -> dict[str, pd.DataFrame]:
    """Bars for the mock adapter of a paper run, loaded once through the data layer (D25).

    Args:
        cfg: Resolved run config.
        secrets: Unused.
        clock: The loop's clock (the window ends now).
        data: The live data service.
        strategy: The strategy (sets the history window).

    Returns:
        Symbol -> frame.
    """
    universe = build_universe(cfg, secrets, clock)
    now = clock.now()
    span = _calendar_span(cfg, live_history_window(cfg, strategy) + REHEARSAL_HISTORY_MARGIN)
    return dict(data.get_universe_bars(universe.symbols, cfg.timeframe, now - span, now, now=now))


def build_runner(
    cfg: RunConfig,
    secrets: Secrets,
    clock: Clock,
    *,
    config_key: str = "default",
    store: StateStore | None = None,
    data: DataService | None = None,
    notifier: Notifier | None = None,
) -> LiveRunner:
    """The paper loop for the config: data layer, adapter, store, notifier, strategy.

    Nothing touches the broker or the data source until the runner starts, except for
    ``adapter.kind: mock``, whose price frames are loaded here once (D25).

    Args:
        cfg: Resolved run config.
        secrets: Broker and Telegram keys.
        clock: The loop's clock (``RealClock`` for ``kestrel run``).
        config_key: Identifies the config in the halt table (the config file's stem).
        store: Replaces the state store at ``<live.state_dir>/kestrel.db``.
        data: Replaces the live data service (``purpose="live"``, D21).
        notifier: Replaces the configured notifier.

    Returns:
        The runner; :meth:`LiveRunner.run_forever` takes the lock and runs it.
    """
    from kestrel.live.runner import LiveRunner

    universe = build_universe(cfg, secrets, clock)
    strategy = build_strategy(cfg, secrets, clock)
    service = data or build_data_service(cfg, secrets, clock, purpose="live")
    frames = None
    if cfg.adapter.kind == "mock":
        frames = load_live_frames(cfg, secrets, clock, data=service, strategy=strategy)
    adapter = build_adapter(cfg, secrets, clock, frames=frames)
    sink = notifier or build_notifier(cfg, secrets, clock)
    return LiveRunner(
        cfg,
        strategy=strategy,
        adapter=adapter,
        clock=clock,
        store=store or build_store(cfg, secrets, clock, mode="create", config_key=config_key),
        notifier=sink,
        symbols=universe.symbols,
        run_id=paper_run_id(cfg),
        data=service,
        report_renderer=build_live_report_renderer(cfg, secrets, clock, notifier=sink),
    )


# --------------------------------------------------------------------------- run gate


@dataclass(frozen=True)
class GateResult:
    """Why ``kestrel run`` may start: the verdict it relies on."""

    verdict: str
    run_id: str
    generated_at: str
    overridden: bool
    reasons: list[str] = field(default_factory=list)


def _matching_reports(cfg: RunConfig) -> list[ValidationReport]:
    """Every schema-2 validation of this strategy, market and exact config, oldest first."""
    from kestrel.validation.report import ValidationReport

    root = Path(cfg.reports_dir)
    if not root.is_dir():
        return []
    fp = cfg.fingerprint()
    found: list[tuple[str, str, ValidationReport]] = []
    for path in sorted(root.rglob("validation.json")):
        try:
            rep = ValidationReport.load(path)
        except ConfigError:
            continue
        if (rep.strategy, rep.market, rep.config_fingerprint) == (
            cfg.strategy.name,
            cfg.market,
            fp,
        ):
            found.append((rep.generated_at, str(path), rep))
    return [rep for _, _, rep in sorted(found, key=lambda item: (item[0], item[1]))]


def verdict_status(cfg: RunConfig) -> dict[str, Any]:
    """The latest validation verdict for this exact config, for summaries (never raises).

    Args:
        cfg: Resolved run config.

    Returns:
        ``verdict`` (``pass``, ``caution``, ``fail`` or ``None``), ``quick``, ``run_id`` and
        ``text`` (one line).
    """
    from kestrel.validation import latest_verdict

    try:
        rep = latest_verdict(
            cfg.strategy.name, cfg.market, Path(cfg.reports_dir), cfg.fingerprint()
        )
    except KestrelError:
        rep = None
    if rep is None:
        return {"verdict": None, "quick": None, "run_id": None, "text": "no verdict"}
    mode = "quick" if rep.quick else "full"
    return {
        "verdict": rep.verdict,
        "quick": rep.quick,
        "run_id": rep.run_id,
        "text": f"{rep.verdict} ({mode} validation, {rep.run_id})",
    }


def run_gate(cfg: RunConfig, *, override: bool, config_hint: str = "<config>") -> GateResult:
    """Decide whether a real paper run may start (spec 10 and 14; decision B07).

    Refuses when no validation verdict exists for this exact config (stricter than the spec),
    when only quick verdicts exist (a full ``kestrel validate`` is required; stricter again),
    and when the latest verdict, or the latest full one, is ``fail`` unless ``override`` is set.
    An override is logged at CRITICAL.

    Args:
        cfg: Resolved run config.
        override: ``--i-understand-this-is-overfit``.
        config_hint: How the user named the config, for the hint in the message.

    Returns:
        The verdict the run relies on.

    Raises:
        ConfigError: When the run must not start (exit code 1).
    """
    from kestrel.validation import latest_verdict

    fp = cfg.fingerprint()
    hint = f"kestrel validate --config {config_hint} --strategy {cfg.strategy.name}"
    latest = latest_verdict(cfg.strategy.name, cfg.market, Path(cfg.reports_dir), fp)
    if latest is None:
        raise ConfigError(
            f"refusing to start: no validation verdict for {cfg.strategy.name} on {cfg.market} "
            f"with this exact config (fingerprint {fp[:12]}); run `{hint}` first"
        )
    full = [rep for rep in _matching_reports(cfg) if not rep.quick]
    newest_full = full[-1] if full else None
    failing = next(
        (rep for rep in (latest, newest_full) if rep is not None and rep.verdict == "fail"), None
    )
    if failing is not None and not override:
        reason = failing.reasons[0] if failing.reasons else "see the validation report"
        mode = "quick " if failing.quick else ""
        raise ConfigError(
            f"refusing to start: the {mode}validation verdict for this config is FAIL "
            f"({failing.run_id}: {reason}); pass --i-understand-this-is-overfit to start anyway"
        )
    if newest_full is None:
        raise ConfigError(
            f"refusing to start: only a quick validation ({latest.verdict}) exists for this "
            f"config; run the full suite with `{hint}` first"
        )
    if failing is not None:
        log.critical(
            "overfit_override",
            strategy=cfg.strategy.name,
            market=cfg.market,
            config_fingerprint=fp,
            validation_run_id=failing.run_id,
            reasons=failing.reasons,
        )
        return GateResult("fail", failing.run_id, failing.generated_at, True, list(failing.reasons))
    return GateResult(
        newest_full.verdict,
        newest_full.run_id,
        newest_full.generated_at,
        False,
        list(newest_full.reasons),
    )


# --------------------------------------------------------------------------- backtest, validate


@dataclass(frozen=True)
class RunOutcome:
    """What ``kestrel backtest`` and ``kestrel validate`` produced."""

    run_id: str
    strategy: str
    out_dir: Path
    report: Path
    metrics: dict[str, Any]
    params: dict[str, Any]
    banners: list[str]
    config_fingerprint: str
    data_fingerprint: str
    validation: ValidationReport | None
    narrative: bool = False

    def to_json(self) -> dict[str, Any]:
        """Plain-JSON form for ``--json``."""
        val = self.validation
        return {
            "run_id": self.run_id,
            "strategy": self.strategy,
            "out_dir": self.out_dir.as_posix(),
            "report": self.report.as_posix(),
            "metrics": self.metrics,
            "params": self.params,
            "banners": self.banners,
            "config_fingerprint": self.config_fingerprint,
            "data_fingerprint": self.data_fingerprint,
            "verdict": val.verdict if val is not None else None,
            "quick": val.quick if val is not None else None,
            "reasons": list(val.reasons) if val is not None else [],
            "trials": val.trials_text() if val is not None else None,
            "narrative": self.narrative,
        }


def _load_research_frames(
    cfg: RunConfig, secrets: Secrets, clock: Clock
) -> tuple[DataService, dict[str, pd.DataFrame]]:
    service = build_data_service(cfg, secrets, clock)
    universe = build_universe(cfg, secrets, clock)
    frames = service.get_universe_bars(
        universe.symbols, cfg.timeframe, cfg.backtest.start_ts, cfg.backtest.end_ts
    )
    return service, dict(frames)


def _diagnostics(strategy: Strategy) -> dict[str, Any] | None:
    fn = getattr(strategy, "diagnostics", None)
    if not callable(fn):
        return None
    try:
        out = fn()
    except (KestrelError, ValueError) as exc:
        log.warning("diagnostics_failed", strategy=strategy.name, error=str(exc))
        return None
    return out if isinstance(out, dict) else None


def _ai_extras(
    cfg: RunConfig, secrets: Secrets, clock: Clock, run_id: str
) -> tuple[str | None, list[tuple[str, str, str]] | None]:
    """Narrative and headlines for a run report; ``(None, None)`` when integrations are off."""
    from kestrel.integrations import available

    avail = available(cfg.integrations, secrets)
    if not avail.any:
        return None, None
    narrative: str | None = None
    headlines: list[tuple[str, str, str]] | None = None
    if avail.ai:
        from kestrel.integrations.narratives import explain_run

        store = build_store(cfg, secrets, clock, mode="create", config_key="narrative")
        try:
            narrator = build_narrator(cfg, secrets, clock, store=store)
            narrative = explain_run(narrator, Path(cfg.reports_dir), run_id)
        finally:
            store.close()
    if avail.news:
        from kestrel.integrations.news import headlines_for_report

        universe = build_universe(cfg, secrets, clock)
        items = headlines_for_report(
            build_news_source(cfg, secrets, clock),
            universe.symbols,
            cfg.integrations.news.max_headlines,
        )
        headlines = [(h.title, h.source, h.url) for h in items] or None
    return narrative, headlines


def _write_report(
    cfg: RunConfig,
    secrets: Secrets,
    clock: Clock,
    result: BacktestResult,
    strategy: Strategy,
    service: DataService,
    validation: ValidationReport | None,
) -> tuple[Path, bool]:
    """Write the run folder (result, validation, manifest, run.json, metrics, report)."""
    from kestrel.ledger import provenance
    from kestrel.reporting.html import write_run_report

    out = Path(cfg.reports_dir) / result.run_id
    kwargs: dict[str, Any] = {
        "validation": validation,
        "manifest": service.data_manifest(),
        "provenance": provenance(cfg.fingerprint(), service.fingerprint()),
        "display_tz": cfg.display_tz,
        "diagnostics": _diagnostics(strategy),
    }
    path = write_run_report(result, out, **kwargs)
    narrative, headlines = _ai_extras(cfg, secrets, clock, result.run_id)
    if narrative or headlines:
        path = write_run_report(result, out, narrative=narrative, headlines=headlines, **kwargs)
    return path, bool(narrative)


def _outcome(
    cfg: RunConfig,
    result: BacktestResult,
    report: Path,
    data_fp: str,
    validation: ValidationReport | None,
    narrative: bool,
) -> RunOutcome:
    return RunOutcome(
        run_id=result.run_id,
        strategy=result.strategy,
        out_dir=report.parent,
        report=report,
        metrics=dict(result.metrics),
        params=dict(result.params),
        banners=[str(b) for b in getattr(result, "banners", [])],
        config_fingerprint=cfg.fingerprint(),
        data_fingerprint=data_fp,
        validation=validation,
        narrative=narrative,
    )


def backtest(
    cfg: RunConfig, secrets: Secrets, clock: Clock, *, validate: bool = True
) -> RunOutcome:
    """One backtest: report folder, trial ledger row and, by default, quick validation (B06).

    Args:
        cfg: Resolved run config.
        secrets: Data keys (and AI keys when the narrative is on).
        clock: Ledger and validation timestamps.
        validate: Attach a validation: the newest full one for this exact config when it
            exists, else a quick validation of this result (``--no-validate`` turns it off).

    Returns:
        The outcome.
    """
    from kestrel.backtest.runner import run_backtest
    from kestrel.validation import run_validation

    service, frames = _load_research_frames(cfg, secrets, clock)
    strategy = build_strategy(cfg, secrets, clock)
    result = run_backtest(cfg, strategy=strategy, frames=frames)
    data_fp = service.fingerprint()
    ledger = build_ledger(cfg, secrets, clock)
    ledger.record_run(
        "backtest",
        result.strategy,
        result.params,
        cfg.fingerprint(),
        {**result.metrics, "periods_per_year": cfg.annualisation},
        data_fingerprint=data_fp,
    )
    rep = None
    if validate:
        # A full verdict for this exact config is never replaced by a quick one (the run folder
        # is the same): the report shows it and the run gate keeps finding it.
        full = [r for r in _matching_reports(cfg) if not r.quick]
        if full:
            rep = full[-1]
            log.info("validation_reused", run_id=rep.run_id, verdict=rep.verdict)
        else:
            rep = run_validation(
                cfg,
                frames,
                result=result,
                quick=True,
                ledger=ledger,
                root=Path.cwd(),
                clock=clock,
                data_fingerprint=data_fp,
            )
    report, narrative = _write_report(cfg, secrets, clock, result, strategy, service, rep)
    return _outcome(cfg, result, report, data_fp, rep, narrative)


def validate(
    cfg: RunConfig,
    secrets: Secrets,
    clock: Clock,
    *,
    quick: bool = False,
    n_trials: int | None = None,
) -> RunOutcome:
    """The validation suite on the config's backtest; writes ``validation.json`` and the report.

    Args:
        cfg: Resolved run config.
        secrets: Data keys.
        clock: Ledger and ``generated_at`` timestamps.
        quick: Quick mode (``--quick``). The config's ``validation.quick`` is never edited, so
            quick and full verdicts share the config fingerprint.
        n_trials: ``--n-trials``; otherwise ``validation.n_trials``, the trial ledger, or 1.

    Returns:
        The outcome, with the validation report.
    """
    from kestrel.backtest.runner import run_backtest
    from kestrel.validation import run_validation

    service, frames = _load_research_frames(cfg, secrets, clock)
    strategy = build_strategy(cfg, secrets, clock)
    result = run_backtest(cfg, strategy=strategy, frames=frames)
    data_fp = service.fingerprint()
    rep = run_validation(
        cfg,
        frames,
        result=result,
        n_trials=n_trials,
        ledger=build_ledger(cfg, secrets, clock),
        quick=True if quick else None,
        root=Path.cwd(),
        clock=clock,
        data_fingerprint=data_fp,
    )
    report, narrative = _write_report(cfg, secrets, clock, result, strategy, service, rep)
    return _outcome(cfg, result, report, data_fp, rep, narrative)


def load_and_render_run(
    reports_dir: Path | str, run_id: str, *, display_tz: str | None = None
) -> Path:
    """Re-render a run's ``report.html`` from its folder with no re-run (D09, 03c's loader).

    Args:
        reports_dir: The reports folder.
        run_id: The run id (its folder name).
        display_tz: Zone for the report; the run config's by default.

    Returns:
        The path written.

    Raises:
        ConfigError: No such run folder, or no saved result in it.
    """
    from kestrel.reporting.html import load_and_render

    if not run_id or Path(run_id).name != run_id:
        raise ConfigError(f"--run-id {run_id!r} must be a run folder name, not a path")
    folder = Path(reports_dir) / run_id
    if not folder.is_dir():
        raise ConfigError(
            f"no run folder {folder.as_posix()}; run ids are the folder names under "
            f"{Path(reports_dir).as_posix()}/"
        )
    return load_and_render(folder, display_tz=display_tz)


# --------------------------------------------------------------------------- sweep


def parse_sweep_axes(specs: Sequence[str]) -> dict[str, list[int | float]]:
    """Parse ``--param name=lo:hi:step`` (inclusive), ``name=a,b,c`` or ``name=value``.

    Args:
        specs: The ``--param`` values.

    Returns:
        Parameter name -> values, integers when every value is whole.

    Raises:
        ConfigError: A malformed spec, a non-positive step, a repeated name, or a grid over
            :data:`SWEEP_MAX_POINTS` points.
    """
    axes: dict[str, list[int | float]] = {}
    size = 1
    for spec in specs:
        m = _AXIS.match(spec.strip())
        if m is None:
            raise ConfigError(f"--param {spec!r}: expected name=lo:hi:step, name=a,b,c or name=v")
        name, body = m.group(1), m.group(2)
        if name in axes:
            raise ConfigError(f"--param {name} given twice")
        try:
            if ":" in body:
                parts = [float(x) for x in body.split(":")]
                if len(parts) != 3:
                    raise ValueError("three numbers")
                lo, hi, step = parts
                if step <= 0 or hi < lo:
                    raise ConfigError(f"--param {spec!r}: need lo <= hi and a positive step")
                values: list[float] = []
                n = 0
                while lo + n * step <= hi + 1e-9 * max(1.0, abs(hi)):
                    values.append(round(lo + n * step, 12))
                    n += 1
            else:
                values = [float(x) for x in body.split(",") if x.strip()]
        except ValueError as exc:
            raise ConfigError(f"--param {spec!r}: not numbers ({exc})") from exc
        if not values:
            raise ConfigError(f"--param {spec!r}: no values")
        whole = all(float(v).is_integer() for v in values)
        axes[name] = [int(v) for v in values] if whole else list(values)
        size *= len(values)
        if size > SWEEP_MAX_POINTS:
            raise ConfigError(f"the grid has more than {SWEEP_MAX_POINTS} points; narrow it")
    if not axes:
        raise ConfigError("give at least one --param name=lo:hi:step")
    return axes


def _with_params(cfg: RunConfig, params: Mapping[str, Any]) -> RunConfig:
    """A copy of ``cfg`` whose strategy runs with ``params`` (kept consistent with the blocks)."""
    from kestrel.config import StrategyConfig

    out = cfg.model_copy(deep=True)
    blocks = {k: dict(v) for k, v in cfg.strategy.params_by_name.items()}
    if cfg.strategy.name in blocks:
        blocks[cfg.strategy.name] = dict(params)
    out.strategy = StrategyConfig(
        name=cfg.strategy.name, params=dict(params), params_by_name=blocks
    )
    return out


def _sweep_point(
    task: tuple[dict[str, Any], dict[str, Any], dict[str, pd.DataFrame], dict[str, MarketMeta]],
) -> dict[str, Any]:
    """Run one grid point (in a worker process or inline). Never raises a kestrel error."""
    from kestrel.backtest.runner import run_backtest
    from kestrel.config import parse_run_config

    raw, point, frames, meta = task
    try:
        cfg = parse_run_config(raw, source="sweep")
        res = run_backtest(cfg, frames=frames, meta=meta)
    except (KestrelError, ValueError) as exc:
        return {"point": point, "error": str(exc).splitlines()[0][:300]}
    m = res.metrics
    return {
        "point": point,
        "params": dict(res.params),
        "fingerprint": cfg.fingerprint(),
        "sharpe": m.get("sharpe"),
        "total_return": m.get("total_return"),
        "max_drawdown": m.get("max_drawdown"),
        "n_trades": m.get("n_trades"),
        "n_round_trips": m.get("n_round_trips"),
        "metrics": {k: v for k, v in m.items() if isinstance(v, int | float | str | None)},
    }


def _quiet_worker() -> None:
    """Sweep workers log warnings only, to stderr (no file handles shared across processes)."""
    from kestrel.logsetup import configure_logging

    configure_logging(None, level="WARNING", console=True)


@dataclass(frozen=True)
class SweepOutcome:
    """What ``kestrel sweep`` produced."""

    strategy: str
    axes: dict[str, list[int | float]]
    rows: list[dict[str, Any]]
    out_dir: Path
    csv_path: Path
    heatmap_path: Path | None
    n_points: int
    n_errors: int
    jobs: int

    def to_json(self) -> dict[str, Any]:
        """Plain-JSON form for ``--json``."""
        return {
            "strategy": self.strategy,
            "axes": self.axes,
            "n_points": self.n_points,
            "n_errors": self.n_errors,
            "n_trials": self.n_points,
            "jobs": self.jobs,
            "csv": self.csv_path.as_posix(),
            "heatmap": self.heatmap_path.as_posix() if self.heatmap_path else None,
            "rows": self.rows,
        }


def _heat_colour(value: float | None, scale: float) -> str:
    if value is None or scale <= 0:
        return "#eeeeee"
    x = max(-1.0, min(1.0, value / scale))
    base = (22, 163, 74) if x >= 0 else (220, 38, 38)
    a = abs(x)
    r, g, b = (round(255 + (c - 255) * a) for c in base)
    return f"#{r:02x}{g:02x}{b:02x}"


def _heatmap_html(
    strategy: str, axes: Mapping[str, list[int | float]], rows: Sequence[Mapping[str, Any]]
) -> str:
    """A self-contained HTML table of Sharpe over the first two axes (others at their first)."""
    names = list(axes)
    xs = axes[names[0]]
    ys = axes[names[1]] if len(names) > 1 else [None]
    fixed = {n: axes[n][0] for n in names[2:]}
    lookup: dict[tuple[Any, Any], float | None] = {}
    for row in rows:
        point = row.get("point", {})
        if any(point.get(n) != v for n, v in fixed.items()):
            continue
        key = (point.get(names[0]), point.get(names[1]) if len(names) > 1 else None)
        value = row.get("sharpe")
        lookup[key] = float(value) if isinstance(value, int | float) else None
    finite = [abs(v) for v in lookup.values() if v is not None]
    scale = max(finite) if finite else 0.0
    head = "".join(f"<th>{html.escape(str(x))}</th>" for x in xs)
    body = []
    for y in ys:
        cells = []
        for x in xs:
            v = lookup.get((x, y))
            text = "n/a" if v is None else f"{v:.2f}"
            cells.append(f'<td style="background:{_heat_colour(v, scale)}">{text}</td>')
        label = html.escape(str(y)) if y is not None else ""
        body.append(f"<tr><th>{label}</th>{''.join(cells)}</tr>")
    note = f"<p>Other parameters fixed at {html.escape(json.dumps(fixed))}.</p>" if fixed else ""
    y_name = html.escape(names[1]) if len(names) > 1 else ""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>kestrel sweep: {html.escape(strategy)}</title>"
        "<style>body{font-family:system-ui,sans-serif;margin:1rem}table{border-collapse:"
        "collapse}td,th{border:1px solid #ccc;padding:.3rem .5rem;text-align:right}</style>"
        f"</head><body><h1>Sweep: {html.escape(strategy)}</h1>"
        f"<p>Annualised Sharpe by {html.escape(names[0])} (columns)"
        f"{' and ' + y_name + ' (rows)' if y_name else ''}. Numbers only; not advice.</p>"
        f"{note}<table><tr><th>{y_name}</th>{head}</tr>{''.join(body)}</table></body></html>\n"
    )


def sweep(
    cfg: RunConfig,
    secrets: Secrets,
    clock: Clock,
    *,
    axes: Mapping[str, list[int | float]],
    jobs: int = 0,
) -> SweepOutcome:
    """Grid backtests over a process pool; every point recorded in the trial ledger (I1).

    Args:
        cfg: Resolved run config (the grid replaces some of its strategy parameters).
        secrets: Data keys.
        clock: Ledger timestamps.
        axes: From :func:`parse_sweep_axes`.
        jobs: Worker processes; 0 picks ``min(cpu count, points, 4)``; 1 runs inline.

    Returns:
        The outcome. ``n_points`` is the trial count to pass to ``validate --n-trials``.
    """
    import itertools

    from kestrel.backtest.meta import load_market_meta
    from kestrel.backtest.runner import market_meta_path

    service, frames = _load_research_frames(cfg, secrets, clock)
    data_fp = service.fingerprint()
    meta = load_market_meta(market_meta_path(cfg), symbols=sorted(frames), market=cfg.market)
    names = list(axes)
    points = [dict(zip(names, combo, strict=True)) for combo in itertools.product(*axes.values())]
    tasks = [
        (_with_params(cfg, {**cfg.strategy.params, **p}).model_dump(mode="json"), p, frames, meta)
        for p in points
    ]
    workers = jobs if jobs > 0 else min(os.cpu_count() or 1, len(tasks), 4)
    workers = max(1, min(workers, len(tasks)))
    if workers == 1:
        rows = [_sweep_point(t) for t in tasks]
    else:
        with ProcessPoolExecutor(max_workers=workers, initializer=_quiet_worker) as pool:
            rows = list(pool.map(_sweep_point, tasks))
    ledger = build_ledger(cfg, secrets, clock)
    for row in rows:
        if "error" in row:
            continue
        ledger.record_run(
            "sweep",
            cfg.strategy.name,
            row["params"],
            row["fingerprint"],
            {**row["metrics"], "periods_per_year": cfg.annualisation},
            data_fingerprint=data_fp,
        )
    grid_key = hashlib.sha256(
        json.dumps({"fp": cfg.fingerprint(), "axes": axes}, sort_keys=True).encode()
    ).hexdigest()[:8]
    out = Path(cfg.reports_dir) / "sweeps" / f"{cfg.strategy.name}-{cfg.market}-{grid_key}"
    out.mkdir(parents=True, exist_ok=True)
    flat = [
        {
            **row["point"],
            "sharpe": row.get("sharpe"),
            "total_return": row.get("total_return"),
            "max_drawdown": row.get("max_drawdown"),
            "n_trades": row.get("n_trades"),
            "n_round_trips": row.get("n_round_trips"),
            "error": row.get("error", ""),
        }
        for row in rows
    ]
    csv_path = out / "sweep.csv"
    columns = [*names, "sharpe", "total_return", "max_drawdown", "n_trades", "n_round_trips"]
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=[*columns, "error"], lineterminator="\n")
        writer.writeheader()
        writer.writerows(flat)
    heatmap = out / "heatmap.html"
    heatmap.write_text(_heatmap_html(cfg.strategy.name, axes, rows), encoding="utf-8", newline="\n")
    n_errors = sum(1 for row in rows if "error" in row)
    return SweepOutcome(
        strategy=cfg.strategy.name,
        axes=dict(axes),
        rows=flat,
        out_dir=out,
        csv_path=csv_path,
        heatmap_path=heatmap,
        n_points=len(points),
        n_errors=n_errors,
        jobs=workers,
    )


# --------------------------------------------------------------------------- rehearsal (I5)


def _rehearsal_config(cfg: RunConfig, workdir: Path) -> RunConfig:
    """Keep a rehearsal's model files out of the project (``xs_rank``'s ``model_dir``)."""
    from kestrel.strategies import STRATEGIES

    cls = STRATEGIES[cfg.strategy.name]
    if "model_dir" not in cls.Params.model_fields:
        return cfg
    return _with_params(cfg, {**cfg.strategy.params, "model_dir": (workdir / "models").as_posix()})


def rehearsal_frames(
    cfg: RunConfig,
    secrets: Secrets,
    clock: Clock,
    *,
    start: datetime,
    duration: timedelta,
    workdir: Path,
) -> dict[str, pd.DataFrame]:
    """Synthetic bars for the config's universe and timeframe, offline, in a temporary cache.

    Args:
        cfg: Resolved run config.
        secrets: Unused.
        clock: Unused (bars still forming at the wall-clock time are never generated).
        start: Rehearsal start (UTC).
        duration: Rehearsal length.
        workdir: Folder for the temporary cache.

    Returns:
        Symbol -> frame with enough history before ``start`` for the strategy's warm-up.
    """
    from kestrel.config import DataConfig
    from kestrel.data.service import DataService

    universe = build_universe(cfg, secrets, clock)
    strategy = build_strategy(cfg, secrets, clock)
    history = live_history_window(cfg, strategy) + REHEARSAL_HISTORY_MARGIN
    data_cfg = DataConfig(
        source="synthetic",
        cache_dir=workdir / "synthetic-cache",
        manifest_path=workdir / "synthetic-manifest.json",
        allow_gaps=cfg.data.allow_gaps,
    )
    service = DataService.from_config(data_cfg, cfg.market, root=workdir, purpose="live")
    bar = timedelta(seconds=cfg.bar_seconds)
    return dict(
        service.get_universe_bars(
            universe.symbols,
            cfg.timeframe,
            start - _calendar_span(cfg, history),
            start + duration + bar,
            purpose="live",
        )
    )


def default_rehearsal_start(cfg: RunConfig, clock: Clock, duration: timedelta) -> datetime:
    """Start a rehearsal so it ends on the config's ``backtest.end`` (or today, if earlier).

    Args:
        cfg: Resolved run config.
        clock: The wall clock.
        duration: Rehearsal length.

    Returns:
        A UTC midnight.
    """
    today = clock.now().astimezone(UTC).date()
    end = min(cfg.backtest.end, today - timedelta(days=1))
    first = end - timedelta(days=max(duration.days, 1))
    return utc_midnight(first)


def rehearse(
    cfg: RunConfig,
    secrets: Secrets,
    clock: Clock,
    *,
    duration: timedelta,
    start: datetime | None = None,
    scenario: Path | None = None,
    keep: Path | None = None,
) -> dict[str, Any]:
    """Replay the paper loop on ``SimClock`` + ``MockAdapter`` over synthetic bars (I5).

    Offline and safe: the configured adapter, notifier and data source are ignored, no broker is
    ever built, the state store, cache and model files live in a temporary folder (or ``keep``),
    and no verdict is required (the verdict gate guards real paper runs only). The summary
    carries the strategy's current verdict status.

    Args:
        cfg: Resolved run config.
        secrets: Unused (a rehearsal needs no keys).
        clock: The wall clock (only to place the default start in the past).
        duration: Simulated length.
        start: Simulated start (UTC midnight of a date); by default the rehearsal ends on
            ``backtest.end``.
        scenario: Mock scenario YAML (rejections, partial fills, latency); else
            ``adapter.mock_scenario``.
        keep: Keep the rehearsal's state store and reports in this folder.

    Returns:
        :meth:`LiveRunner.rehearse`'s summary plus ``verdict``, ``verdict_text``, ``config``
        and ``summary_line``.
    """
    from kestrel.live.runner import LiveRunner, summary_line

    begin = start if start is not None else default_rehearsal_start(cfg, clock, duration)
    status = verdict_status(cfg)
    with tempfile.TemporaryDirectory(prefix="kestrel-rehearse-", ignore_cleanup_errors=True) as tmp:
        work = Path(keep) if keep is not None else Path(tmp)
        work.mkdir(parents=True, exist_ok=True)
        rcfg = _rehearsal_config(cfg, work.resolve())
        frames = rehearsal_frames(
            rcfg, secrets, clock, start=begin, duration=duration, workdir=Path(tmp)
        )
        summary = LiveRunner.rehearse(
            rcfg,
            start=begin,
            duration=duration,
            frames=frames,
            scenario=scenario,
            workdir=keep,
        )
    summary["verdict"] = status["verdict"]
    summary["verdict_text"] = status["text"]
    summary["config_fingerprint"] = cfg.fingerprint()
    summary["summary_line"] = summary_line(summary)
    summary["state_dir"] = (Path(keep) / "state").as_posix() if keep is not None else None
    return summary


# --------------------------------------------------------------------------- data commands


DEFAULT_FETCH_START = date(2022, 1, 1)
"""``kestrel data fetch --from`` without a config (the spec's example)."""


def fetch_config(
    path: Path | str | None,
    *,
    market: str | None = None,
    universe: str | None = None,
    timeframe: str | None = None,
    source: str | None = None,
    start: date | None = None,
    end: date | None = None,
) -> RunConfig:
    """The config ``kestrel data fetch`` works from: the file, or the defaults, plus flags.

    Without a config: market ``crypto``, universe ``crypto_top20``, timeframe ``1d``, source
    ``ccxt``, from 2022-01-01. The end date defaults to the config's ``backtest.end``; without a
    config the fetch runs to now (see :func:`data_fetch`).

    Args:
        path: ``--config``, if given.
        market: ``--market``.
        universe: ``--universe``.
        timeframe: ``--timeframe``.
        source: ``--source``.
        start: ``--from``.
        end: ``--to``.

    Returns:
        A validated config whose ``market``, ``universe``, ``timeframe``, ``data.source`` and
        backtest window describe the fetch.

    Raises:
        ConfigError: An invalid value (the message names the field).
    """
    from kestrel.config import load_run_config, parse_run_config

    if path is not None:
        raw = load_run_config(path).model_dump(mode="python")
    else:
        raw = {
            "market": "crypto",
            "timeframe": "1d",
            "universe": "crypto_top20",
            "strategy": {"name": "sma_cross"},
            "backtest": {"start": DEFAULT_FETCH_START, "end": date(2099, 12, 31)},
        }
    if market is not None:
        raw["market"] = market
    if universe is not None:
        raw["universe"] = universe
    if timeframe is not None:
        raw["timeframe"] = timeframe
    if source is not None:
        raw.setdefault("data", {})["source"] = source
    if start is not None:
        raw["backtest"]["start"] = start
    if end is not None:
        raw["backtest"]["end"] = end
    return parse_run_config(raw, source=str(path) if path is not None else "data fetch flags")


def data_fetch(
    cfg: RunConfig, secrets: Secrets, clock: Clock, *, to_now: bool = False
) -> dict[str, Any]:
    """Fill the cache for the config's universe, timeframe and backtest window.

    Args:
        cfg: From :func:`fetch_config`.
        secrets: Data keys.
        clock: Ends the window at the current time when ``to_now`` is set.
        to_now: Fetch up to now instead of ``backtest.end`` (no ``--to`` and no config).

    Returns:
        ``series`` (symbol, bars, first, last) and ``fetches`` (source calls made; a repeat of
        the same request makes none).
    """
    service = build_data_service(cfg, secrets, clock)
    universe = build_universe(cfg, secrets, clock)
    if universe.market != cfg.market:
        raise ConfigError(
            f"universe {universe.name} is a {universe.market} universe, not {cfg.market}"
        )
    end = clock.now() if to_now else cfg.backtest.end_ts
    frames = service.get_universe_bars(universe.symbols, cfg.timeframe, cfg.backtest.start_ts, end)
    rows = [
        {
            "symbol": sym,
            "bars": len(frame),
            "first": frame.index[0].isoformat(),
            "last": frame.index[-1].isoformat(),
        }
        for sym, frame in frames.items()
    ]
    return {
        "market": cfg.market,
        "universe": universe.name,
        "timeframe": cfg.timeframe,
        "source": cfg.data.source,
        "cache_dir": Path(cfg.data.cache_dir).as_posix(),
        "series": rows,
        "fetches": service.fetch_calls,
    }


def data_check(
    cfg: RunConfig,
    secrets: Secrets,
    clock: Clock,
    *,
    against: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> dict[str, Any]:
    """Check the configured cache (D10) and, with ``against``, cross-check closes (I10).

    Args:
        cfg: Resolved run config: its ``data`` section names the cache that is checked.
        secrets: Data keys (only for ``against``).
        clock: Unused.
        against: A second public source (``kraken``, ``synthetic``, ...).
        start: Cross-check window start (default ``backtest.start``).
        end: Cross-check window end (default ``backtest.end``).

    Returns:
        ``rows`` (one per cached series: status ``ok``, ``gaps``, ``invalid``,
        ``hash_mismatch`` or ``unreadable``), ``cross_check`` (one per universe symbol, or
        empty), ``problems``.
    """
    service = build_data_service(cfg, secrets, clock, cache_only=True)
    try:
        rows = service.check()
    except (OSError, ValueError) as exc:
        # A cached file that no longer parses (truncated, overwritten) stops DataService.check
        # for every series; check them one by one instead so the others are still reported.
        log.warning("cache_check_fallback", error=str(exc)[:300])
        rows = _check_one_by_one(service)
    problems = [
        f"{r['market']}/{r['symbol']}/{r['timeframe']}: {r['status']} {r['detail']}".strip()
        for r in rows
        if r["status"] in ("invalid", "hash_mismatch", "unreadable")
    ]
    cross: list[dict[str, Any]] = []
    if against:
        live = build_data_service(cfg, secrets, clock)
        other = build_bar_source(cfg, secrets, clock, against)
        universe = build_universe(cfg, secrets, clock)
        s = start or cfg.backtest.start_ts
        e = end or cfg.backtest.end_ts
        for symbol in universe.symbols:
            res = live.cross_check(symbol, cfg.timeframe, s, e, other)
            cross.append(res.to_dict())
            if res.divergent:
                problems.append(
                    f"{symbol}: {res.divergent}/{res.compared} closes differ from {res.other} "
                    f"by more than {res.tolerance:.2%} (worst {res.worst_diff:.2%} at "
                    f"{res.worst_ts})"
                )
    return {
        "cache_dir": Path(cfg.data.cache_dir).as_posix(),
        "manifest": Path(cfg.data.manifest_path).as_posix(),
        "rows": rows,
        "cross_check": cross,
        "problems": problems,
    }


def _check_one_by_one(service: DataService) -> list[dict[str, object]]:
    """Per-series cache check that survives unreadable files (status ``unreadable``)."""
    rows: list[dict[str, object]] = []
    cache = service.cache
    for market, symbol, timeframe in cache.series():
        row: dict[str, object] = {
            "market": market,
            "symbol": symbol,
            "timeframe": timeframe,
            "rows": 0,
            "first": None,
            "last": None,
            "status": "ok",
            "detail": "",
        }
        try:
            frame = cache.read(market, symbol, timeframe)
        except (OSError, ValueError, KestrelError) as exc:
            row.update(status="unreadable", detail=str(exc).splitlines()[0][:200])
            rows.append(row)
            continue
        row.update(
            rows=len(frame),
            first=frame.index[0].isoformat() if len(frame) else None,
            last=frame.index[-1].isoformat() if len(frame) else None,
        )
        if not cache.verify(market, symbol, timeframe):
            row.update(
                status="hash_mismatch", detail="file bytes differ from the manifest's sha256"
            )
        rows.append(row)
    return rows


# --------------------------------------------------------------------------- listings


def features_rows() -> list[dict[str, Any]]:
    """The feature registry, one row per family (``kestrel features list``).

    Returns:
        :func:`kestrel.features.feature_table` rows.
    """
    from kestrel.features import feature_table

    return feature_table()


def strategies_rows() -> list[dict[str, Any]]:
    """Registered strategies with description and whether their extra is installed.

    Returns:
        One row per strategy: ``name``, ``description``, ``available``, ``extra``.
    """
    from kestrel.strategies import STRATEGIES

    rows = []
    for name, cls in sorted(STRATEGIES.items()):
        check = getattr(cls, "available", None)
        rows.append(
            {
                "name": name,
                "description": cls.description,
                "available": bool(check()) if callable(check) else True,
                "extra": getattr(cls, "extra", None),
            }
        )
    return rows


def strategy_schema(name: str) -> tuple[dict[str, Any], list[str]]:
    """A strategy's parameter JSON schema and its schema problems (``strategies schema``).

    Args:
        name: Registered strategy name.

    Returns:
        ``(schema, problems)``; problems are documentation gaps, printed as warnings.

    Raises:
        ConfigError: Unknown strategy.
    """
    from kestrel.strategies import STRATEGIES

    _check_strategy(name)
    cls = STRATEGIES[name]
    problems_fn = getattr(cls, "schema_problems", None)
    problems = list(problems_fn()) if callable(problems_fn) else []
    return cls.schema(), [str(p) for p in problems]


def trials_view(
    ledger: SqliteRunLedger, *, strategy: str | None = None, limit: int = 20
) -> dict[str, Any]:
    """Trial counts per strategy and the latest runs (``kestrel trials``, I1).

    Args:
        ledger: The trial ledger.
        strategy: Only this strategy's runs.
        limit: Most recent runs to list.

    Returns:
        ``ledger`` (path), ``trials`` (strategy -> distinct parameter sets) and ``runs``.
    """
    counts = ledger.strategies()
    if strategy is not None:
        counts = {strategy: counts.get(strategy, 0)}
    return {
        "ledger": Path(ledger.path).as_posix(),
        "trials": counts,
        "runs": ledger.list_runs(strategy, limit=limit),
    }


def trials_reset(ledger: SqliteRunLedger, strategy: str) -> int:
    """Delete a strategy's recorded trials; logged, because the deflated Sharpe gets less strict.

    Args:
        ledger: The trial ledger.
        strategy: Strategy name.

    Returns:
        Rows deleted.
    """
    deleted = ledger.reset(strategy)
    log.warning("trials_reset", strategy=strategy, deleted=deleted, ledger=str(ledger.path))
    return deleted


# --------------------------------------------------------------------------- AI commands


def explain(cfg: RunConfig, secrets: Secrets, clock: Clock, *, run_id: str) -> dict[str, Any]:
    """A plain-language walkthrough of a run and its verdict (AI), or the plain summary.

    Args:
        cfg: Resolved run config (integrations, reports folder, state folder).
        secrets: Provider key.
        clock: Budget month.
        run_id: The run.

    Returns:
        ``run_id``, ``source`` (``ai`` or ``plain``) and ``text``.
    """
    from kestrel.integrations.narratives import explain_run, plain_summary, run_dir, run_payload

    folder = run_dir(Path(cfg.reports_dir), run_id)
    store = build_store(cfg, secrets, clock, mode="create", config_key="explain")
    try:
        text = explain_run(
            build_narrator(cfg, secrets, clock, store=store), cfg.reports_dir, run_id
        )
    finally:
        store.close()
    if text:
        return {"run_id": run_id, "source": "ai", "text": text}
    return {"run_id": run_id, "source": "plain", "text": plain_summary(run_payload(folder))}


def describe(cfg: RunConfig, secrets: Secrets, clock: Clock, *, name: str) -> dict[str, Any]:
    """A draft ``docs/strategies.md`` page for a strategy (AI), or its parameter schema.

    Args:
        cfg: Resolved run config (integrations, state folder).
        secrets: Provider key.
        clock: Budget month.
        name: Strategy name.

    Returns:
        ``name``, ``source`` (``ai`` or ``schema``) and ``text``.
    """
    from kestrel.integrations.narratives import describe_strategy

    schema, _ = strategy_schema(name)
    store = build_store(cfg, secrets, clock, mode="create", config_key="describe")
    try:
        text = describe_strategy(build_narrator(cfg, secrets, clock, store=store), name)
    finally:
        store.close()
    if text:
        return {"name": name, "source": "ai", "text": text}
    return {"name": name, "source": "schema", "text": json.dumps(schema, indent=2)}


# --------------------------------------------------------------------------- state commands


def halt(state_dir: Path | str, clock: Clock, *, reason: str, config_key: str) -> dict[str, Any]:
    """Set the halt flag; the running loop flattens on its next check (03b).

    Args:
        state_dir: The loop's state folder.
        clock: When the halt is set.
        reason: Why; typed back to resume.
        config_key: The config naming the halt.

    Returns:
        ``set`` (False when a halt was already active) and the active ``halt``.

    Raises:
        ConfigError: No state database (D06: nothing is created).
    """
    from kestrel.live.kill_switch import request_halt

    if not reason.strip():
        raise ConfigError("--reason must not be empty")
    store = store_at(state_dir, mode="existing", config_key=config_key)
    try:
        done = request_halt(store, reason, clock.now())
        return {"set": done, "halt": store.get_halt()}
    finally:
        store.close()


def resume(state_dir: Path | str, *, reason: str, config_key: str) -> dict[str, Any]:
    """Clear the halt flag when ``reason`` matches the active halt's reason (spec 11).

    Args:
        state_dir: The loop's state folder.
        reason: The halt reason, typed back (case and spacing ignored).
        config_key: The config asking.

    Returns:
        ``was_halted``, ``resumed`` and the ``halt`` row after the call.

    Raises:
        ConfigError: No state database (D06), or the reason does not match.
    """
    from kestrel.live.kill_switch import resume_halt

    store = store_at(state_dir, mode="existing", config_key=config_key)
    try:
        before = store.get_halt()
        if not before.get("halted"):
            return {"was_halted": False, "resumed": False, "halt": before}
        if not resume_halt(store, reason):
            raise ConfigError(
                "resume refused: --reason does not match the active halt's reason; type it "
                "back as `kestrel state show` prints it (case and spacing do not matter)"
            )
        return {"was_halted": True, "resumed": True, "halt": store.get_halt()}
    finally:
        store.close()


def state_show(state_dir: Path | str, *, trades: int = 10) -> dict[str, Any]:
    """Positions, cash, last cycle, halt status and recent trades, read-only (D06).

    Args:
        state_dir: The loop's state folder.
        trades: Recent trades to include.

    Returns:
        ``status``, ``equity``, ``positions``, ``signals``, ``recent_trades``, ``db``.

    Raises:
        ConfigError: No state database (nothing is created).
    """
    store = store_at(state_dir, mode="readonly")
    try:
        return {
            "db": store.path.as_posix(),
            "schema_version": store.schema_version,
            "status": store.status(),
            "equity": store.equity_summary(),
            "positions": store.positions(),
            "signals": store.last_signals(),
            "recent_trades": store.recent_trades(trades),
        }
    finally:
        store.close()


def state_export(state_dir: Path | str, dest: Path, *, overwrite: bool = False) -> Path:
    """A consistent single-file backup of the state database (I8), read-only on the source.

    Args:
        state_dir: The loop's state folder.
        dest: Target file.
        overwrite: Replace an existing target.

    Returns:
        The path written.

    Raises:
        ConfigError: No state database, or ``dest`` exists without ``overwrite``.
    """
    if Path(dest).exists() and not overwrite:
        raise ConfigError(f"{Path(dest).as_posix()} exists; pass --overwrite to replace it")
    store = store_at(state_dir, mode="readonly")
    try:
        return store.export(dest, overwrite=overwrite)
    finally:
        store.close()


# --------------------------------------------------------------------------- init and doctor


def init_project(path: Path, *, force: bool = False) -> dict[str, Any]:
    """Create a project folder from the packaged templates; idempotent; ``.env`` never replaced.

    Args:
        path: The project folder.
        force: Replace existing configs with the packaged versions (``.env`` is still kept).

    Returns:
        ``path``, ``written`` (project-relative paths) and ``kept`` (count of existing files).

    Raises:
        ConfigError: The templates are missing from the install.
    """
    from kestrel.config import install_templates, template_files

    base = path.resolve()
    for folder in ("configs/universes", "data/cache", "state", "reports", "logs"):
        (base / folder).mkdir(parents=True, exist_ok=True)
    written = install_templates(base, overwrite=force)
    total = len(template_files(env_target=".env"))
    return {
        "path": base.as_posix(),
        "written": [p.relative_to(base).as_posix() for p in written],
        "kept": total - len(written),
    }


@dataclass(frozen=True)
class Probe:
    """One paper-endpoint reachability result for ``kestrel doctor``."""

    adapter: str
    url: str
    reachable: bool
    detail: str


def paper_endpoints(cfg: RunConfig | None) -> list[tuple[str, str]]:
    """Paper and sandbox endpoints to probe: the config's adapter, or every supported one.

    Every URL comes from the hard-coded allowlist and passes ``assert_paper_endpoint``.

    Args:
        cfg: Resolved run config, or ``None`` for all adapters.

    Returns:
        ``(adapter, url)`` pairs; none for ``adapter.kind: mock``.
    """
    from kestrel.execution.safety import (
        ALPACA_PAPER_URL,
        CCXT_SANDBOX_HOSTS,
        assert_paper_endpoint,
    )

    out: list[tuple[str, str]] = []
    if cfg is None or cfg.adapter.kind == "alpaca":
        out.append(("alpaca", assert_paper_endpoint(ALPACA_PAPER_URL, provider="alpaca")))
    if cfg is None or cfg.adapter.kind == "ccxt":
        exchanges = sorted(CCXT_SANDBOX_HOSTS) if cfg is None else [cfg.adapter.exchange]
        for ex in exchanges:
            for host in sorted(CCXT_SANDBOX_HOSTS.get(ex, ())):
                url = assert_paper_endpoint(f"https://{host}", provider="ccxt", exchange=ex)
                out.append((f"ccxt:{ex}", url))
    return out


def probe_endpoints(
    endpoints: Sequence[tuple[str, str]],
    *,
    timeout: float = PROBE_TIMEOUT_S,
    client: httpx.Client | None = None,
) -> list[Probe]:
    """GET each paper endpoint once, without keys, and report whether it answered.

    Any HTTP answer counts as reachable (401 and 404 included); 451, or 403 with a location
    message, is reported as a region block. Failures are reported, never raised, and never
    retried.

    Args:
        endpoints: ``(adapter, url)`` pairs from :func:`paper_endpoints`.
        timeout: Seconds per request.
        client: An ``httpx.Client`` (checks inject a mock transport).

    Returns:
        One :class:`Probe` per endpoint.
    """
    import httpx

    from kestrel.errors import is_region_block

    own = client is None
    http = client or httpx.Client(timeout=timeout, follow_redirects=False)
    out: list[Probe] = []
    try:
        for adapter, url in endpoints:
            try:
                resp = http.get(url, timeout=timeout)
            except httpx.HTTPError as exc:
                out.append(Probe(adapter, url, False, f"unreachable: {type(exc).__name__}"))
                continue
            status = resp.status_code
            text = resp.text[:500] if status in (403, 451) else ""
            blocked = status == 451 or (
                status == 403 and is_region_block(_HttpStatusError(status, text))
            )
            detail = (
                f"HTTP {status}: blocked from this region; see docs/thailand.md"
                if blocked
                else f"reachable (HTTP {status})"
            )
            out.append(Probe(adapter, url, not blocked, detail))
    finally:
        if own:
            http.close()
    return out


class _HttpStatusError(Exception):
    """Carries an HTTP status and body text for :func:`kestrel.errors.is_region_block`."""

    def __init__(self, status: int, text: str) -> None:
        super().__init__(f"HTTP {status} {text}")
        self.status_code = status
        self.http_status = status


def _lock_health(state_dir: Path) -> dict[str, Any]:
    from kestrel.live.lock import InstanceLock, pid_alive

    path = state_db(state_dir).with_suffix(".lock")
    if not path.exists():
        return {"path": path.as_posix(), "state": "none"}
    holder = InstanceLock(path).holder() or {}
    pid = holder.get("pid")
    started = holder.get("started")
    alive = isinstance(pid, int) and pid_alive(
        pid, float(started) if isinstance(started, int | float) else None
    )
    return {
        "path": path.as_posix(),
        "state": "held" if alive else "stale (reclaimed at the next start)",
        "pid": pid,
    }


def _state_health(state_dir: Path) -> dict[str, Any]:
    db = state_db(state_dir)
    if not db.exists():
        return {"db": db.as_posix(), "state": "none (created by the first `kestrel run`)"}
    try:
        store = store_at(state_dir, mode="readonly")
    except (KestrelError, sqlite3.DatabaseError) as exc:
        return {"db": db.as_posix(), "state": f"unusable: {exc}"}
    try:
        halt_row = store.get_halt()
        return {
            "db": db.as_posix(),
            "state": "ok",
            "schema_version": store.schema_version,
            "halted": bool(halt_row.get("halted")),
            "halt_reason": halt_row.get("reason") if halt_row.get("halted") else None,
        }
    finally:
        store.close()


def _spend(cfg: RunConfig | None, state_dir: Path, clock: Clock) -> dict[str, Any]:
    from kestrel.config import LLMConfig
    from kestrel.integrations.llm import estimate_monthly_spend

    llm = cfg.integrations.llm if cfg is not None else LLMConfig()
    store = None
    if state_db(state_dir).exists():
        try:
            store = store_at(state_dir, mode="readonly")
        except (KestrelError, sqlite3.DatabaseError):
            store = None
    try:
        est = estimate_monthly_spend(llm, store, now=clock.now())
    finally:
        if store is not None:
            store.close()
    return {
        "tokens_this_month": est.tokens,
        "usd_so_far": est.usd,
        "usd_projected": est.projected_usd,
        "basis": est.basis,
        "line": est.line(),
    }


def doctor_report(
    cfg: RunConfig | None,
    secrets: Secrets,
    clock: Clock,
    *,
    offline: bool = False,
    probe_client: httpx.Client | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Environment health without printing any secret value (spec 14 and 15).

    Args:
        cfg: Resolved run config, or ``None`` for the defaults (``state/``, ``data/cache``,
            integrations off).
        secrets: Presence only.
        clock: Month for the AI spend estimate.
        offline: Skip the paper-endpoint probes (``kestrel init`` and checks).
        probe_client: Injected HTTP client for the probes.
        root: Project folder that relative paths are read from (default: the working
            directory).

    Returns:
        A JSON-ready report: versions, keys present, adapter reachability, cache, disk, ML
        extra, lock and state health, AI and news availability, AI tokens and spend.
    """
    import importlib.util

    from kestrel.config import DataConfig, IntegrationsConfig
    from kestrel.data.cache import Manifest, ParquetCache
    from kestrel.integrations import available

    base = root or Path.cwd()

    def under(p: Path) -> Path:
        return p if p.is_absolute() else base / p

    data = cfg.data if cfg is not None else DataConfig()
    state_dir = under(Path(cfg.live.state_dir) if cfg is not None else Path("state"))
    integrations = cfg.integrations if cfg is not None else IntegrationsConfig()
    cache = ParquetCache(
        under(Path(data.cache_dir)),
        Manifest(under(Path(data.manifest_path))),
        data.max_partition_mb,
    )
    usage = shutil.disk_usage(base)
    avail = available(integrations, secrets)
    endpoints = paper_endpoints(cfg)
    if offline:
        probes = [Probe(a, u, False, "not probed (offline)") for a, u in endpoints]
    else:
        probes = probe_endpoints(endpoints, client=probe_client)
    return {
        "version": __version__,
        "python": platform.python_version(),
        "python_ok": sys.version_info >= (3, 11),
        "platform": platform.platform(terse=True),
        "secrets_present": secrets.presence(),
        "telegram_chat_id_set": bool(secrets.kestrel_telegram_chat_id),
        "adapter": cfg.adapter.kind if cfg is not None else None,
        "paper_endpoints": [
            {"adapter": p.adapter, "url": p.url, "reachable": p.reachable, "detail": p.detail}
            for p in probes
        ],
        "cache_dir": Path(data.cache_dir).as_posix(),
        "cache_mb": round(cache.size_bytes() / 1e6, 2),
        "cached_series": len(cache.series()),
        "disk_free_gb": round(usage.free / 1e9, 1),
        "ml_extra": importlib.util.find_spec("lightgbm") is not None,
        "lock": _lock_health(state_dir),
        "state": _state_health(state_dir),
        "ai": {"available": avail.ai, "reason": avail.ai_reason, "model": avail.ai_model},
        "news": {"available": avail.news, "reason": avail.news_reason},
        "ai_spend": _spend(cfg, state_dir, clock),
    }


def write_doctor_report(project: Path, report: Mapping[str, Any]) -> Path:
    """Write ``reports/doctor.json`` in a project folder (``kestrel init``).

    Args:
        project: The project folder.
        report: :func:`doctor_report` output.

    Returns:
        The path written.
    """
    path = project / DOCTOR_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(report, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return path
