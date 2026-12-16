"""The composition root's pure parts: config resolution (D04), argument parsers, the sweep heatmap,
the doctor report and its endpoint probes (offline, on a mock HTTP transport)."""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from kestrel import wiring
from kestrel.clock import SimClock
from kestrel.config import Secrets, template_dir
from kestrel.errors import ConfigError
from kestrel.execution.safety import ALPACA_PAPER_URL, CCXT_SANDBOX_HOSTS, assert_paper_endpoint
from tests.helpers import isolated_logging, write_run_config

QUICKSTART = template_dir() / "quickstart_synthetic.yaml"
NO_KEYS = Secrets(_env_file=None)  # type: ignore[call-arg]
CLOCK = SimClock(datetime(2025, 6, 2, tzinfo=UTC))


def fake_key() -> str:
    return "-".join(["not", "a", "real", "key"])


@pytest.fixture
def project() -> Path:
    """The working folder with the packaged configs and universes (``kestrel init`` files)."""
    wiring.init_project(Path.cwd())
    return Path.cwd()


# --------------------------------------------------------------------------- config resolution


def test_strategy_override_takes_its_own_params_block() -> None:
    """D04: ``--strategy X`` runs X's ``params_by_name`` block, never the configured one's."""
    base = wiring.resolve_config(QUICKSTART)
    assert base.strategy.name == "sma_cross"
    blocks = base.strategy.params_by_name
    for name in ("sma_cross", "boll_revert", "xs_rank"):
        cfg = wiring.resolve_config(QUICKSTART, strategy=name)
        assert cfg.strategy.name == name
        assert cfg.strategy.params == blocks[name]
    assert "fast" not in wiring.resolve_config(QUICKSTART, strategy="boll_revert").strategy.params


def test_strategy_without_a_block_runs_its_own_defaults(tmp_path: Path) -> None:
    path = write_run_config(
        tmp_path / "lone.yaml", strategy={"name": "sma_cross", "params": {"fast": 7, "slow": 21}}
    )
    cfg = wiring.resolve_config(path, strategy="boll_revert")
    assert cfg.strategy.name == "boll_revert" and cfg.strategy.params == {}
    assert wiring.resolve_config(path).strategy.params == {"fast": 7, "slow": 21}


def test_the_configured_strategy_named_again_has_the_same_fingerprint() -> None:
    plain = wiring.resolve_config(QUICKSTART)
    named = wiring.resolve_config(QUICKSTART, strategy="sma_cross")
    assert plain.fingerprint() == named.fingerprint()
    other = wiring.resolve_config(QUICKSTART, strategy="boll_revert")
    assert other.fingerprint() != plain.fingerprint()


def test_resolve_config_applies_window_and_halts() -> None:
    cfg = wiring.resolve_config(
        QUICKSTART, start=date(2024, 1, 1), end=date(2024, 6, 30), enforce_halts=True
    )
    assert cfg.backtest.start == date(2024, 1, 1) and cfg.backtest.end == date(2024, 6, 30)
    assert cfg.risk.backtest_halts == "enforce"
    with pytest.raises(ConfigError):
        wiring.resolve_config(QUICKSTART, start=date(2025, 1, 1), end=date(2024, 1, 1))


def test_resolve_config_refuses_an_unknown_strategy() -> None:
    with pytest.raises(ConfigError, match="unknown strategy 'nope'; registered: "):
        wiring.resolve_config(QUICKSTART, strategy="nope")


def test_config_problems_names_each_problem(project: Path, tmp_path: Path) -> None:
    for path in sorted((project / "configs").glob("*.yaml")):
        assert wiring.config_problems(path) == [], path.name
    bad_params = write_run_config(
        tmp_path / "bad.yaml",
        strategy={
            "name": "sma_cross",
            "params_by_name": {"boll_revert": {"window": "wide"}, "ghost": {}},
        },
        universe="no_such_universe",
    )
    problems = wiring.config_problems(bad_params)
    assert any("strategy boll_revert: invalid params" in p for p in problems)
    assert any("strategy 'ghost' is not registered" in p for p in problems)
    assert any("universe 'no_such_universe'" in p for p in problems)
    broken = tmp_path / "broken.yaml"
    broken.write_text("market: [unclosed\n", encoding="utf-8")
    assert len(wiring.config_problems(broken)) == 1


