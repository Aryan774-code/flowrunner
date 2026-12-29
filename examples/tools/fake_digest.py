"""Stand-in for a report writer: one Markdown page from the figures it is given.

    python fake_digest.py --pages 4 --items 3 --total 159.75 --out digest.md
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pages", type=int, required=True)
    parser.add_argument("--items", type=int, required=True)
    parser.add_argument("--total", type=float, required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    target = Path(args.out)
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Digest", "", f"- pages fetched: {args.pages}", f"- items: {args.items}", f"- total: {args.total:.2f}"]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
