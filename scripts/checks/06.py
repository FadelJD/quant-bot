"""Re-run every "Done when" check of plan 06 (release-ready 0.1.0 and owner handover).

Standard library plus kestrel only. No broker, exchange or market-data host is contacted: the
wheel is built and installed with ``uv --offline`` from the cache ``uv sync`` filled, and the
rehearsals run on a simulated clock and the mock broker. The one network call is
``git ls-remote --tags origin`` (GitHub), which proves no tag was pushed. One line per check;
exit 1 if any check fails. From the repository root:

    uv run python scripts/checks/06.py
    uv run python scripts/checks/06.py --fast          # skip static tools, build and rehearsals
    uv run python scripts/checks/06.py --only owner-todo,release-audit

Done-when lines (plan 06 under the brief's override: no tag, no release, no publish) and the
checks that cover them:

- Version 0.1.0 agrees everywhere: ``version``.
- CHANGELOG in Keep a Changelog form with Added and Known limitations: ``changelog``.
- OWNER_TODO complete, dated, the six start-up steps first, no secret value: ``owner-todo``.
- Pre-release audit (D01 to the last register id closed or deferred, I1 to I10, spec coverage),
  paper-only, secrets, build, performance and success-criteria records: ``release-audit``,
  ``cited-tests``.
- Paper only: ``paper-only`` (grep of the tracked tree for live hosts plus the structural facts
  that leave no flag, environment variable or config path to a live endpoint).
- Secrets: ``secrets-scan`` (CI form, ``.env`` ignored, empty template values) and
  ``history-scan`` (every commit on every ref, key-shaped strings counted, never printed).
- Wheel installs in a clean folder and the quickstart passes: ``wheel-install``.
- The three 7-day rehearsals exit 0 with broker, runner and store matching: ``rehearsals``.
- No tag, locally or on origin: ``no-tag``.
- Static gates: ``ruff-check``, ``ruff-format``, ``mypy``, ``lint-imports``.
- Handoff note: ``handoff``.
"""

from __future__ import annotations

import argparse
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
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = Path(tempfile.gettempdir())
"""Replaced by a fresh temporary folder in :func:`main`."""

VERSION = "0.1.0"
RELEASE_DATE = "2026-12-16"
RELEASE_DOC = "docs/release/0.1.0.md"
MASTER_INDEX = "plans/2026_11_11_00_master_index_and_execution_order.md"
STRATEGIES = ("sma_cross", "boll_revert", "xs_rank")
DATE = re.compile(r"\b20\d\d-\d\d-\d\d\b")

AUDIT_SECTIONS = (
    "(a) Pre-release audit",
    "(b) Paper-only audit",
    "(c) Secrets audit",
    "(d) Build and install proof",
    "(e) Performance record",
    "(f) Success criteria",
)

# The six start-up steps of plan 06 item 8, in order: (what the line must contain, label).
START_STEPS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("paper account", "testnet key"), "paper account or testnet key"),
    (("environment variables", "names only"), "environment variable names"),
    (("kestrel doctor",), "kestrel doctor"),
    (("kestrel run --rehearse 7d", "summary"), "kestrel run --rehearse 7d"),
    (("kestrel validate --config",), "kestrel validate --config"),
    (("kestrel run --config", "supervisor"), "kestrel run --config under a supervisor"),
)
ADAPTER_SECRETS = (
    "APCA_API_KEY_ID",
    "APCA_API_SECRET_KEY",
    "KESTREL_CCXT_EXCHANGE",
    "KESTREL_CCXT_API_KEY",
    "KESTREL_CCXT_SECRET",
)

