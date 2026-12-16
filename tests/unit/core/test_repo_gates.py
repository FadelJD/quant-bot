"""Repository defects D15, D16 and D27, pinned as tests so every CI run enforces them.

They were found in the skeleton's repository rather than its code: no lock file, no secrets
baseline and no container files (D15), a README pointing at a spec path that did not exist (D16),
and a CI whose first step failed because `setup-uv` caching needs a committed `uv.lock` (D27).
`scripts/checks/01.py` checks the same things, but only when someone runs it.
"""

from __future__ import annotations

import re
import subprocess
from typing import Any

import yaml

from tests.helpers import REPO_ROOT

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def tracked(*names: str) -> set[str]:
    """The given paths that git tracks in this checkout."""
    out = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "--", *names],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return set(out.split())


def workflow() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return data


def steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = job.get("steps", [])
    return found


def test_d15_lock_secrets_baseline_and_container_files_are_committed_and_gated() -> None:
    names = {"uv.lock", ".secrets.baseline", "Dockerfile", "docker-compose.yml", ".env.example"}
    assert tracked(*names) == names
    assert not tracked(".env")  # the real secrets file is never committed
    jobs = workflow()["jobs"]
    scan = next(s for s in steps(jobs["test"]) if s.get("name") == "Secrets scan")
    assert "detect-secrets-hook --baseline .secrets.baseline" in scan["run"]
    assert not scan.get("continue-on-error")
    assert "docker" in jobs and not jobs["docker"].get("continue-on-error")
    assert any("docker build" in s.get("run", "") for s in steps(jobs["docker"]))


def test_d16_readme_points_at_the_spec_and_every_file_it_links_exists() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "docs/SPEC.md" in readme and (REPO_ROOT / "docs" / "SPEC.md").is_file()
    named = set(re.findall(r"docs/[\w./-]+\.md", readme))
    linked = {
        target.split("#")[0]
        for target in re.findall(r"\]\(([^)\s]+)\)", readme)
        if not re.match(r"[a-z]+:", target) and not target.startswith("#")
    }
    missing = sorted(p for p in named | linked if not (REPO_ROOT / p).exists())
    assert named and linked and missing == []


def test_d27_ci_installs_from_the_committed_lock_with_a_working_setup_uv() -> None:
    assert tracked("uv.lock") == {"uv.lock"}
    wf = workflow()
    assert str(wf["env"]["UV_FROZEN"]) == "1"  # every uv command in every job uses the lock
    uses = [s.get("uses", "") for job in wf["jobs"].values() for s in steps(job)]
    setup = [u for u in uses if u.startswith("astral-sh/setup-uv@")]
    assert setup and not any(u.startswith("astral-sh/setup-uv@v3") for u in setup)
    syncs = [
        s["run"]
        for job in wf["jobs"].values()
        for s in steps(job)
        if re.search(r"\buv sync\b", s.get("run", ""))
    ]
    assert syncs and all("--frozen" in run for run in syncs)
    install = next(s for s in steps(wf["jobs"]["test"]) if s.get("name") == "Install (locked)")
    assert install["run"].strip() == "uv sync --all-extras --frozen"
    assert not install.get("continue-on-error")
