"""Re-run every "Done when" check of plan 04b (packaging, deployment and CI).

Standard library plus kestrel (and its dependencies) only. No network: every ``uv`` call runs with
``--offline`` against the local cache that ``uv sync`` filled, and nothing contacts a broker. No
Docker daemon is needed: the image's steps are mirrored in a scratch virtual environment, and the
real ``docker build`` is CI's ``docker`` job. One line per check; exit 1 if any check fails. From
the repo root:

    uv run python scripts/checks/04b.py
    uv run python scripts/checks/04b.py --fast              # skip static checks, smoke, installs
    uv run python scripts/checks/04b.py --only wheel-install,image-steps

Done-when lines and the checks that cover them:

- CI green on all four matrix cells with every step but pytest's coverage gate enforced; triggers,
  least privilege, concurrency, nothing published: ``ci-workflow`` (the run itself is GitHub's).
- ``pipx install`` of the built wheel reaches a passing quickstart in an empty folder:
  ``wheel-contents``, ``wheel-install`` (offline, locked dependencies); the online ``pipx``
  install is CI's ``wheel`` job.
- ``docker build`` succeeds in CI and the image runs ``kestrel doctor`` and
  ``kestrel run --rehearse 1d``: ``dockerfile``, ``image-steps`` (the builder and runtime steps in
  a scratch environment, including the health check), ``compose``; the build is CI's ``docker``.
- The systemd unit passes ``systemd-analyze verify``; the PowerShell scripts parse: ``systemd``,
  ``windows`` (``pwsh`` parse when present here; always in CI's ``deploy-windows`` job).
- D15 (Docker half) closed: ``d15``.
- Plan items: dependency hygiene ``deps-floors``; pre-commit ``precommit``; Docker health check
  ``healthcheck``; housekeeping snippets ``schedules``; repository hygiene ``repo-hygiene``;
  smoke gate final form ``smoke``; CONTRACTS brought up to date ``contracts-doc``; handoff
  ``handoff``.
- Static checks: ``ruff-check``, ``ruff-format``, ``mypy`` (whole tree, linux and win32),
  ``lint-imports``, ``secrets-scan`` (CI form).
"""

from __future__ import annotations

import argparse
import ast
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = Path(tempfile.gettempdir())
"""Replaced by a fresh temporary folder in :func:`main`."""

UV_VERSION = "0.11.32"
"""The uv version CI pins (setup-uv) and the Dockerfile copies (ghcr.io/astral-sh/uv)."""
IMAGE_EXTRAS = ("ml", "ai")
CAPPED = {"apscheduler": "<4"}
"""The only upper bounds allowed: majors known to break kestrel (APScheduler 4 rewrote its API)."""
SMOKE_BUDGET_S = 90.0
HEADER_INSTALL = re.compile(r"^\W*Install:\s+\S", re.MULTILINE)
HEADER_REMOVE = re.compile(r"^\W*Remove:\s+\S", re.MULTILINE)
DEPLOY_FILES = (
    "deploy/systemd/kestrel.service",
    "deploy/windows/install-nssm.ps1",
    "deploy/windows/kestrel-task.xml",
    "deploy/schedules/state-backup.cron",
    "deploy/schedules/state-backup.ps1",
)
PUBLISHING = (
    "pypi-publish",
    "uv publish",
    "twine",
    "docker push",
    "docker login",
    "git push",
    "git tag",
    "gh release",
    "action-gh-release",
    "create-release",
    "upload-release-asset",
)


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def expect(cond: object, message: str) -> None:
    if not cond:
        raise CheckError(message)


