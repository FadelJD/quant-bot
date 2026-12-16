"""Run config and secrets (``kestrel.config``), spec section 15 and section 17's ``config`` row.

YAML round-trip with defaults; bad params give a readable error naming the field; secrets never
appear in ``repr`` or logs; the same config gives the same run id on every platform (D29).
"""

from __future__ import annotations

import hashlib
import importlib.resources
import json
import re
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path, PosixPath, WindowsPath
from typing import Any

import pydantic
import pytest
import yaml

from kestrel.backtest.runner import run_backtest, run_id_for
from kestrel.config import (
    ENV_TEMPLATE,
    TIMEFRAME_SECONDS,
    BacktestConfig,
    LiveConfig,
    RunConfig,
    Secrets,
    StrategyConfig,
    annualisation_factor,
    install_templates,
    load_run_config,
    parse_run_config,
    template_dir,
    template_files,
)
from kestrel.errors import ConfigError
from kestrel.logsetup import configure_logging, get_logger
from tests.helpers import make_run_config, run_config_dict, synthetic_frames

MINIMAL_YAML = """\
market: crypto
strategy:
  name: sma_cross
backtest:
  start: 2024-01-01
  end: 2024-12-31
"""


def fake_value(*parts: str) -> str:
    """A made-up secret assembled at run time, so no literal looks like a key."""
    return "-".join(("not", "a", "real", *parts))


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- YAML round trip


def test_yaml_round_trip_fills_every_default(tmp_path: Path) -> None:
    cfg = load_run_config(write(tmp_path / "min.yaml", MINIMAL_YAML))
    dumped = yaml.safe_load(cfg.to_yaml())
    for section in (
        "market",
        "timeframe",
        "adapter",
        "data",
        "universe",
        "universe_dir",
        "strategy",
        "risk",
        "backtest",
        "validation",
        "live",
        "notify",
        "integrations",
        "display_tz",
        "reports_dir",
        "artifacts_dir",
    ):
        assert section in dumped, section
    assert dumped["timeframe"] == "1d"
    assert dumped["adapter"]["kind"] == "mock"
    assert dumped["data"] == {
        "source": "ccxt",
        "exchange": "binance",
        "cache_dir": "data/cache",
        "manifest_path": "data/manifest.json",
        "fixtures_dir": None,
        "allow_gaps": False,
        "max_partition_mb": 50,
        "rate_limit_per_second": 5.0,
        "cross_check_source": None,
        "cross_check_tolerance": 0.005,
    }
    assert dumped["risk"]["max_daily_loss"] == 0.03
    assert dumped["risk"]["rebalance_band"] == 0.02
    assert dumped["backtest"]["start"] == "2024-01-01"
    assert dumped["backtest"]["fees"] == {"rate_bps": 10.0}
    assert dumped["display_tz"] == "Asia/Bangkok"
    again = load_run_config(write(tmp_path / "again.yaml", cfg.to_yaml()))
    assert again == cfg
    assert again.to_yaml() == cfg.to_yaml()
    assert again.fingerprint() == cfg.fingerprint()


def test_every_packaged_config_loads_and_round_trips(tmp_path: Path) -> None:
    templates = sorted(template_dir().glob("*.yaml"))
    assert {p.name for p in templates} >= {"quickstart_synthetic.yaml", "paper_crypto.yaml"}
    for path in templates:
        cfg = load_run_config(path)
        assert cfg.adapter.kind in ("mock", "ccxt", "alpaca")  # never anything live
        again = load_run_config(write(tmp_path / path.name, cfg.to_yaml()))
        assert again.fingerprint() == cfg.fingerprint(), path.name


# --------------------------------------------------------------------------- readable errors