# Live trading and market hosts. A hit is allowed only in the deny list, the Bitkub refusal
# message, a test or check, or documentation (a warning or an audit record).
LIVE_HOSTS = re.compile(
    r"(?<![\w.-])(?:api|broker-api)\.alpaca\.markets"
    r"|(?<![\w.-])(?:api[1-4]?|fapi|dapi|eapi|papi|www)\.binance\.com"
    r"|api\.binance\.us"
    r"|(?<![\w.-])api\.(?:bybit\.com|bytick\.com|bybit\.nl|bybit\.eu|bybit\.id)"
    r"|(?<![\w.-])(?:www|aws|eea|us)\.okx\.com"
    r"|api\.kraken\.com|futures\.kraken\.com"
    r"|api(?:\.exchange)?\.coinbase\.com|drb\.coinbase\.com"
    r"|api\.bitkub\.com"
)
ALLOWED_LIVE_HOST_PLACES: tuple[tuple[str, str], ...] = (
    ("src/kestrel/execution/safety.py", "deny list"),
    ("src/kestrel/execution/bitkub_adapter.py", "refusal message"),
    ("tests/", "test"),
    ("scripts/checks/", "check"),
    ("scripts/smoke.py", "check"),
    ("docs/", "documentation"),
    ("plans/", "documentation"),
    ("README.md", "documentation"),
    ("CHANGELOG.md", "documentation"),
    (".github/pull_request_template.md", "documentation"),
)
LIVE_SWITCHES = re.compile(
    r"paper\s*=\s*False|set_sandbox_mode\(\s*False|url_override\s*=|--live\b"
    r"|KESTREL_LIVE|live_mode|allow_live|APCA_API_BASE_URL"
)

KEY_PATTERNS: dict[str, str] = {
    "aws_access_key_id": r"\bAKIA[0-9A-Z]{16}\b",
    "anthropic_key": r"\bsk-ant-[A-Za-z0-9_-]{20,}",
    "openai_key": r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}",
    "telegram_bot_token": r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b",
    "alpaca_key_id": r"\b[PA]K[A-Z0-9]{18}\b",
    "private_key_block": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "github_token": r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{22,})",
    "slack_token": r"\bxox[baprs]-[A-Za-z0-9-]{10,}",
    "assigned_secret": (
        r"(?i)(?:api[_-]?key|secret|token|password)[\"']?\s*[:=]\s*[\"'][A-Za-z0-9/+_-]{24,}[\"']"
    ),
}
"""Key shapes searched for in the whole history. Matches are counted, never printed."""
HASHED_SECRET_LINE = re.compile(r'^[+-]\s*"hashed_secret": "[0-9a-f]{40}",?$')
"""A ``.secrets.baseline`` entry: the SHA-1 of a reviewed false positive, not a secret."""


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
    full_env.pop("KESTREL_INTEGRATION", None)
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
        raise CheckError(f"`{' '.join(cmd[:5])}` exited {proc.returncode}: {tail}")
    return proc


def uv() -> str:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return path


def text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def sections(doc: str, level: int = 2) -> list[tuple[str, str]]:
    """``(heading, body)`` for each heading of ``level`` in a Markdown document."""
    marker = "#" * level + " "
    out: list[tuple[str, str]] = []
    current: str | None = None
    body: list[str] = []
    fenced = False
    for line in doc.splitlines():
        if line.strip().startswith("```"):
            fenced = not fenced
        if not fenced and line.startswith(marker):
            if current is not None:
                out.append((current, "\n".join(body)))
            current, body = line[len(marker) :].strip(), []
        elif current is not None:
            body.append(line)
    if current is not None:
        out.append((current, "\n".join(body)))
    return out


def register_ids() -> list[str]:
    """Defect ids in the master index register (section 8), in order."""
    ids = re.findall(r"^\| (D\d\d) \|", text(MASTER_INDEX), re.M)
    expect(ids, "no defect ids found in the master index register")
    return ids


# --------------------------------------------------------------------------- static checks


def check_ruff() -> str:
    run([uv(), "run", "--frozen", "ruff", "check", "."])
    return "ruff check . clean"