def run(
    cmd: list[str],
    *,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
    timeout: int = 900,
    ok: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a command; with ``ok`` raise CheckError with the output tail on a non-zero exit."""
    full_env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8", **(env or {})}
    full_env.pop("VIRTUAL_ENV", None)
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=full_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if ok and proc.returncode != 0:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-4:])
        raise CheckError(f"`{' '.join(cmd[:4])}` exited {proc.returncode}: {tail}")
    return proc


def uv() -> str:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return path


def text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def tracked(*rels: str) -> set[str]:
    return set(run(["git", "ls-files", *rels]).stdout.split())


def load_yaml(rel: str) -> Any:
    import yaml

    return yaml.safe_load(text(rel))


def ascii_only(rel: str) -> None:
    bad = [i for i, ch in enumerate(text(rel)) if ord(ch) > 127]
    expect(not bad, f"{rel} has non-ASCII characters (first at offset {bad[:1]})")


# --------------------------------------------------------------------------- versions


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def vtuple(version: str) -> tuple[int, ...]:
    parts = re.match(r"^\d+(?:\.\d+)*", version)
    expect(parts is not None, f"cannot read version {version!r}")
    return tuple(int(p) for p in parts.group(0).split(".")) if parts else ()


def parse_requirement(req: str) -> tuple[str, dict[str, str]]:
    """``"pandas>=3.1.2"`` -> ``("pandas", {">=": "3.1.2"})`` (markers are not used here)."""
    m = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*([^;]*)", req)
    expect(m is not None, f"cannot parse requirement {req!r}")
    assert m is not None
    specs: dict[str, str] = {}
    for part in filter(None, (p.strip() for p in m.group(2).split(","))):
        op = re.match(r"^(~=|==|!=|<=|>=|<|>)\s*(\S+)$", part)
        expect(op is not None, f"cannot parse specifier {part!r} in {req!r}")
        assert op is not None
        specs[op.group(1)] = op.group(2)
    return norm(m.group(1)), specs


def locked_versions() -> dict[str, list[str]]:
    lock = tomllib.loads(text("uv.lock"))
    out: dict[str, list[str]] = {}
    for pkg in lock["package"]:
        out.setdefault(norm(pkg["name"]), []).append(pkg["version"])
    return out


def project() -> dict[str, Any]:
    return tomllib.loads(text("pyproject.toml"))


# --------------------------------------------------------------------------- static checks


def check_ruff() -> str:
    run([uv(), "run", "--frozen", "ruff", "check", "."])
    return "ruff check . clean"


def check_format() -> str:
    run([uv(), "run", "--frozen", "ruff", "format", "--check", "."])
    return "ruff format --check . clean"


def check_mypy() -> str:
    run([uv(), "run", "--frozen", "mypy", "--strict"])
    run([uv(), "run", "--frozen", "mypy", "--strict", "--platform", "win32"])
    return "mypy --strict clean on the whole tree (linux and win32)"


def check_lint_imports() -> str:
    out = run([uv(), "run", "--frozen", "lint-imports"]).stdout
    expect(" 0 broken" in out, "import-linter reports broken contracts")
    return "lint-imports: every contract kept"


def check_secrets() -> str:
    files = [f for f in run(["git", "ls-files", "-z"]).stdout.split("\0") if f]
    hook = [uv(), "run", "--frozen", "detect-secrets-hook", "--baseline", ".secrets.baseline"]
    run([*hook, *files])
    return f"CI-form secrets scan clean on {len(files)} tracked files"


# --------------------------------------------------------------------------- dependencies


def check_deps_floors() -> str:
    doc = project()
    locked = locked_versions()
    groups: dict[str, list[str]] = {
        "dependencies": doc["project"]["dependencies"],
        **{f"extra {k}": v for k, v in doc["project"]["optional-dependencies"].items()},
        "dev": doc["dependency-groups"]["dev"],
    }
    expect(
        {"ml", "research", "ai"} <= set(doc["project"]["optional-dependencies"]),
        "extras ml, research and ai must exist",
    )
    declared: set[str] = set()
    n = 0
    for group, reqs in groups.items():
        for req in reqs:
            name, specs = parse_requirement(req)
            n += 1
            if group != "dev":
                declared.add(name)
            versions = locked.get(name)
            expect(versions, f"{group}: {name} is not in uv.lock")
            assert versions is not None
            lowest = min(versions, key=vtuple)
            expect(">=" in specs, f"{group}: {req!r} has no lower bound")
            expect(
                vtuple(specs[">="]) == vtuple(lowest),
                f"{group}: {req!r} lower bound is not the lowest locked version {lowest}",
            )
            uppers = {op: v for op, v in specs.items() if op in ("<", "<=", "==", "~=")}
            if name in CAPPED:
                expect(
                    uppers == {"<": CAPPED[name].lstrip("<")},
                    f"{group}: {req!r} must keep exactly {CAPPED[name]}",
                )
            else:
                expect(not uppers, f"{group}: {req!r} has an upper bound on no known break")
    ml = {parse_requirement(r)[0] for r in doc["project"]["optional-dependencies"]["ml"]}
    expect({"lightgbm", "scikit-learn"} <= ml, "[ml] must hold lightgbm and scikit-learn")
    research = {
        parse_requirement(r)[0] for r in doc["project"]["optional-dependencies"]["research"]
    }
    expect("yfinance" in research, "[research] must hold yfinance")
    # Every third-party import in src/ is a declared runtime dependency or extra.
    dists = importlib.metadata.packages_distributions()
    stdlib = set(sys.stdlib_module_names)
    missing: set[str] = set()
    for path in sorted((ROOT / "src" / "kestrel").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module.split(".")[0]]
            for top in names:
                if top in stdlib or top in ("kestrel", "__future__"):
                    continue
                owners = {norm(d) for d in dists.get(top, [top])}
                if not owners & declared:
                    missing.add(f"{top} ({path.relative_to(ROOT).as_posix()})")
    for lazy in ("lightgbm",):  # imported through importlib by xs_rank
        expect(norm(lazy) in declared, f"{lazy} is not declared")
    expect(not missing, f"imports without a declared dependency: {sorted(missing)[:5]}")
    omit = doc["tool"]["coverage"]["run"].get("omit", [])
    stale = [p for p in omit if not (ROOT / p).exists()]
    expect(not stale, f"coverage omits files that do not exist: {stale} (03e)")
    run([uv(), "lock", "--check", "--offline"])
    return (
        f"{n} requirements: lower bound = lowest locked version, upper bound only "
        f"{', '.join(f'{k}{v}' for k, v in CAPPED.items())}; extras ml, research, ai; every src "
        "import declared; uv.lock current"
    )


# --------------------------------------------------------------------------- wheel


def build_wheel() -> Path:
    dist = SCRATCH / "dist"
    if not dist.is_dir():
        run([uv(), "build", "--wheel", "--offline", "--out-dir", str(dist)])
    wheels = sorted(dist.glob("kestrel-*.whl"))
    expect(len(wheels) == 1, f"expected one wheel in {dist}, found {wheels}")
    return wheels[0]


def check_wheel_contents() -> str:
    wheel = build_wheel()
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        meta_name = next(n for n in names if n.endswith(".dist-info/METADATA"))
        meta = zf.read(meta_name).decode("utf-8")
        entry = zf.read(meta_name.replace("METADATA", "entry_points.txt")).decode("utf-8")
    templates = (ROOT / "src" / "kestrel" / "_templates").rglob("*")
    want = {
        "kestrel/py.typed",
        "kestrel/reporting/templates/report.html.j2",
        "kestrel/reporting/templates/vendor/plotly-basic.min.js.gz",
        "kestrel/reporting/templates/vendor/plotly.js-LICENSE.txt",
        *(
            "kestrel/" + p.relative_to(ROOT / "src" / "kestrel").as_posix()
            for p in templates
            if p.is_file() and "__pycache__" not in p.parts
        ),
    }
    absent = sorted(want - names)
    expect(not absent, f"wheel lacks {absent[:5]}")
    stray = sorted(n for n in names if n.startswith(("tests/", "scripts/", "docs/")) or ".pyc" in n)
    expect(not stray, f"wheel carries {stray[:5]}")
    expect("kestrel = kestrel.cli:app" in entry, "console script kestrel = kestrel.cli:app missing")
    expect("Classifier: Typing :: Typed" in meta, "Typing :: Typed classifier missing")
    for extra in ("ml", "research", "ai"):
        expect(f"Provides-Extra: {extra}" in meta, f"extra {extra} missing from METADATA")
    reqs = {
        parse_requirement(line.split(":", 1)[1])[0]
        for line in meta.splitlines()
        if line.startswith("Requires-Dist:") and "extra ==" not in line
    }
    declared = {parse_requirement(r)[0] for r in project()["project"]["dependencies"]}
    expect(reqs == declared, "wheel Requires-Dist differs from pyproject")
    n_templates = sum(1 for n in names if "/_templates/" in n)
    return (
        f"{wheel.name}: py.typed, {n_templates} template files, report template and plotly bundle; "
        "console script; extras ml, research, ai; no tests or scripts"
    )


_VENV: dict[str, Path] = {}


def image_venv() -> Path:
    """The Dockerfile's builder stage, mirrored offline: locked, hash-checked deps, the wheel."""
    if "py" in _VENV:
        return _VENV["py"]
    wheel = build_wheel()
    venv = SCRATCH / "opt-kestrel"
    extras = [a for e in IMAGE_EXTRAS for a in ("--extra", e)]
    run(
        [uv(), "sync", "--frozen", "--offline", "--no-dev", "--no-install-project", *extras,
         "--python", sys.executable],
        env={"UV_PROJECT_ENVIRONMENT": str(venv)},
    )  # fmt: skip
    py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    run([uv(), "pip", "install", "--offline", "--python", str(py), "--no-deps", str(wheel)])
    run([uv(), "pip", "check", "--offline", "--python", str(py)])
    absent = run([str(py), "-c", "import importlib.util as u; print(u.find_spec('pytest'))"])
    expect(absent.stdout.strip() == "None", "the dev group reached the image environment")
    _VENV["py"] = py
    return py


def venv_kestrel(py: Path, *args: str, cwd: Path, timeout: int = 600) -> str:
    env = {"PYTHONDONTWRITEBYTECODE": "1", "COLUMNS": "200"}
    return run([str(py), "-m", "kestrel.cli", *args], cwd=cwd, env=env, timeout=timeout).stdout


def check_wheel_install() -> str:
    py = image_venv()
    where = run([str(py), "-c", "import kestrel; print(kestrel.__file__)"], cwd=SCRATCH).stdout
    expect(
        not Path(where.strip()).resolve().is_relative_to(ROOT),
        f"kestrel imported from the checkout ({where.strip()}), not the wheel",
    )
    project_dir = SCRATCH / "empty-folder"
    project_dir.mkdir()
    venv_kestrel(py, "init", cwd=project_dir)
    venv_kestrel(py, "backtest", "--config", "configs/quickstart_synthetic.yaml", cwd=project_dir)
    for name in ("report.html", "metrics.json", "validation.json"):
        expect(list(project_dir.glob(f"reports/*/{name}")), f"quickstart wrote no {name}")
    return (
        "wheel + uv.lock dependencies installed offline in a fresh venv (hash-checked, pip check "
        "ok); kestrel init and the quickstart backtest (quick validation) pass in an empty folder"
    )


def check_image_steps() -> str:
    docker = text("Dockerfile")
    joined = re.sub(r"\\\n\s*", "", docker)
    for needle in (
        "UV_PROJECT_ENVIRONMENT=/opt/kestrel uv sync --frozen --no-dev --no-install-project "
        + " ".join(f"--extra {e}" for e in IMAGE_EXTRAS),
        "--no-deps /dist/kestrel-*.whl",
        "uv pip check",
        "kestrel init --path /app",
        "rm -f /app/.env /app/reports/doctor.json",
        "COPY deploy/healthcheck.py /opt/kestrel/healthcheck.py",
    ):
        expect(needle in joined, f"Dockerfile no longer runs {needle!r}; update this mirror")
    py = image_venv()
    app = SCRATCH / "app"
    app.mkdir()
    venv_kestrel(py, "init", "--path", str(app), cwd=app)
    for rel in (".env", "reports/doctor.json"):
        (app / rel).unlink()
    (app / "artifacts").mkdir()
    venv_kestrel(py, "doctor", "--offline", cwd=app)
    out = venv_kestrel(py, "run", "--rehearse", "1d", "--config", "configs/paper_crypto.yaml",
                       "--json", cwd=app)  # fmt: skip
    doc = json.loads(out)
    expect(
        doc.get("ok") and doc.get("cycles"), f"rehearsal in the image env: {doc.get('problems')}"
    )
    code = (
        "import lightgbm; from kestrel.strategies import build_strategy; "
        "build_strategy('xs_rank'); print(lightgbm.__version__)"
    )
    lgbm = run([str(py), "-c", code], cwd=app).stdout.strip()
    health = [str(py), str(ROOT / "deploy" / "healthcheck.py")]
    env = {"KESTREL_CONFIG": "configs/paper_crypto.yaml"}
    expect(run(health, cwd=app, env=env, ok=False).returncode == 1, "healthy with no heartbeat")
    beat = (
        "from datetime import UTC, datetime, timedelta; from pathlib import Path; "
        "from kestrel.live.heartbeat import write_heartbeat; now = datetime.now(tz=UTC); "
        "write_heartbeat(Path('state/heartbeat.json'), run_id='c', bar_ts=now, "
        "cycle_ts=now - timedelta(hours={h}), status='ok', cycles=1)"
    )
    run([str(py), "-c", beat.replace("{h}", "0")], cwd=app)
    expect(run(health, cwd=app, env=env, ok=False).returncode == 0, "unhealthy after a cycle")
    run([str(py), "-c", beat.replace("{h}", "24")], cwd=app)
    expect(run(health, cwd=app, env=env, ok=False).returncode == 1, "healthy a day after a cycle")
    return (
        f"image steps mirrored: init without .env, doctor --offline, run --rehearse 1d "
        f"({doc['cycles']} cycles, ok), xs_rank with lightgbm {lgbm}, health check 1/0/1"
    )


# --------------------------------------------------------------------------- Docker files


def dockerfile_stages(src: str) -> list[list[str]]:
    """Instructions per stage (continuation lines joined, comments dropped)."""
    joined = re.sub(r"\\\n", " ", src)
    stages: list[list[str]] = []
    for line in joined.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.upper().startswith("FROM "):
            stages.append([])
        if stages:
            stages[-1].append(line)
        else:
            expect(line.upper().startswith("ARG "), f"instruction before FROM: {line!r}")
    return stages


def check_dockerfile() -> str:
    src = text("Dockerfile")
    ascii_only("Dockerfile")
    expect(
        re.search(r"^ARG PYTHON_IMAGE=python:3\.12-slim$", src, re.MULTILINE),
        "base image must default to python:3.12-slim",
    )
    stages = dockerfile_stages(src)
    froms = [s[0] for s in stages]
    expect(len(stages) >= 3, f"expected the uv, builder and runtime stages, got {froms}")
    expect(
        froms[0] == f"FROM ghcr.io/astral-sh/uv:{UV_VERSION} AS uv",
        f"uv image must be pinned to {UV_VERSION} (CI's version): {froms[0]}",
    )
    expect(froms[1].startswith("FROM ${PYTHON_IMAGE} AS builder"), "second stage is the builder")
    final = stages[-1]
    expect(final[0].startswith("FROM ${PYTHON_IMAGE} AS runtime"), "last stage is the runtime")
    copies = [i for i in final if i.upper().startswith("COPY ")]
    allowed = {
        "COPY --from=builder /opt/kestrel /opt/kestrel",
        "COPY deploy/healthcheck.py /opt/kestrel/healthcheck.py",
    }
    expect(
        set(copies) <= allowed, f"final stage copies more than the env and health check: {copies}"
    )
    users = [i for i in final if i.upper().startswith("USER ")]
    expect(users and users[-1] == "USER 1000:1000", f"final user must be 1000:1000, got {users}")
    last = [i.split()[0].upper() for i in final]
    expect(
        last.index("USER") > max(i for i, k in enumerate(last) if k == "RUN"),
        "a RUN comes after USER (would run as non-root by surprise)",
    )
    health = [i for i in final if i.upper().startswith("HEALTHCHECK ")]
    expect(health and "healthcheck.py" in health[0], "HEALTHCHECK must run healthcheck.py")
    expect('ENTRYPOINT ["kestrel"]' in final, "ENTRYPOINT must be the kestrel console script")
    expect(any(i.startswith("CMD [") and '"run"' in i for i in final), "default CMD must be `run`")
    expect(not re.search(r"^\s*ADD\s", src, re.MULTILINE), "use COPY, never ADD")
    names = [
        tok.split("=", 1)[0]
        for stage in stages
        for ins in stage
        if ins.split()[0].upper() in ("ENV", "ARG")
        for tok in ins.split()[1:]
        if re.match(r"^[A-Za-z_]\w*(=|$)", tok)
    ]
    expect(len(names) >= 8, f"could not read the ENV and ARG names: {names}")
    secretish = [n for n in names if re.search(r"KEY|SECRET|TOKEN|PASSWORD", n, re.IGNORECASE)]
    expect(not secretish, f"secret-like ENV or ARG names: {secretish}")
    expect("rm -rf /var/lib/apt/lists/*" in src, "apt lists must be removed in the same layer")
    expect("libgomp1" in src, "LightGBM needs libgomp1 in the runtime image")
    # The build context is an allowlist; every COPY source is let in, .env never is.
    ignore = [ln.strip() for ln in text(".dockerignore").splitlines() if ln.strip()]
    ignore = [ln for ln in ignore if not ln.startswith("#")]
    expect(ignore[0] == "*", ".dockerignore must start by excluding everything (*)")
    allow = {ln[1:].rstrip("/") for ln in ignore if ln.startswith("!")}
    expect(not any(a.startswith(".env") for a in allow), ".dockerignore lets .env in")
    sources: list[str] = []
    for stage in stages:
        for ins in stage:
            parts = ins.split()
            if parts[0].upper() == "COPY" and not any(p.startswith("--from") for p in parts):
                sources.extend(p.rstrip("/") for p in parts[1:-1])
    uncovered = [s for s in sources if s not in allow]
    expect(not uncovered, f"COPY sources excluded by .dockerignore: {uncovered}")
    return (
        f"{len(stages)} stages (uv {UV_VERSION}, builder, runtime on python:3.12-slim); final "
        "stage holds the env and health check only, USER 1000:1000, HEALTHCHECK, ENTRYPOINT; "
        f".dockerignore allowlists {len(allow)} paths, .env never"
    )


def check_compose() -> str:
    ascii_only("docker-compose.yml")
    doc = load_yaml("docker-compose.yml")
    svc = doc["services"]["kestrel"]
    expect(svc.get("restart") == "always", "restart must be always")
    expect(svc.get("env_file") == [".env"], "env_file must be .env")
    expect(svc.get("init") is True, "init: true (signals and zombies)")
    expect(svc.get("user") == "${KESTREL_UID:-1000}:${KESTREL_GID:-1000}", "user must be 1000")
    expect(not svc.get("privileged") and not svc.get("ports"), "no privileges and no ports")
    expect(svc.get("cap_drop") == ["ALL"], "cap_drop: [ALL]")
    expect("no-new-privileges:true" in svc.get("security_opt", []), "no-new-privileges")
    mounts = {v.split(":")[1]: v for v in svc["volumes"]}
    for folder in ("state", "data", "logs", "reports", "artifacts"):
        expect(f"/app/{folder}" in mounts, f"no volume for {folder}/")
    expect(mounts.get("/app/configs", "").endswith(":ro"), "configs/ must be mounted read-only")
    expect(svc["command"][:2] == ["run", "--config"], "command must be `run --config ...`")
    expect(svc.get("build", {}).get("context") == ".", "build context must be the checkout")
    docker = shutil.which("docker")
    if docker is None:
        return "compose: restart always, .env, five volumes, configs read-only (no docker client)"
    tmp = SCRATCH / "compose"
    tmp.mkdir()
    shutil.copyfile(ROOT / ".env.example", tmp / ".env")
    run(
        [docker, "compose", "-f", str(ROOT / "docker-compose.yml"), "--project-directory",
         str(tmp), "config", "--quiet"]
    )  # fmt: skip
    return (
        "compose: restart always, env_file .env, init, uid 1000, no caps, five volumes, configs "
        "read-only; `docker compose config` valid"
    )


def load_healthcheck() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "kestrel_healthcheck", ROOT / "deploy" / "healthcheck.py"
    )
    expect(spec is not None and spec.loader is not None, "cannot load deploy/healthcheck.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_healthcheck() -> str:
    from kestrel.config import load_run_config, template_dir
    from kestrel.live.heartbeat import write_heartbeat
    from kestrel.live.lock import InstanceLock

    hc = load_healthcheck()
    work = SCRATCH / "health"
    (work / "state").mkdir(parents=True)
    cwd = Path.cwd()
    os.chdir(work)
    try:
        crypto = template_dir() / "paper_crypto.yaml"  # 1h bars, dead_man_bars 3
        equities = template_dir() / "paper_equities.yaml"  # 1d NYSE bars
        expect(load_run_config(crypto).timeframe == "1h", "paper_crypto is no longer hourly")
        now = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)  # a Monday
        hb = Path("state/heartbeat.json")

        def beat(cycle: datetime) -> None:
            write_heartbeat(hb, run_id="c", bar_ts=cycle, cycle_ts=cycle, status="ok", cycles=1)

        results = {"missing": hc.check(crypto, None, now)[0]}
        beat(now - timedelta(minutes=30))
        results["fresh"] = hc.check(crypto, None, now)[0]
        beat(now - timedelta(hours=4))
        results["stale"] = hc.check(crypto, None, now)[0]
        results["fixed-limit"] = hc.check(crypto, 5 * 3600.0, now)[0]
        # Friday after the close, checked on Tuesday afternoon: 3 NYSE closes have not passed yet
        # (Mon, Tue, Wed), though 3 x 24 h have; the weekend is not silence.
        beat(datetime(2026, 12, 11, 21, 30, tzinfo=UTC))
        results["weekend"] = hc.check(equities, None, datetime(2026, 12, 15, 18, 0, tzinfo=UTC))[0]
        results["weekend-wall-clock"] = hc.check(
            equities, 3 * 86_400.0, datetime(2026, 12, 15, 18, 0, tzinfo=UTC)
        )[0]
        hb.unlink()
        lock = InstanceLock(Path("state/kestrel.lock"))
        lock.acquire()
        try:
            results["lock-only"] = hc.check(crypto, None, datetime.now(tz=UTC))[0]
        finally:
            lock.release()
        Path("state/kestrel.lock").write_text(json.dumps({"pid": 2**22 + 7, "started": 1.0}))
        results["dead-lock"] = hc.check(crypto, None, datetime.now(tz=UTC))[0]
    finally:
        os.chdir(cwd)
    want = {
        "missing": False,
        "fresh": True,
        "stale": False,
        "fixed-limit": True,
        "weekend": True,
        "weekend-wall-clock": False,
        "lock-only": True,
        "dead-lock": False,
    }
    wrong = {k: v for k, v in results.items() if want[k] != v}
    expect(not wrong, f"health check wrong for {wrong}")
    return "health check: " + ", ".join(
        f"{k} {'ok' if v else 'unhealthy'}" for k, v in results.items()
    )


