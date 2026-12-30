"""Stand-in for a tool that has an exit code for "finished, but look at the result".

    python fake_extract.py anvil=120.50 lantern=n/a rope=14.25 --json

Every argument is a record, NAME=PRICE. The report is complete in each case
and goes to standard output; the exit code says how it went:

    0   every record was read
    3   partial result: some records could not be read, they are listed in the report
    2   bad usage, or no record could be read at all
"""

from __future__ import annotations

import argparse
import json
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("records", nargs="+", metavar="NAME=PRICE")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    prices: dict[str, float] = {}
    failures: list[dict[str, str]] = []
    for record in args.records:
        name, separator, price = record.partition("=")
        if not separator or not name:
            failures.append({"record": record, "reason": "expected NAME=PRICE"})
            continue
        try:
            prices[name] = float(price)
        except ValueError:
            failures.append({"record": record, "reason": "the price is not a number"})
    if not prices:
        print("error: no record could be read", file=sys.stderr)
        return 2

    report = {
        "schema_version": 1,
        "status": "partial" if failures else "ok",
        "read": len(prices),
        "failed": len(failures),
        "total": round(sum(prices.values()), 2),
        "failures": failures,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"{report['read']} record(s) read, {report['failed']} failed, total {report['total']}")
    if failures:
        print(f"{len(failures)} of {len(args.records)} record(s) could not be read", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