def check_format() -> str:
    run([uv(), "run", "--frozen", "ruff", "format", "--check", "."])
    return "ruff format --check . clean"


def check_mypy() -> str:
    out = run([uv(), "run", "--frozen", "mypy", "--strict"]).stdout
    return out.strip().splitlines()[-1] if out.strip() else "mypy --strict clean"


def check_lint_imports() -> str:
    out = run([uv(), "run", "--frozen", "lint-imports"]).stdout
    m = re.search(r"Contracts: (\d+) kept, (\d+) broken", out)
    expect(m is not None and m.group(2) == "0", "import-linter reports broken contracts")
    assert m is not None
    return f"lint-imports: {m.group(1)} contracts kept, 0 broken"


# --------------------------------------------------------------------------- version, changelog


def check_version() -> str:
    import kestrel

    pyproject = tomllib.loads(text("pyproject.toml"))["project"]["version"]
    out = run([uv(), "run", "--frozen", "kestrel", "--version"]).stdout.strip()
    expect(pyproject == VERSION, f"pyproject.toml version {pyproject!r} != {VERSION}")
    expect(kestrel.__version__ == VERSION, f"kestrel.__version__ {kestrel.__version__!r}")
    expect(out == f"kestrel {VERSION}", f"`kestrel --version` printed {out!r}")
    return f"pyproject.toml, kestrel.__version__ and `kestrel --version` all say {VERSION}"


def check_changelog() -> str:
    doc = text("CHANGELOG.md")
    expect(doc.startswith("# Changelog\n"), "CHANGELOG.md must start with '# Changelog'")
    expect("keepachangelog.com" in doc, "CHANGELOG.md does not name Keep a Changelog")
    heads = [h for h, _ in sections(doc)]
    want = f"[{VERSION}] - {RELEASE_DATE}"
    expect(want in heads, f"no '## {want}' entry (found {heads})")
    body = dict(sections(doc))[want]
    subs = dict(sections(body, level=3))
    counts: dict[str, int] = {}
    for name in ("Added", "Known limitations"):
        expect(name in subs, f"0.1.0 entry has no '### {name}'")
        counts[name] = len(re.findall(r"^- ", subs[name], re.M))
        expect(counts[name] >= 5, f"'### {name}' has only {counts[name]} entries")
    expect(
        not re.search(r"^\[[^\]]+\]:\s*\S", doc, re.M),
        "CHANGELOG.md has link definitions; no tag exists to link to",
    )
    return (
        f"Keep a Changelog: {VERSION} dated {RELEASE_DATE}, {counts['Added']} Added and "
        f"{counts['Known limitations']} Known limitations entries, no tag links"
    )


# --------------------------------------------------------------------------- OWNER_TODO


