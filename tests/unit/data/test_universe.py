"""Universes (``kestrel.data.universe``): dated static lists with the survivorship caveat."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from kestrel.config import template_dir
from kestrel.data.universe import (
    Universe,
    check_symbols,
    load_universe,
    universe_from_symbols,
)
from kestrel.errors import ConfigError

GOOD = "market: crypto\nas_of: '2026-01-01'\nnote: static list\nsymbols: [BTC/USDT, ETH/USDT]\n"


def write(folder: Path, name: str, text: str) -> Path:
    path = folder / f"{name}.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_every_packaged_universe_loads() -> None:
    folder = template_dir() / "universes"
    names = sorted(p.stem for p in folder.glob("*.yaml"))
    assert {
        "crypto_top20",
        "us_large_cap_30",
        "synthetic_5",
        "fixtures_crypto_5",
        "fixtures_equities_10",
    } <= set(names)
    for name in names:
        uni = load_universe(name, folder)
        date.fromisoformat(uni.as_of)
        assert uni.name == name and uni.market in ("crypto", "equities") and uni.symbols
        assert not check_symbols(uni.market, uni.symbols)
    assert len(load_universe("us_large_cap_30", folder).symbols) == 30
    assert "survivorship" in load_universe("crypto_top20", folder).note.lower()


def test_load_a_good_file(tmp_path: Path) -> None:
    write(tmp_path, "mine", GOOD)
    uni = load_universe("mine", tmp_path)
    assert uni == Universe("mine", "crypto", "2026-01-01", ("BTC/USDT", "ETH/USDT"), "static list")
    write(tmp_path, "dated", GOOD.replace("'2026-01-01'", "2026-01-01").replace("static list", ""))
    dated = load_universe("dated", str(tmp_path))
    assert dated.as_of == "2026-01-01" and dated.note == ""  # YAML date and empty note


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("market: crypto\nas_of: '2026-01-01'\nnote: ''\nsymbols: [btcusdt]\n", "btcusdt not in"),
        ("market: equities\nas_of: '2026-01-01'\nnote: ''\nsymbols: [BTC/USDT]\n", "e.g. AAPL"),
        ("market: crypto\nnote: ''\nsymbols: [BTC/USDT]\n", r"missing \['as_of'\]"),
        ("market: crypto\nas_of: soon\nnote: ''\nsymbols: [BTC/USDT]\n", "not an ISO date"),
        ("market: crypto\nas_of: '2026-01-01'\nsymbols: [BTC/USDT]\n", r"missing \['note'\]"),
        ("market: forex\nas_of: '2026-01-01'\nnote: ''\nsymbols: [EUR/USD]\n", "market must be"),
        ("market: crypto\nas_of: '2026-01-01'\nnote: ''\nsymbols: BTC/USDT\n", "must be a list"),
        ("market: crypto\nas_of: '2026-01-01'\nnote: ''\nsymbols: []\n", "has no symbols"),
        (
            "market: crypto\nas_of: '2026-01-01'\nnote: ''\nsymbols: [BTC/USDT, BTC/USDT]\n",
            "duplicate symbols",
        ),
        ("- BTC/USDT\n", "must be a mapping"),
    ],
)
def test_bad_files_are_refused(tmp_path: Path, text: str, message: str) -> None:
    write(tmp_path, "bad", text)
    with pytest.raises(ConfigError, match=message):
        load_universe("bad", tmp_path)


def test_missing_universe_and_symbol_formats(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="universe 'nope' not found"):
        load_universe("nope", tmp_path)
    assert check_symbols("crypto", ["BTC/USDT", "1INCH/USDT", "btc/usdt", "BTCUSDT"]) == [
        "btc/usdt",
        "BTCUSDT",
    ]
    assert check_symbols("equities", ("AAPL", "BRK.B", "BF-B", "GOOGL1", "TOOLONG")) == [
        "GOOGL1",
        "TOOLONG",
    ]
    with pytest.raises(ConfigError, match="unknown market 'forex'"):
        check_symbols("forex", ["EUR/USD"])


def test_in_memory_universes_are_not_format_checked() -> None:
    uni = universe_from_symbols("tmp", "crypto", ["anything", "goes"])
    assert uni.symbols == ("anything", "goes") and uni.as_of == "" and uni.note == ""