def test_ai_is_available_only_with_an_enabled_config_and_its_key(tmp_path: Path) -> None:
    enabled = write_run_config(
        tmp_path / "ai.yaml", integrations={"llm": {"enabled": True, "provider": "anthropic"}}
    )
    keyed = Secrets(_env_file=None, ANTHROPIC_API_KEY=fake_key())  # type: ignore[call-arg]
    assert wiring.ai_available(None) is False
    assert wiring.ai_available(QUICKSTART, keyed) is False  # integration off
    assert wiring.ai_available(enabled, NO_KEYS) is False  # no key
    assert wiring.ai_available(enabled, keyed) is True
    assert wiring.ai_available(tmp_path / "missing.yaml", keyed) is False


def test_state_and_reports_folders_follow_flag_then_config_then_default(tmp_path: Path) -> None:
    cfg = write_run_config(
        tmp_path / "c.yaml", live={"state_dir": "custom/state"}, reports_dir="custom/reports"
    )
    assert wiring.state_dir_for(cfg, "flag") == Path("flag")
    assert wiring.state_dir_for(cfg, None) == Path("custom/state")
    assert wiring.state_dir_for(None, None) == Path("state")
    assert wiring.reports_dir_for(cfg, "flag") == Path("flag")
    assert wiring.reports_dir_for(cfg, None) == Path("custom/reports")
    assert wiring.reports_dir_for(None, None) == Path("reports")
    assert wiring.state_db("s") == Path("s") / "kestrel.db"


def test_fetch_config_defaults_and_flags(tmp_path: Path) -> None:
    cfg = wiring.fetch_config(None)
    assert (cfg.market, cfg.universe, cfg.timeframe, cfg.data.source) == (
        "crypto",
        "crypto_top20",
        "1d",
        "ccxt",
    )
    assert cfg.backtest.start == date(2022, 1, 1)
    flagged = wiring.fetch_config(
        QUICKSTART,
        market="crypto",
        universe="fixtures_crypto_5",
        timeframe="1h",
        source="fixtures",
        start=date(2024, 1, 1),
        end=date(2024, 2, 1),
    )
    assert flagged.universe == "fixtures_crypto_5" and flagged.timeframe == "1h"
    assert flagged.data.source == "fixtures" and flagged.backtest.end == date(2024, 2, 1)
    with pytest.raises(ConfigError, match="timeframe"):
        wiring.fetch_config(None, timeframe="3d")


# --------------------------------------------------------------------------- parsers


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("7d", timedelta(days=7)),
        ("36h", timedelta(hours=36)),
        ("90m", timedelta(minutes=90)),
        ("2w", timedelta(weeks=2)),
        (" 3D ", timedelta(days=3)),
    ],
)
def test_parse_duration(text: str, want: timedelta) -> None:
    assert wiring.parse_duration(text) == want


@pytest.mark.parametrize("text", ["0d", "seven", "7x", "-1d", "7", "d"])
def test_parse_duration_refuses(text: str) -> None:
    with pytest.raises(ConfigError, match="expected a length such as 7d"):
        wiring.parse_duration(text)


def test_parse_date_and_utc_bounds() -> None:
    assert wiring.parse_date("2024-01-02", "--from") == date(2024, 1, 2)
    assert wiring.parse_date(" 2024-01-02T10:00:00+00:00 ", "--to") == date(2024, 1, 2)
    with pytest.raises(ConfigError, match="--from 'soon' is not an ISO date"):
        wiring.parse_date("soon", "--from")
    assert wiring.utc_midnight(date(2024, 1, 2)) == datetime(2024, 1, 2, tzinfo=UTC)
    assert wiring.utc_end_of_day(date(2024, 1, 2)) == datetime(2024, 1, 2, 23, 59, 59, tzinfo=UTC)


def test_parse_sweep_axes_ranges_lists_and_single_values() -> None:
    axes = wiring.parse_sweep_axes(["fast=5:15:5", "k=1.5,2.0", "slow=40", "w=0.1:0.3:0.1"])
    assert axes == {"fast": [5, 10, 15], "k": [1.5, 2.0], "slow": [40], "w": [0.1, 0.2, 0.3]}
    assert all(isinstance(v, int) for v in axes["fast"])
    assert wiring.parse_sweep_axes(["k=2.0,3"]) == {"k": [2, 3]}


