"""The end-to-end run of spec 17: ``data fetch`` (fixtures), ``backtest``, ``validate``,
``report``, in process, from a fresh ``kestrel init`` folder; and its golden ``metrics.json``.

The golden run is ``tests/fixtures/golden/e2e_fixtures_crypto.yaml``: ``sma_cross`` on the five
committed crypto fixtures, copied into the project's own ``fixtures/`` folder so that every path
in the config is relative and the run id and fingerprint are the same on every machine.

Regenerate the golden file only after a deliberate change to the numbers (say why in the commit)::

    uv run python -m tests.integration.e2e.pipeline --write-golden
"""

from __future__ import annotations

import argparse
import math
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tests.helpers import FIXTURES_DIR, init_project, run_cli
from tests.integration.cli.cliutil import one_document, read_json

GOLDEN_DIR = FIXTURES_DIR / "golden"
GOLDEN_CONFIG = GOLDEN_DIR / "e2e_fixtures_crypto.yaml"
GOLDEN_METRICS = GOLDEN_DIR / "e2e_fixtures_crypto_metrics.json"
CONFIG = "configs/e2e.yaml"
TOLERANCE = 1e-9
"""Spec 17: ``metrics.json`` matches the golden file within 1e-9 (relative above magnitude 1)."""


def prepare_project(folder: Path) -> Path:
    """``kestrel init`` in ``folder``, the crypto fixtures in ``fixtures/``, the golden config."""
    project = init_project(folder)
    target = project / "fixtures"
    (target / "crypto").mkdir(parents=True, exist_ok=True)
    for parquet in sorted((FIXTURES_DIR / "crypto").glob("*.parquet")):
        shutil.copy2(parquet, target / "crypto" / parquet.name)
    shutil.copy2(FIXTURES_DIR / "market_meta.json", target / "market_meta.json")
    shutil.copy2(GOLDEN_CONFIG, project / CONFIG)
    return project


def cli_json(*args: str) -> Any:
    """``kestrel <args> --json``: exit 0 and exactly one JSON document on stdout."""
    result = run_cli(*args, "--json")
    if result.exit_code != 0:
        raise AssertionError(f"kestrel {' '.join(args)} exited {result.exit_code}: {result.output}")
    return one_document(result.stdout)


@dataclass
class Outputs:
    """What each step of the pipeline returned (``--json`` documents) and the run folder."""

    fetch: dict[str, Any]
    backtest: dict[str, Any]
    validate: dict[str, Any]
    report: dict[str, Any]
    run_dir: Path

    @property
    def metrics(self) -> dict[str, Any]:
        doc: dict[str, Any] = read_json(self.run_dir / "metrics.json")
        return doc


def run_pipeline(project: Path) -> Outputs:
    """Run the four commands in ``project`` (the working folder must be ``project``)."""
    fetch = cli_json("data", "fetch", "--config", CONFIG)
    backtest = cli_json("backtest", "--config", CONFIG, "--no-validate")
    validate = cli_json("validate", "--config", CONFIG)
    report = cli_json("report", "--run-id", validate["run_id"])
    return Outputs(fetch, backtest, validate, report, project / validate["out_dir"])


def differences(actual: Any, expected: Any, path: str = "$") -> list[str]:
    """Every place where ``actual`` differs from ``expected``; numbers within :data:`TOLERANCE`."""
    if isinstance(expected, bool) or isinstance(actual, bool):
        return [] if actual is expected else [f"{path}: {actual!r} != {expected!r}"]
    if isinstance(expected, int | float) and isinstance(actual, int | float):
        if isinstance(expected, int) and isinstance(actual, int):
            return [] if actual == expected else [f"{path}: {actual} != {expected}"]
        if math.isfinite(expected) and abs(actual - expected) <= TOLERANCE * max(
            1.0, abs(expected)
        ):
            return []
        return [f"{path}: {actual!r} != {expected!r} (tolerance {TOLERANCE})"]
    if isinstance(expected, dict) and isinstance(actual, dict):
        out = [f"{path}: missing key {k!r}" for k in sorted(set(expected) - set(actual))]
        out += [f"{path}: unexpected key {k!r}" for k in sorted(set(actual) - set(expected))]
        for key in sorted(set(expected) & set(actual)):
            out += differences(actual[key], expected[key], f"{path}.{key}")
        return out
    if isinstance(expected, list) and isinstance(actual, list):
        if len(actual) != len(expected):
            return [f"{path}: length {len(actual)} != {len(expected)}"]
        out = []
        for i, (a, e) in enumerate(zip(actual, expected, strict=True)):
            out += differences(a, e, f"{path}[{i}]")
        return out
    return [] if actual == expected else [f"{path}: {actual!r} != {expected!r}"]


def write_golden() -> Path:
    """Run the pipeline in a temporary folder and copy its ``metrics.json`` to the golden file."""
    with tempfile.TemporaryDirectory(prefix="kestrel-golden-") as tmp:
        here = os.getcwd()
        project = prepare_project(Path(tmp) / "project")
        os.chdir(project)
        try:
            out = run_pipeline(project)
            data = (out.run_dir / "metrics.json").read_bytes()
        finally:
            os.chdir(here)
    GOLDEN_METRICS.write_bytes(data)
    return GOLDEN_METRICS


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write-golden", action="store_true", help="rewrite the golden file")
    args = parser.parse_args(argv)
    if not args.write_golden:
        parser.print_help()
        return 2
    print(f"wrote {write_golden()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
