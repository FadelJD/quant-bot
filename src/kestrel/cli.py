"""The kestrel command line: argument parsing and printing only.

Every object is built by :mod:`kestrel.wiring`, the composition root; this module parses options,
calls one wiring function per command and prints its result.

Exit codes: 0 ok, 1 user or config error, 2 data error, 3 adapter error, 4 risk halt (130 when
interrupted with Ctrl+C). One decorator (:func:`_guarded`) maps every
:class:`~kestrel.errors.KestrelError` to its code and prints a one-line message on stderr; the
traceback only with ``kestrel --debug``.

Output: human output on stdout through ``rich`` (plain when stdout is not a terminal, no colour
with ``NO_COLOR``, ASCII tables so Windows PowerShell and cmd show it on any code page); logs on
stderr, and for commands that do work also in ``logs/kestrel-YYYY-MM-DD.jsonl``. ``--json``
prints exactly one JSON document on stdout and nothing else (D26), also on failure.
"""

from __future__ import annotations

import functools
import json
import math
import sys
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, ParamSpec, TypeVar

import typer
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from kestrel import __version__
from kestrel.errors import KestrelError

P = ParamSpec("P")
R = TypeVar("R")

app = typer.Typer(
    help=(
        "Backtest, validate and paper-trade strategies, and find out when a backtest is lying. "
        "Paper only: there is no live-money mode."
    ),
    no_args_is_help=True,
    rich_markup_mode=None,
    pretty_exceptions_enable=False,
    add_completion=True,
    context_settings={"max_content_width": 120},
)
data_app = typer.Typer(help="Fill and check the bar cache.", no_args_is_help=True)
features_app = typer.Typer(help="List the feature registry.", no_args_is_help=True)
strategies_app = typer.Typer(
    help="List strategies and print parameter schemas.", no_args_is_help=True
)
config_app = typer.Typer(help="Show and check run configs.", no_args_is_help=True)
state_app = typer.Typer(help="Inspect and back up the live state store.", no_args_is_help=True)
trials_app = typer.Typer(invoke_without_command=True)
"""Help comes from the ``trials`` callback's docstring (it holds the example)."""
app.add_typer(data_app, name="data")
app.add_typer(features_app, name="features")
app.add_typer(strategies_app, name="strategies")
app.add_typer(config_app, name="config")
app.add_typer(state_app, name="state")
app.add_typer(trials_app, name="trials")

console = Console(highlight=False, emoji=False, safe_box=True)
"""Human output (stdout). Plain when not a terminal; rich honours ``NO_COLOR``."""

err = Console(stderr=True, highlight=False, emoji=False, safe_box=True)
"""Error lines (stderr)."""

_VERDICT_STYLE = {"pass": "green", "caution": "yellow", "fail": "red"}


# --------------------------------------------------------------------------- shared options

ConfigOpt = typer.Option(
    ..., "--config", help="Run config YAML, e.g. configs/backtest_crypto.yaml."
)
OptConfigOpt = typer.Option(None, "--config", help="Run config YAML (optional).")
StrategyOpt = typer.Option(
    None,
    "--strategy",
    help="Run this strategy with its own params_by_name block (or its defaults), D04.",
)
JsonOpt = typer.Option(False, "--json", help="Print exactly one JSON document on stdout.")
ShowConfigOpt = typer.Option(
    False, "--show-config", help="Print the resolved config (defaults filled) before running."
)
StateDirOpt = typer.Option(
    None, "--state-dir", help="State folder (default: the config's live.state_dir, else state)."
)


@dataclass(frozen=True)
class _Options:
    """Root options, kept on the click context (``ctx.obj``)."""

    debug: bool = False
    verbose: bool = False
    quiet: bool = False


def _opts(ctx: object) -> _Options:
    # typer hands commands its vendored click context, not an instance of typer.Context.
    obj = getattr(ctx, "obj", None)
    return obj if isinstance(obj, _Options) else _Options()


def _print_version(value: bool) -> None:
    """``--version``: eager, so it works without a command (``no_args_is_help`` would stop it)."""
    if value:
        console.print(f"kestrel {__version__}", markup=False)
        raise typer.Exit()


@app.callback()
def _root(
    ctx: typer.Context,
    version: bool = typer.Option(
        False,
        "--version",
        help="Print the version and exit.",
        is_eager=True,
        callback=_print_version,
    ),
    debug: bool = typer.Option(
        False, "--debug", help="Debug logs, and a traceback on errors (they never show secrets)."
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show INFO logs on stderr."),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Show only warnings on stderr."),
) -> None:
    ctx.obj = _Options(debug=debug, verbose=verbose, quiet=quiet)


# --------------------------------------------------------------------------- output helpers