# --------------------------------------------------------------------------- supervision files


def header(rel: str) -> str:
    """The first comment lines of a deploy file (the three-line install/remove header)."""
    lines = text(rel).splitlines()
    if lines and lines[0].startswith("<?xml"):
        lines = lines[1:]
    return "\n".join(lines[:3])


def check_systemd() -> str:
    rel = "deploy/systemd/kestrel.service"
    unit = text(rel)
    ascii_only(rel)
    head = header(rel)
    expect(
        HEADER_INSTALL.search(head) and HEADER_REMOVE.search(head),
        f"{rel}: header lacks Install/Remove",
    )
    directives = dict(
        ln.split("=", 1) for ln in unit.splitlines() if "=" in ln and not ln.startswith("#")
    )
    want = {
        "Restart": "always",
        "RestartSec": "10",
        "EnvironmentFile": "/opt/kestrel/.env",
        "NoNewPrivileges": "yes",
        "ProtectSystem": "strict",
        "StartLimitIntervalSec": "0",
        "KillSignal": "SIGTERM",
    }
    wrong = {k: directives.get(k) for k, v in want.items() if directives.get(k) != v}
    expect(not wrong, f"{rel}: {wrong}")
    writable = directives.get("ReadWritePaths", "").split()
    for folder in ("state", "data", "logs", "reports", "artifacts"):
        expect(f"/opt/kestrel/{folder}" in writable, f"{rel}: {folder}/ not in ReadWritePaths")
    expect(
        directives.get("ExecStart", "").endswith("run --config configs/paper_crypto.yaml"),
        "ExecStart",
    )
    tool = shutil.which("systemd-analyze")
    if tool is None:
        return f"{rel}: header, Restart=always, hardening (systemd-analyze absent: CI verifies)"
    tmp = SCRATCH / "systemd"
    tmp.mkdir()
    stub = tmp / "kestrel"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    exe = directives["ExecStart"].split()[0]
    (tmp / "kestrel.service").write_text(unit.replace(exe, str(stub)), encoding="utf-8")
    proc = run([tool, "verify", str(tmp / "kestrel.service")], ok=False)
    out = (proc.stdout + proc.stderr).strip()
    expect(proc.returncode == 0 and not out, f"systemd-analyze verify: {out or proc.returncode}")
    real = run([tool, "verify", str(ROOT / rel)], ok=False)
    other = [
        ln
        for ln in (real.stdout + real.stderr).splitlines()
        if ln.strip() and "is not executable" not in ln
    ]
    expect(not other, f"systemd-analyze verify on the unit as shipped: {other}")
    return (
        f"{rel}: header, Restart=always, RestartSec=10, EnvironmentFile, NoNewPrivileges, "
        "ProtectSystem=strict, 5 writable folders; systemd-analyze verify reports nothing"
    )


