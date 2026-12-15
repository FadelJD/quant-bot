"""Load per-symbol trading rules from ``market_meta.json`` (format frozen in ``kestrel.types``).

The data lane (02a) writes the file next to the fixtures; the backtester reads lot step and
minimum notional from it. When the file is absent every symbol gets the conservative per-market
defaults of :func:`kestrel.types.default_meta`, so a missing file never stops a backtest.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from kestrel.errors import ConfigError
from kestrel.types import (
    MARKET_META_SCHEMA_VERSION,
    MarketMeta,
    MarketMetaEntry,
    default_meta,
    market_meta_from_entry,
)

META_FILE_NAME = "market_meta.json"
"""File name the fixture scripts write and :func:`load_market_meta` looks for in a directory."""

_ENTRY_FIELDS = ("min_notional", "lot_step", "tick_size", "taker_fee")


def _entry(path: Path, symbol: str, raw: Any) -> MarketMetaEntry:
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: symbols.{symbol} must be an object")
    market = raw.get("market")
    if market not in ("crypto", "equities"):
        raise ConfigError(f"{path}: symbols.{symbol}.market must be 'crypto' or 'equities'")
    values: dict[str, float] = {}
    for name in _ENTRY_FIELDS:
        value = raw.get(name)
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ConfigError(f"{path}: symbols.{symbol}.{name} must be a number")
        if not math.isfinite(value) or value < 0:
            raise ConfigError(f"{path}: symbols.{symbol}.{name} must be finite and >= 0")
        values[name] = float(value)
    return MarketMetaEntry(
        market=market,
        min_notional=values["min_notional"],
        lot_step=values["lot_step"],
        tick_size=values["tick_size"],
        taker_fee=values["taker_fee"],
    )


def load_market_meta(
    path: Path | str | None,
    *,
    symbols: Iterable[str] = (),
    market: str = "crypto",
) -> dict[str, MarketMeta]:
    """Read ``market_meta.json`` and fill in defaults for symbols it does not list.

    Args:
        path: The JSON file, or a directory holding ``market_meta.json``, or ``None``. A path
            that does not exist means "no file".
        symbols: Symbols the caller needs; any not in the file get ``default_meta(symbol,
            market)``.
        market: Market used for the defaults (``crypto`` or ``equities``).

    Returns:
        Symbol -> :class:`MarketMeta` for every symbol in the file plus every requested symbol,
        in sorted order.

    Raises:
        ConfigError: If the file exists but is not valid JSON, has another schema version, or an
            entry is malformed. The message names the file and the field.
    """
    out: dict[str, MarketMeta] = {}
    file = Path(path) if path is not None else None
    if file is not None and file.is_dir():
        file = file / META_FILE_NAME
    if file is not None and file.is_file():
        try:
            raw = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"{file}: not readable as JSON ({exc})") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"{file}: top level must be an object")
        version = raw.get("schema_version")
        if version != MARKET_META_SCHEMA_VERSION:
            raise ConfigError(
                f"{file}: schema_version {version!r} is not {MARKET_META_SCHEMA_VERSION}"
            )
        entries = raw.get("symbols")
        if not isinstance(entries, dict):
            raise ConfigError(f"{file}: symbols must be an object keyed by symbol")
        for sym in sorted(entries):
            out[str(sym)] = market_meta_from_entry(str(sym), _entry(file, str(sym), entries[sym]))
    for sym in sorted(set(symbols)):
        if sym not in out:
            out[sym] = default_meta(sym, market)
    return dict(sorted(out.items()))