@pytest.mark.parametrize(
    ("override", "field", "reason"),
    [
        ({"risk": {"max_weight_per_symbol": 2.0}}, "risk.max_weight_per_symbol", "(0, 1]"),
        ({"risk": {"max_drawdown": 0.0}}, "risk.max_drawdown", "(0, 1]"),
        ({"risk": {"max_wieght": 0.1}}, "risk.max_wieght", "Extra inputs are not permitted"),
        ({"risk": {"rebalance_band": 1.0}}, "risk.rebalance_band", "less than 1"),
        ({"timeframe": "2h"}, "timeframe", "Input should be"),
        ({"market": "forex"}, "market", "Input should be"),
        ({"adapter": {"kind": "live"}}, "adapter.kind", "Input should be"),
        ({"data": {"cross_check_tolerance": 0}}, "data.cross_check_tolerance", "greater than 0"),
        ({"backtest": {"initial_cash": "lots"}}, "backtest.initial_cash", "valid number"),
        ({"live": {"dead_man_bars": 0}}, "live.dead_man_bars", "greater than or equal to 1"),
        ({"display_tz": "Mars/Olympus"}, "display_tz", "unknown time zone 'Mars/Olympus'"),
        ({"backtest": {"end": "2021-12-31"}}, "backtest", "backtest.end (2021-12-31) must be"),
        ({"surprise": 1}, "surprise", "Extra inputs are not permitted"),
    ],
)
def test_bad_values_name_the_field(override: dict[str, Any], field: str, reason: str) -> None:
    raw = run_config_dict("synthetic", **override)
    with pytest.raises(ConfigError) as info:
        parse_run_config(raw, source="unit.yaml")
    message = str(info.value)
    assert message.startswith("invalid config (unit.yaml):")
    assert re.search(rf"^  {re.escape(field)}: .*{re.escape(reason)}", message, re.M), message


def test_missing_required_sections_are_named() -> None:
    with pytest.raises(ConfigError) as info:
        parse_run_config({"market": "crypto"})
    message = str(info.value)
    assert "  strategy: Field required" in message
    assert "  backtest: Field required" in message
    assert "(<dict>)" in message


def test_load_run_config_file_errors(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="config file not found"):
        load_run_config(tmp_path / "nope.yaml")
    with pytest.raises(ConfigError, match="could not parse YAML"):
        load_run_config(write(tmp_path / "broken.yaml", "market: [crypto\n"))
    with pytest.raises(ConfigError, match="must be a mapping at the top level"):
        load_run_config(write(tmp_path / "list.yaml", "- market: crypto\n"))
    with pytest.raises(ConfigError, match=r"risk\.max_daily_loss"):
        load_run_config(write(tmp_path / "bad.yaml", MINIMAL_YAML + "risk:\n  max_daily_loss: 3\n"))


def test_assignment_is_validated() -> None:
    cfg = make_run_config()
    with pytest.raises(pydantic.ValidationError, match="max_drawdown"):
        cfg.risk.max_drawdown = 5.0
    with pytest.raises(pydantic.ValidationError):
        cfg.timeframe = "7m"  # type: ignore[assignment]


# --------------------------------------------------------------------------- defaults and derived


def test_equities_default_to_two_bps_unless_fees_are_set() -> None:
    assert make_run_config("synthetic").backtest.fees.rate_bps == 10.0
    assert make_run_config("fixtures_equities").backtest.fees.rate_bps == 2.0
    explicit = make_run_config("fixtures_equities", backtest={"fees": {"rate_bps": 7.5}})
    assert explicit.backtest.fees.rate_bps == 7.5


@pytest.mark.parametrize(
    ("market", "timeframe", "bars"),
    [
        ("crypto", "1d", 365.0),
        ("crypto", "1h", 8_760.0),
        ("crypto", "4h", 2_190.0),
        ("crypto", "1m", 525_600.0),
        ("equities", "1d", 252.0),
        ("equities", "1h", 1_638.0),
        ("equities", "15m", 6_552.0),
    ],
)
def test_annualisation_factor(market: str, timeframe: str, bars: float) -> None:
    assert annualisation_factor(market, timeframe) == pytest.approx(bars)


def test_bar_seconds_annualisation_and_window_instants() -> None:
    cfg = make_run_config(timeframe="4h")
    assert cfg.bar_seconds == TIMEFRAME_SECONDS["4h"] == 14_400
    assert cfg.annualisation == pytest.approx(2_190.0)
    bt = BacktestConfig(start=date(2024, 1, 1), end=date(2024, 6, 30))
    assert bt.start_ts == datetime(2024, 1, 1, tzinfo=UTC)
    assert bt.end_ts == datetime(2024, 6, 30, 23, 59, 59, tzinfo=UTC)
    with pytest.raises(pydantic.ValidationError, match="must be after"):
        BacktestConfig(start=date(2024, 1, 1), end=date(2024, 1, 1))