def ps_parse(rel: str) -> str:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if pwsh is None:
        return "pwsh absent here: parsed in CI (deploy-windows)"
    script = (
        "$t=$null; $e=$null; [System.Management.Automation.Language.Parser]::ParseFile("
        f"'{ROOT / rel}', [ref]$t, [ref]$e) | Out-Null; if ($e) {{ $e; exit 1 }}"
    )
    run([pwsh, "-NoProfile", "-NonInteractive", "-Command", script])
    return "parses"


def check_windows() -> str:
    details = []
    for rel in ("deploy/windows/install-nssm.ps1", "deploy/schedules/state-backup.ps1"):
        src = text(rel)
        ascii_only(rel)
        head = header(rel)
        expect(HEADER_INSTALL.search(head) and HEADER_REMOVE.search(head), f"{rel}: header")
        expect("#Requires -Version 5.1" in src, f"{rel}: #Requires -Version 5.1")
        expect("Set-StrictMode -Version Latest" in src, f"{rel}: Set-StrictMode")
        expect("Invoke-Expression" not in src and " iex " not in src, f"{rel}: Invoke-Expression")
        for open_, close in (("{", "}"), ("(", ")"), ("[", "]")):
            expect(src.count(open_) == src.count(close), f"{rel}: unbalanced {open_}{close}")
        expect(not re.search(r'"[^"\n]*\$[A-Za-z_]\w*:[^\w\\]', src), f"{rel}: $name: in a string")
        details.append(f"{Path(rel).name} {ps_parse(rel)}")
    nssm = text("deploy/windows/install-nssm.ps1")
    for needle in ("'AppExit', 'Default', 'Restart'", "'AppRestartDelay', '10000'", "'remove'"):
        expect(needle in nssm, f"install-nssm.ps1 lacks {needle}")
    rel = "deploy/windows/kestrel-task.xml"
    ascii_only(rel)
    head = header(rel)
    expect(HEADER_INSTALL.search(head) and HEADER_REMOVE.search(head), f"{rel}: header")
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    root = ET.parse(ROOT / rel).getroot()
    expect(root.tag == "{" + ns["t"] + "}Task", f"{rel}: root is not a Task")

    def val(path: str) -> str | None:
        node = root.find(path, ns)
        return None if node is None else (node.text or "").strip()

    want = {
        "t:Settings/t:ExecutionTimeLimit": "PT0S",
        "t:Settings/t:MultipleInstancesPolicy": "IgnoreNew",
        "t:Settings/t:RestartOnFailure/t:Interval": "PT1M",
        "t:Settings/t:DisallowStartIfOnBatteries": "false",
        "t:Settings/t:StopIfGoingOnBatteries": "false",
        "t:Principals/t:Principal/t:LogonType": "S4U",
        "t:Triggers/t:BootTrigger/t:Enabled": "true",
        "t:Triggers/t:TimeTrigger/t:Repetition/t:Interval": "PT5M",
        "t:Actions/t:Exec/t:Arguments": r"run --config configs\paper_crypto.yaml",
    }
    wrong = {k: val(k) for k, v in want.items() if val(k) != v}
    expect(not wrong, f"{rel}: {wrong}")
    count = val("t:Settings/t:RestartOnFailure/t:Count")
    expect(count is not None and 1 <= int(count) <= 255, f"{rel}: RestartOnFailure Count {count}")
    return "; ".join(details) + f"; {Path(rel).name} well-formed, restart on failure, no time limit"