def _clean(obj: Any) -> Any:
    """JSON-safe values: non-finite floats become null, paths and dates become strings."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Mapping):
        return {str(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple | set | frozenset):
        return [_clean(v) for v in obj]
    if isinstance(obj, Path):
        return obj.as_posix()
    if obj is None or isinstance(obj, bool | int | str):
        return obj
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    return str(obj)


def _emit_json(doc: Any) -> None:
    """Write one JSON document to stdout (ASCII only, valid JSON: no NaN)."""
    sys.stdout.write(json.dumps(_clean(doc), indent=2, ensure_ascii=True, allow_nan=False) + "\n")
    sys.stdout.flush()


def _say(text: str) -> None:
    """One plain line of human output (no markup interpretation)."""
    console.print(text, markup=False, highlight=False, soft_wrap=True)


def _table(title: str | None, columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> Table:
    t = Table(title=escape(title) if title else None, box=box.ASCII, title_justify="left")
    for c in columns:
        t.add_column(escape(c), overflow="fold")
    for row in rows:
        t.add_row(*(escape(_cell(v)) for v in row))
    return t


def _cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        if not math.isfinite(value):
            return "n/a"
        return f"{value:,.4f}" if abs(value) < 1e6 else f"{value:,.0f}"
    if isinstance(value, dict | list):
        return json.dumps(_clean(value), ensure_ascii=True)
    return str(value)


def _kv(title: str, data: Mapping[str, Any]) -> Table:
    return _table(title, ("item", "value"), [(k, v) for k, v in data.items()])


def _verdict_text(verdict: str | None, suffix: str = "") -> Text:
    label = verdict or "none"
    return Text(f"verdict: {label}{suffix}", style=_VERDICT_STYLE.get(label, ""))


def _show_config(cfg: Any, json_out: bool) -> None:
    """``--show-config``: stdout in human mode; stderr with ``--json`` (stdout holds the doc)."""
    text = f"# resolved config, fingerprint {cfg.fingerprint()}\n{cfg.to_yaml()}"
    if json_out:
        sys.stderr.write(text)
        sys.stderr.flush()
    else:
        console.print(text, markup=False, highlight=False, soft_wrap=True)


def _fail(message: str, code: int, json_out: bool, kind: str = "error") -> NoReturn:
    message = " ".join(part.strip() for part in message.splitlines() if part.strip())
    if json_out:
        _emit_json({"ok": False, "error": kind, "message": message, "exit_code": code})
    err.print(f"error: {message}", markup=False, highlight=False, soft_wrap=True)
    raise typer.Exit(code=code)


def _guarded(
    *, file_logs: bool = True, console_level: str = "INFO"
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """The one decorator every command wears: logging set-up and exit-code mapping.

    Sets up logging (stderr, plus ``logs/`` when ``file_logs``), runs the command, and maps a
    :class:`~kestrel.errors.KestrelError` to its exit code with a one-line message on stderr
    (and an error document on stdout with ``--json``). Any other exception is exit 1 with one
    line; ``kestrel --debug`` prints the traceback.
    """

    def deco(fn: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(fn)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            from kestrel import wiring

            opts = _opts(kwargs.get("ctx"))
            json_out = bool(kwargs.get("json_out", False))
            wiring.configure_logs(
                Path("logs") if file_logs else None,
                debug=opts.debug,
                console_level=_console_level(opts, console_level),
            )
            try:
                return fn(*args, **kwargs)
            except KestrelError as exc:
                if opts.debug:
                    traceback.print_exc()
                _fail(str(exc), exc.exit_code, json_out, type(exc).__name__)
            except KeyboardInterrupt:
                _fail("interrupted", 130, json_out, "KeyboardInterrupt")
            except Exception as exc:
                if type(exc).__module__.split(".")[0] in ("typer", "click"):
                    raise
                wiring.log_crash(exc)
                if opts.debug:
                    traceback.print_exc()
                hint = "" if opts.debug else " (kestrel --debug ... shows the traceback)"
                _fail(f"{type(exc).__name__}: {exc}{hint}", 1, json_out, "internal")

        return wrapper

    return deco


def _console_level(opts: _Options, default: str) -> str:
    if opts.debug:
        return "DEBUG"
    if opts.verbose:
        return "INFO"
    if opts.quiet:
        return "WARNING"
    return default


def _date(text: str | None, option: str) -> Any:
    from kestrel import wiring

    return wiring.parse_date(text, option) if text else None


# --------------------------------------------------------------------------- init / doctor


@app.command()
@_guarded(file_logs=False)
def init(
    ctx: typer.Context,
    path: Path = typer.Option(Path("."), "--path", help="Project folder (created if missing)."),
    force: bool = typer.Option(
        False, "--force", help="Replace existing configs with the packaged ones (.env is kept)."
    ),
    json_out: bool = JsonOpt,
) -> None:
    """Create configs/, .env, data/, state/, reports/ and logs/ and write a doctor report.

    Idempotent: existing configs are kept (unless --force) and an existing .env is never
    overwritten. The doctor report (offline: no network) goes to reports/doctor.json.

    For example:

      kestrel init

      kestrel init --path my-kestrel
    """
    from kestrel import wiring

    done = wiring.init_project(path, force=force)
    project = Path(done["path"])
    report = wiring.doctor_report(
        None, wiring.load_secrets(project / ".env"), wiring.build_clock(), offline=True,
        root=project,
    )  # fmt: skip
    doctor_path = wiring.write_doctor_report(project, report)
    if json_out:
        _emit_json({**done, "doctor": report, "doctor_report": doctor_path})
        return
    for rel in done["written"]:
        _say(f"wrote {rel}")
    if done["kept"]:
        _say(f"kept {done['kept']} existing file(s) (an existing .env is never overwritten)")
    _say(f"initialised {done['path']}")
    _say(f"doctor report: {doctor_path.as_posix()}")
    _say("next: kestrel backtest --config configs/quickstart_synthetic.yaml")


@app.command()
@_guarded(file_logs=False)
def doctor(
    ctx: typer.Context,
    config: Path | None = OptConfigOpt,
    offline: bool = typer.Option(
        False, "--offline", help="Skip the paper-endpoint reachability probes (no network)."
    ),
    json_out: bool = JsonOpt,
    show_config: bool = ShowConfigOpt,
) -> None:
    """Check the environment: keys present (never values), paper endpoints, cache, disk, state.

    Probes the paper and sandbox endpoints of the config's adapter (all of them without a
    config) once each with a 5 s timeout; failures are reported, not fatal. Also reports the
    ML extra, the instance lock, the state database, AI and news availability, and AI tokens
    used this month with an estimated spend.

    For example:

      kestrel doctor

      kestrel doctor --config configs/paper_crypto.yaml --json
    """
    from kestrel import wiring

    cfg = wiring.resolve_config(config) if config else None
    if show_config and cfg is not None:
        _show_config(cfg, json_out)
    report = wiring.doctor_report(cfg, wiring.load_secrets(), wiring.build_clock(), offline=offline)
    if json_out:
        _emit_json(report)
        return
    flat = {
        k: v
        for k, v in report.items()
        if k not in ("paper_endpoints", "secrets_present", "lock", "state", "ai", "news")
    }
    flat["ai_spend"] = report["ai_spend"]["line"]
    console.print(_kv("kestrel doctor", flat))
    keys = [(name, "present" if ok else "absent") for name, ok in report["secrets_present"].items()]
    console.print(_table("keys (values are never shown)", ("variable", "state"), keys))
    probes = [(p["adapter"], p["url"], p["detail"]) for p in report["paper_endpoints"]]
    if probes:
        console.print(_table("paper endpoints", ("adapter", "url", "result"), probes))
    console.print(_kv("lock", report["lock"]))
    console.print(_kv("state", report["state"]))
    console.print(
        _kv(
            "integrations",
            {"ai": report["ai"]["reason"], "news": report["news"]["reason"]},
        )
    )


# --------------------------------------------------------------------------- config


@config_app.command("show")
@_guarded(file_logs=False)
def config_show(
    ctx: typer.Context,
    config: Path = ConfigOpt,
    strategy: str | None = StrategyOpt,
    json_out: bool = JsonOpt,
) -> None:
    """Print a run config as kestrel resolves it: defaults filled, --strategy applied.

    The fingerprint printed here keys validation verdicts and the run gate.

    For example:

      kestrel config show --config configs/paper_crypto.yaml --strategy boll_revert
    """
    from kestrel import wiring

    cfg = wiring.resolve_config(config, strategy=strategy)
    if json_out:
        _emit_json({"fingerprint": cfg.fingerprint(), "config": cfg.model_dump(mode="json")})
        return
    _show_config(cfg, False)


@config_app.command("validate")
@_guarded(file_logs=False)
def config_validate(
    ctx: typer.Context,
    config: list[Path] | None = typer.Option(
        None, "--config", help="Config to check; repeatable. Default: every configs/*.yaml."
    ),
    json_out: bool = JsonOpt,
) -> None:
    """Check run configs: fields, every params_by_name block, and the universe.

    Exits 1 when any config has a problem.

    For example:

      kestrel config validate

      kestrel config validate --config configs/backtest_crypto.yaml
    """
    from kestrel import wiring
    from kestrel.errors import ConfigError

    paths = list(config or sorted(Path("configs").glob("*.yaml")))
    if not paths:
        raise ConfigError("no configs given and none in configs/; run `kestrel init` first")
    results = {p.as_posix(): wiring.config_problems(p) for p in paths}
    bad = {k: v for k, v in results.items() if v}
    if json_out:
        _emit_json({"ok": not bad, "configs": results})
    else:
        for name, problems in results.items():
            _say(f"{'ok  ' if not problems else 'FAIL'} {name}")
            for line in problems:
                _say(f"     - {line}")
    if bad:
        raise typer.Exit(code=1)


# --------------------------------------------------------------------------- data


@data_app.command("fetch")
@_guarded()
def data_fetch(
    ctx: typer.Context,
    config: Path | None = OptConfigOpt,
    market: str | None = typer.Option(None, "--market", help="crypto or equities."),
    universe: str | None = typer.Option(
        None, "--universe", help="Universe name, e.g. crypto_top20."
    ),
    timeframe: str | None = typer.Option(None, "--timeframe", help="1m 5m 15m 1h 4h 1d."),
    from_: str | None = typer.Option(None, "--from", help="First date (default 2022-01-01)."),
    to: str | None = typer.Option(None, "--to", help="Last date (default: config end, or now)."),
    source: str | None = typer.Option(
        None, "--source", help="ccxt, alpaca, yfinance, fixtures or synthetic."
    ),
    json_out: bool = JsonOpt,
    show_config: bool = ShowConfigOpt,
) -> None:
    """Fill the bar cache for a universe; a repeated request fetches nothing.

    Without --config the defaults are crypto, crypto_top20, 1d, ccxt, from 2022-01-01 to now;
    flags override the config.

    For example:

      kestrel data fetch --market crypto --universe crypto_top20 --timeframe 1d --from 2022-01-01

      kestrel data fetch --config configs/backtest_crypto.yaml
    """
    from kestrel import wiring

    cfg = wiring.fetch_config(
        config,
        market=market,
        universe=universe,
        timeframe=timeframe,
        source=source,
        start=_date(from_, "--from"),
        end=_date(to, "--to"),
    )
    if show_config:
        _show_config(cfg, json_out)
    out = wiring.data_fetch(
        cfg, wiring.load_secrets(), wiring.build_clock(), to_now=config is None and to is None
    )
    if json_out:
        _emit_json(out)
        return
    for row in out["series"]:
        _say(f"{row['symbol']}: {row['bars']} bars {row['first'][:10]} to {row['last'][:10]}")
    _say(f"fetches: {out['fetches']}")


@data_app.command("check")
@_guarded()
def data_check(
    ctx: typer.Context,
    config: Path | None = OptConfigOpt,
    against: str | None = typer.Option(
        None,
        "--against",
        help="Compare closes with a second public source (I10), e.g. kraken or synthetic.",
    ),
    from_: str | None = typer.Option(None, "--from", help="Cross-check start (default: config)."),
    to: str | None = typer.Option(None, "--to", help="Cross-check end (default: config)."),
    json_out: bool = JsonOpt,
    show_config: bool = ShowConfigOpt,
) -> None:
    """Validate the configured cache, print gaps, and optionally cross-check another source.

    Reads the cache and manifest named in the config's data section (D10); without a config,
    data/cache. Exits 2 when a series is invalid or unreadable, its file hash differs from the
    manifest, or closes diverge from the --against source beyond data.cross_check_tolerance.

    For example:

      kestrel data check --config configs/backtest_crypto.yaml

      kestrel data check --config configs/backtest_crypto.yaml --against kraken
    """
    from kestrel import wiring
    from kestrel.errors import DataError

    cfg = wiring.fetch_config(config)
    if show_config:
        _show_config(cfg, json_out)
    start, end = _date(from_, "--from"), _date(to, "--to")
    out = wiring.data_check(
        cfg,
        wiring.load_secrets(),
        wiring.build_clock(),
        against=against,
        start=wiring.utc_midnight(start) if start else None,
        end=wiring.utc_end_of_day(end) if end else None,
    )
    if json_out:
        _emit_json({"ok": not out["problems"], **out})
        if out["problems"]:
            raise typer.Exit(code=DataError.exit_code)
        return

    def stamp(value: Any) -> str:
        text = str(value or "")[:16].replace("T", " ")
        return text[:10] if text.endswith(" 00:00") else text

    rows = [
        [f"{r['market']}/{r['symbol']}/{r['timeframe']}", r["rows"], stamp(r["first"]),
         stamp(r["last"]), r["status"], r["detail"]]
        for r in out["rows"]
    ]  # fmt: skip
    cols = ("series", "rows", "first", "last", "status", "detail")
    console.print(_table(f"cache check: {out['cache_dir']}", cols, rows))
    if not out["rows"]:
        _say(f"no cached series in {out['cache_dir']}")
    if out["cross_check"]:
        xcols = ("symbol", "other", "compared", "divergent", "worst_diff")
        xrows = [[r[c] for c in xcols] for r in out["cross_check"]]
        console.print(_table("cross-source check (I10)", xcols, xrows))
    for line in out["problems"]:
        _say(f"problem: {line}")
    if out["problems"]:
        raise DataError(f"{len(out['problems'])} data problem(s); see above")


# --------------------------------------------------------------------------- features, strategies


@features_app.command("list")
@_guarded(file_logs=False)
def features_list(ctx: typer.Context, json_out: bool = JsonOpt) -> None:
    """List the feature families strategies can request (from the registry).

    For example:

      kestrel features list
    """
    from kestrel import wiring

    rows = wiring.features_rows()
    if json_out:
        _emit_json(rows)
        return
    cols = ("family", "example", "lookback", "description")
    table = [
        [r["family"], r["example"], r["lookback"], r["description"]
         + (" (recursive)" if r["recursive"] else "")]
        for r in rows
    ]  # fmt: skip
    console.print(_table("features (parameters and outputs with --json)", cols, table))


@strategies_app.command("list")
@_guarded(file_logs=False)
def strategies_list(ctx: typer.Context, json_out: bool = JsonOpt) -> None:
    """List registered strategies and whether their optional extra is installed.

    For example:

      kestrel strategies list
    """
    from kestrel import wiring

    rows = wiring.strategies_rows()
    if json_out:
        _emit_json(rows)
        return
    table = _table(
        "strategies",
        ("name", "available", "description"),
        [(r["name"], "yes" if r["available"] else f"no (needs [{r['extra']}])", r["description"])
         for r in rows],
    )  # fmt: skip
    console.print(table)


@strategies_app.command("schema")
@_guarded(file_logs=False)
def strategies_schema(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Strategy name."),
    json_out: bool = JsonOpt,
) -> None:
    """Print a strategy's parameter schema (JSON); documentation gaps go to stderr.

    For example:

      kestrel strategies schema sma_cross
    """
    from kestrel import wiring

    schema, problems = wiring.strategy_schema(name)
    for line in problems:
        err.print(f"warning: {line}", markup=False, highlight=False)
    _emit_json(schema)


def strategies_describe(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Strategy name."),
    config: Path = ConfigOpt,
    json_out: bool = JsonOpt,
) -> None:
    """Draft a docs/strategies.md page for a strategy with the AI integration (owner edits it).

    Only registered when --config enables integrations.llm and its key is present. Falls back
    to the parameter schema when the provider fails or the budget is spent.

    For example:

      kestrel strategies describe boll_revert --config configs/backtest_crypto.yaml
    """
    from kestrel import wiring

    cfg = wiring.resolve_config(config)
    out = wiring.describe(cfg, wiring.load_secrets(), wiring.build_clock(), name=name)
    if json_out:
        _emit_json(out)
        return
    _say(out["text"])


# --------------------------------------------------------------------------- backtest / validate


def _print_outcome(out: Any, title: str) -> None:
    keys = (
        "total_return", "cagr", "sharpe", "sortino", "max_drawdown", "calmar", "n_trades",
        "n_round_trips", "hit_rate", "profit_factor", "turnover_annual", "fees_pct_of_gross_pnl",
    )  # fmt: skip
    rows = [(k, out.metrics.get(k)) for k in keys if k in out.metrics]
    _say(f"{title}: {out.run_id}")
    console.print(_table(None, ("metric", "value"), rows))
    for banner in out.banners:
        _say(f"note: {banner}")
    val = out.validation
    if val is None:
        _say("verdict: not validated (provisional numbers); run `kestrel validate`")
    else:
        mode = " (quick)" if val.quick else ""
        console.print(_verdict_text(val.verdict, mode))
        for reason in val.reasons:
            _say(f"  - {reason}")
        _say(f"  {val.trials_text()}")
    _say(f"report: {out.report.as_posix()}")


@app.command()
@_guarded()
def backtest(
    ctx: typer.Context,
    config: Path = ConfigOpt,
    strategy: str | None = StrategyOpt,
    from_: str | None = typer.Option(None, "--from", help="Override backtest.start."),
    to: str | None = typer.Option(None, "--to", help="Override backtest.end."),
    enforce_halts: bool = typer.Option(
        False,
        "--enforce-halts",
        help="Flatten and stop on risk breaches as the live loop would (risk.backtest_halts).",
    ),
    no_validate: bool = typer.Option(
        False, "--no-validate", help="Skip the quick validation that runs by default (B06)."
    ),
    json_out: bool = JsonOpt,
    show_config: bool = ShowConfigOpt,
) -> None:
    """Run one backtest and write its report folder.

    Writes reports/<run_id>/: report.html, metrics.json, run.json, data_manifest.json, the
    saved result, and validation.json: a quick validation of this run (B06), or the newest full
    verdict when `kestrel validate` already ran on this exact config; --no-validate skips it.
    Records the run in the trial ledger (state/ledger.db).

    For example:

      kestrel backtest --config configs/quickstart_synthetic.yaml

      kestrel backtest --config configs/backtest_crypto.yaml --strategy boll_revert
    """
    from kestrel import wiring

    cfg = wiring.resolve_config(
        config,
        strategy=strategy,
        start=_date(from_, "--from"),
        end=_date(to, "--to"),
        enforce_halts=enforce_halts,
    )
    if show_config:
        _show_config(cfg, json_out)
    out = wiring.backtest(
        cfg, wiring.load_secrets(), wiring.build_clock(), validate=not no_validate
    )
    if json_out:
        _emit_json(out.to_json())
        return
    _print_outcome(out, out.strategy)


@app.command()
@_guarded()
def validate(
    ctx: typer.Context,
    config: Path = ConfigOpt,
    strategy: str | None = StrategyOpt,
    quick: bool = typer.Option(False, "--quick", help="Quick mode: fewer windows and resamples."),
    n_trials: int | None = typer.Option(
        None,
        "--n-trials",
        min=1,
        help="Variants tried, for the deflated Sharpe (default: the trial ledger).",
    ),
    json_out: bool = JsonOpt,
    show_config: bool = ShowConfigOpt,
) -> None:
    """Run the full validation suite; writes validation.json and re-renders the report.

    The verdict is keyed by the config fingerprint: `kestrel run` with the same config (and
    --strategy) needs a full verdict that is not fail.

    For example:

      kestrel validate --config configs/backtest_crypto.yaml

      kestrel validate --config configs/paper_crypto.yaml --strategy boll_revert --quick
    """
    from kestrel import wiring

    cfg = wiring.resolve_config(config, strategy=strategy)
    if show_config:
        _show_config(cfg, json_out)
    out = wiring.validate(
        cfg, wiring.load_secrets(), wiring.build_clock(), quick=quick, n_trials=n_trials
    )
    if json_out:
        assert out.validation is not None
        _emit_json({**out.to_json(), "validation": json.loads(out.validation.to_json())})
        return
    _print_outcome(out, f"{out.strategy} validation")


@app.command()
@_guarded()
def sweep(
    ctx: typer.Context,
    config: Path = ConfigOpt,
    param: list[str] = typer.Option(
        ...,
        "--param",
        help="name=lo:hi:step (inclusive), name=a,b,c or name=value; repeatable.",
    ),
    strategy: str | None = StrategyOpt,
    jobs: int = typer.Option(
        0, "--jobs", min=0, help="Worker processes (0: up to 4 by CPU count; 1: no pool)."
    ),
    json_out: bool = JsonOpt,
    show_config: bool = ShowConfigOpt,
) -> None:
    """Grid backtests over a process pool; writes sweep.csv and heatmap.html.

    Every point is recorded in the trial ledger. The grid size printed at the end is the trial
    count for `kestrel validate --n-trials`.

    For example:

      kestrel sweep --config configs/backtest_crypto.yaml --param fast=5:30:5 --param slow=50:200:25
    """
    from kestrel import wiring

    cfg = wiring.resolve_config(config, strategy=strategy)
    if show_config:
        _show_config(cfg, json_out)
    axes = wiring.parse_sweep_axes(param)
    out = wiring.sweep(cfg, wiring.load_secrets(), wiring.build_clock(), axes=axes, jobs=jobs)
    if json_out:
        _emit_json(out.to_json())
        return
    cols = [*out.axes, "sharpe", "max_drawdown", "n_trades", "error"]
    console.print(
        _table(f"sweep {out.strategy}", cols, [[r.get(c) for c in cols] for r in out.rows])
    )
    _say(f"csv: {out.csv_path.as_posix()}")
    if out.heatmap_path is not None:
        _say(f"heatmap: {out.heatmap_path.as_posix()}")
    _say(
        f"grid size {out.n_points} ({out.n_errors} invalid) on {out.jobs} worker(s): "
        f"n_trials {out.n_points} for `kestrel validate --n-trials {out.n_points}`"
    )


@app.command()
@_guarded()
def report(
    ctx: typer.Context,
    run_id: str = typer.Option(..., "--run-id", help="The run's folder name under reports/."),
    reports_dir: Path | None = typer.Option(
        None, "--reports-dir", help="Reports folder (default: the config's, else reports)."
    ),
    config: Path | None = OptConfigOpt,
    display_tz: str | None = typer.Option(
        None, "--display-tz", help="Time zone for the report (default: the run's config)."
    ),
    json_out: bool = JsonOpt,
) -> None:
    """Regenerate a run's report.html from its saved files, without re-running (D09).

    For example:

      kestrel report --run-id sma_cross-crypto-20220101-20251231-1a2b3c4d
    """
    from kestrel import wiring

    folder = wiring.reports_dir_for(config, reports_dir)
    path = wiring.load_and_render_run(folder, run_id, display_tz=display_tz)
    if json_out:
        _emit_json({"run_id": run_id, "report": path})
        return
    _say(f"report: {path.as_posix()}")


def explain(
    ctx: typer.Context,
    run_id: str = typer.Option(..., "--run-id", help="The run's folder name under reports/."),
    config: Path = ConfigOpt,
    json_out: bool = JsonOpt,
) -> None:
    """Explain a backtest and its verdict in plain language with the AI integration.

    Only registered when --config enables integrations.llm and its key is present. Falls back
    to a plain summary when the provider fails or the budget is spent. Not financial advice.

    For example:

      kestrel explain --config configs/backtest_crypto.yaml --run-id RUN_ID
    """
    from kestrel import wiring

    cfg = wiring.resolve_config(config)
    out = wiring.explain(cfg, wiring.load_secrets(), wiring.build_clock(), run_id=run_id)
    if json_out:
        _emit_json(out)
        return
    _say(out["text"])


# --------------------------------------------------------------------------- trials


@trials_app.callback()
@_guarded(file_logs=False)
def trials(
    ctx: typer.Context,
    strategy: str | None = typer.Option(None, "--strategy", help="Only this strategy's runs."),
    limit: int = typer.Option(20, "--limit", min=1, help="Most recent runs to list."),
    config: Path | None = OptConfigOpt,
    state_dir: Path | None = StateDirOpt,
    json_out: bool = JsonOpt,
) -> None:
    """Show trials per strategy (distinct parameter sets) and the latest recorded runs.

    The deflated Sharpe in `kestrel validate` reads these counts (I1).

    For example:

      kestrel trials

      kestrel trials --strategy sma_cross --json
    """
    if ctx.invoked_subcommand is not None:
        return
    from kestrel import wiring

    ledger = wiring.ledger_at(wiring.state_dir_for(config, state_dir), wiring.build_clock())
    out = wiring.trials_view(ledger, strategy=strategy, limit=limit)
    if json_out:
        _emit_json(out)
        return
    console.print(
        _table(f"trials ({out['ledger']})", ("strategy", "trials"), out["trials"].items())
    )
    cols = ("started", "kind", "strategy", "sharpe", "verdict")
    rows = [
        [str(r.get("started_at") or "")[:19].replace("T", " "), *(r.get(c) for c in cols[1:])]
        for r in out["runs"]
    ]
    console.print(_table("latest runs (UTC; run ids with --json)", cols, rows))


@trials_app.command("reset")
@_guarded()
def trials_reset(
    ctx: typer.Context,
    strategy: str = typer.Option(..., "--strategy", help="Strategy whose trials are deleted."),
    yes: bool = typer.Option(False, "--yes", help="Confirm: the deflated Sharpe gets less strict."),
    config: Path | None = OptConfigOpt,
    state_dir: Path | None = StateDirOpt,
    json_out: bool = JsonOpt,
) -> None:
    """Delete a strategy's recorded trials. The deflated Sharpe then gets LESS strict.

    Needs --yes. Use it only when the earlier trials really do not apply any more.

    For example:

      kestrel trials reset --strategy sma_cross --yes
    """
    from kestrel import wiring
    from kestrel.errors import ConfigError

    warning = (
        f"resetting the trial ledger for {strategy} makes its deflated Sharpe less strict: "
        "earlier variants no longer count"
    )
    if not yes:
        raise ConfigError(warning + "; pass --yes to confirm")
    ledger = wiring.ledger_at(wiring.state_dir_for(config, state_dir), wiring.build_clock())
    deleted = wiring.trials_reset(ledger, strategy)
    if json_out:
        _emit_json({"strategy": strategy, "deleted": deleted, "warning": warning})
        return
    err.print(f"warning: {warning}", markup=False, highlight=False)
    _say(f"deleted {deleted} recorded run(s) of {strategy}")


# --------------------------------------------------------------------------- run / halt / resume


def _print_rehearsal(summary: Mapping[str, Any]) -> None:
    _say(str(summary["summary_line"]))
    _say(f"window: {summary['start']} to {summary['end']} (simulated, synthetic bars, no broker)")
    console.print(
        _verdict_text(
            summary.get("verdict"),
            f" ({summary['verdict_text']})"
            if summary.get("verdict")
            else " (a rehearsal needs no verdict; `kestrel run` does)",
        )
    )
    if summary.get("positions"):
        rows = sorted(summary["positions"].items())
        console.print(_table("final broker positions", ("symbol", "qty"), rows))
    if summary.get("state_dir"):
        _say(f"state kept: kestrel state show --state-dir {summary['state_dir']}")


@app.command()
@_guarded()
def run(
    ctx: typer.Context,
    config: Path = ConfigOpt,
    strategy: str | None = StrategyOpt,
    rehearse: str | None = typer.Option(
        None,
        "--rehearse",
        metavar="DURATION",
        help="Replay the loop offline on SimClock + MockAdapter for e.g. 7d (I5); no broker.",
    ),
    scenario: Path | None = typer.Option(
        None, "--scenario", help="With --rehearse: mock scenario YAML (rejections, latency)."
    ),
    start: str | None = typer.Option(
        None,
        "--start",
        help="With --rehearse: simulated start date (default: ends at the config's backtest.end).",
    ),
    keep_state: Path | None = typer.Option(
        None,
        "--keep-state",
        help="With --rehearse: keep the state store and reports in this folder.",
    ),
    i_understand_this_is_overfit: bool = typer.Option(
        False,
        "--i-understand-this-is-overfit",
        help="Start even though the validation verdict is fail (logged at CRITICAL).",
    ),
    json_out: bool = typer.Option(
        False, "--json", help="With --rehearse: print the summary as JSON."
    ),
    show_config: bool = ShowConfigOpt,
) -> None:
    """Start the paper loop in the foreground, or rehearse it offline with --rehearse.

    A real run refuses (exit 1) without a full validation verdict for this exact config and
    strategy, and with a fail verdict unless --i-understand-this-is-overfit. It takes the
    instance lock state/kestrel.lock; supervision is external (docs/runbook.md).

    A rehearsal needs no verdict and no keys: it never builds a broker, uses synthetic bars for
    the config's universe and timeframe, a temporary state store, and prints a summary; it exits
    1 when broker, runner and store disagree at the end.

    For example:

      kestrel run --rehearse 7d --config configs/paper_crypto.yaml --strategy sma_cross

      kestrel run --config configs/paper_crypto.yaml
    """
    from kestrel import wiring
    from kestrel.errors import ConfigError

    cfg = wiring.resolve_config(config, strategy=strategy)
    if show_config:
        _show_config(cfg, json_out)
    if rehearse is None:
        if scenario or start or keep_state or json_out:
            raise ConfigError("--scenario, --start, --keep-state and --json need --rehearse")
        gate = wiring.run_gate(
            cfg, override=i_understand_this_is_overfit, config_hint=config.as_posix()
        )
        if gate.overridden:
            err.print(
                f"WARNING: starting {cfg.strategy.name} although its validation verdict is FAIL "
                f"({gate.run_id}); --i-understand-this-is-overfit was given and logged",
                markup=False,
                style="red",
            )
        secrets, clock = wiring.load_secrets(), wiring.build_clock()
        runner = wiring.build_runner(cfg, secrets, clock, config_key=config.stem)
        _say(
            f"paper loop: {runner.run_id}; adapter {runner.adapter.name}; notifier "
            f"{runner.notifier.name}; verdict {gate.verdict} ({gate.run_id}). Ctrl+C stops it."
        )
        try:
            runner.run_forever(secrets=secrets)
        except KeyboardInterrupt:
            _say("stopped")
        return
    opts = _opts(ctx)
    wiring.configure_logs(
        Path("logs"), debug=opts.debug, console_level=_console_level(opts, "WARNING")
    )
    summary = wiring.rehearse(
        cfg,
        wiring.load_secrets(),
        wiring.build_clock(),
        duration=wiring.parse_duration(rehearse),
        start=wiring.utc_midnight(_date(start, "--start")) if start else None,
        scenario=scenario,
        keep=keep_state,
    )
    ok = bool(summary.get("positions_match")) and bool(summary.get("orders_match"))
    if json_out:
        _emit_json({"ok": ok, **summary})
    else:
        _print_rehearsal(summary)
    if not ok:
        err.print(
            "error: rehearsal mismatch: " + "; ".join(summary.get("problems", [])),
            markup=False,
        )
        raise typer.Exit(code=1)


@app.command()
@_guarded()
def halt(
    ctx: typer.Context,
    reason: str = typer.Option(..., "--reason", help="Why; you type it back to resume."),
    config: Path | None = OptConfigOpt,
    state_dir: Path | None = StateDirOpt,
    json_out: bool = JsonOpt,
) -> None:
    """Set the halt flag; the running loop flattens on its next check (within 30 s).

    Never creates a state database (D06).

    For example:

      kestrel halt --reason "manual stop"
    """
    from kestrel import wiring

    folder = wiring.state_dir_for(config, state_dir)
    out = wiring.halt(
        folder, wiring.build_clock(), reason=reason, config_key=config.stem if config else "cli"
    )
    if json_out:
        _emit_json(out)
        return
    if out["set"]:
        _say(f"halt flag set: {reason}")
    else:
        _say(f"already halted: {out['halt'].get('reason')} (since {out['halt'].get('since')})")


@app.command()
@_guarded()
def resume(
    ctx: typer.Context,
    reason: str = typer.Option(
        ..., "--reason", help="The active halt's reason, typed back (spec 11)."
    ),
    config: Path | None = OptConfigOpt,
    state_dir: Path | None = StateDirOpt,
    json_out: bool = JsonOpt,
) -> None:
    """Clear the halt flag; the reason must match the active halt's reason.

    Exits 1 when it does not match. Never creates a state database (D06).

    For example:

      kestrel resume --reason "manual stop"
    """
    from kestrel import wiring

    folder = wiring.state_dir_for(config, state_dir)
    out = wiring.resume(folder, reason=reason, config_key=config.stem if config else "cli")
    if json_out:
        _emit_json(out)
        return
    _say("halt cleared; limits re-arm on the next cycle" if out["resumed"] else "not halted")


@state_app.command("show")
@_guarded(file_logs=False)
def state_show(
    ctx: typer.Context,
    config: Path | None = OptConfigOpt,
    state_dir: Path | None = StateDirOpt,
    json_out: bool = JsonOpt,
) -> None:
    """Print positions, cash, last cycle, halt status and recent trades (read-only).

    For example:

      kestrel state show

      kestrel state show --state-dir state --json
    """
    from kestrel import wiring

    out = wiring.state_show(wiring.state_dir_for(config, state_dir))
    if json_out:
        _emit_json(out)
        return
    status = dict(out["status"])
    halt_row = status.pop("halt", {})
    console.print(_kv(f"state ({out['db']})", {**status, "halted": halt_row.get("halted")}))
    if halt_row.get("halted"):
        _say(f"halt reason: {halt_row.get('reason')} (since {halt_row.get('since')})")
    if out["equity"]:
        console.print(_kv("equity", out["equity"]))
    cols = ("symbol", "qty", "avg_cost", "market_value")
    console.print(_table("positions", cols, [[p[c] for c in cols] for p in out["positions"]]))
    if out["signals"]:
        console.print(_table("last signals", ("symbol", "target"), sorted(out["signals"].items())))
    if out["recent_trades"]:
        keys = ("ts", "symbol", "side", "qty", "price", "fee", "reason")
        trades = [
            [str(t.get("ts") or "")[:16].replace("T", " "), *(t.get(k) for k in keys[1:])]
            for t in out["recent_trades"]
        ]
        console.print(_table("recent trades (UTC)", keys, trades))


@state_app.command("export")
@_guarded()
def state_export(
    ctx: typer.Context,
    path: Path = typer.Argument(..., help="Backup file to write."),
    config: Path | None = OptConfigOpt,
    state_dir: Path | None = StateDirOpt,
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace an existing file."),
    json_out: bool = JsonOpt,
) -> None:
    """Write a consistent single-file backup of the state database (I8), read-only on it.

    For example:

      kestrel state export backups/kestrel-2026-12-15.db
    """
    from kestrel import wiring

    out = wiring.state_export(wiring.state_dir_for(config, state_dir), path, overwrite=overwrite)
    if json_out:
        _emit_json({"exported": out})
        return
    _say(f"exported: {out.as_posix()}")


# --------------------------------------------------------------------------- optional AI commands


def _argv_config(argv: Sequence[str]) -> str | None:
    """The ``--config`` value on the command line, if any (decides the AI commands)."""
    for i, arg in enumerate(argv):
        if arg == "--config" and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith("--config="):
            return arg.split("=", 1)[1]
    return None


def _register_ai_commands(argv: Sequence[str]) -> bool:
    """Register ``explain`` and ``strategies describe`` only when the AI integration is on.

    Spec 15: with no key (or ``integrations.llm.enabled: false``, or no ``--config``) these
    commands are absent from the CLI and its help.
    """
    path = _argv_config(argv)
    if path is None:
        return False
    from kestrel import wiring

    if not wiring.ai_available(Path(path)):
        return False
    app.command("explain")(_guarded()(explain))
    strategies_app.command("describe")(_guarded(file_logs=False)(strategies_describe))
    return True


AI_COMMANDS = _register_ai_commands(sys.argv[1:])
"""Whether ``explain`` and ``strategies describe`` are registered in this process."""


if __name__ == "__main__":  # pragma: no cover - runs only as python -m kestrel.cli
    app()