def test_heartbeat_file_defaults_under_state_dir() -> None:
    assert LiveConfig().heartbeat_file == Path("state") / "heartbeat.json"
    assert LiveConfig(state_dir=Path("s2")).heartbeat_file == Path("s2") / "heartbeat.json"
    assert LiveConfig(heartbeat_path=Path("hb.json")).heartbeat_file == Path("hb.json")


# --------------------------------------------------------------------------- strategy params


def test_params_for_never_returns_another_strategys_params() -> None:
    block = StrategyConfig(
        name="sma_cross",
        params={"fast": 10, "slow": 30},
        params_by_name={"boll_revert": {"window": 20}},
    )
    assert block.params_for("sma_cross") == {"fast": 10, "slow": 30}
    assert block.params_for("boll_revert") == {"window": 20}
    assert block.params_for("xs_rank") == {}
    copy = block.params_for("sma_cross")
    copy["fast"] = 99
    assert block.params["fast"] == 10  # a copy, never the config's own dict


def test_conflicting_param_blocks_are_refused() -> None:
    with pytest.raises(pydantic.ValidationError, match="disagree"):
        StrategyConfig(
            name="sma_cross",
            params={"fast": 10},
            params_by_name={"sma_cross": {"fast": 12}},
        )
    agree = StrategyConfig(
        name="sma_cross", params={"fast": 10}, params_by_name={"sma_cross": {"fast": 10}}
    )
    assert agree.params_for("sma_cross") == {"fast": 10}


def test_with_strategy_switches_params_and_leaves_the_original() -> None:
    cfg = make_run_config(
        strategy={
            "name": "sma_cross",
            "params": {"fast": 10, "slow": 30},
            "params_by_name": {"boll_revert": {"window": 15}},
        }
    )
    other = cfg.with_strategy("boll_revert")
    assert (other.strategy.name, other.strategy.params) == ("boll_revert", {"window": 15})
    assert other.strategy.params_by_name == {"boll_revert": {"window": 15}}
    assert (cfg.strategy.name, cfg.strategy.params) == ("sma_cross", {"fast": 10, "slow": 30})
    assert cfg.with_strategy("xs_rank").strategy.params == {}


# --------------------------------------------------------------------------- fingerprints (D29)


if sys.platform == "win32":
    _NativePath = WindowsPath
else:
    _NativePath = PosixPath


class _WindowsStylePath(_NativePath):
    """A path that prints with backslashes, as ``WindowsPath`` does on Windows, on every OS.

    It derives from the platform's concrete path class: ``PosixPath`` cannot be created on Windows.
    """

    def __str__(self) -> str:
        return super().__str__().replace("/", "\\")

    def as_posix(self) -> str:
        return super().__str__().replace("\\", "/")


def _as_on_windows(cfg: RunConfig) -> RunConfig:
    """The same config as Windows holds it: every path field renders with backslashes."""
    win = cfg.model_copy(deep=True)
    for owner, name in (
        (win.data, "cache_dir"),
        (win.data, "manifest_path"),
        (win.live, "state_dir"),
        (win, "reports_dir"),
        (win, "artifacts_dir"),
    ):
        object.__setattr__(owner, name, _WindowsStylePath(getattr(owner, name)))
    return win


def test_d29_same_config_same_run_id_and_dump_with_windows_paths() -> None:
    cfg = make_run_config(backtest={"start": "2022-01-01", "end": "2022-03-31"})
    win = _as_on_windows(cfg)
    # The trap D29 fell into: the platform's own JSON dump writes Windows paths with
    # backslashes, so it differs from the portable form (on Linux it also differs from cfg's).
    assert win.model_dump(mode="json")["data"]["cache_dir"] == "data\\cache"
    assert win.model_dump(mode="json") != win.portable_dump()
    # Every config dump that leaves the process is platform-neutral.
    assert win.portable_dump() == cfg.portable_dump()
    assert win.portable_dump()["data"]["cache_dir"] == "data/cache"
    assert "\\" not in json.dumps(win.portable_dump())
    assert win.canonical_json() == cfg.canonical_json()
    assert win.fingerprint() == cfg.fingerprint()
    assert run_id_for(win, "sma_cross") == run_id_for(cfg, "sma_cross")
    # On POSIX the portable dump is byte-identical to the old native one, so no run id moved.
    # (A POSIX-only claim: on Windows the native dump is the backslash form D29 replaced.)
    if sys.platform != "win32":
        assert cfg.portable_dump() == cfg.model_dump(mode="json")
    portable = json.dumps(cfg.portable_dump(), sort_keys=True).encode()
    digest = hashlib.sha256(portable).hexdigest()[:8]
    assert run_id_for(cfg, "sma_cross").endswith(f"-{digest}")
    # The backtest result carries the same config section on both platforms.
    frames = synthetic_frames(
        ["SYN1/USDT", "SYN2/USDT"], n=90, start=datetime(2022, 1, 1, tzinfo=UTC)
    )
    ours = run_backtest(cfg, frames=frames)
    theirs = run_backtest(win, frames=frames)
    assert theirs.config == ours.config == cfg.portable_dump()
    assert theirs.run_id == ours.run_id