def check_owner_todo() -> str:
    from kestrel.config import Secrets

    doc = text("docs/OWNER_TODO.md")
    secs = sections(doc)
    expect(secs, "OWNER_TODO has no sections")
    first_head, first_body = secs[0]
    expect("Start a paper run" in first_head, f"first section is {first_head!r}")
    expect(DATE.search(first_head), "the 'Start a paper run' heading carries no date")
    steps = re.findall(r"^(\d+)\. (.*(?:\n {3}.*)*)", first_body, re.M)
    expect(len(steps) == 6, f"'Start a paper run' has {len(steps)} numbered steps, not 6")
    for i, ((num, body), (needles, label)) in enumerate(zip(steps, START_STEPS, strict=True), 1):
        flat = " ".join(body.split())
        expect(int(num) == i, f"step {i} is numbered {num}")
        missing = [n for n in needles if n not in flat]
        expect(not missing, f"step {i} is not '{label}' (lacks {missing})")
    # Step 2 names variables, never values, and only names kestrel reads.
    aliases = {f.alias for f in Secrets.model_fields.values() if f.alias}
    named = set(re.findall(r"`([A-Z][A-Z0-9_]{4,})`", steps[1][1]))
    expect(set(ADAPTER_SECRETS) <= named, f"step 2 lacks {sorted(set(ADAPTER_SECRETS) - named)}")
    expect(named <= aliases, f"step 2 names variables kestrel never reads: {named - aliases}")
    secret_aliases = {
        f.alias for f in Secrets.model_fields.values() if f.alias and "Secret" in str(f.annotation)
    }
    for alias in secret_aliases:
        m = re.search(rf"\b{alias}\s*[=:]\s*[^\s`]", doc)
        expect(m is None, f"OWNER_TODO assigns a value to the secret {alias}")
    for name, pat in KEY_PATTERNS.items():
        expect(not re.search(pat, doc), f"OWNER_TODO holds a {name}-shaped string")
    heads = [h for h, _ in secs]
    expect(
        any(h.startswith("Open decisions (spec section 21)") for h in heads),
        "no 'Open decisions (spec section 21)' section",
    )
    decisions = dict(secs)[next(h for h in heads if h.startswith("Open decisions"))]
    n_dec = len(re.findall(r"^- \[[ x]\] .*", decisions, re.M))
    expect(n_dec == 6, f"{n_dec} open decisions, spec section 21 has 6")
    expect(decisions.count("Default taken") == 6, "every decision needs its 'Default taken'")
    for wave in ("2", "3", "4", "5"):
        expect(
            any(h.startswith(f"Owner checks from wave {wave}") for h in heads),
            f"the wave {wave} owner checks section is gone",
        )
    undated: list[str] = []
    n_open = 0
    for head, body in secs:
        for line in body.splitlines():
            if re.match(r"^\s*(?:- |\d+\. )\[ \]", line):
                n_open += 1
                if not (DATE.search(line) or DATE.search(head)):
                    undated.append(line.strip()[:50])
    expect(not undated, f"undated open items: {undated[:3]}")
    return (
        f"six start-up steps first ({first_head}); {len(named)} variable names, no values; "
        f"6 spec 21 decisions with defaults; {n_open} open items, each dated"
    )


# --------------------------------------------------------------------------- release audit


def check_release_audit() -> str:
    doc = text(RELEASE_DOC)
    heads = [h for h, _ in sections(doc)]
    for want in AUDIT_SECTIONS:
        expect(any(h.startswith(want) for h in heads), f"{RELEASE_DOC} lacks '## {want}'")
    ids = register_ids()
    status: dict[str, str] = {}
    for m in re.finditer(r"^\| (D\d\d) \| (closed|deferred)\b", doc, re.M):
        status[m.group(1)] = m.group(2)
    missing = [d for d in ids if d not in status]
    expect(not missing, f"register ids without a status in {RELEASE_DOC}: {missing}")
    extra = sorted(set(status) - set(ids))
    expect(not extra, f"{RELEASE_DOC} has ids not in the register: {extra}")
    for d, s in status.items():
        if s == "deferred":
            row = re.search(rf"^\| {d} \| deferred \|(.*)$", doc, re.M)
            expect(row and len(row.group(1).strip(" |")) > 20, f"{d} is deferred without a reason")
    additions = re.findall(r"^\| (I\d+) \| (shipped|not in 0\.1\.0)\b", doc, re.M)
    expect(
        sorted({i for i, _ in additions}) == sorted(f"I{n}" for n in range(1, 11)),
        f"additions I1 to I10 need a status (found {sorted({i for i, _ in additions})})",
    )
    for needle in ("Spec coverage", "Gaps", "Success criteria", "7-day"):
        expect(needle in doc, f"{RELEASE_DOC} lacks {needle!r}")
    closed = sum(1 for s in status.values() if s == "closed")
    return (
        f"6 audit sections; {len(ids)} defects ({ids[0]} to {ids[-1]}): {closed} closed, "
        f"{len(ids) - closed} deferred; I1 to I10 each with a status"
    )


