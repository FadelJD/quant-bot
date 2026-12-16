"""Wheel install smoke (plan 05 lane F; brief: the wheel installs in a clean folder and
``kestrel init`` and the quickstart backtest pass) and D08 (templates ship in the wheel).

Offline: ``uv build --offline`` uses the build backend already in uv's cache (``uv sync`` built
the editable install with it), and the wheel goes into a fresh virtual environment with
``--no-deps``; its dependencies come from this environment's site-packages through
``PYTHONPATH``, which does not process ``.pth`` files, so ``kestrel`` resolves to the wheel and
never to this checkout. CI's ``wheel`` job proves the install with dependencies resolved from the
wheel's own metadata.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import sysconfig
import zipfile
from pathlib import Path

import pytest

from kestrel.config import template_dir
from tests.helpers import REPO_ROOT

pytestmark = pytest.mark.slow


def uv() -> str:
    path = shutil.which("uv")
    assert path is not None, "uv is not on PATH (the suite runs through `uv run`)"
    return path


def run(cmd: list[str], cwd: Path, env: dict[str, str]) -> str:
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )
    assert proc.returncode == 0, f"{' '.join(cmd[:4])} exited {proc.returncode}:\n{proc.stderr}"
    return proc.stdout


def packaged_files(root: Path) -> set[str]:
    """Every file under ``root`` as its path inside the wheel (``kestrel/...``)."""
    import kestrel

    package = Path(kestrel.__file__).parent
    return {
        "kestrel/" + p.relative_to(package).as_posix()
        for p in root.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    }


@pytest.fixture
def wheel(tmp_path: Path) -> Path:
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    dist = tmp_path / "dist"
    run([uv(), "build", "--wheel", "--offline", "--out-dir", str(dist)], REPO_ROOT, env)
    found = sorted(dist.glob("kestrel-*-py3-none-any.whl"))
    assert len(found) == 1, found
    return found[0]


def test_d08_templates_ship_in_the_wheel_and_init_works_from_it(
    wheel: Path, tmp_path: Path
) -> None:
    """D08: ``kestrel init`` copied configs through a repo-relative path and broke from a wheel."""
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        entry_points = next(n for n in names if n.endswith(".dist-info/entry_points.txt"))
        assert "kestrel = kestrel.cli:app" in zf.read(entry_points).decode("utf-8")
    templates = packaged_files(template_dir())
    reporting = packaged_files(REPO_ROOT / "src" / "kestrel" / "reporting" / "templates")
    assert "kestrel/_templates/quickstart_synthetic.yaml" in templates
    assert "kestrel/reporting/templates/vendor/plotly-basic.min.js.gz" in reporting
    missing = sorted((templates | reporting | {"kestrel/py.typed"}) - names)
    assert not missing, f"not in the wheel: {missing}"

    venv = tmp_path / "venv"
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    env.update(NO_COLOR="1", PYTHONIOENCODING="utf-8")
    run([uv(), "venv", "--python", sys.executable, str(venv)], tmp_path, env)
    bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
    python = bin_dir / ("python.exe" if os.name == "nt" else "python")
    run([uv(), "pip", "install", "--offline", "--no-deps", "--python", str(python), str(wheel)],
        tmp_path, env)  # fmt: skip
    env["PYTHONPATH"] = sysconfig.get_paths()["purelib"]
    project = tmp_path / "clean-folder"
    project.mkdir()
    where = run([str(python), "-c", "import kestrel; print(kestrel.__file__)"], project, env)
    assert not Path(where.strip()).resolve().is_relative_to(REPO_ROOT), where
    script = bin_dir / ("kestrel.exe" if os.name == "nt" else "kestrel")
    assert run([str(script), "--version"], project, env).startswith("kestrel ")

    run([str(script), "init", "--path", str(project)], project, env)
    for template in sorted(template_dir().glob("*.yaml")):
        copied = project / "configs" / template.name
        assert copied.read_bytes() == template.read_bytes(), template.name
    assert (project / ".env").is_file() and (project / "configs" / "universes").is_dir()

    run([str(script), "backtest", "--config", "configs/quickstart_synthetic.yaml",
         "--no-validate"], project, env)  # fmt: skip
    reports = sorted(project.glob("reports/*/report.html"))
    assert len(reports) == 1 and (reports[0].parent / "metrics.json").is_file()
    assert reports[0].stat().st_size < 5_000_000
