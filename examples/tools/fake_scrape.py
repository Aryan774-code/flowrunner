"""Stand-in for a scraper: fetch a site's pages, write the items, report as JSON.

    python fake_scrape.py --url http://127.0.0.1:8000 --out items.jsonl --json

The items go to the ``--out`` file, one JSON object per line. With ``--json``
the report is the only thing on standard output; progress goes to standard error.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path


def fetch(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    base = args.url.rstrip("/")
    index = fetch(base + "/")
    items = []
    for link in index["links"]:
        print(f"fetching {link}", file=sys.stderr)
        items.append({"url": link, **fetch(base + link)})

    target = Path(args.out)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        for item in items:
            handle.write(json.dumps(item) + "\n")

    report = {"schema_version": 1, "pages_fetched": len(items) + 1, "items": len(items), "output": args.out}
    if args.json:
        print(json.dumps(report))
    else:
        print(f"{report['items']} item(s) from {report['pages_fetched']} page(s) written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