def check_schedules() -> str:
    import inspect

    from kestrel.logsetup import DailyJsonlFileHandler, configure_logging

    rel = "deploy/schedules/state-backup.cron"
    ascii_only(rel)
    head = header(rel)
    expect(HEADER_INSTALL.search(head) and HEADER_REMOVE.search(head), f"{rel}: header")
    lines = [ln for ln in text(rel).splitlines() if ln.strip() and not ln.startswith("#")]
    expect(len(lines) == 2, f"{rel}: expected two crontab lines, got {len(lines)}")
    for ln in lines:
        fields = ln.split(None, 5)
        expect(len(fields) == 6, f"{rel}: not a crontab line: {ln!r}")
        expect(all(re.fullmatch(r"[\d*/,-]+", f) for f in fields[:5]), f"{rel}: schedule {ln!r}")
        expect("%" not in fields[5].replace(r"\%", ""), f"{rel}: unescaped % in {ln!r}")
    expect("state export" in lines[0] and "--overwrite" in lines[0], f"{rel}: export line")
    expect("-mtime +30 -delete" in lines[1], f"{rel}: 30-day pruning line")
    ps = text("deploy/schedules/state-backup.ps1")
    expect(
        "state export" in ps and "[int]$KeepDays = 30" in ps, "state-backup.ps1: export, 30 days"
    )
    days = inspect.signature(configure_logging).parameters["retention_days"].default
    handler = inspect.signature(DailyJsonlFileHandler.__init__).parameters["retention_days"].default
    expect(days == handler == 30, f"log retention is {days}/{handler} days, the snippets say 30")
    return f"{rel} and state-backup.ps1: daily state export, 30-day pruning; logs kept {days} days"


