"""Fail if this branch's test coverage is lower than the base branch's.

Usage: python scripts/coverage_gate.py BASE_JSON HEAD_JSON
Each file is `coverage json` output. A missing or unreadable base file counts
as 0% (for example when the base branch has no tests yet).
"""
from __future__ import annotations

import json
import sys

TOLERANCE = 0.01  # percentage points, to absorb rounding noise


def percent(path: str) -> float | None:
    try:
        with open(path) as f:
            return float(json.load(f)["totals"]["percent_covered"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def check(base: float | None, head: float | None) -> tuple[bool, str]:
    if head is None:
        return False, "No coverage data for this branch."
    base = base or 0.0
    msg = f"Coverage: base {base:.2f}%, this branch {head:.2f}% ({head - base:+.2f})"
    if head + TOLERANCE < base:
        return False, msg + ". Coverage must not decrease: add tests for the new code."
    return True, msg


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    ok, msg = check(percent(argv[1]), percent(argv[2]))
    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
