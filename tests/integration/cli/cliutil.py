"""Small helpers for the CLI integration tests (lane 05h): run a command, parse its JSON."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import Result

from tests.helpers import run_cli

QUICKSTART = "configs/quickstart_synthetic.yaml"
SHORT = "configs/short.yaml"
"""The quickstart config cut to two synthetic pairs and 2024 (366 daily bars): fast enough for
CLI tests that only need some bars, trades and a verdict (a quick validation in about a second)."""

PAIR_UNIVERSE = """# Two of the quickstart's synthetic pairs (lane 05h tests).
market: crypto
as_of: "2026-11-05"
note: "Synthetic data for the CLI tests."
symbols: [SYN1/USDT, SYN2/USDT]
"""


def ok(*args: str | Path) -> Result:
    """Run ``kestrel <args>``; fail the test with the output unless it exits 0."""
    result = run_cli(*args)
    assert result.exit_code == 0, f"kestrel {' '.join(map(str, args))}: {result.output}"
    return result


def fails(code: int, *args: str | Path) -> Result:
    """Run ``kestrel <args>``; fail the test unless it exits ``code``."""
    result = run_cli(*args)
    assert result.exit_code == code, f"kestrel {' '.join(map(str, args))}: {result.output}"
    return result


def one_document(text: str) -> Any:
    """Parse ``text`` as exactly one ASCII JSON document (D26); trailing data is an error."""
    assert text.strip(), "stdout is empty"
    assert text.isascii(), "stdout is not ASCII"
    return json.loads(text)


def jok(*args: str | Path) -> Any:
    """Run ``kestrel <args> --json``, require exit 0, return the one document on stdout."""
    return one_document(ok(*args, "--json").stdout)


def write_short_config(project: Path, name: str = SHORT, **replace: str) -> str:
    """Write the quickstart config cut to two pairs and 2024 (plus any text replacements)."""
    (project / "configs" / "universes" / "synthetic_2.yaml").write_text(
        PAIR_UNIVERSE, encoding="utf-8"
    )
    text = (project / QUICKSTART).read_text(encoding="utf-8")
    edits = {
        "start: 2022-01-01": "start: 2024-01-01",
        "end: 2025-12-31": "end: 2024-12-31",
        "universe: synthetic_5": "universe: synthetic_2",
    }
    for old, new in {**edits, **replace}.items():
        assert old in text, f"{old!r} not in the quickstart template"
        text = text.replace(old, new)
    (project / name).write_text(text, encoding="utf-8")
    return name


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))