def defined_tests() -> dict[str, set[str]]:
    """``test_dNN_*`` function name -> files under tests/ that define it."""
    out: dict[str, set[str]] = {}
    for path in (ROOT / "tests").rglob("test_*.py"):
        rel = path.relative_to(ROOT).as_posix()
        for name in re.findall(r"^\s*def (test_d\d\d_\w+)\(", path.read_text("utf-8"), re.M):
            out.setdefault(name, set()).add(rel)
    return out


def check_cited_tests() -> str:
    doc = text(RELEASE_DOC)
    defined = defined_tests()
    cited_pairs = re.findall(r"(tests/[\w/]+\.py)::(test_d\d\d_\w+)", doc)
    cited_bare = set(re.findall(r"\b(test_d\d\d_\w+)\b(?!\.py)", doc))  # not file names
    expect(cited_bare, f"{RELEASE_DOC} cites no named defect test")
    absent = sorted(n for n in cited_bare if n not in defined)
    expect(not absent, f"cited tests that do not exist in tests/: {absent[:4]}")
    wrong = [f"{p}::{n}" for p, n in cited_pairs if p not in defined.get(n, set())]
    expect(not wrong, f"cited tests not in the named file: {wrong[:3]}")
    uncited = sorted(set(defined) - cited_bare)
    expect(not uncited, f"named defect tests the audit does not cite: {uncited[:4]}")
    checks = set(re.findall(r"scripts/checks/(\w+)\.py", doc))
    gone = sorted(c for c in checks if not (ROOT / "scripts" / "checks" / f"{c}.py").is_file())
    expect(not gone, f"cited check scripts that do not exist: {gone}")
    ids = {n[5:8].upper() for n in cited_bare}
    return (
        f"{len(cited_bare)} named tests cited for {len(ids)} defects, all defined where cited; "
        f"every test_dNN_ in tests/ cited; {len(checks)} check scripts cited exist"
    )


# --------------------------------------------------------------------------- paper only


def check_paper_only() -> str:
    from kestrel.config import AdapterConfig, Secrets
    from kestrel.errors import ConfigError
    from kestrel.execution.safety import (
        ALPACA_PAPER_URL,
        CCXT_SANDBOX_HOSTS,
        KNOWN_LIVE_URLS,
        assert_paper_endpoint,
    )

    grep = run(["git", "grep", "-n", "-I", "-P", LIVE_HOSTS.pattern, "--", "."], ok=False)
    expect(grep.returncode in (0, 1), f"git grep failed: {grep.stderr.strip()[:200]}")
    by_kind: dict[str, int] = {}
    bad: list[str] = []
    for line in grep.stdout.splitlines():
        path = line.split(":", 1)[0]
        kind = next((k for p, k in ALLOWED_LIVE_HOST_PLACES if path.startswith(p)), None)
        if kind is None or path == "uv.lock":
            if path != "uv.lock":
                bad.append(path)
            continue
        by_kind[kind] = by_kind.get(kind, 0) + 1
    expect(not bad, f"live hosts outside the allowed places: {sorted(set(bad))[:5]}")
    # No switch to a live endpoint anywhere in the package, configs or deployment files.
    switches = run(
        ["git", "grep", "-n", "-I", "-P", LIVE_SWITCHES.pattern, "--", "src", "configs", "deploy",
         "Dockerfile", "docker-compose.yml", ".env.example"],
        ok=False,
    )  # fmt: skip
    hits = [
        ln
        for ln in switches.stdout.splitlines()
        # docstrings that state the rule are fine; assignments and flags are not
        if not re.search(r"no ``url_override``|no ``--live``|``url_override``", ln)
    ]
    expect(not hits, f"live switch in shipped files: {[h[:80] for h in hits[:3]]}")
    fields = set(AdapterConfig.model_fields)
    expect(fields == {"kind", "exchange", "mock_scenario"}, f"AdapterConfig fields {fields}")
    kinds = AdapterConfig.model_fields["kind"].annotation
    expect(set(getattr(kinds, "__args__", ())) == {"mock", "ccxt", "alpaca"}, f"kinds {kinds}")
    aliases = {f.alias or "" for f in Secrets.model_fields.values()}
    urlish = [a for a in aliases if re.search(r"URL|BASE|ENDPOINT|HOST|LIVE", a)]
    expect(not urlish, f"environment variables that could pick an endpoint: {urlish}")
    expect(ALPACA_PAPER_URL == "https://paper-api.alpaca.markets", "Alpaca paper URL changed")
    for exchange, hosts in CCXT_SANDBOX_HOSTS.items():
        for host in hosts:
            expect(re.search(r"testnet|sandbox", host), f"{exchange} host {host} is no testnet")
    refused = 0
    for url in KNOWN_LIVE_URLS:
        for provider in ("alpaca", "ccxt"):
            try:
                assert_paper_endpoint(url, provider=provider)
            except ConfigError:
                refused += 1
            else:
                raise CheckError(f"{provider} accepted live URL {url}")
    help_out = run([uv(), "run", "--frozen", "kestrel", "run", "--help"]).stdout
    expect("--live" not in help_out, "`kestrel run --help` offers --live")
    tally = ", ".join(f"{k} {v}" for k, v in sorted(by_kind.items()))
    return (
        f"live-host hits only in allowed places ({tally}); no live switch in src, configs or "
        f"deploy; adapter kinds mock/ccxt/alpaca, no URL field or variable; "
        f"{refused} refusals of {len(KNOWN_LIVE_URLS)} live URLs x 2 providers"
    )