# --------------------------------------------------------------------------- CI, pre-commit, repo


def check_ci() -> str:
    wf = load_yaml(".github/workflows/ci.yml")
    raw = text(".github/workflows/ci.yml")
    workflows = sorted(p.name for p in (ROOT / ".github" / "workflows").iterdir())
    expect(workflows == ["ci.yml"], f"unexpected workflows: {workflows}")
    triggers = wf.get("on") or wf.get(True)
    expect(set(triggers) == {"pull_request", "workflow_dispatch"}, f"triggers {sorted(triggers)}")
    expect(sorted(triggers["pull_request"]["branches"]) == ["develop", "main"], "PR branches")
    expect(wf["concurrency"].get("cancel-in-progress") is True, "cancel-in-progress")
    expect(wf.get("permissions") == {"contents": "read"}, "top-level permissions: contents read")
    jobs: dict[str, Any] = wf["jobs"]
    for name, job in jobs.items():
        perms = job.get("permissions")
        expect(perms in (None, {"contents": "read"}), f"job {name} widens permissions: {perms}")
    low = raw.lower()
    found = [p for p in PUBLISHING if p in low]
    expect(not found, f"ci.yml publishes or pushes: {found}")
    want_jobs = {"test", "core", "wheel", "deps", "benchmark", "docker", "deploy", "deploy-windows"}
    expect(want_jobs <= set(jobs), f"missing jobs: {sorted(want_jobs - set(jobs))}")
    # Every job blocks; plan 05 switched the benchmark on (a gate once on stays on).
    blocking = {"test", "core", "wheel", "deps", "benchmark", "docker", "deploy", "deploy-windows"}
    for name in blocking:
        expect(not jobs[name].get("continue-on-error"), f"job {name} must be blocking")
    matrix = jobs["test"]["strategy"]["matrix"]
    expect(
        sorted(matrix["os"]) == ["ubuntu-latest", "windows-latest"]
        and sorted(matrix["python"]) == ["3.11", "3.12"],
        "test matrix must be ubuntu/windows x 3.11/3.12",
    )

    def steps(job: str) -> dict[str, dict[str, Any]]:
        return {s.get("name", s.get("uses", "")): s for s in jobs[job]["steps"]}

    test = steps("test")
    enforced = {
        "Install (locked)": "uv sync --all-extras --frozen",
        "Secrets scan": "detect-secrets-hook --baseline .secrets.baseline",
        "Format": "ruff format --check",
        "Lint": "ruff check",
        "Type check": "mypy --strict",
        "Import boundaries": "lint-imports",
        "Import check": "import_module",
        "Strategy xs_rank builds": "build_strategy('xs_rank')",
        "Smoke gate": "scripts/smoke.py",
    }
    for name, needle in enforced.items():
        step = test.get(name)
        expect(step is not None and needle in step["run"], f"test step {name!r} missing or changed")
        assert step is not None
        expect(not step.get("continue-on-error"), f"test step {name!r} must be blocking")
    for name in ("Tests with coverage", "Coverage 100% on backtest, risk, validation"):
        expect(name in test, f"test step {name!r} missing")
        expect(not test[name].get("continue-on-error"), f"{name!r} must be blocking (plan 05)")
    core = steps("core")
    expect(core["Install (locked, no extras)"]["run"].strip() == "uv sync --frozen", "core install")
    expect("scripts/smoke.py" in core["Smoke gate"]["run"], "core job runs the smoke gate")
    wheel = steps("wheel")
    expect("pipx install" in wheel["pipx install the wheel"]["run"], "wheel job uses pipx")
    quick = wheel["Quickstart in an empty folder"]["run"]
    expect("kestrel init" in quick and "quickstart_synthetic.yaml" in quick, "wheel quickstart")
    deps = steps("deps")
    expect("uv lock --check" in deps["Lock file matches pyproject.toml"]["run"], "lock check")
    expect(
        not deps["Lock file matches pyproject.toml"].get("continue-on-error"), "lock check blocks"
    )
    expect(
        deps["Vulnerability audit"].get("continue-on-error") is True, "audit is information only"
    )
    docker = steps("docker")
    for name, needle in {
        "Dockerfile checks": "docker build --check",
        "Build image": "docker build --tag kestrel:ci .",
        "kestrel doctor in the image": "doctor --offline",
        "kestrel run --rehearse 1d in the image": "run --rehearse 1d",
        "Health check script in the image": "healthcheck.py",
        "Compose file is valid": "docker compose config",
    }.items():
        step = docker.get(name)
        expect(step is not None and needle in step["run"], f"docker step {name!r} missing")
        assert step is not None
        expect(not step.get("continue-on-error"), f"docker step {name!r} must be blocking")
    expect("--network none" in docker["kestrel run --rehearse 1d in the image"]["run"], "offline")
    expect("systemd-analyze verify" in steps("deploy")["systemd-analyze verify"]["run"], "systemd")
    win = steps("deploy-windows")
    expect("ParseFile" in win["Parse with Windows PowerShell 5.1"]["run"], "PowerShell parse")
    expect("Invoke-ScriptAnalyzer" in win["PSScriptAnalyzer"]["run"], "PSScriptAnalyzer")
    versions = set(re.findall(r'version: "(\d+\.\d+\.\d+)"', raw))
    expect(versions == {UV_VERSION}, f"setup-uv versions {versions}, want {UV_VERSION}")
    for name, job in jobs.items():
        for step in job["steps"]:
            if str(step.get("uses", "")).startswith("astral-sh/setup-uv"):
                expect(step["with"].get("enable-cache") is True, f"{name}: uv cache off")
    return (
        f"{len(jobs)} jobs; PR and manual triggers, cancel-in-progress, read-only; test matrix 2x2 "
        "with xs_rank on every leg; core, wheel (pipx), lock, docker, deploy files, pytest with "
        "coverage, the 100% step and the benchmark blocking; only the audit is informational; "
        "nothing published"
    )


