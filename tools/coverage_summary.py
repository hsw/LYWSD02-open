#!/usr/bin/env python3
"""Turn fw/qa/reports/coverage.txt (make -C fw/qa coverage) into a Markdown table."""
import re
import sys

ROW = re.compile(r"^(\S+\.c)\s+(\d+)/(\d+)\s+\S+%\s+(\d+)/(\d+)\s+\S+%")


def cell(hit: int, total: int) -> str:
    return f"{100 * hit / total:.1f} % ({hit}/{total})" if total else "-"


def main() -> int:
    with open(sys.argv[1], encoding="utf-8") as f:
        rows = [(m[1], *map(int, m.groups()[1:])) for m in map(ROW.match, f) if m]
    if not rows:
        print("no coverage rows found", file=sys.stderr)
        return 1
    print("| File | Lines | Branches |\n|---|---|---|")
    for name, *n in rows:
        print(f"| {name} | {cell(*n[:2])} | {cell(*n[2:])} |")
    total = [sum(r[i] for r in rows) for i in range(1, 5)]
    print(f"| **total** | **{cell(*total[:2])}** | **{cell(*total[2:])}** |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