# --------------------------------------------------------------------------- secrets


def check_secrets_scan() -> str:
    from kestrel.config import Secrets

    files = [f for f in run(["git", "ls-files", "-z"]).stdout.split("\0") if f]
    hook = [uv(), "run", "--frozen", "detect-secrets-hook", "--baseline", ".secrets.baseline"]
    run([*hook, *files])
    expect(".env" not in files, ".env is tracked")
    ignored = run(["git", "check-ignore", "-q", ".env"], ok=False)
    expect(ignored.returncode == 0, ".env is not git-ignored")
    secret_aliases = {
        f.alias
        for f in Secrets.model_fields.values()
        if f.alias and "SecretStr" in str(f.annotation)
    }
    for rel in (".env.example", "src/kestrel/_templates/env.example"):
        for line in text(rel).splitlines():
            name, sep, value = line.partition("=")
            if sep and name.strip() in secret_aliases:
                expect(value.strip() == "", f"{rel} gives {name.strip()} a value")
    return (
        f"detect-secrets (CI form) clean on {len(files)} tracked files; .env ignored and "
        f"untracked; {len(secret_aliases)} secret names empty in both env templates"
    )


def check_history_scan() -> str:
    refs = run(["git", "rev-list", "--all"]).stdout.split()
    log = run(["git", "log", "-p", "--all", "--cc", "--no-color"], timeout=600).stdout
    counts = dict.fromkeys(KEY_PATTERNS, 0)
    where: set[str] = set()
    commit = path = "?"
    for line in log.splitlines():
        if line.startswith("commit ") and re.fullmatch(r"commit [0-9a-f]{40}.*", line):
            commit = line.split()[1][:9]
        elif line.startswith("diff --"):
            path = line.rsplit(" ", 1)[-1].removeprefix("b/")
        if HASHED_SECRET_LINE.match(line):
            continue
        for name, pat in KEY_PATTERNS.items():
            n = len(re.findall(pat, line))
            if n:
                counts[name] += n
                where.add(f"{commit}:{path}")
    found = {k: v for k, v in counts.items() if v}
    expect(not found, f"key-shaped strings in history: {found} at {sorted(where)[:5]}")
    return (
        f"{len(refs)} commits on all refs, {len(log.splitlines())} patch lines: 0 matches for "
        f"{len(KEY_PATTERNS)} key patterns (values never printed)"
    )