@pytest.mark.parametrize(
    ("specs", "message"),
    [
        (["fast"], "expected name=lo:hi:step"),
        (["1x=2"], "expected name=lo:hi:step"),
        (["fast=5", "fast=6"], "given twice"),
        (["fast=5:1:1"], "lo <= hi and a positive step"),
        (["fast=1:5:0"], "lo <= hi and a positive step"),
        (["fast=1:5"], "not numbers"),
        (["fast=a,b"], "not numbers"),
        (["fast=,"], "no values"),
        (["a=1:100:1", "b=1:100:1"], "more than 5000 points"),
        ([], "at least one --param"),
    ],
)
def test_parse_sweep_axes_refuses(specs: list[str], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        wiring.parse_sweep_axes(specs)


def test_with_params_keeps_the_blocks_consistent() -> None:
    cfg = wiring.resolve_config(QUICKSTART)
    out = wiring._with_params(cfg, {"fast": 12, "slow": 40})
    assert out.strategy.params == {"fast": 12, "slow": 40}
    assert out.strategy.params_by_name["sma_cross"] == {"fast": 12, "slow": 40}
    assert out.strategy.params_by_name["boll_revert"] == cfg.strategy.params_by_name["boll_revert"]
    assert cfg.strategy.params == {"fast": 10, "slow": 30}  # the input is not changed


# --------------------------------------------------------------------------- sweep heatmap


def test_heatmap_is_a_self_contained_escaped_table() -> None:
    axes: dict[str, list[int | float]] = {"fast": [5, 10], "slow": [30, 40], "k": [1, 2]}
    rows: list[dict[str, Any]] = [
        {"point": {"fast": 5, "slow": 30, "k": 1}, "sharpe": 1.0},
        {"point": {"fast": 10, "slow": 30, "k": 1}, "sharpe": -0.5},
        {"point": {"fast": 5, "slow": 40, "k": 1}, "error": "invalid"},
        {"point": {"fast": 10, "slow": 40, "k": 2}, "sharpe": 9.0},  # other k: not shown
    ]
    page = wiring._heatmap_html("<sma>", axes, rows)
    assert page.startswith("<!doctype html>") and page.endswith("</html>\n")
    assert "&lt;sma&gt;" in page and "<sma>" not in page
    assert ">1.00<" in page and ">-0.50<" in page and "n/a" in page and "9.00" not in page
    assert "Other parameters fixed at {&quot;k&quot;: 1}." in page
    assert "http" not in page and "src=" not in page
    one = wiring._heatmap_html("s", {"fast": [5]}, [{"point": {"fast": 5}, "sharpe": 0.2}])
    assert "(columns)." in one and "(rows)" not in one


def test_heat_colours() -> None:
    assert wiring._heat_colour(None, 1.0) == "#eeeeee"
    assert wiring._heat_colour(1.0, 0.0) == "#eeeeee"
    assert wiring._heat_colour(1.0, 1.0) == "#16a34a"
    assert wiring._heat_colour(-1.0, 1.0) == "#dc2626"
    assert wiring._heat_colour(0.0, 1.0) == "#ffffff"


# --------------------------------------------------------------------------- doctor


def test_paper_endpoints_come_from_the_allowlist(tmp_path: Path) -> None:
    every = wiring.paper_endpoints(None)
    assert ("alpaca", ALPACA_PAPER_URL) in every
    hosts = {url.split("//", 1)[1] for adapter, url in every if adapter.startswith("ccxt:")}
    assert hosts == set().union(*CCXT_SANDBOX_HOSTS.values())
    for adapter, url in every:
        provider = "alpaca" if adapter == "alpaca" else "ccxt"
        exchange = adapter.partition(":")[2] or None
        assert assert_paper_endpoint(url, provider=provider, exchange=exchange) == url
    assert wiring.paper_endpoints(wiring.resolve_config(QUICKSTART)) == []  # mock adapter
    alpaca = write_run_config(tmp_path / "a.yaml", adapter={"kind": "alpaca"}, market="equities",
                              universe="fixtures_equities_10")  # fmt: skip
    assert wiring.paper_endpoints(wiring.resolve_config(alpaca)) == [("alpaca", ALPACA_PAPER_URL)]
    bybit = write_run_config(tmp_path / "b.yaml", adapter={"kind": "ccxt", "exchange": "bybit"})
    assert wiring.paper_endpoints(wiring.resolve_config(bybit)) == [
        ("ccxt:bybit", "https://api-testnet.bybit.com")
    ]


def test_probe_endpoints_reports_each_answer_once_without_retry() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        host = request.url.host
        if host == "paper-api.alpaca.markets":
            return httpx.Response(401, text="unauthorized")
        if host == "api-testnet.bybit.com":
            return httpx.Response(403, text="Service unavailable from a restricted location")
        if host == "testnet.binancefuture.com":
            raise httpx.ConnectError("refused", request=request)
        if host == "forbidden.example":
            return httpx.Response(403, text="forbidden")
        return httpx.Response(451, text="unavailable for legal reasons")

    endpoints = [*wiring.paper_endpoints(None), ("other", "https://forbidden.example")]
    client = httpx.Client(transport=httpx.MockTransport(handler))
    probes = {p.url: p for p in wiring.probe_endpoints(endpoints, client=client)}
    assert len(seen) == len(endpoints)
    assert probes[ALPACA_PAPER_URL].reachable and probes[ALPACA_PAPER_URL].detail == (
        "reachable (HTTP 401)"
    )
    bybit = probes["https://api-testnet.bybit.com"]
    assert not bybit.reachable and "blocked from this region" in bybit.detail
    vision = probes["https://testnet.binance.vision"]
    assert not vision.reachable and vision.detail.startswith("HTTP 451")
    assert probes["https://testnet.binancefuture.com"].detail == "unreachable: ConnectError"
    plain_403 = probes["https://forbidden.example"]
    assert plain_403.reachable and plain_403.detail == "reachable (HTTP 403)"
    assert not client.is_closed  # an injected client stays open
    assert wiring.probe_endpoints([]) == []  # its own client, no request


def test_doctor_report_offline_names_presence_only(monkeypatch: pytest.MonkeyPatch) -> None:
    value = fake_key()
    monkeypatch.setenv("ANTHROPIC_API_KEY", value)
    monkeypatch.setenv("KESTREL_TELEGRAM_CHAT_ID", "12345")
    report = wiring.doctor_report(None, Secrets(_env_file=None), CLOCK, offline=True)  # type: ignore[call-arg]
    text = json.dumps(report, default=str)
    assert value not in text
    assert report["secrets_present"]["anthropic_api_key"] is True
    assert report["secrets_present"]["apca_api_key_id"] is False
    assert report["telegram_chat_id_set"] is True
    assert report["python_ok"] is True and report["adapter"] is None
    assert all(p["detail"] == "not probed (offline)" for p in report["paper_endpoints"])
    assert report["cache_mb"] == 0 and report["cached_series"] == 0
    assert report["lock"]["state"] == "none"
    assert report["state"]["state"].startswith("none")
    assert report["ai"]["available"] is False and report["news"]["available"] is False
    assert report["ai_spend"]["tokens_this_month"] == 0 and report["ai_spend"]["line"]


def test_doctor_report_reads_state_lock_and_probes(tmp_path: Path) -> None:
    from kestrel.live.state import StateStore

    root = tmp_path / "project"
    (root / "state").mkdir(parents=True)
    StateStore(root / "state" / "kestrel.db", mode="create").close()
    lock = root / "state" / "kestrel.lock"
    lock.write_text(json.dumps({"pid": os.getpid(), "started": None}), encoding="utf-8")
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    cfg = wiring.resolve_config(write_run_config(tmp_path / "c.yaml", adapter={"kind": "ccxt"}))
    report = wiring.doctor_report(cfg, NO_KEYS, CLOCK, probe_client=client, root=root)
    assert report["adapter"] == "ccxt"
    assert {p["detail"] for p in report["paper_endpoints"]} == {"reachable (HTTP 200)"}
    assert report["state"]["state"] == "ok" and report["state"]["halted"] is False
    assert report["lock"]["state"] == "held" and report["lock"]["pid"] == os.getpid()
    lock.write_text(json.dumps({"pid": 2**22 + 12345, "started": 1.0}), encoding="utf-8")
    stale = wiring.doctor_report(cfg, NO_KEYS, CLOCK, offline=True, root=root)
    assert stale["lock"]["state"].startswith("stale")


def test_doctor_reports_an_unusable_state_database(tmp_path: Path) -> None:
    """Spec 14: ``doctor`` checks the environment; a corrupt state file is reported, not a crash."""
    root = tmp_path / "project"
    (root / "state").mkdir(parents=True)
    (root / "state" / "kestrel.db").write_bytes(b"not a database at all, just bytes" * 10)
    report = wiring.doctor_report(None, NO_KEYS, CLOCK, offline=True, root=root)
    assert report["state"]["state"].startswith("unusable")
    assert report["ai_spend"]["tokens_this_month"] == 0


def test_write_doctor_report(tmp_path: Path) -> None:
    path = wiring.write_doctor_report(tmp_path, {"b": 1, "a": Path("x")})
    assert path == tmp_path / "reports" / "doctor.json"
    assert path.read_text(encoding="utf-8") == '{\n  "a": "x",\n  "b": 1\n}\n'


def test_paper_run_id_and_builders_need_no_network(project: Path) -> None:
    cfg = wiring.resolve_config(QUICKSTART)
    assert wiring.paper_run_id(cfg) == "sma_cross-crypto-paper-mock"
    assert wiring.build_universe(cfg, NO_KEYS, CLOCK).name == "synthetic_5"
    assert wiring.build_strategy(cfg, NO_KEYS, CLOCK).params.fast == 10  # type: ignore[attr-defined]
    swept = wiring.build_strategy(cfg, NO_KEYS, CLOCK, params={"fast": 3, "slow": 9})
    assert swept.params.fast == 3  # type: ignore[attr-defined]
    assert wiring.build_risk(cfg, NO_KEYS, CLOCK) is not None
    assert wiring.build_notifier(cfg, NO_KEYS, CLOCK).name == "null"
    assert wiring.build_live_report_renderer(cfg, NO_KEYS, CLOCK) is None
    assert wiring.build_news_source(cfg, NO_KEYS, CLOCK) is None
    assert wiring.build_clock().now().tzinfo is not None
    assert wiring.strategy_names() == sorted(wiring.strategy_names())


# --------------------------------------------------------------------------- small helpers


def test_default_rehearsal_start_ends_on_the_config_or_yesterday() -> None:
    cfg = wiring.resolve_config(QUICKSTART)  # backtest.end 2025-12-31
    later = SimClock(datetime(2026, 12, 15, 9, 30, tzinfo=UTC))
    assert wiring.default_rehearsal_start(cfg, later, timedelta(days=7)) == datetime(
        2025, 12, 24, tzinfo=UTC
    )
    earlier = SimClock(datetime(2025, 6, 2, 9, 30, tzinfo=UTC))
    assert wiring.default_rehearsal_start(cfg, earlier, timedelta(hours=36)) == datetime(
        2025, 5, 31, tzinfo=UTC
    )


def test_cache_only_service_never_fetches(project: Path) -> None:
    from kestrel.errors import DataError

    cfg = wiring.resolve_config(project / "configs" / "quickstart_synthetic.yaml")
    service = wiring.build_data_service(cfg, NO_KEYS, CLOCK, cache_only=True)
    start, end = datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 31, tzinfo=UTC)
    with pytest.raises(DataError, match="run `kestrel data fetch` first"):
        service.get_bars("SYN1/USDT", "1d", start, end)
    assert not list(Path("data").rglob("*.parquet"))