def test_run_id_ignores_now_and_tracks_the_config() -> None:
    cfg = make_run_config()
    rid = run_id_for(cfg, "sma_cross")
    assert re.fullmatch(r"sma_cross-crypto-20220101-20221231-[0-9a-f]{8}", rid)
    assert run_id_for(cfg, "sma_cross", now=datetime(2030, 1, 1, tzinfo=UTC)) == rid
    assert run_id_for(make_run_config(risk={"max_daily_loss": 0.05}), "sma_cross") != rid


def test_fingerprint_is_stable_and_sensitive_to_every_field() -> None:
    a, b = make_run_config(), make_run_config()
    fp = a.fingerprint()
    assert re.fullmatch(r"[0-9a-f]{64}", fp)
    assert b.fingerprint() == fp
    assert fp == hashlib.sha256(a.canonical_json().encode()).hexdigest()
    text = a.canonical_json()
    assert " " not in text and "\n" not in text
    assert list(json.loads(text)) == sorted(json.loads(text))
    for change in (
        {"validation": {"n_windows": 7}},
        {"live": {"cycle_offset_s": 6}},
        {"display_tz": "UTC"},
        {"strategy": {"params": {"fast": 11}}},
    ):
        assert make_run_config(**change).fingerprint() != fp, change


def test_portable_dump_handles_decimals_and_dates() -> None:
    cfg = make_run_config(strategy={"params": {"limit": Decimal("1.50"), "when": date(2024, 1, 2)}})
    params = cfg.portable_dump()["strategy"]["params"]
    assert params == {"limit": "1.50", "when": "2024-01-02"}
    assert json.loads(cfg.canonical_json())["backtest"]["start"] == "2022-01-01"


# --------------------------------------------------------------------------- templates


def test_template_files_map_configs_universes_and_env() -> None:
    files = template_files()
    assert files[".env.example"] == template_dir() / ENV_TEMPLATE
    assert "configs/quickstart_synthetic.yaml" in files
    assert "configs/universes/synthetic_5.yaml" in files
    assert all(p.is_file() for p in files.values())
    assert list(files) == [*sorted(k for k in files if k.startswith("configs/")), ".env.example"]
    assert ".env" in template_files(env_target=".env")


def test_install_templates_is_idempotent_and_never_overwrites_env(tmp_path: Path) -> None:
    written = install_templates(tmp_path)
    assert tmp_path / ".env" in written
    assert (tmp_path / "configs" / "universes" / "crypto_top20.yaml").is_file()
    assert install_templates(tmp_path) == []
    env = tmp_path / ".env"
    env.write_text("KESTREL_DISPLAY_TZ=UTC\n", encoding="utf-8")
    config = tmp_path / "configs" / "quickstart_synthetic.yaml"
    config.write_text("# edited\n", encoding="utf-8")
    again = install_templates(tmp_path, overwrite=True)
    assert env not in again and env.read_text(encoding="utf-8") == "KESTREL_DISPLAY_TZ=UTC\n"
    assert config in again and config.read_text(encoding="utf-8") != "# edited\n"


def test_template_dir_missing_is_a_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Files:
        def joinpath(self, name: str) -> str:
            return "/nonexistent/kestrel/_templates"

    monkeypatch.setattr(importlib.resources, "files", lambda _pkg: _Files())
    with pytest.raises(ConfigError, match="packaged templates not found"):
        template_dir()


# --------------------------------------------------------------------------- secrets


