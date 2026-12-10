"""Write the deterministic synthetic fixture set and its frozen market_meta.json.

5 crypto pairs and 10 stocks, two years of daily bars (2024-01-01 to 2025-12-31), float32,
in the layout described in ``kestrel.data.fixtures``. Equities bars sit on NYSE session dates at
00:00 UTC. No network. Re-running it reproduces the same values.

Usage (identical in PowerShell and bash):

    uv run python scripts/make_fixtures.py                 # write tests/fixtures/
    uv run python scripts/make_fixtures.py --out DIR       # write somewhere else
    uv run python scripts/make_fixtures.py --check         # exit 1 if tests/fixtures/ differs

The real-data version is scripts/fetch_fixtures.py (owner's machine, network needed).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np

from kestrel.data.fixtures import (
    FIXTURE_TIMEFRAME,
    MARKET_META_FILE,
    fixture_path,
    market_meta_json,
    read_fixture,
    synthetic_fixtures,
    synthetic_market_meta,
    write_fixture,
    write_market_meta,
)

ROOT = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
MAX_TOTAL_BYTES = 2_000_000


def write(out: Path) -> int:
    """Write every fixture and the meta file under ``out``; return the total bytes."""
    total = 0
    for (market, symbol), frame in synthetic_fixtures().items():
        path = write_fixture(frame, out, market, symbol, FIXTURE_TIMEFRAME)
        total += path.stat().st_size
        print(f"{market:9} {symbol:10} {len(frame):4} bars  {path.stat().st_size:7} B")
    meta = write_market_meta(out, synthetic_market_meta())
    total += meta.stat().st_size
    return total


def check(root: Path) -> list[str]:
    """Differences between the fixtures under ``root`` and a fresh synthetic set."""
    problems: list[str] = []
    for (market, symbol), frame in synthetic_fixtures().items():
        path = fixture_path(root, market, symbol, FIXTURE_TIMEFRAME)
        if not path.exists():
            problems.append(f"missing {path}")
            continue
        got = read_fixture(root, market, symbol, FIXTURE_TIMEFRAME)
        want = frame[list(got.columns[:5])].astype("float32").astype("float64")
        if not got.index.equals(want.index):
            problems.append(f"{path.name}: index differs")
        elif not np.array_equal(got.iloc[:, :5].to_numpy(), want.to_numpy()):
            problems.append(f"{path.name}: values differ")
    meta_path = root / MARKET_META_FILE
    if not meta_path.exists():
        problems.append(f"missing {meta_path}")
    elif meta_path.read_text(encoding="utf-8") != market_meta_json(synthetic_market_meta()):
        problems.append(f"{MARKET_META_FILE} differs from the frozen synthetic rules")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=ROOT, help="fixtures root")
    parser.add_argument("--check", action="store_true", help="compare instead of writing")
    args = parser.parse_args()
    if args.check:
        problems = check(args.out)
        for line in problems:
            print("DIFF", line)
        print("fixtures match" if not problems else f"{len(problems)} difference(s)")
        return 1 if problems else 0
    total = write(args.out)
    print(f"fixtures written to {args.out}: {total} bytes")
    if total > MAX_TOTAL_BYTES:
        print(f"over the {MAX_TOTAL_BYTES} byte budget")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