# --------------------------------------------------------------------------- wheel


def readme_first_line(command: str) -> str:
    """The ``# =>`` line that follows ``command`` in the README's bash quickstart."""
    lines = text("README.md").splitlines()
    for i, line in enumerate(lines[:-1]):
        if line.strip() == command and lines[i + 1].startswith("# => "):
            return lines[i + 1].removeprefix("# => ").strip()
    raise CheckError(f"README has no expected line for {command!r}")


def check_wheel_install() -> str:
    dist = SCRATCH / "dist"
    run([uv(), "build", "--offline", "--out-dir", str(dist)], timeout=600)
    wheels = sorted(dist.glob(f"kestrel-{VERSION}-*.whl"))
    sdists = sorted(dist.glob(f"kestrel-{VERSION}.tar.gz"))
    expect(len(wheels) == 1 and len(sdists) == 1, f"uv build gave {sorted(dist.iterdir())}")
    venv = SCRATCH / "venv"
    run([uv(), "venv", "--offline", "--python", sys.executable, str(venv)])
    py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    exe = venv / ("Scripts/kestrel.exe" if os.name == "nt" else "bin/kestrel")
    run([uv(), "pip", "install", "--offline", "--python", str(py), str(wheels[0])], timeout=900)
    folder = SCRATCH / "empty-folder"
    folder.mkdir()
    env = {"PYTHONDONTWRITEBYTECODE": "1", "COLUMNS": "200"}

    def kestrel(*args: str) -> str:
        return run([str(exe), *args], cwd=folder, env=env, timeout=600).stdout

    where = run([str(py), "-c", "import kestrel; print(kestrel.__file__)"], cwd=folder).stdout
    expect(
        not Path(where.strip()).resolve().is_relative_to(ROOT),
        f"kestrel imported from the checkout ({where.strip()}), not the wheel",
    )
    version = kestrel("--version").strip()
    expect(version == f"kestrel {VERSION}", f"installed `kestrel --version` printed {version!r}")
    kestrel("init")
    expect((folder / "configs" / "quickstart_synthetic.yaml").is_file(), "init wrote no configs")
    expect((folder / ".env").is_file(), "init wrote no .env")
    cfg = "configs/quickstart_synthetic.yaml"
    fetch = kestrel("data", "fetch", "--config", cfg).strip().splitlines()
    want = readme_first_line(f"uv run kestrel data fetch --config {cfg}")
    expect(fetch and fetch[0] == want, f"data fetch printed {fetch[:1]}, README says {want!r}")
    back = kestrel("backtest", "--config", cfg).strip().splitlines()
    want = readme_first_line(f"uv run kestrel backtest --config {cfg}")
    expect(back and back[0] == want, f"backtest printed {back[:1]}, README says {want!r}")
    run_id = want.split(": ", 1)[1]
    report = folder / "reports" / run_id / "report.html"
    expect(report.is_file(), f"no {report.relative_to(folder)}")
    metrics = json.loads((report.parent / "metrics.json").read_text(encoding="utf-8"))
    expect(metrics.get("verdict") in {"pass", "caution", "fail"}, "the quickstart has no verdict")
    return (
        f"uv build: {wheels[0].name} and {sdists[0].name}; wheel installed in a fresh venv "
        f"(offline); in an empty folder `kestrel --version`, `init`, the README quickstart "
        f"(first lines as the README says) and report.html with verdict {metrics['verdict']}"
    )


# --------------------------------------------------------------------------- rehearsals


