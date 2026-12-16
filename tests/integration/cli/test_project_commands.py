"""``kestrel init``, ``doctor``, ``config`` and the listings, run in process from a fresh project
folder (spec 14 and 15). Nothing reaches the network: ``doctor`` runs ``--offline``."""

from __future__ import annotations

from pathlib import Path

import pytest

from kestrel import wiring
from kestrel.config import Secrets
from kestrel.features import feature_table
from kestrel.strategies import STRATEGIES
from tests.helpers import run_cli
from tests.integration.cli.cliutil import QUICKSTART, fails, jok, ok, one_document


def test_init_writes_the_project_and_never_overwrites_env(tmp_path: Path) -> None:
    folder = tmp_path / "fresh"
    first = ok("init", "--path", folder)
    assert "wrote configs/quickstart_synthetic.yaml" in first.stdout
    assert "next: kestrel backtest --config configs/quickstart_synthetic.yaml" in first.stdout
    for rel in (".env", QUICKSTART, "configs/paper_crypto.yaml", "reports/doctor.json"):
        assert (folder / rel).is_file(), rel
    for rel in ("configs/universes", "data/cache", "state", "reports", "logs"):
        assert (folder / rel).is_dir(), rel
    env_lines = [
        line
        for line in (folder / ".env").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    secret_names = {
        field.alias
        for field in Secrets.model_fields.values()
        if "SecretStr" in str(field.annotation)
    }
    secrets = [line for line in env_lines if line.split("=", 1)[0] in secret_names]
    assert len(secrets) == len(secret_names)  # every key is listed, by name only
    assert all(line.split("=", 1)[1].strip() == "" for line in secrets)
    env = folder / ".env"
    env.write_text(env.read_text(encoding="utf-8") + "# owner edit\n", encoding="utf-8")
    owned = env.read_bytes()
    again = jok("init", "--path", folder)
    assert again["written"] == [] and again["kept"] > 0
    assert again["doctor"]["python_ok"] is True
    assert "kept" in ok("init", "--path", folder).stdout
    (folder / QUICKSTART).write_text("# edited\n", encoding="utf-8")
    forced = jok("init", "--path", folder, "--force")
    assert QUICKSTART in forced["written"] and ".env" not in forced["written"]
    assert (folder / QUICKSTART).read_text(encoding="utf-8") != "# edited\n"
    assert env.read_bytes() == owned


def test_doctor_reports_key_presence_never_values(
    kestrel_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    value = "-".join(["placeholder", "not", "a", "key", "0042"])
    monkeypatch.setenv("ANTHROPIC_API_KEY", value)
    result = ok("doctor", "--offline", "--json")
    doc = one_document(result.stdout)
    assert doc["secrets_present"]["anthropic_api_key"] is True
    assert value not in result.stdout + result.stderr
    for key in ("paper_endpoints", "cache_mb", "disk_free_gb", "ml_extra", "lock", "state",
                "ai", "news", "ai_spend", "python_ok", "version"):  # fmt: skip
        assert key in doc, key
    assert all(p["detail"] == "not probed (offline)" for p in doc["paper_endpoints"])
    human = ok("doctor", "--offline", "--config", "configs/paper_crypto.yaml")
    assert "keys (values are never shown)" in human.stdout
    assert "anthropic_api_key" in human.stdout and value not in human.stdout
    for title in ("kestrel doctor", "paper endpoints", "lock", "state", "integrations"):
        assert title in human.stdout
    shown = ok("doctor", "--offline", "--config", QUICKSTART, "--show-config", "--json")
    assert shown.stderr.startswith("# resolved config, fingerprint ")
    assert one_document(shown.stdout)["adapter"] == "mock"


def test_config_show_resolves_the_strategy_block(kestrel_project: Path) -> None:
    shown = jok("config", "show", "--config", "configs/paper_crypto.yaml", "--strategy",
                "boll_revert")  # fmt: skip
    cfg = wiring.resolve_config(
        kestrel_project / "configs/paper_crypto.yaml", strategy="boll_revert"
    )
    assert shown["fingerprint"] == cfg.fingerprint()
    block = shown["config"]["strategy"]["params_by_name"]["boll_revert"]
    assert shown["config"]["strategy"]["params"] == block
    human = ok("config", "show", "--config", QUICKSTART).stdout
    assert human.startswith("# resolved config, fingerprint ") and "params_by_name" in human


def test_config_validate_flags_a_broken_config(kestrel_project: Path) -> None:
    good = jok("config", "validate")
    assert good["ok"] is True and len(good["configs"]) == 5
    assert all(problems == [] for problems in good["configs"].values())
    text = (kestrel_project / QUICKSTART).read_text(encoding="utf-8")
    broken = kestrel_project / "configs" / "broken.yaml"
    broken.write_text(
        text.replace(
            "sma_cross: { fast: 10, slow: 30 }", "sma_cross: { fast: 10, slow: 30, x: 1 }"
        ),
        encoding="utf-8",
    )
    result = fails(1, "config", "validate", "--config", "configs/broken.yaml")
    assert "FAIL configs/broken.yaml" in result.stdout
    doc = one_document(fails(1, "config", "validate", "--json").stdout)
    assert doc["ok"] is False and doc["configs"]["configs/broken.yaml"]
    assert "ok   configs/paper_crypto.yaml" in fails(1, "config", "validate").stdout
    backtest = fails(1, "backtest", "--config", "configs/broken.yaml")
    assert backtest.stderr.startswith("error: ") and backtest.stderr.count("\n") == 1


def test_config_validate_without_configs_is_a_user_error(tmp_path: Path) -> None:
    result = fails(1, "config", "validate")
    assert "run `kestrel init` first" in result.stderr


def test_listings_match_the_registries(
    kestrel_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    features = jok("features", "list")
    assert len(features) == len(feature_table())
    human = ok("features", "list").stdout
    assert all(row["family"] in human for row in features)
    strategies = jok("strategies", "list")
    assert [r["name"] for r in strategies] == sorted(STRATEGIES)
    assert all(isinstance(r["available"], bool) for r in strategies)
    schema = jok("strategies", "schema", "sma_cross")
    assert {"fast", "slow"} <= set(schema["properties"])
    plain = ok("strategies", "schema", "boll_revert")
    assert one_document(plain.stdout)["properties"]["window"]
    fails(1, "strategies", "schema", "nope")
    rows = [{"name": "xs_rank", "description": "needs [ml]: [bold]x", "available": False,
             "extra": "ml"}]  # fmt: skip
    monkeypatch.setattr(wiring, "strategies_rows", lambda: rows)
    out = run_cli("strategies", "list").stdout
    assert "needs [ml]: [bold]x" in out and "no (needs [ml])" in out  # markup never eaten


def test_strategy_schema_problems_go_to_stderr(
    kestrel_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        wiring, "strategy_schema", lambda name: ({"title": name}, ["fast has no description"])
    )
    result = ok("strategies", "schema", "sma_cross")
    assert one_document(result.stdout) == {"title": "sma_cross"}
    assert result.stderr.strip() == "warning: fast has no description"


def test_d33_config_show_json_writes_paths_with_slashes(
    kestrel_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The config printed next to the (portable) fingerprint is the same on Windows and Linux.
    from tests.unit.core.test_config import _as_on_windows

    real = wiring.resolve_config
    native = jok("config", "show", "--config", QUICKSTART)
    monkeypatch.setattr(wiring, "resolve_config", lambda *a, **k: _as_on_windows(real(*a, **k)))
    shown = jok("config", "show", "--config", QUICKSTART)
    assert shown == native
    assert shown["config"]["data"]["cache_dir"] == "data/cache"