def test_secrets_never_appear_in_repr_or_str(monkeypatch: pytest.MonkeyPatch) -> None:
    key, secret, token = fake_value("id"), fake_value("secret"), fake_value("tg")
    monkeypatch.setenv("APCA_API_KEY_ID", key)
    monkeypatch.setenv("APCA_API_SECRET_KEY", secret)
    monkeypatch.setenv("KESTREL_TELEGRAM_TOKEN", token)
    s = Secrets()
    for text in (repr(s), str(s), repr(s.apca_api_key_id), str(s.model_dump())):
        for value in (key, secret, token):
            assert value not in text
    assert s.apca_api_key_id is not None and s.apca_api_key_id.get_secret_value() == key
    assert repr(s).startswith("Secrets({") and "'apca_api_key_id': True" in repr(s)


def test_presence_reports_only_secret_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", fake_value("oa"))
    monkeypatch.setenv("KESTREL_CCXT_API_KEY", "   ")  # blank counts as absent
    monkeypatch.setenv("KESTREL_TELEGRAM_CHAT_ID", "12345")
    s = Secrets()
    presence = s.presence()
    assert presence["openai_api_key"] is True
    assert presence["kestrel_ccxt_api_key"] is False
    assert s.kestrel_ccxt_api_key is None
    assert "kestrel_telegram_chat_id" not in presence  # an id, not a secret
    assert "kestrel_display_tz" not in presence
    assert set(presence) == {
        "apca_api_key_id",
        "apca_api_secret_key",
        "kestrel_ccxt_api_key",
        "kestrel_ccxt_secret",
        "kestrel_telegram_token",
        "anthropic_api_key",
        "openai_api_key",
        "kestrel_news_api_key",
    }
    assert s.has("kestrel_telegram_chat_id") and not s.has("anthropic_api_key")
    assert not s.has("no_such_field")
    assert s.kestrel_ccxt_exchange == "binance" and s.kestrel_display_tz == "Asia/Bangkok"


def test_secrets_load_reads_env_file_and_environment_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from_file, from_env = fake_value("file"), fake_value("env")
    env_file = write(
        tmp_path / "custom.env",
        f"KESTREL_NEWS_API_KEY={from_file}\nANTHROPIC_API_KEY={from_file}\nKESTREL_INTEGRATION=1\n",
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", from_env)
    s = Secrets.load(env_file)
    assert s.kestrel_news_api_key is not None
    assert s.kestrel_news_api_key.get_secret_value() == from_file
    assert s.anthropic_api_key is not None
    assert s.anthropic_api_key.get_secret_value() == from_env
    assert s.integration_tests_enabled
    assert not Secrets.load(None).integration_tests_enabled
    assert Secrets.load(tmp_path / "absent.env").presence()["kestrel_news_api_key"] is False


def test_secrets_never_read_dotenv_implicitly() -> None:
    write(Path(".env"), f"OPENAI_API_KEY={fake_value('dotenv')}\n")  # the test's own folder
    assert Secrets().openai_api_key is None
    assert Secrets.load().openai_api_key is not None  # load() reads .env by default
    Path(".env").unlink()


def test_packaged_env_template_holds_names_only() -> None:
    s = Secrets.load(template_dir() / ENV_TEMPLATE)
    assert not any(s.presence().values())
    assert not s.integration_tests_enabled


def test_secrets_never_appear_in_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key, secret = fake_value("logid"), fake_value("logsecret")
    monkeypatch.setenv("APCA_API_KEY_ID", key)
    monkeypatch.setenv("KESTREL_CCXT_SECRET", secret)
    s = Secrets()
    configure_logging(tmp_path / "logs", console=False)
    log = get_logger("tests.config")
    log.info("doctor", secrets=s, key=s.apca_api_key_id, detail=repr(s))
    log.info("raw", note=f"ccxt secret={secret}", headers={"apikey": key})
    configure_logging(None, console=False)  # closes the file
    text = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "logs").glob("*.jsonl"))
    assert "doctor" in text and "raw" in text
    assert key not in text and secret not in text


def test_d33_to_yaml_writes_windows_paths_with_slashes() -> None:
    # The YAML kestrel prints before a run is the same file on Windows and Linux.
    cfg = make_run_config()
    win = _as_on_windows(cfg)
    assert win.to_yaml() == cfg.to_yaml()
    assert yaml.safe_load(win.to_yaml())["data"]["cache_dir"] == "data/cache"