def check_rehearsals() -> str:
    parts: list[str] = []
    for strategy in STRATEGIES:
        t0 = time.perf_counter()
        proc = run(
            [uv(), "run", "--frozen", "kestrel", "run", "--rehearse", "7d", "--config",
             "configs/paper_crypto.yaml", "--strategy", strategy, "--json"],
            timeout=900,
        )  # fmt: skip
        secs = time.perf_counter() - t0
        try:
            summary = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise CheckError(f"{strategy}: --json output is not one JSON document: {exc}") from None
        problems = summary.get("problems")
        expect(summary.get("ok") is True, f"{strategy}: rehearsal not ok: {problems}")
        for key in ("positions_match", "orders_match"):
            expect(summary.get(key) is True, f"{strategy}: {key} is {summary.get(key)!r}")
        parts.append(
            f"{strategy} exit 0 in {secs:.0f}s ({summary.get('halts', '?')} halts, books match)"
        )
    return "7-day rehearsals on configs/paper_crypto.yaml: " + ", ".join(parts)


# --------------------------------------------------------------------------- tags, handoff


def check_no_tag() -> str:
    local = run(["git", "tag", "--list"]).stdout.split()
    expect(not local, f"local tags exist: {local[:5]}")
    remote = run(["git", "ls-remote", "--tags", "origin"], timeout=120).stdout.strip()
    expect(not remote, f"origin has tags: {remote.splitlines()[:3]}")
    return "no tag locally and none on origin (git ls-remote --tags origin is empty)"


def check_handoff() -> str:
    path = ROOT / "docs" / "handoff" / "06.md"
    expect(path.is_file(), "docs/handoff/06.md missing")
    note = path.read_text(encoding="utf-8")
    for needle in (
        "Summary line (goes to BUILD_LOG):",
        "Done:",
        "Not done and why:",
        "Defects closed",
        "Contract changes",
        "Dependency requests:",
        "Owner decisions",
        "Smoke gate:",
        "Requests for other owners",
        "Decisions",
        "Performance",
    ):
        expect(needle in note, f"handoff lacks {needle!r}")
    return "docs/handoff/06.md has every template heading, requests, decisions and performance"


# --------------------------------------------------------------------------- runner

CHECKS: tuple[tuple[str, Callable[[], str], str], ...] = (
    # (name, function, kind): kinds "static" and "slow" are skipped by --fast
    ("version", check_version, "fast"),
    ("changelog", check_changelog, "fast"),
    ("owner-todo", check_owner_todo, "fast"),
    ("release-audit", check_release_audit, "fast"),
    ("cited-tests", check_cited_tests, "fast"),
    ("paper-only", check_paper_only, "fast"),
    ("secrets-scan", check_secrets_scan, "static"),
    ("history-scan", check_history_scan, "fast"),
    ("no-tag", check_no_tag, "fast"),
    ("handoff", check_handoff, "fast"),
    ("ruff-check", check_ruff, "static"),
    ("ruff-format", check_format, "static"),
    ("mypy", check_mypy, "static"),
    ("lint-imports", check_lint_imports, "static"),
    ("wheel-install", check_wheel_install, "slow"),
    ("rehearsals", check_rehearsals, "slow"),
)


def main(argv: list[str] | None = None) -> int:
    global SCRATCH
    parser = argparse.ArgumentParser(description="plan 06 done-when checks")
    parser.add_argument("--fast", action="store_true", help="skip static tools, build, rehearsals")
    parser.add_argument("--only", default="", help="comma-separated check names")
    args = parser.parse_args(argv)
    only = {n.strip() for n in args.only.split(",") if n.strip()}
    unknown = only - {name for name, _, _ in CHECKS}
    if unknown:
        parser.error(f"unknown checks: {sorted(unknown)}")
    failed: list[str] = []
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kestrel-check06-", ignore_cleanup_errors=True) as tmp:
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
                f"{'PASS' if ok else 'FAIL':5} {name}: {detail} [{time.perf_counter() - t0:.1f}s]",
                flush=True,
            )
            if not ok:
                failed.append(name)
    total = time.perf_counter() - started
    if failed:
        print(f"checks/06: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/06: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
