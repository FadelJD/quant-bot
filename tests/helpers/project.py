"""The ``kestrel`` command in-process, and a project folder made by ``kestrel init``."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner, Result

from tests.helpers.isolation import isolated_logging


def run_cli(*args: str | Path, input: str | None = None, catch_exceptions: bool = True) -> Result:
    """Run ``kestrel <args>`` in this process, as one process would, and undo its logging setup.

    Each command configures logging for its own process (a stream bound to the captured stderr
    of that moment, and a daily file under ``logs/``); this undoes it afterwards so later code in
    the same test logs normally.

    Args:
        *args: Command-line arguments (paths are turned into strings).
        input: Text for standard input.
        catch_exceptions: As for ``CliRunner.invoke``; ``False`` lets an exception propagate.

    Returns:
        Typer's ``Result``: ``exit_code``, ``stdout``, ``stderr``, ``exception``.
    """
    from kestrel.cli import app

    argv = [str(a) for a in args]
    with isolated_logging():
        return CliRunner().invoke(app, argv, input=input, catch_exceptions=catch_exceptions)


def init_project(path: Path) -> Path:
    """Run ``kestrel init --path <path>`` and return the folder (absolute).

    It holds ``configs/`` (every packaged run config and universe), an ``.env`` with names only,
    ``data/cache/``, ``state/``, ``reports/doctor.json`` and ``logs/``.

    Raises:
        AssertionError: If ``kestrel init`` does not exit 0 (with its output).
    """
    result = run_cli("init", "--path", path, "--json")
    if result.exit_code != 0:
        raise AssertionError(f"kestrel init exited {result.exit_code}: {result.output}")
    return path.resolve()
