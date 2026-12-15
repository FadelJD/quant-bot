"""Re-run every "Done when" check of plan 04c (documentation set).

Standard library plus kestrel only. No network: the quickstart runs in a local ``git clone`` of
this repository with ``UV_OFFLINE=1`` (uv installs from its cache), and no documented command that
needs a key or a provider is ever executed. One line per check; exit 1 if any check fails. From
the repo root:

    uv run python scripts/checks/04c.py
    uv run python scripts/checks/04c.py --fast            # skip static tools and executed commands
    uv run python scripts/checks/04c.py --only links,cli-flags
    uv run python scripts/checks/04c.py --write           # regenerate the generated doc sections
    uv run python scripts/checks/04c.py --screenshots     # re-render docs/img/validate_terminal.png

Conventions the docs follow, and these checks enforce:

- Shell blocks are fenced ``shell`` (identical in PowerShell and bash), or a ``powershell`` block
  followed by its ``bash`` twin. The first line labels the block: ``# PowerShell and bash``,
  ``# PowerShell`` or ``# bash``.
- Every command in a shell block is followed by ``# => <first line it printed>``. ``<...>`` marks
  a machine-specific part. ``# => (...)`` describes the output instead (``(no output)``,
  ``(not run here: <reason>)``); such lines are not compared.
- Provider facts live in tables with a ``Source`` column: a file path or URL plus a date, or the
  words ``owner check``.
- Generated sections sit between ``<!-- generated:NAME -->`` and ``<!-- /generated:NAME -->``.

Done-when lines and the checks that cover them:

- A fresh clone reaches a passing ``kestrel backtest`` by following the README alone:
  ``quickstart`` (the bash block, run line by line in a local clone, first lines compared),
  ``strategy-snippet`` (the README's 15-line strategy runs), ``doc-commands`` (every other
  documented ``kestrel`` command with a literal expected line, re-run and compared).
- Every command and flag mentioned in the docs exists: ``cli-flags`` (against ``--help`` output
  of every command, the AI commands included), ``generated`` (parameter, feature and command
  tables regenerated from the code).
- Every provider claim carries a source and a date or is an owner check: ``provider-claims``
  (table rows, cited SDK files exist) and ``sdk-facts`` (the facts re-read from the installed
  SDKs and found in the docs).
- No stub files remain under ``docs/``: ``no-stubs``.
- Plan items: ``readme-outline`` (spec section 19), ``links`` (internal links and anchors),
  ``shell-pairs`` and ``expected-lines`` (both shells, first lines), ``style`` (AU/UK spelling, no
  exclamation marks or emoji in prose), ``glossary``, ``images``, ``handoff``.
- Static checks: ``ruff-check``, ``ruff-format``, ``mypy`` (whole tree), ``lint-imports``.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
OWNED_DOCS: tuple[str, ...] = (
    "README.md",
    "docs/ARCHITECTURE.md",
    "docs/KNOWLEDGE_BASE.md",
    "docs/strategies.md",
    "docs/runbook.md",
    "docs/thailand.md",
    "docs/integrations.md",
)
"""Documents this plan owns, in the order their commands are executed."""

SCRATCH = Path(tempfile.gettempdir())
"""Replaced by a fresh temporary folder in :func:`main`."""

PENDING_04B: tuple[str, ...] = ("deploy/", "Dockerfile", "docker-compose.yml", "SECURITY.md")
"""Paths 04b creates in parallel. A link into them is PENDING (not a failure) only while none of
them exists; once 04b has merged, every such link must resolve."""

SHELL_LABELS = {"shell": "# PowerShell and bash", "powershell": "# PowerShell", "bash": "# bash"}
ONE_OS = {"powershell": "# PowerShell (Windows only)", "bash": "# bash (Ubuntu only)"}
"""Labels of blocks that apply to one operating system and so have no twin."""
NOT_PORTABLE = re.compile(
    r"\$env:|^export |\bxdg-open\b|\bInvoke-Item\b|\bsudo\b|(?<![-\w])(?:cp|mv|rm|mkdir) "
    r"|&&|\|\||\||\$\(|~/|(?<![<>])>(?!\s*\()|;\s*\S|\\[A-Za-z]"
)
"""What a ``shell`` block (identical in both shells) may not contain."""

EXPECT = "# =>"
WILDCARD = re.compile(r"<[^<>]+>")


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def expect(cond: object, message: str) -> None:
    if not cond:
        raise CheckError(message)


# --------------------------------------------------------------------------- markdown helpers


@dataclass
class Block:
    """One fenced code block."""

    path: str
    lang: str
    line: int
    """1-based line of the opening fence."""
    lines: list[str]


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def code_blocks(rel: str, text: str | None = None) -> list[Block]:
    """Fenced blocks (``` only) in file order; indentation before the fence is allowed."""
    text = read(rel) if text is None else text
    out: list[Block] = []
    current: Block | None = None
    for i, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if current is None:
            if stripped.startswith("```"):
                current = Block(rel, stripped[3:].strip().lower(), i, [])
        elif stripped.startswith("```"):
            out.append(current)
            current = None
        else:
            current.lines.append(raw.rstrip())
    expect(current is None, f"{rel}: unclosed code fence at line {current.line if current else 0}")
    return out


def prose(text: str) -> str:
    """Text with fenced blocks, inline code, HTML comments, URLs and link targets removed."""
    out: list[str] = []
    fenced = False
    for raw in text.splitlines():
        if raw.strip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            out.append(raw)
    body = "\n".join(out)
    body = re.sub(r"<!--.*?-->", " ", body, flags=re.S)
    body = re.sub(r"`[^`\n]*`", " ", body)
    body = re.sub(r"\]\([^)]*\)", "]", body)
    body = re.sub(r"https?://\S+", " ", body)
    return body


def inline_code(text: str) -> list[str]:
    no_fences = []
    fenced = False
    for raw in text.splitlines():
        if raw.strip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            no_fences.append(raw)
    return re.findall(r"`([^`\n]+)`", "\n".join(no_fences))


def heading_texts(text: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    fenced = False
    for raw in text.splitlines():
        if raw.strip().startswith("```"):
            fenced = not fenced
            continue
        m = re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", raw)
        if m and not fenced:
            out.append((len(m.group(1)), m.group(2)))
    return out


def slug(heading: str) -> str:
    """GitHub's heading anchor: rendered text, lower case, punctuation dropped, spaces to dashes."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    text = text.replace("`", "")
    text = re.sub(r"<[^>]+>", "", text)
    text = text.lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors(rel: str) -> set[str]:
    text = read(rel)
    seen: dict[str, int] = {}
    out: set[str] = set()
    for _, title in heading_texts(text):
        base = slug(title)
        n = seen.get(base, 0)
        out.add(base if n == 0 else f"{base}-{n}")
        seen[base] = n + 1
    out.update(re.findall(r'<a\s+(?:id|name)="([^"]+)"', text))
    return out


def links(rel: str) -> list[tuple[int, str]]:
    """``(line, target)`` of every markdown link, image and HTML ``href``/``src`` outside code."""
    out: list[tuple[int, str]] = []
    fenced = False
    for i, raw in enumerate(read(rel).splitlines(), start=1):
        if raw.strip().startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        line = re.sub(r"`[^`]*`", "", raw)
        out += [(i, t) for t in re.findall(r"\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)", line)]
        out += [(i, t) for t in re.findall(r'(?:href|src)="([^"]+)"', line)]
    return out


def tables(text: str) -> list[list[list[str]]]:
    """Markdown tables as rows of stripped cells (header first, the separator row dropped)."""
    out: list[list[list[str]]] = []
    current: list[list[str]] = []
    for raw in [*text.splitlines(), ""]:
        line = raw.strip()
        if line.startswith("|") and line.endswith("|"):
            cells = [c.strip() for c in re.split(r"(?<!\\)\|", line[1:-1])]
            if all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                continue
            current.append(cells)
        elif current:
            out.append(current)
            current = []
    return out


# --------------------------------------------------------------------------- subprocess helpers


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """A clean environment: no colour, wide help, no keys, no inherited virtualenv."""
    env = {**os.environ, "NO_COLOR": "1", "COLUMNS": "200", "PYTHONIOENCODING": "utf-8"}
    for name in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "KESTREL_NEWS_API_KEY",
        "APCA_API_KEY_ID",
        "APCA_API_SECRET_KEY",
        "KESTREL_CCXT_API_KEY",
        "KESTREL_CCXT_SECRET",
        "KESTREL_TELEGRAM_TOKEN",
        "FORCE_COLOR",
        "VIRTUAL_ENV",
        "UV_PROJECT_ENVIRONMENT",
        "UV_PYTHON",
    ):
        env.pop(name, None)
    if "UV_NATIVE_TLS" in env:  # deprecated in uv 0.11; its warning would be the first line
        env.setdefault("UV_SYSTEM_CERTS", env.pop("UV_NATIVE_TLS"))
    env.update(extra or {})
    return env


def run_tool(*cmd: str) -> str:
    proc = subprocess.run(
        [shutil.which("uv") or "uv", "run", "--frozen", *cmd],
        cwd=ROOT,
        env=child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
        check=False,
    )
    if proc.returncode != 0:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-4:])
        raise CheckError(f"`{' '.join(cmd)}` exited {proc.returncode}: {tail}")
    return (proc.stdout.strip().splitlines() or [""])[-1]


def cli(*args: str, cwd: Path | None = None, extra_env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "kestrel.cli", *args],
        cwd=cwd or ROOT,
        env=child_env(extra_env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    expect(proc.returncode == 0, f"`kestrel {' '.join(args)}` exited {proc.returncode}")
    return proc.stdout


# --------------------------------------------------------------------------- static


def check_ruff() -> str:
    return run_tool("ruff", "check", ".")


def check_format() -> str:
    return run_tool("ruff", "format", "--check", ".")


def check_mypy() -> str:
    return run_tool("mypy", "--strict")


def check_lint_imports() -> str:
    return run_tool("lint-imports")


# --------------------------------------------------------------------------- outline, stubs


README_SECTIONS: tuple[str, ...] = (
    "Why",
    "Quickstart (5 minutes, no accounts needed)",
    "What it does",
    "Paper trading",
    "From Thailand",
    "Writing a strategy",
    "Optional integrations",
    "Architecture",
    "Development",
    "Roadmap",
    "Licence",
)
"""Spec section 19, in order."""


def check_readme_outline() -> str:
    text = read("README.md")
    heads = heading_texts(text)
    expect(heads and heads[0] == (1, "kestrel"), "README must start with '# kestrel'")
    level2 = [t for lvl, t in heads if lvl == 2]
    expect(
        tuple(level2) == README_SECTIONS, f"README sections {level2} != spec 19 {README_SECTIONS}"
    )
    for needle in (
        "Backtest, validate, and paper-trade strategies across crypto and US equities,\n"
        "and find out when your backtest is lying.",
        "> Paper trading only. kestrel has no live-money mode and refuses non-paper endpoints.\n"
        "> Nothing here is financial advice.",
        "docs/img/report_verdict.png",
        "docs/img/architecture.svg",
        "docs/SPEC.md",
        "docs/runbook.md",
        "docs/thailand.md",
        "docs/strategies.md",
        "docs/ARCHITECTURE.md",
        "Draft for Med to edit",
        "asohail.dev",
        "github.com/FadelJD/Help-me-resume",
    ):
        expect(needle in text, f"README lacks {needle!r}")
    why = text.split("## Why", 1)[1].split("\n## ", 1)[0]
    sentences = [s for s in re.split(r"(?<=\.)\s+", " ".join(why.split())) if s]
    expect(len(sentences) == 3, f"'Why' has {len(sentences)} sentences, spec 19 asks for three")
    return f"README follows spec 19: tagline, notice, {len(level2)} sections, three-line Why"


STUB_MARKERS = re.compile(r"to be written|\bTBD\b|lorem ipsum|coming soon|\(stub\)", re.I)


def check_no_stubs() -> str:
    files = sorted(p for p in (ROOT / "docs").rglob("*.md"))
    bad = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(ROOT).as_posix()
        if STUB_MARKERS.search(text) or len(text.encode("utf-8")) < 300:
            bad.append(rel)
    expect(not bad, f"stub files under docs/: {bad}")
    return f"{len(files)} markdown files under docs/, none a stub"


# --------------------------------------------------------------------------- links


def check_links() -> str:
    pending: list[str] = []
    broken: list[str] = []
    n = 0
    pending_open = not any((ROOT / p.rstrip("/")).exists() for p in PENDING_04B)
    for rel in OWNED_DOCS:
        base = (ROOT / rel).parent
        for line, target in links(rel):
            if re.match(r"^(https?:|mailto:)", target):
                continue
            n += 1
            path_part, _, anchor = target.partition("#")
            dest = (base / path_part).resolve() if path_part else ROOT / rel
            where = f"{rel}:{line} -> {target}"
            try:
                inside = dest.relative_to(ROOT).as_posix()
            except ValueError:
                broken.append(f"{where} (outside the repo)")
                continue
            if not dest.exists():
                if pending_open and inside.startswith(PENDING_04B):
                    pending.append(inside)
                else:
                    broken.append(where)
                continue
            if anchor:
                if dest.suffix != ".md":
                    broken.append(f"{where} (anchor on a non-markdown file)")
                elif anchor not in anchors(dest.relative_to(ROOT).as_posix()):
                    broken.append(f"{where} (no such heading)")
    expect(not broken, f"{len(broken)} broken links: {broken[:6]}")
    note = f"; PENDING 04b: {sorted(set(pending))}" if pending else ""
    return f"{n} internal links and anchors resolve in {len(OWNED_DOCS)} documents{note}"


# --------------------------------------------------------------------------- CLI tree


AI_PATHS: tuple[tuple[str, ...], ...] = (("explain",), ("strategies", "describe"))
"""Commands registered only with ``--config`` enabling ``integrations.llm`` and a key present."""

ROOT_ONLY = {"--version", "--debug", "-v", "--verbose", "-q", "--quiet", "--help"}


def parse_help(text: str) -> tuple[set[str], list[str]]:
    """Options and subcommand names from a click help page."""
    options: set[str] = set()
    commands: list[str] = []
    section = ""
    for raw in text.splitlines():
        if re.match(r"^[A-Z][A-Za-z ]*:$", raw):
            section = raw[:-1]
            continue
        if section == "Options":
            m = re.match(r"^\s{2}(-{1,2}[A-Za-z][\w-]*(?:,\s*-{1,2}[A-Za-z][\w-]*)*)", raw)
            if m:
                options.update(o.strip() for o in m.group(1).split(","))
        elif section == "Commands":
            m = re.match(r"^\s{2}([a-z][\w-]*)\s{2,}", raw) or re.match(
                r"^\s{2}([a-z][\w-]*)$", raw
            )
            if m:
                commands.append(m.group(1))
    return options, commands


_TREE: dict[tuple[str, ...], set[str]] = {}


def help_tree() -> dict[tuple[str, ...], set[str]]:
    """Every command path with its options, read from ``--help`` output."""
    if _TREE:
        return _TREE
    queue: list[tuple[str, ...]] = [()]
    while queue:
        path = queue.pop(0)
        options, commands = parse_help(cli(*path, "--help"))
        _TREE[path] = options
        queue += [(*path, c) for c in commands]
    ai_cfg = SCRATCH / "ai.yaml"
    ai_cfg.write_text(
        read("configs/quickstart_synthetic.yaml")
        + "integrations:\n  llm: { enabled: true, provider: anthropic }\n",
        encoding="utf-8",
    )
    key = {"ANTHROPIC_API_KEY": "placeholder-not-a-key"}  # pragma: allowlist secret
    for path in AI_PATHS:
        options, _ = parse_help(cli(*path, "--help", "--config", str(ai_cfg), extra_env=key))
        expect("--config" in options, f"AI command {' '.join(path)} not registered")
        _TREE[path] = options
    return _TREE


def kestrel_invocations(rel: str) -> list[tuple[str, str]]:
    """``(where, text after 'kestrel ')`` for every kestrel command in code blocks and spans."""
    text = read(rel)
    found: list[tuple[str, str]] = []
    pattern = re.compile(r"^\s*(?:uv run\s+)?kestrel\s+(-[\w-]+|[a-z][\w-]*|\.\.\.)(.*)$")
    for block in code_blocks(rel):
        if block.lang not in {"shell", "bash", "powershell"}:
            continue
        for j, line in enumerate(block.lines):
            if line.lstrip().startswith("#"):
                continue
            m = pattern.search(line)
            if m:
                found.append((f"{rel}:{block.line + j + 1}", m.group(1) + m.group(2)))
    for span in inline_code(text):
        m = re.match(r"^(?:uv run\s+)?kestrel\s+(.*)$", span.strip())
        if m:
            found.append((f"{rel} `{span}`", m.group(1)))
    return found


def check_invocation(rest: str, tree: dict[tuple[str, ...], set[str]]) -> str | None:
    """Problem with one invocation, or None when every command and flag exists."""
    try:
        tokens = shlex.split(rest)
    except ValueError:
        tokens = rest.split()
    i = 0
    while i < len(tokens) and tokens[i] in ROOT_ONLY:
        i += 1
    if i >= len(tokens) or tokens[i] in {"...", "--help"} or tokens[i].startswith("<"):
        return None
    path: tuple[str, ...] = ()
    while i < len(tokens) and (*path, tokens[i]) in tree:
        path = (*path, tokens[i])
        i += 1
    if not path:
        return f"unknown command {tokens[i]!r}"
    known = tree[path] | {"--help"}
    for tok in tokens[i:]:
        if tok.startswith("-") and not re.fullmatch(r"-?\d+(\.\d+)?", tok):
            name = tok.split("=", 1)[0]
            if name not in known:
                return f"`kestrel {' '.join(path)}` has no option {name}"
    return None


def check_cli_flags() -> str:
    tree = help_tree()
    problems = []
    n = 0
    for rel in OWNED_DOCS:
        for where, rest in kestrel_invocations(rel):
            n += 1
            problem = check_invocation(rest, tree)
            if problem:
                problems.append(f"{where}: {problem}")
    expect(not problems, f"{len(problems)} invalid commands or flags: {problems[:5]}")
    expect(n >= 40, f"only {n} kestrel invocations found; the parser lost some")
    return f"{n} kestrel invocations checked against --help of {len(tree)} commands"


# --------------------------------------------------------------------------- shell blocks


def shell_blocks(rel: str) -> list[Block]:
    return [b for b in code_blocks(rel) if b.lang in {"shell", "bash", "powershell", "sh", "ps1"}]


def commands_in(block: Block) -> list[tuple[str, str | None]]:
    """``(command, expected first line or None)`` for every command line of a shell block."""
    out: list[tuple[str, str | None]] = []
    lines = [ln for ln in block.lines if ln.strip()]
    for k, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        nxt = lines[k + 1].strip() if k + 1 < len(lines) else ""
        out.append((line.strip(), nxt[len(EXPECT) :].strip() if nxt.startswith(EXPECT) else None))
    return out


def check_shell_pairs() -> str:
    problems: list[str] = []
    counts = {"shell": 0, "pair": 0, "one_os": 0}
    for rel in OWNED_DOCS:
        blocks = shell_blocks(rel)
        k = 0
        while k < len(blocks):
            b = blocks[k]
            where = f"{rel}:{b.line}"
            if b.lang not in SHELL_LABELS:
                problems.append(f"{where}: fence {b.lang!r}; use shell, powershell or bash")
                k += 1
                continue
            first = b.lines[0].strip() if b.lines else ""
            alone = ONE_OS.get(b.lang) == first
            if first != SHELL_LABELS[b.lang] and not alone:
                problems.append(f"{where}: first line must be {SHELL_LABELS[b.lang]!r}")
            if alone:
                counts["one_os"] += 1
                k += 1
            elif b.lang == "shell":
                counts["shell"] += 1
                for cmd, _ in commands_in(b):
                    if NOT_PORTABLE.search(cmd):
                        problems.append(f"{where}: not identical in both shells: {cmd}")
                k += 1
            elif b.lang == "powershell":
                nxt = blocks[k + 1] if k + 1 < len(blocks) else None
                if nxt is None or nxt.lang != "bash":
                    problems.append(f"{where}: a powershell block needs a bash block after it")
                    k += 1
                else:
                    counts["pair"] += 1
                    k += 2
            else:
                problems.append(f"{where}: a bash block needs a powershell block before it")
                k += 1
    expect(not problems, f"{len(problems)} shell block problems: {problems[:5]}")
    return (
        f"{counts['shell']} blocks identical in both shells, {counts['pair']} PowerShell/bash "
        f"pairs, {counts['one_os']} single-OS blocks (systemd, NSSM)"
    )


def check_expected_lines() -> str:
    missing: list[str] = []
    n = 0
    for rel in OWNED_DOCS:
        for b in shell_blocks(rel):
            for cmd, exp in commands_in(b):
                n += 1
                if not exp:
                    missing.append(f"{rel}:{b.line}: {cmd}")
    expect(not missing, f"{len(missing)} commands without a '# =>' line: {missing[:5]}")
    return f"{n} commands, each followed by its first line of output"


# --------------------------------------------------------------------------- generated sections


def _range(prop: dict[str, Any]) -> str:
    if prop.get("type") == "boolean":
        return "true or false"
    if prop.get("type") == "string":
        lo, hi = prop.get("minLength"), prop.get("maxLength")
        return f"{lo} to {hi} characters" if lo is not None and hi is not None else "text"
    lo = prop.get("minimum")
    xlo = prop.get("exclusiveMinimum")
    hi = prop.get("maximum")
    xhi = prop.get("exclusiveMaximum")
    low = f"{_num(lo)}" if lo is not None else (f"above {_num(xlo)}" if xlo is not None else "")
    high = f"{_num(hi)}" if hi is not None else (f"below {_num(xhi)}" if xhi is not None else "")
    if low and high:
        return f"{low} to {high}" if hi is not None else f"{low}, {high}"
    return low or high or "any"


def _num(v: Any) -> str:
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        return f"{v:.1f}"
    return f"{v:,}" if isinstance(v, int) and abs(v) >= 10_000 else str(v)


def md_text(text: str) -> str:
    """Plain text safe inside a markdown table cell."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("|", "/")


def params_table(name: str) -> str:
    from kestrel.strategies import STRATEGIES

    schema = STRATEGIES[name].schema()
    rows = [
        "| Parameter | Type | Default | Allowed range | What it does |",
        "| --- | --- | --- | --- | --- |",
    ]
    for pname, prop in schema["properties"].items():
        default = prop.get("default")
        shown = json.dumps(default) if isinstance(default, bool | str) else _num(default)
        desc = md_text(str(prop.get("description", "")))
        rows.append(f"| `{pname}` | {prop.get('type')} | `{shown}` | {_range(prop)} | {desc} |")
    return "\n".join(rows)


def features_table() -> str:
    from kestrel.features import feature_table

    rows = [
        "| Family | Example | Lookback (bars) | Recursive | What it computes |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in feature_table():
        rec = "yes" if r["recursive"] else "no"
        desc = md_text(r["description"])
        rows.append(f"| `{r['family']}` | `{r['example']}` | {r['lookback']} | {rec} | {desc} |")
    return "\n".join(rows)


def commands_table() -> str:
    tree = help_tree()
    rows = ["| Command | What it does |", "| --- | --- |"]
    for path in sorted(p for p in tree if p):
        text = cli(*path, "--help") if path not in AI_PATHS else ""
        if path in AI_PATHS:
            summary = {
                ("explain",): "Explain a run in plain language (AI integration only).",
                ("strategies", "describe"): "Draft a strategy page (AI integration only).",
            }[path]
        else:
            body = text.split("\n\n", 2)
            summary = " ".join(body[1].split()) if len(body) > 1 else ""
            summary = summary.split(". ")[0].rstrip(".") + "."
        rows.append(f"| `kestrel {' '.join(path)}` | {md_text(summary)} |")
    return "\n".join(rows)


GENERATORS: dict[str, Callable[[], str]] = {
    "params:sma_cross": lambda: params_table("sma_cross"),
    "params:boll_revert": lambda: params_table("boll_revert"),
    "params:xs_rank": lambda: params_table("xs_rank"),
    "features": features_table,
    "commands": commands_table,
}
GENERATED_RE = re.compile(r"(<!-- generated:([\w:]+) -->)(.*?)(<!-- /generated:\2 -->)", re.S)


def generated_sections(write: bool = False) -> list[str]:
    """Names of stale sections; with ``write`` they are rewritten instead."""
    stale: list[str] = []
    found: set[str] = set()
    for rel in OWNED_DOCS:
        text = read(rel)

        def repl(m: re.Match[str], rel: str = rel) -> str:
            name = m.group(2)
            found.add(name)
            fresh = "\n\n" + GENERATORS[name]() + "\n\n"
            if m.group(3) != fresh:
                stale.append(f"{rel}:{name}")
            return m.group(1) + fresh + m.group(4)

        new = GENERATED_RE.sub(repl, text)
        if write and new != text:
            (ROOT / rel).write_text(new, encoding="utf-8", newline="\n")
    missing = sorted(set(GENERATORS) - found)
    expect(write or not missing, f"generated sections missing from the docs: {missing}")
    return stale


def check_generated() -> str:
    stale = generated_sections()
    expect(not stale, f"stale generated sections (run with --write): {stale}")
    return f"{len(GENERATORS)} generated sections match the code (schemas, features, --help)"


# --------------------------------------------------------------------------- strategy snippet


def check_strategy_snippet() -> str:
    text = read("README.md").split("## Writing a strategy", 1)[1].split("\n## ", 1)[0]
    blocks = code_blocks("README.md", text)
    python = [b for b in blocks if b.lang == "python"]
    expect(len(python) == 1, "the 'Writing a strategy' section needs exactly one python block")
    code = [ln for ln in python[0].lines if ln.strip()]
    expect(len(code) == 15, f"the strategy snippet has {len(code)} lines; the spec says 15")
    template = read("src/kestrel/_templates/strategy_template.py")
    for needle in ("register_strategy", "StrategyParams", "def on_bar", "def requires"):
        expect(needle in template, f"the starter template lost {needle}")
    from kestrel.backtest.runner import load_frames, run_backtest
    from kestrel.config import install_templates, load_run_config
    from kestrel.strategies.base import STRATEGIES, build_strategy, validate_targets

    namespace: dict[str, Any] = {"__name__": "readme_snippet"}
    exec(compile("\n".join(python[0].lines), "README.md", "exec"), namespace)
    name = next(
        v.name for v in namespace.values() if isinstance(v, type) and v in STRATEGIES.values()
    )
    project = SCRATCH / "snippet"
    project.mkdir(parents=True, exist_ok=True)
    install_templates(project)
    cfg = load_run_config(project / "configs" / "quickstart_synthetic.yaml").with_strategy(name)
    frames = load_frames(cfg, root=project)
    strategy = build_strategy(name, {}, timeframe=cfg.timeframe, universe=cfg.universe)
    result = run_backtest(cfg, strategy=strategy, frames=frames, root=project)
    n = int(result.metrics["n_trades"])
    expect(n > 0, "the README strategy made no trades on the quickstart bars")
    del validate_targets
    return f"README strategy ({len(code)} lines) registers as {name!r} and makes {n} trades"


# --------------------------------------------------------------------------- provider claims

SOURCE_DATE = re.compile(r"20\d\d-\d\d-\d\d")
SDK_PATH = re.compile(r"`((?:ccxt|alpaca|pandas_market_calendars|anthropic)/[\w/.-]+\.py)`")
SOURCE_REF = re.compile(
    r"https?://\S+|[\w./-]+\.(?:py|toml|yaml|md|json)\b"
    r"|`?[A-Za-z_][\w-]*`?\s+\d+(?:\.\d+)+\b|tzdata\s+\d{4}[a-z]\b"
)
"""A file path, a URL, or a package with its version (``pandas_market_calendars 5.7.1``)."""


def site_packages() -> Path:
    import ccxt

    return Path(ccxt.__file__).resolve().parents[1]


def check_provider_claims() -> str:
    rows = 0
    problems: list[str] = []
    cited: set[str] = set()
    for rel in OWNED_DOCS:
        for table in tables(read(rel)):
            header = [c.lower() for c in table[0]]
            if "source" not in header:
                continue
            col = header.index("source")
            for row in table[1:]:
                rows += 1
                cell = row[col] if col < len(row) else ""
                if "owner check" in cell.lower():
                    continue
                if not (SOURCE_REF.search(cell) and SOURCE_DATE.search(cell)):
                    problems.append(f"{rel}: {row[0]!r} has no source and date: {cell!r}")
                cited.update(SDK_PATH.findall(cell))
    base = site_packages()
    missing = sorted(p for p in cited if not (base / p).is_file())
    expect(not problems, f"{len(problems)} provider rows without a source: {problems[:4]}")
    expect(not missing, f"cited SDK files not installed: {missing}")
    expect(rows >= 20, f"only {rows} sourced rows found")
    return f"{rows} provider rows sourced and dated or owner checks; {len(cited)} SDK files exist"


def sdk_facts() -> list[tuple[str, str, str]]:
    """``(fact, value read from the installed SDK, document that must state it)``."""
    import ccxt
    import pandas as pd
    import pandas_market_calendars as mcal
    from alpaca.common.enums import BaseURL
    from alpaca.data.enums import DataFeed

    from kestrel.execution.safety import CCXT_SANDBOX_EXCHANGES

    def host(url: str, hostname: str = "") -> str:
        return urlparse(url.replace("{hostname}", hostname)).hostname or ""

    binance, bybit, okx = ccxt.binance(), ccxt.bybit(), ccxt.okx()
    okx_sandbox = inspect.getsource(type(okx).set_sandbox_mode)
    expect("x-simulated-trading" in okx_sandbox, "ccxt okx sandbox no longer sets the header")
    expect(okx.urls["test"]["rest"] == "https://{hostname}", "ccxt okx test URL changed")
    expect(not hasattr(ccxt, "bitkub"), "ccxt now has a Bitkub class; update docs/thailand.md")
    expect(ccxt.kraken().urls.get("test") is None, "ccxt kraken gained a test URL")
    nyse = mcal.get_calendar("NYSE").schedule(start_date="2026-03-05", end_date="2026-11-30")

    def bkk(day: str, col: str) -> str:
        ts = pd.Timestamp(nyse.loc[day][col]).tz_convert("Asia/Bangkok")
        return ts.strftime("%H:%M")

    t = "docs/thailand.md"
    return [
        ("Binance spot testnet host", host(binance.urls["test"]["public"]), t),
        ("Binance futures testnet host", host(binance.urls["test"]["fapiPublic"]), t),
        ("Bybit testnet host", host(bybit.urls["test"]["public"], bybit.hostname), t),
        ("OKX demo host", okx.hostname, t),
        ("Alpaca paper URL", BaseURL.TRADING_PAPER.value, t),
        ("Alpaca live URL (refused)", BaseURL.TRADING_LIVE.value, t),
        ("Alpaca free feed", DataFeed.IEX.value, t),
        ("ccxt version", ccxt.__version__, t),
        ("Binance OHLCV page", str(binance.features["spot"]["fetchOHLCV"]["limit"]), t),
        ("sandbox exchanges", " and ".join(CCXT_SANDBOX_EXCHANGES), t),
        ("NYSE open 2026-03-06 (US winter time)", bkk("2026-03-06", "market_open"), t),
        ("NYSE open 2026-03-09 (US summer time)", bkk("2026-03-09", "market_open"), t),
        ("NYSE close 2026-03-09", bkk("2026-03-09", "market_close"), t),
        ("NYSE open 2026-11-02 (US winter time)", bkk("2026-11-02", "market_open"), t),
        ("NYSE early close 2026-11-27", bkk("2026-11-27", "market_close"), t),
    ]


def check_sdk_facts() -> str:
    missing = []
    facts = sdk_facts()
    for name, value, rel in facts:
        if value not in read(rel):
            missing.append(f"{name} = {value!r} not in {rel}")
    expect(not missing, f"{len(missing)} SDK facts not in the docs: {missing[:4]}")
    return f"{len(facts)} provider facts re-read from the installed SDKs and found in the docs"


# --------------------------------------------------------------------------- style


US_SPELLINGS = re.compile(
    r"\b(colou?r(?<!colour)s?|behaviors?|optimiz\w*|analyz\w*|organiz\w*|favor\w*|centers?|"
    r"centered|labeled|labeling|canceled|canceling|modeling|defense|gray|catalogs?|initializ\w*|"
    r"serializ\w*|summariz\w*|recogniz\w*|prioritiz\w*|minimiz\w*|maximiz\w*|utiliz\w*|"
    r"normaliz\w*|artifacts?|(?:a|the|MIT|this|your|its)\s+license)\b",
    re.I,
)
ALLOWED_CHARS = re.compile(r"[\x09\x0a\x0d\x20-\x7eÀ-ÿ]")


def check_style() -> str:
    problems: list[str] = []
    for rel in OWNED_DOCS:
        text = read(rel)
        body = prose(text)
        body_no_images = re.sub(r"!\[", "[", body)
        if "!" in body_no_images:
            line = next(ln for ln in body_no_images.splitlines() if "!" in ln)
            problems.append(f"{rel}: exclamation mark in prose: {line.strip()[:60]!r}")
        odd = sorted({c for c in text if not ALLOWED_CHARS.match(c)})
        if odd:
            problems.append(f"{rel}: characters outside ASCII and Latin-1 letters: {odd}")
        for m in US_SPELLINGS.finditer(body):
            if m.group(0).lower() != "colour" and not m.group(0).lower().startswith("colours"):
                problems.append(f"{rel}: US spelling {m.group(0)!r}")
    expect(not problems, f"{len(problems)} style problems: {problems[:6]}")
    return f"{len(OWNED_DOCS)} documents: AU/UK spelling, no exclamation marks or emoji in prose"


GLOSSARY_TERMS: tuple[str, ...] = (
    "Bar",
    "Target weight",
    "Cycle",
    "Reconcile",
    "Halt",
    "Paper",
    "Sandbox or testnet",
    "Walk-forward",
    "Embargo",
    "Deflated Sharpe",
    "Regime",
    "Universe",
)
"""Spec section 21."""


def check_glossary() -> str:
    kb = read("docs/KNOWLEDGE_BASE.md")
    expect("glossary" in anchors("docs/KNOWLEDGE_BASE.md"), "KNOWLEDGE_BASE.md has no Glossary")
    section = kb.split("## Glossary", 1)[1].split("\n## ", 1)[0]
    terms = {row[0] for t in tables(section) for row in t[1:]}
    missing = [t for t in GLOSSARY_TERMS if t not in terms]
    expect(not missing, f"glossary lacks spec 21 terms: {missing}")
    unlinked = [
        rel
        for rel in OWNED_DOCS
        if rel != "docs/KNOWLEDGE_BASE.md" and "KNOWLEDGE_BASE.md#glossary" not in read(rel)
    ]
    expect(not unlinked, f"documents not linking the glossary: {unlinked}")
    return f"one glossary ({len(terms)} terms, spec 21 included), linked from every document"


# --------------------------------------------------------------------------- images


PNG_KEY = "kestrel-transcript-sha256"


def png_text(path: Path) -> dict[str, str]:
    data = path.read_bytes()
    expect(data[:8] == b"\x89PNG\r\n\x1a\n", f"{path.name} is not a PNG")
    out: dict[str, str] = {}
    pos = 8
    while pos < len(data):
        (length,) = struct.unpack(">I", data[pos : pos + 4])
        kind = data[pos + 4 : pos + 8]
        if kind == b"tEXt":
            key, _, value = data[pos + 8 : pos + 8 + length].partition(b"\0")
            out[key.decode("latin-1")] = value.decode("latin-1")
        pos += 12 + length
    return out


def png_with_text(data: bytes, key: str, value: str) -> bytes:
    body = key.encode("latin-1") + b"\0" + value.encode("latin-1")
    chunk = struct.pack(">I", len(body)) + b"tEXt" + body
    chunk += struct.pack(">I", zlib.crc32(b"tEXt" + body) & 0xFFFFFFFF)
    return data[:33] + chunk + data[33:]


def check_images() -> str:
    svg = ROOT / "docs" / "img" / "architecture.svg"
    tree = ET.parse(svg)
    ns = "{http://www.w3.org/2000/svg}"
    root = tree.getroot()
    expect(root.find(f"{ns}title") is not None and root.find(f"{ns}desc") is not None, "svg a11y")
    style = "".join(e.text or "" for e in root.iter(f"{ns}style"))
    expect("prefers-color-scheme: dark" in style, "architecture.svg has no dark-mode styles")
    expect(not re.search(r"(?:href|src)=\"https?:", svg.read_text(encoding="utf-8")), "svg fetches")
    for name in ("report_verdict.png", "report_mobile.png", "validate_terminal.png"):
        expect((ROOT / "docs" / "img" / name).is_file(), f"docs/img/{name} missing")
    meta = png_text(ROOT / "docs" / "img" / "validate_terminal.png")
    expect(PNG_KEY in meta, "validate_terminal.png lacks its transcript hash (--screenshots)")
    return "architecture.svg (title, description, dark mode, no external refs) and 3 PNGs present"


# --------------------------------------------------------------------------- executed commands


@dataclass
class Shell:
    """Runs documented commands one by one, like a person pasting a block."""

    cwd: Path
    env: dict[str, str] = field(default_factory=dict)
    outputs: dict[str, tuple[int, str, str]] = field(default_factory=dict)
    kind: str = "bash"
    """``bash``, or ``powershell`` (``pwsh``, else Windows PowerShell)."""

    def argv(self, command: str) -> list[str]:
        if self.kind == "bash":
            return ["bash", "-c", command]
        exe = shutil.which("pwsh") or shutil.which("powershell")
        expect(exe, "no pwsh or powershell on PATH")
        return [str(exe), "-NoProfile", "-NonInteractive", "-Command", command]

    def run(self, command: str, timeout: int = 900) -> tuple[int, str, str]:
        if command.startswith("cd "):
            self.cwd = (self.cwd / command[3:].strip()).resolve()
            return 0, "", ""
        proc = subprocess.run(
            self.argv(command),
            cwd=self.cwd,
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        result = (proc.returncode, proc.stdout, proc.stderr)
        self.outputs[command] = result
        return result


def first_line(out: str, err: str) -> str:
    """First stdout line; else the first stderr line that is not a JSON log record."""
    for line in out.splitlines():
        if line.strip():
            return line.rstrip()
    for line in err.splitlines():
        if line.strip() and not line.lstrip().startswith("{"):
            return line.rstrip()
    return ""


def matches(expected: str, actual: str, *, partial: bool = False) -> bool:
    """``actual`` equals ``expected`` with ``<...>`` as wildcards (or contains it, ``partial``)."""
    parts = WILDCARD.split(expected)
    pattern = ".*".join(re.escape(p) for p in parts)
    if partial:
        return re.search(pattern, actual) is not None
    return re.fullmatch(pattern, actual.rstrip()) is not None


_CLONE: dict[str, Shell] = {}


QUICKSTART_BLOCKS = {
    "bash": ("**Ubuntu (bash)**", "bash"),
    "powershell": ("**Windows (PowerShell)**", "powershell"),
}
OPENERS = ("xdg-open ", "Invoke-Item ")
SHELL_KIND = "bash"
"""Which README quickstart block ``quickstart`` runs (``--shell``)."""


def quickstart_shell() -> Shell:
    """Run a README quickstart block once in a local clone; later checks reuse the folder."""
    if "shell" in _CLONE:
        return _CLONE["shell"]
    heading, lang = QUICKSTART_BLOCKS[SHELL_KIND]
    block = code_blocks("README.md", read("README.md").split(heading, 1)[1])[0]
    expect(block.lang == lang, f"the {heading} quickstart block is not {lang}")
    env = child_env({"UV_OFFLINE": "1", "GIT_TERMINAL_PROMPT": "0"})
    shell = Shell(SCRATCH / "fresh", env, kind=SHELL_KIND)
    shell.cwd.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    for cmd, exp in commands_in(block):
        real = cmd
        if cmd.startswith("git clone https://github.com/FadelJD/quant-bot.git"):
            local = shlex.quote(str(ROOT)) if SHELL_KIND == "bash" else f"'{ROOT}'"
            real = cmd.replace("https://github.com/FadelJD/quant-bot.git", local)
        if cmd.startswith(OPENERS):
            target = shell.cwd / cmd.split(" ", 1)[1].replace("\\", "/")
            if not target.is_file():
                problems.append(f"{cmd}: no such file")
            continue
        code, out, err = shell.run(real)
        line = first_line(out, err)
        if code != 0:
            problems.append(f"`{cmd}` exited {code}: {line or err.strip()[-200:]}")
            break
        # git and uv write to stderr, which PowerShell may prefix; kestrel's stdout is exact.
        partial = not cmd.startswith("uv run kestrel")
        if exp and not exp.startswith("(") and not matches(exp, line, partial=partial):
            problems.append(f"`{cmd}` first line {line!r}, README says {exp!r}")
    expect(not problems, "; ".join(problems))
    _CLONE["shell"] = shell
    return shell


def check_quickstart() -> str:
    started = time.perf_counter()
    shell = quickstart_shell()
    report = next(shell.cwd.glob("reports/sma_cross-*/report.html"))
    metrics = json.loads((report.parent / "metrics.json").read_text(encoding="utf-8"))
    expect(metrics.get("verdict") in {"pass", "caution", "fail"}, "the backtest has no verdict")
    if SHELL_KIND == "powershell":
        note = "PowerShell block executed"
    elif shutil.which("pwsh"):
        note = "run again with --shell powershell for the PowerShell block"
    else:
        note = "no pwsh here: the Windows CI step requested in docs/handoff/04c.md runs that block"
    return (
        f"README {SHELL_KIND} quickstart in a fresh local clone: first lines match, report.html "
        f"written, verdict {metrics['verdict']} ({time.perf_counter() - started:.0f}s); {note}"
    )


def documented_commands() -> list[tuple[str, str, str]]:
    """``(document, command, expected)`` for every ``uv run kestrel`` line with a literal line."""
    out: list[tuple[str, str, str]] = []
    for rel in OWNED_DOCS:
        for b in shell_blocks(rel):
            if b.lang == "powershell":
                continue
            for cmd, exp in commands_in(b):
                if cmd.startswith("uv run kestrel") and exp and not exp.startswith("("):
                    out.append((rel, cmd, exp))
    return out


def check_doc_commands() -> str:
    shell = quickstart_shell()
    code, _, err = shell.run("uv sync --all-extras --frozen")
    expect(code == 0, f"uv sync --all-extras --frozen failed: {err.strip()[-200:]}")
    problems: list[str] = []
    ran = 0
    for rel, cmd, exp in documented_commands():
        if cmd in shell.outputs:
            code, out, err = shell.outputs[cmd]
        else:
            code, out, err = shell.run(cmd)
            ran += 1
        line = first_line(out, err)
        if code != 0 and not exp.startswith("error:"):
            problems.append(f"{rel}: `{cmd}` exited {code}: {line}")
        elif not matches(exp, line):
            problems.append(f"{rel}: `{cmd}` first line {line!r}, doc says {exp!r}")
    expect(not problems, f"{len(problems)} documented commands differ: {problems[:3]}")
    transcript = validate_transcript(shell)
    meta = png_text(ROOT / "docs" / "img" / "validate_terminal.png")
    digest = hashlib.sha256(transcript.encode("utf-8")).hexdigest()
    expect(
        meta.get(PNG_KEY) == digest,
        "docs/img/validate_terminal.png shows another output; re-render with --screenshots",
    )
    return f"{ran} more documented kestrel commands re-run in the clone; first lines match"


VALIDATE_CMD = "uv run kestrel validate --config configs/quickstart_synthetic.yaml"


def validate_transcript(shell: Shell) -> str:
    """The README's ``kestrel validate`` stdout, as run in the quickstart clone."""
    if VALIDATE_CMD not in shell.outputs:
        shell.run(VALIDATE_CMD)
    code, out, _ = shell.outputs[VALIDATE_CMD]
    expect(code == 0, "kestrel validate failed in the clone")
    return "\n".join(ln.rstrip() for ln in out.splitlines()).strip() + "\n"


def render_validate_png() -> str:
    """Render docs/img/validate_terminal.png from a real run (Node Playwright, offline)."""
    import html as html_mod

    shell = quickstart_shell()
    transcript = validate_transcript(shell)
    page = SCRATCH / "validate.html"
    body = html_mod.escape(f"$ {VALIDATE_CMD}\n{transcript}")
    page.write_text(
        "<!doctype html><meta charset='utf-8'><style>body{margin:0;background:#0d1117}"
        "pre{margin:0;padding:20px 24px;color:#e6edf3;background:#0d1117;"
        "font:14px/1.45 'DejaVu Sans Mono',Consolas,monospace;display:inline-block}"
        "</style><pre id='t'>" + body + "</pre>",
        encoding="utf-8",
    )
    out = SCRATCH / "validate.png"
    script = SCRATCH / "shot.mjs"
    script.write_text(
        "import { execSync } from 'node:child_process';\n"
        "import { createRequire } from 'node:module';\n"
        "import path from 'node:path';\n"
        "const require = createRequire(import.meta.url);\n"
        "const root = execSync('npm root -g', { encoding: 'utf8' }).trim();\n"
        "const { chromium } = require(path.join(root, 'playwright'));\n"
        "const [page, out] = process.argv.slice(2);\n"
        "const browser = await chromium.launch();\n"
        "const ctx = await browser.newContext({ offline: true, deviceScaleFactor: 1 });\n"
        "const p = await ctx.newPage();\n"
        "await p.goto('file://' + path.resolve(page));\n"
        "await p.locator('#t').screenshot({ path: out });\n"
        "await browser.close();\n",
        encoding="utf-8",
    )
    node = shutil.which("node")
    expect(node, "node not on PATH (needed to render the screenshot)")
    proc = subprocess.run(
        [str(node), str(script), str(page), str(out)], capture_output=True, text=True, check=False
    )
    expect(proc.returncode == 0, f"screenshot failed: {proc.stderr.strip()[-300:]}")
    digest = hashlib.sha256(transcript.encode("utf-8")).hexdigest()
    target = ROOT / "docs" / "img" / "validate_terminal.png"
    target.write_bytes(png_with_text(out.read_bytes(), PNG_KEY, digest))
    return f"rendered {target.relative_to(ROOT)} ({target.stat().st_size // 1024} KB)"


# --------------------------------------------------------------------------- handoff


def check_handoff() -> str:
    text = read("docs/handoff/04c.md")
    for needle in (
        "Summary line",
        "Done:",
        "Not done and why:",
        "Defects closed",
        "Contract changes",
        "Dependency requests",
        "Owner decisions",
        "Smoke gate",
        "Requests for other owners",
        "Decisions",
        "Owner checks",
        "windows-latest",
    ):
        expect(needle in text, f"docs/handoff/04c.md lacks {needle!r}")
    return "docs/handoff/04c.md has every template heading, the requests and the CI step"


# --------------------------------------------------------------------------- runner

CHECKS: tuple[tuple[str, Callable[[], str], bool], ...] = (
    ("ruff-check", check_ruff, True),
    ("ruff-format", check_format, True),
    ("mypy", check_mypy, True),
    ("lint-imports", check_lint_imports, True),
    ("readme-outline", check_readme_outline, False),
    ("no-stubs", check_no_stubs, False),
    ("links", check_links, False),
    ("cli-flags", check_cli_flags, False),
    ("shell-pairs", check_shell_pairs, False),
    ("expected-lines", check_expected_lines, False),
    ("generated", check_generated, False),
    ("provider-claims", check_provider_claims, False),
    ("sdk-facts", check_sdk_facts, False),
    ("style", check_style, False),
    ("glossary", check_glossary, False),
    ("images", check_images, False),
    ("strategy-snippet", check_strategy_snippet, False),
    ("quickstart", check_quickstart, True),
    ("doc-commands", check_doc_commands, True),
    ("handoff", check_handoff, False),
)


def quiet_logging() -> None:
    from kestrel.logsetup import configure_logging

    configure_logging(None, level="ERROR", console=False)


def iter_selected(only: set[str], fast: bool) -> Iterator[tuple[str, Callable[[], str]]]:
    for name, fn, slow in CHECKS:
        if (only and name not in only) or (fast and slow and not only):
            continue
        yield name, fn


def main(argv: list[str] | None = None) -> int:
    global SCRATCH, SHELL_KIND
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--fast", action="store_true", help="skip static tools and executed commands"
    )
    parser.add_argument("--only", default="", help="comma-separated check names")
    parser.add_argument("--write", action="store_true", help="regenerate generated doc sections")
    parser.add_argument(
        "--screenshots", action="store_true", help="re-render validate_terminal.png"
    )
    parser.add_argument("--verbose", action="store_true", help="print tracebacks")
    parser.add_argument(
        "--shell",
        choices=sorted(QUICKSTART_BLOCKS),
        default="bash",
        help="which README quickstart block `quickstart` runs (powershell needs pwsh)",
    )
    args = parser.parse_args(argv)
    only = {n.strip() for n in args.only.split(",") if n.strip()}
    SHELL_KIND = args.shell
    unknown = only - {name for name, _, _ in CHECKS}
    if unknown:
        parser.error(f"unknown checks: {sorted(unknown)}")
    quiet_logging()
    failed = 0
    started_all = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kestrel-check04c-", ignore_cleanup_errors=True) as tmp:
        SCRATCH = Path(tmp)
        if args.write:
            generated_sections(write=True)
            print("wrote generated sections", flush=True)
        if args.screenshots:
            print(render_validate_png(), flush=True)
        for name, fn in iter_selected(only, args.fast):
            started = time.perf_counter()
            try:
                detail = fn()
                print(f"PASS  {name}: {detail} [{time.perf_counter() - started:.1f}s]", flush=True)
            except Exception as exc:  # noqa: BLE001 - every failure is reported, not raised
                failed += 1
                print(f"FAIL  {name}: {type(exc).__name__}: {exc}", flush=True)
                if args.verbose:
                    traceback.print_exc()
    total = time.perf_counter() - started_all
    print(f"checks/04c: {'ok' if not failed else f'{failed} FAILED'} in {total:.1f}s")
    return 1 if failed else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
