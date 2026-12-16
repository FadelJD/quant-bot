"""Universe definitions: static symbol lists in YAML, dated, with the survivorship caveat.

A universe file has four keys::

    market: crypto            # crypto or equities
    as_of: "2026-11-05"       # ISO date the list was drawn up
    note: "..."               # provenance and caveats (may be empty)
    symbols: [BTC/USDT, ...]  # BASE/QUOTE for crypto, a ticker for equities

A static list chosen today has survivorship bias: symbols that died before ``as_of`` are missing.
Point-in-time universes are a v2 item.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import yaml

from kestrel.errors import ConfigError

MARKETS: tuple[str, ...] = ("crypto", "equities")
REQUIRED_KEYS: tuple[str, ...] = ("market", "as_of", "note", "symbols")
SYMBOL_FORMATS: dict[str, re.Pattern[str]] = {
    "crypto": re.compile(r"^[A-Z0-9]{1,20}/[A-Z0-9]{2,10}$"),
    "equities": re.compile(r"^[A-Z]{1,5}([.-][A-Z]{1,2})?$"),
}
"""``BASE/QUOTE`` in capitals for crypto (``BTC/USDT``); a ticker for equities (``BRK.B``)."""


@dataclass(frozen=True)
class Universe:
    """A named list of symbols for one market."""

    name: str
    market: str
    as_of: str
    symbols: tuple[str, ...]
    note: str = ""


def check_symbols(market: str, symbols: tuple[str, ...] | list[str]) -> list[str]:
    """Symbols that do not match the market's format.

    Args:
        market: ``crypto`` or ``equities``.
        symbols: Symbols to check.

    Returns:
        The offending symbols, in order (empty when all match).

    Raises:
        ConfigError: If the market is unknown.
    """
    pattern = SYMBOL_FORMATS.get(market)
    if pattern is None:
        raise ConfigError(f"unknown market {market!r}; expected one of {list(MARKETS)}")
    return [s for s in symbols if not pattern.fullmatch(s)]


def _validated(name: str, where: str, market: str, symbols: tuple[str, ...]) -> None:
    if not symbols:
        raise ConfigError(f"universe {where} has no symbols")
    if len(set(symbols)) != len(symbols):
        raise ConfigError(f"universe {where} has duplicate symbols")
    bad = check_symbols(market, symbols)
    if bad:
        form = "BASE/QUOTE, e.g. BTC/USDT" if market == "crypto" else "a ticker, e.g. AAPL"
        raise ConfigError(f"universe {name!r}: {', '.join(bad)} not in {market} format ({form})")


def load_universe(name: str, universe_dir: Path | str = "configs/universes") -> Universe:
    """Load ``<universe_dir>/<name>.yaml``.

    Args:
        name: Universe key, e.g. ``crypto_top20``.
        universe_dir: Directory of universe YAML files.

    Returns:
        The :class:`Universe`.

    Raises:
        ConfigError: If the file is missing or malformed, ``as_of`` is not an ISO date, or a
            symbol does not match the market's format.
    """
    path = Path(universe_dir) / f"{name}.yaml"
    if not path.exists():
        raise ConfigError(f"universe {name!r} not found at {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ConfigError(f"universe {path} must be a mapping")
    missing = [k for k in REQUIRED_KEYS if k not in raw]
    if missing:
        raise ConfigError(f"universe {path} must define {list(REQUIRED_KEYS)}; missing {missing}")
    market = str(raw["market"])
    if market not in MARKETS:
        raise ConfigError(f"universe {path}: market must be one of {list(MARKETS)}")
    as_of = raw["as_of"]
    try:
        as_of_text = as_of.isoformat() if isinstance(as_of, date) else str(as_of)
        date.fromisoformat(as_of_text)
    except ValueError as exc:
        raise ConfigError(f"universe {path}: as_of {as_of!r} is not an ISO date") from exc
    if not isinstance(raw["symbols"], list):
        raise ConfigError(f"universe {path}: symbols must be a list")
    symbols = tuple(str(s) for s in raw["symbols"])
    _validated(name, str(path), market, symbols)
    return Universe(
        name=name,
        market=market,
        as_of=as_of_text,
        symbols=symbols,
        note=str(raw["note"] or ""),
    )


def universe_from_symbols(name: str, market: str, symbols: list[str]) -> Universe:
    """Build an in-memory universe (tests and the synthetic data source).

    Not format-checked, so tests can use placeholder symbols; :func:`check_symbols` is there for
    callers that want the check.
    """
    return Universe(name=name, market=market, as_of="", symbols=tuple(symbols))
