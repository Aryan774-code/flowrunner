"""Stand-in for a tool that reads a file and prints figures about it as JSON.

    python fake_summarise.py items.jsonl --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("items")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    try:
        text = Path(args.items).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"error: cannot read {args.items}: {exc.strerror or exc}", file=sys.stderr)
        return 2
    items = [json.loads(line) for line in text.splitlines() if line.strip()]
    report = {
        "schema_version": 1,
        "items": len(items),
        "total": round(sum(item["price"] for item in items), 2),
        "names": sorted(item["name"] for item in items),
    }
    if args.json:
        print(json.dumps(report))
    else:
        print(f"{report['items']} item(s), total {report['total']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