def check_precommit() -> str:
    cfg = load_yaml(".pre-commit-config.yaml")
    hooks = {h["id"]: h for repo in cfg["repos"] for h in repo["hooks"]}
    for hook in (
        "ruff-check",
        "ruff-format",
        "mypy",
        "lint-imports",
        "detect-secrets",
        "uv-lock",
        "check-added-large-files",
        "detect-private-key",
    ):
        expect(hook in hooks, f"pre-commit hook {hook} missing")
    expect("--baseline .secrets.baseline" in hooks["detect-secrets"]["entry"], "baseline")
    expect("uv lock --check" in hooks["uv-lock"]["entry"], "uv-lock hook")
    expect("uv run pre-commit install" in text(".pre-commit-config.yaml"), "install line")
    run([uv(), "run", "--frozen", "pre-commit", "validate-config", ".pre-commit-config.yaml"])
    return (
        f"{len(hooks)} hooks mirror CI (ruff, mypy, import-linter, secrets baseline, lock), valid"
    )


def check_repo_hygiene() -> str:
    sec = text("SECURITY.md")
    for needle in ("paper", "security/advisories/new", "Never include a\nreal API key"):
        expect(needle in sec, f"SECURITY.md lacks {needle!r}")
    tpl = text(".github/pull_request_template.md")
    for needle in (
        "Paper and sandbox only",
        "No secrets",
        "feat/<plan_id>",
        "Only files this plan owns",
        "uv lock --check",
        "mypy --strict",
        "scripts/smoke.py",
        "scripts/checks/<plan_id>.py",
        "Google-style docstrings",
        "Conventional commits",
        "three logged attempts",
        "docs/handoff/<plan_id>.md",
    ):
        expect(needle in tpl, f"PR template lacks {needle!r}")
    ascii_only("SECURITY.md")
    ascii_only(".github/pull_request_template.md")
    return "SECURITY.md (paper only, private report path); PR template with the section 4 checklist"


def check_smoke() -> str:
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import smoke
    finally:
        sys.path.pop(0)
    pending = [s.name for s in smoke.STEPS if s.status != "required"]
    expect(not pending, f"smoke steps still pending: {pending}")
    t0 = time.perf_counter()
    out = run([sys.executable, str(ROOT / "scripts" / "smoke.py")], timeout=600).stdout
    took = time.perf_counter() - t0
    expect("smoke: ok" in out, "smoke gate did not report ok")
    passed = [ln for ln in out.splitlines() if ln.startswith("PASS ")]
    expect(len(passed) == len(smoke.STEPS), f"{len(passed)} of {len(smoke.STEPS)} steps passed")
    expect(took < SMOKE_BUDGET_S, f"smoke gate took {took:.0f} s, budget {SMOKE_BUDGET_S:.0f} s")
    return f"all {len(smoke.STEPS)} smoke steps required and passing in {took:.0f} s (< 90 s)"