def test_diagnostics_are_optional_and_never_fatal() -> None:
    class Plain:
        name = "plain"

    class Broken:
        name = "broken"

        def diagnostics(self) -> dict[str, Any]:
            raise ValueError("no folds yet")

    class Odd:
        name = "odd"

        def diagnostics(self) -> list[int]:
            return [1]

    class Good:
        name = "good"

        def diagnostics(self) -> dict[str, Any]:
            return {"folds": []}

    assert wiring._diagnostics(Plain()) is None  # type: ignore[arg-type]
    assert wiring._diagnostics(Broken()) is None  # type: ignore[arg-type]
    assert wiring._diagnostics(Odd()) is None  # type: ignore[arg-type]
    assert wiring._diagnostics(Good()) == {"folds": []}  # type: ignore[arg-type]


def test_logs_fall_back_to_stderr_when_the_folder_is_unwritable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import logging

    from kestrel import logsetup

    calls: list[Path | None] = []
    real = logsetup.configure_logging

    def picky(log_dir: Path | None = None, **kwargs: Any) -> None:
        calls.append(log_dir)
        if log_dir is not None:
            raise OSError("read-only folder")
        real(None, **kwargs)

    monkeypatch.setattr(logsetup, "configure_logging", picky)
    with isolated_logging():
        wiring.configure_logs(Path("logs"), console_level="WARNING")
        streams = [h for h in logging.getLogger().handlers if type(h) is logging.StreamHandler]
        assert streams and all(h.level == logging.WARNING for h in streams)
        wiring.log_crash(RuntimeError("shown"), console=True)
        wiring.log_crash(RuntimeError("hidden"))
        assert all(h.level == logging.WARNING for h in streams)  # levels put back
    assert calls == [Path("logs"), None]
    err = capsys.readouterr().err
    assert "shown" in err and "hidden" not in err
    assert not Path("logs").exists()
