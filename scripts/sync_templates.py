"""Regenerate the repo-root copies of the packaged templates, or check they are in sync.

The canonical default configs, universes and environment template live in
``src/kestrel/_templates/`` and ship in the wheel (``kestrel init`` copies them from there). The
repo root keeps byte-identical copies in ``configs/`` and ``.env.example`` so a checkout works
without running ``kestrel init``. Edit the template, then run this script; never edit the copy.

Usage (identical in PowerShell and bash):

    uv run python scripts/sync_templates.py          # write the copies
    uv run python scripts/sync_templates.py --check  # exit 1 if any copy differs or is stale

Standard library plus kestrel only; no network.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from kestrel.config import template_dir, template_files

ROOT = Path(__file__).resolve().parents[1]


def _expected() -> dict[str, Path]:
    tdir = template_dir().resolve()
    if ROOT not in tdir.parents:
        raise SystemExit(
            f"templates resolve to {tdir}, outside this checkout ({ROOT}); "
            "run with `uv run` from the repo so the editable install is used"
        )
    return template_files(env_target=".env.example")


def _orphans(expected: dict[str, Path]) -> list[str]:
    """YAML files under configs/ that no template produces (stale copies)."""
    configs = ROOT / "configs"
    if not configs.is_dir():
        return []
    found = {p.relative_to(ROOT).as_posix() for p in configs.rglob("*.yaml")}
    return sorted(found - set(expected))


def check() -> list[str]:
    """Return one problem line per copy that is missing, different or stale."""
    expected = _expected()
    problems: list[str] = []
    for rel, src in expected.items():
        dst = ROOT / rel
        if not dst.is_file():
            problems.append(f"missing: {rel} (template {src.name})")
        elif dst.read_bytes() != src.read_bytes():
            problems.append(f"differs: {rel} != {src.relative_to(ROOT).as_posix()}")
    problems.extend(f"stale: {rel} has no template" for rel in _orphans(expected))
    return problems


def write() -> list[str]:
    """Write every copy and delete stale ones. Returns the paths changed."""
    expected = _expected()
    changed: list[str] = []
    for rel, src in expected.items():
        dst = ROOT / rel
        if dst.is_file() and dst.read_bytes() == src.read_bytes():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        changed.append(rel)
    for rel in _orphans(expected):
        (ROOT / rel).unlink()
        changed.append(f"{rel} (removed)")
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="verify only; exit 1 on drift")
    args = parser.parse_args(argv)
    if args.check:
        problems = check()
        for line in problems:
            print(f"sync_templates: {line}")
        if problems:
            print("sync_templates: FAIL (run `uv run python scripts/sync_templates.py`)")
            return 1
        print(f"sync_templates: ok ({len(_expected())} files in sync)")
        return 0
    changed = write()
    for rel in changed:
        print(f"sync_templates: wrote {rel}")
    print(f"sync_templates: ok ({len(changed)} changed)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
