"""``kestrel data fetch`` and ``kestrel data check`` (spec 14; D10: ``data check`` reads the
configured cache, never a synthetic stand-in, and never fetches)."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from kestrel.data.service import DataService
from tests.integration.cli.cliutil import fails, jok, ok, one_document, write_short_config

ALT = "configs/alt_cache.yaml"


@pytest.fixture
def alt_config(kestrel_project: Path) -> str:
    """The short config with its own cache folder and manifest (not ``data/cache``)."""
    return write_short_config(
        kestrel_project,
        ALT,
        **{
            "  source: synthetic": (
                "  source: synthetic\n  cache_dir: alt/cache\n  manifest_path: alt/manifest.json"
            )
        },
    )


def test_data_fetch_fills_the_cache_once(kestrel_project: Path, alt_config: str) -> None:
    first = ok("data", "fetch", "--config", alt_config)
    assert "SYN1/USDT: 366 bars 2024-01-01 to 2024-12-31" in first.stdout
    assert "fetches: 2" in first.stdout
    assert "fetch" in first.stderr  # logs go to stderr (D26), never stdout
    second = jok("data", "fetch", "--config", alt_config)
    assert second["fetches"] == 0 and second["cache_dir"] == "alt/cache"
    assert [s["bars"] for s in second["series"]] == [366, 366]
    assert sorted((kestrel_project / "alt" / "cache").rglob("*.parquet"))
    assert not list((kestrel_project / "data" / "cache").rglob("*.parquet"))
    assert list((kestrel_project / "logs").glob("kestrel-*.jsonl"))


def test_data_fetch_from_flags_without_a_config(kestrel_project: Path) -> None:
    out = jok(
        "data", "fetch", "--market", "crypto", "--universe", "synthetic_5", "--timeframe", "1d",
        "--source", "synthetic", "--from", "2024-01-01", "--to", "2024-01-31",
    )  # fmt: skip
    assert out["universe"] == "synthetic_5" and out["source"] == "synthetic"
    assert out["fetches"] == 5 and all(s["bars"] == 31 for s in out["series"])
    shown = ok("data", "fetch", "--universe", "synthetic_5", "--source", "synthetic",
               "--from", "2024-01-01", "--to", "2024-01-31", "--show-config")  # fmt: skip
    assert shown.stdout.startswith("# resolved config") and "fetches: 0" in shown.stdout
    wrong = fails(1, "data", "fetch", "--market", "equities", "--universe", "synthetic_5",
                  "--source", "synthetic", "--to", "2024-01-31")  # fmt: skip
    assert "is a crypto universe, not equities" in wrong.stderr


def test_d10_data_check_reads_the_configured_cache(kestrel_project: Path, alt_config: str) -> None:
    """D10: ``data check`` built a synthetic service instead of reading the config's cache."""
    ok("data", "fetch", "--config", alt_config)
    checked = jok("data", "check", "--config", alt_config)
    assert checked["ok"] is True and checked["problems"] == []
    assert checked["cache_dir"] == "alt/cache" and checked["manifest"] == "alt/manifest.json"
    assert {r["symbol"] for r in checked["rows"]} == {"SYN1/USDT", "SYN2/USDT"}
    assert all(r["status"] == "ok" and r["rows"] == 366 for r in checked["rows"])
    default = jok("data", "check", "--config", "configs/quickstart_synthetic.yaml")
    assert default["cache_dir"] == "data/cache" and default["rows"] == []  # nothing fetched
    assert not list((kestrel_project / "data" / "cache").rglob("*.parquet"))
    human = ok("data", "check", "--config", alt_config).stdout
    assert "cache check: alt/cache" in human and "crypto/SYN1/USDT/1d" in human
    assert "no cached series in data/cache" in ok("data", "check").stdout


def test_data_check_cross_checks_another_source(kestrel_project: Path, alt_config: str) -> None:
    """I10: closes compared with a second public source (here the synthetic one, offline)."""
    ok("data", "fetch", "--config", alt_config)
    out = jok("data", "check", "--config", alt_config, "--against", "synthetic",
              "--from", "2024-02-01", "--to", "2024-03-31")  # fmt: skip
    assert len(out["cross_check"]) == 2
    assert all(c["divergent"] == 0 and c["compared"] == 60 for c in out["cross_check"])
    human = ok("data", "check", "--config", alt_config, "--against", "synthetic").stdout
    assert "cross-source check (I10)" in human


def test_data_check_exits_2_on_a_corrupted_file(kestrel_project: Path, alt_config: str) -> None:
    ok("data", "fetch", "--config", alt_config)
    victim = sorted((kestrel_project / "alt" / "cache").rglob("*.parquet"))[0]
    victim.write_bytes(victim.read_bytes()[:-8] + b"corrupt!")
    human = fails(2, "data", "check", "--config", alt_config)
    assert "problem: " in human.stdout
    assert "data problem(s); see above" in human.stderr
    doc = one_document(fails(2, "data", "check", "--config", alt_config, "--json").stdout)
    assert doc["ok"] is False and len(doc["problems"]) == 1
    assert sorted(r["status"] for r in doc["rows"]) == ["ok", "unreadable"]


def test_data_check_exits_2_when_a_file_differs_from_its_manifest(
    kestrel_project: Path, alt_config: str
) -> None:
    ok("data", "fetch", "--config", alt_config)
    victim = sorted((kestrel_project / "alt" / "cache").rglob("*.parquet"))[0]
    frame = pd.read_parquet(victim)
    frame.iloc[5, frame.columns.get_loc("close")] *= 1.01  # still valid bars, other bytes
    frame.to_parquet(victim)
    doc = one_document(fails(2, "data", "check", "--config", alt_config, "--json").stdout)
    assert sorted(r["status"] for r in doc["rows"]) == ["hash_mismatch", "ok"]


def test_data_check_survives_a_check_that_raises(
    kestrel_project: Path, alt_config: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cache whose check stops on one bad file still reports every series, one by one."""
    ok("data", "fetch", "--config", alt_config)
    files = sorted((kestrel_project / "alt" / "cache").rglob("*.parquet"))
    files[0].write_bytes(b"PAR1 not parquet")

    def stops(self: DataService) -> list[dict[str, object]]:
        raise ValueError("Parquet magic bytes not found")

    monkeypatch.setattr(DataService, "check", stops)
    doc = one_document(fails(2, "data", "check", "--config", alt_config, "--json").stdout)
    statuses = sorted(r["status"] for r in doc["rows"])
    assert statuses == ["ok", "unreadable"]
    assert any("unreadable" in p for p in doc["problems"])
