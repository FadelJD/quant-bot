"""A ``RunConfig`` builder: a small preset plus nested overrides, validated by kestrel itself.

Dict values merge into the preset key by key; anything else replaces::

    cfg = make_run_config("fixtures_equities", risk={"max_daily_loss": 0.05})
    cfg = make_run_config(strategy={"name": "boll_revert"}, backtest={"end": "2022-03-31"})

Presets name only what they need and leave every other field at the model's default. The
strategy is named without parameters, so it runs its own defaults unless a test sets
``strategy.params``. Relative paths (``data/cache``, ``reports``, ``state``) resolve inside the
test's own working folder; ``universe_dir`` points at the packaged universes.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from kestrel.config import RunConfig, parse_run_config
from tests.helpers.paths import FIXTURES_DIR, universes_dir

PRESETS: dict[str, dict[str, Any]] = {
    "synthetic": {
        "market": "crypto",
        "timeframe": "1d",
        "universe": "synthetic_5",
        "data": {"source": "synthetic"},
        "strategy": {"name": "sma_cross"},
        "backtest": {"start": "2022-01-01", "end": "2022-12-31"},
    },
    "fixtures_crypto": {
        "market": "crypto",
        "timeframe": "1d",
        "universe": "fixtures_crypto_5",
        "data": {"source": "fixtures", "fixtures_dir": FIXTURES_DIR.as_posix()},
        "strategy": {"name": "sma_cross"},
        "backtest": {"start": "2024-01-01", "end": "2025-12-31"},
    },
    "fixtures_equities": {
        "market": "equities",
        "timeframe": "1d",
        "universe": "fixtures_equities_10",
        "data": {"source": "fixtures", "fixtures_dir": FIXTURES_DIR.as_posix()},
        "strategy": {"name": "sma_cross"},
        "backtest": {"start": "2024-01-01", "end": "2025-12-31"},
    },
}
"""``synthetic``: 5 synthetic pairs, 2022 daily, no files needed. ``fixtures_*``: the committed
fixtures, 2024 to 2025 daily."""


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """``base`` with ``override`` applied: dicts merge key by key, other values replace."""
    out = copy.deepcopy(dict(base))
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), Mapping):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def run_config_dict(preset: str = "synthetic", **overrides: Any) -> dict[str, Any]:
    """The raw mapping :func:`make_run_config` validates (to write YAML for a CLI test).

    Raises:
        KeyError: For an unknown preset, naming the ones that exist.
    """
    if preset not in PRESETS:
        raise KeyError(f"unknown preset {preset!r}; have {sorted(PRESETS)}")
    base = {"universe_dir": universes_dir().as_posix(), **PRESETS[preset]}
    return deep_merge(base, overrides)


def make_run_config(preset: str = "synthetic", **overrides: Any) -> RunConfig:
    """A validated :class:`~kestrel.config.RunConfig` from a preset and overrides.

    Raises:
        kestrel.errors.ConfigError: When the result is invalid; the message names the field.
    """
    return parse_run_config(run_config_dict(preset, **overrides), source=f"preset {preset}")


def write_run_config(path: Path, preset: str = "synthetic", **overrides: Any) -> Path:
    """Write :func:`run_config_dict` as YAML to ``path`` (parent folders created); return it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(run_config_dict(preset, **overrides), sort_keys=False)
    path.write_text(text, encoding="utf-8")
    return path
