"""Absolute paths into the repository, so no test depends on the working folder.

Every test runs in its own empty temporary working folder (``tests/conftest.py``), so a relative
path such as ``tests/fixtures`` does not resolve to the repository. Use these constants instead.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
"""The repository root (the folder holding ``pyproject.toml``)."""
TESTS_DIR = REPO_ROOT / "tests"
UNIT_DIR = TESTS_DIR / "unit"
INTEGRATION_DIR = TESTS_DIR / "integration"
FIXTURES_DIR = TESTS_DIR / "fixtures"
"""Committed fixture data: ``crypto/``, ``equities/``, ``market_meta.json`` (owner 02a)."""
SCENARIOS_DIR = FIXTURES_DIR / "scenarios"
"""Scripted ``MockAdapter`` scenarios, one YAML mapping per file (``tests/README.md``)."""
OVERFIT_STRATEGY_FILE = FIXTURES_DIR / "overfit_strategy.py"
"""The deliberately overfit strategy validation must fail (spec section 10)."""


def universes_dir() -> Path:
    """The packaged universe YAML files (``kestrel/_templates/universes``), absolute."""
    from kestrel.config import template_dir

    return template_dir() / "universes"
