"""Step functions for ``etl_pipeline.yml``.

Each function is a plain Python callable. flowrunner passes the ``args`` from
the workflow file as keyword arguments and, because the functions declare a
``context`` parameter, a dictionary describing the run:

``context["params"]``   run parameters (defaults merged with ``--param``)
``context["outputs"]``  return values of the tasks that already succeeded

The data is synthetic and generated from a fixed seed, so runs are repeatable.
Only the standard library is used.
"""

from __future__ import annotations

import csv
import json
import os
import random
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any

REGIONS = ["north", "south", "east", "west"]
PRODUCTS = {"notebook": 4.5, "desk lamp": 23.0, "backpack": 38.0, "water bottle": 12.0, "headphones": 59.0}
FIELDS = ["order_id", "region", "product", "quantity", "unit_price"]


def _output_dir(context: dict[str, Any]) -> Path:
    """Return (and create) the output directory named by the ``output_dir`` parameter."""
    directory = Path(context["params"].get("output_dir", "output/etl"))
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def generate_orders(context: dict[str, Any], seed: int = 7) -> dict[str, Any]:
    """Write ``raw_orders.csv`` with ``params.rows`` synthetic orders.

    Roughly one row in ten is deliberately broken (missing region or a
    non-positive quantity) so that the cleaning step has something to do.
    """
    rows = int(context["params"].get("rows", 200))
    rng = random.Random(seed)
    path = _output_dir(context) / "raw_orders.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(FIELDS)
        for order_id in range(1, rows + 1):
            product = rng.choice(list(PRODUCTS))
            region = rng.choice(REGIONS)
            quantity = rng.randint(1, 6)
            roll = rng.random()
            if roll < 0.05:
                region = ""
            elif roll < 0.10:
                quantity = 0
            writer.writerow([order_id, region.upper() if roll > 0.8 else region, product, quantity, PRODUCTS[product]])
    print(f"wrote {rows} raw orders to {path}")
    return {"path": str(path), "rows": rows}


def clean_orders(context: dict[str, Any]) -> dict[str, Any]:
    """Drop invalid rows, lower-case regions and add a ``total`` column."""
    source = Path(context["outputs"]["generate"]["path"])
    target = source.with_name("clean_orders.csv")
    kept = dropped = 0
    with source.open(newline="", encoding="utf-8") as src, target.open("w", newline="", encoding="utf-8") as dst:
        writer = csv.DictWriter(dst, fieldnames=[*FIELDS, "total"])
        writer.writeheader()
        for row in csv.DictReader(src):
            quantity = int(row["quantity"])
            if not row["region"] or quantity <= 0:
                dropped += 1
                continue
            row["region"] = row["region"].lower()
            row["total"] = f"{quantity * float(row['unit_price']):.2f}"
            writer.writerow(row)
            kept += 1
    print(f"kept {kept} rows, dropped {dropped}")
    return {"path": str(target), "kept": kept, "dropped": dropped}


def _read_clean(context: dict[str, Any]) -> list[dict[str, str]]:
    with Path(context["outputs"]["clean"]["path"]).open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def revenue_by_region(context: dict[str, Any]) -> dict[str, float]:
    """Return total revenue per region."""
    totals: dict[str, float] = defaultdict(float)
    for row in _read_clean(context):
        totals[row["region"]] += float(row["total"])
    result = {region: round(total, 2) for region, total in sorted(totals.items())}
    print(json.dumps(result))
    return result


def top_products(context: dict[str, Any], limit: int = 3) -> list[dict[str, Any]]:
    """Return the ``limit`` best-selling products by units sold."""
    units: dict[str, int] = defaultdict(int)
    for row in _read_clean(context):
        units[row["product"]] += int(row["quantity"])
    ranked = sorted(units.items(), key=lambda item: (-item[1], item[0]))[:limit]
    result = [{"product": product, "units": count} for product, count in ranked]
    print(json.dumps(result))
    return result


def write_report(context: dict[str, Any]) -> dict[str, Any]:
    """Write ``report.md`` from the two summary tasks."""
    outputs = context["outputs"]
    revenue: dict[str, float] = outputs["revenue_by_region"]
    products: list[dict[str, Any]] = outputs["top_products"]
    lines = [
        f"# {os.environ.get('REPORT_TITLE', 'Report')}",
        "",
        f"Run `{context['run_id']}` - {outputs['clean']['kept']} valid orders, "
        f"{outputs['clean']['dropped']} dropped.",
        "",
        "## Revenue by region",
        "",
        "| Region | Revenue |",
        "| --- | ---: |",
        *[f"| {region} | {amount:.2f} |" for region, amount in revenue.items()],
        "",
        f"Total: {sum(revenue.values()):.2f}",
        "",
        "## Top products",
        "",
        *[f"{rank}. {item['product']} ({item['units']} units)" for rank, item in enumerate(products, start=1)],
        "",
        os.environ.get("REPORT_FOOTER", ""),
        "",
    ]
    path = _output_dir(context) / "report.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {path}")
    return {"path": str(path), "total_revenue": round(sum(revenue.values()), 2)}


def archive_report(context: dict[str, Any]) -> dict[str, str]:
    """Copy the report to ``report-<run id>.md``."""
    report = Path(context["outputs"]["report"]["path"])
    target = report.with_name(f"report-{context['run_id']}.md")
    shutil.copyfile(report, target)
    print(f"archived to {target}")
    return {"path": str(target)}
