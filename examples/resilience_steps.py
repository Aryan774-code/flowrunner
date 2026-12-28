"""Step functions for ``retry_and_resume.yml``.

Nothing here touches the network: the "flaky source" and the "outage" are
simulated so that the example behaves the same on every machine.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

PRICES_EUR = {"notebook": 4.5, "desk lamp": 23.0, "backpack": 38.0}


def load_rates(context: dict[str, Any]) -> dict[str, float]:
    """Return exchange rates, failing on the first two attempts.

    ``context["attempt"]`` is the 1-based attempt number, which makes the
    failure deterministic without keeping any state on disk.
    """
    attempt = context["attempt"]
    if attempt < 3:
        raise ConnectionError(f"simulated flaky source (attempt {attempt})")
    print(f"rates loaded on attempt {attempt}")
    return {"USD": 1.1, "GBP": 0.85}


def convert_prices(context: dict[str, Any]) -> dict[str, dict[str, float]]:
    """Convert the EUR price list into every currency returned by ``load_rates``."""
    rates: dict[str, float] = context["outputs"]["load_rates"]
    converted = {
        product: {currency: round(price * rate, 2) for currency, rate in rates.items()}
        for product, price in PRICES_EUR.items()
    }
    print(json.dumps(converted))
    return converted


def deliver(context: dict[str, Any]) -> dict[str, str]:
    """Write the converted price list, unless an outage is being simulated."""
    if context["params"].get("simulate_outage"):
        raise RuntimeError("simulated outage: delivery target unavailable")
    directory = Path(context["params"].get("output_dir", "output/resilience"))
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "prices.json"
    path.write_text(json.dumps(context["outputs"]["convert_prices"], indent=2), encoding="utf-8")
    print(f"delivered {path}")
    return {"path": str(path)}


def audit(seconds: float = 0.3) -> dict[str, float]:
    """Stand-in for a slow, independent check."""
    time.sleep(seconds)
    print(f"audit finished after {seconds}s")
    return {"slept": seconds}


def summary(context: dict[str, Any]) -> str:
    """Report where the price list was delivered."""
    message = f"delivered to {context['outputs']['deliver']['path']}"
    print(message)
    return message


def cleanup() -> None:
    """Stand-in for removing temporary resources."""
    print("temporary files removed")


def alert(context: dict[str, Any]) -> str:
    """Stand-in for a notification: name the tasks that did not succeed."""
    broken = [f"{task} ({status})" for task, status in context["statuses"].items() if status != "success"]
    message = f"run {context['run_id']} needs attention: {', '.join(broken)}"
    print(message)
    return message