def check_contracts_doc() -> str:
    doc = text("docs/CONTRACTS.md")
    entries = {
        "02g run ledger": ("SqliteRunLedger", "write_run_json", "state/ledger.db"),
        "02a data conventions": ("purpose=\"research\" | \"live\"", "`filled`", "00:00 UTC"),
        "02b helpers": ("schema_problems", "state_to_json", "state_from_json", "assert_causal",
                        "find_lookahead"),
        "03d xs_rank": ("bind_run", "diagnostics", "ml_available", "kestrel[ml]"),
        "03e usage store": ("MemoryUsageStore",),
        "03b live": ("open_readonly", "open_existing", "try_halt", "request_halt", "resume_halt",
                     "run_forever(secrets=...)", "prefill_cache"),
        "03a validation": ("run_validation", "payload_hash", "trials_text"),
        "04a wiring": ("Composition root (`kestrel.wiring`", "run_gate", "resolve_config",
                       "Ctrl+C 130", '"ok": false'),
        "04b packaging": ("Packaging and deployment", "deploy/healthcheck.py", "apscheduler<4"),
    }  # fmt: skip
    missing = [f"{k}: {n}" for k, names in entries.items() for n in names if n not in doc]
    expect(not missing, f"CONTRACTS.md lacks {missing[:4]}")
    # The names it lists resolve.
    from kestrel.features.causality import assert_causal, find_lookahead  # noqa: F401
    from kestrel.integrations.llm import MemoryUsageStore
    from kestrel.ledger import DEFAULT_LEDGER_PATH, SqliteRunLedger, provenance, write_run_json  # noqa: F401
    from kestrel.live.kill_switch import request_halt, resume_halt  # noqa: F401
    from kestrel.live.runner import LiveRunner, summary_line  # noqa: F401
    from kestrel.live.state import StateStore
    from kestrel.strategies.base import Strategy, state_from_json, state_to_json  # noqa: F401
    from kestrel.strategies.xs_rank import XsRank, ml_available, rank_ic, usable_rows  # noqa: F401
    from kestrel.validation import ValidationReport, latest_verdict, run_validation  # noqa: F401
    from kestrel.wiring import resolve_config, run_gate  # noqa: F401

    expect(DEFAULT_LEDGER_PATH.as_posix() == "state/ledger.db", "ledger default path changed")
    for owner, attrs in (
        (StateStore, ("open", "open_existing", "open_readonly", "try_halt", "resume", "export")),
        (LiveRunner, ("serve", "run_forever", "rehearse")),
        (XsRank, ("available", "bind_run", "training_frame", "diagnostics")),
        (ValidationReport, ("payload", "payload_json", "payload_hash", "problems", "from_dict",
                            "trials_text")),
        (Strategy, ("schema_problems",)),
    ):  # fmt: skip
        absent = [a for a in attrs if not hasattr(owner, a)]
        expect(not absent, f"{owner.__name__} lacks {absent}")
    for impl in (StateStore, MemoryUsageStore):
        expect(all(hasattr(impl, m) for m in ("add_llm_usage", "llm_tokens_since")), impl.__name__)
    # The smoke table matches scripts/smoke.py: every step listed, every one required.
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import smoke
    finally:
        sys.path.pop(0)
    for step in smoke.STEPS:
        row = re.search(rf"^\| `{re.escape(step.name)}`.*?\| (required|pending) \|", doc, re.M)
        expect(row is not None, f"CONTRACTS smoke table lacks {step.name}")
        assert row is not None
        expect(row.group(1) == step.status, f"CONTRACTS says {step.name} is {row.group(1)}")
    expect("| Docker build (`docker` job, Ubuntu) |" in doc and "| plan 04b |" in doc, "CI table")
    return f"CONTRACTS lists the 9 requested entries (names resolve), {len(smoke.STEPS)} smoke rows"


def check_d15() -> str:
    files = tracked(
        "uv.lock", ".secrets.baseline", "Dockerfile", "docker-compose.yml", ".dockerignore"
    )
    absent = {
        "uv.lock",
        ".secrets.baseline",
        "Dockerfile",
        "docker-compose.yml",
        ".dockerignore",
    } - files
    expect(not absent, f"not committed: {sorted(absent)} (D15)")
    deploy = tracked("deploy")
    missing = [p for p in DEPLOY_FILES if p not in deploy] + (
        ["deploy/healthcheck.py"] if "deploy/healthcheck.py" not in deploy else []
    )
    expect(not missing, f"supervision files not committed: {missing}")
    jobs = load_yaml(".github/workflows/ci.yml")["jobs"]
    expect(not jobs["docker"].get("continue-on-error"), "the Docker build gate is off (D15)")
    return (
        "D15: uv.lock, .secrets.baseline, Dockerfile, compose, .dockerignore, deploy/ committed; "
        "Docker gate on"
    )


def check_handoff() -> str:
    path = ROOT / "docs" / "handoff" / "04b.md"
    expect(path.is_file(), "docs/handoff/04b.md missing")
    note = path.read_text(encoding="utf-8")
    for heading in ("Done", "Not done and why", "Requests for other owners", "Decisions"):
        expect(re.search(rf"^(## )?{re.escape(heading)}\b", note, re.M), f"no {heading!r} section")
    for needle in (
        "Summary line",
        "Defects closed",
        "Contract changes",
        "Dependency requests",
        "Owner decisions",
        "Smoke gate: pass",
        "Decisions",
        "D15",
        "unproven",
        "release",
    ):
        expect(needle in note, f"handoff lacks {needle!r}")
    return "docs/handoff/04b.md has the template sections, D15, requests, decisions, release steps"


# --------------------------------------------------------------------------- runner

CHECKS: tuple[tuple[str, Callable[[], str], str], ...] = (
    # (name, function, kind): kind "static" and "slow" are skipped by --fast
    ("ruff-check", check_ruff, "static"),
    ("ruff-format", check_format, "static"),
    ("mypy", check_mypy, "static"),
    ("lint-imports", check_lint_imports, "static"),
    ("secrets-scan", check_secrets, "static"),
    ("deps-floors", check_deps_floors, "fast"),
    ("wheel-contents", check_wheel_contents, "fast"),
    ("wheel-install", check_wheel_install, "slow"),
    ("image-steps", check_image_steps, "slow"),
    ("dockerfile", check_dockerfile, "fast"),
    ("compose", check_compose, "fast"),
    ("healthcheck", check_healthcheck, "fast"),
    ("systemd", check_systemd, "fast"),
    ("windows", check_windows, "fast"),
    ("schedules", check_schedules, "fast"),
    ("ci-workflow", check_ci, "fast"),
    ("precommit", check_precommit, "fast"),
    ("repo-hygiene", check_repo_hygiene, "fast"),
    ("contracts-doc", check_contracts_doc, "fast"),
    ("d15", check_d15, "fast"),
    ("handoff", check_handoff, "fast"),
    ("smoke", check_smoke, "slow"),
)


def main(argv: list[str] | None = None) -> int:
    global SCRATCH
    parser = argparse.ArgumentParser(description="plan 04b done-when checks")
    parser.add_argument("--fast", action="store_true", help="skip static, install and smoke checks")
    parser.add_argument("--only", default="", help="comma-separated check names")
    args = parser.parse_args(argv)
    only = {n.strip() for n in args.only.split(",") if n.strip()}
    unknown = only - {name for name, _, _ in CHECKS}
    if unknown:
        parser.error(f"unknown checks: {sorted(unknown)}")
    failed: list[str] = []
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kestrel-check04b-", ignore_cleanup_errors=True) as tmp:
        SCRATCH = Path(tmp)
        for name, fn, kind in CHECKS:
            if only and name not in only:
                continue
            if args.fast and kind != "fast" and not only:
                print(f"SKIP  {name} (--fast)")
                continue
            t0 = time.perf_counter()
            try:
                detail, ok = fn(), True
            except CheckError as exc:
                detail, ok = str(exc), False
            except Exception as exc:  # noqa: BLE001 - any crash is a failed check
                detail, ok = f"{type(exc).__name__}: {exc}", False
                traceback.print_exc()
            print(
                f"{'PASS' if ok else 'FAIL':5} {name}: {detail} [{time.perf_counter() - t0:.1f}s]"
            )
            if not ok:
                failed.append(name)
    total = time.perf_counter() - started
    if failed:
        print(f"checks/04b: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/04b: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
