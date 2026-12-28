"""Child-process entry point for Python steps.

The engine never calls user code in its own process. A Python step is run as::

    python -P .../flowrunner/pyrunner.py <payload.json> <result.json>

so that it can be timed out and killed like any other command, cannot corrupt
the scheduler's state, and gets the same environment handling as shell steps.

This file is run as a script and only uses the standard library. ``-P`` keeps
the working directory off ``sys.path``, and the workflow's directory is added
*after* the standard library, so a file such as ``json.py`` next to the
workflow can never take the place of a standard module. It still comes before
installed packages, as a script's own directory would.

The payload holds the ``module:callable`` target, its keyword arguments and
the run context. The callable's return value must be JSON-serialisable; it is
written to the result file and becomes the task's ``output``.
"""

from __future__ import annotations

import importlib
import inspect
import io
import json
import os
import site
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

#: Exit code used when the callable returned something that is not JSON-serialisable.
EXIT_BAD_OUTPUT = 3


def resolve_target(target: str) -> Callable[..., Any]:
    """Import ``module`` and return the (possibly dotted) attribute after the colon."""
    module_name, _, attribute_path = target.partition(":")
    obj: Any = importlib.import_module(module_name)
    for attribute in attribute_path.split("."):
        obj = getattr(obj, attribute)
    if not callable(obj):
        raise TypeError(f"{target} is not callable")
    return obj


def accepts_context(func: Callable[..., Any]) -> bool:
    """Return True when ``func`` declares a ``context`` parameter or ``**kwargs``."""
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return "context" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )


def _use_utf8_output() -> None:
    """Write UTF-8 to the task log whatever the platform's default encoding is.

    Output redirected to a file uses the ANSI code page on Windows, where
    printing a character outside of it would crash the step.
    """
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def _site_directories() -> set[str]:
    """Return where installed packages live, normalised for comparison."""
    found: list[str] = []
    for getter in ("getsitepackages", "getusersitepackages"):
        try:
            value = getattr(site, getter)()
        except Exception:  # not available in every embedded or frozen interpreter
            continue
        found.extend([value] if isinstance(value, str) else value)
    return {os.path.normcase(os.path.abspath(entry)) for entry in found}


def add_import_paths(entries: Iterable[str]) -> None:
    """Make ``entries`` importable: after the standard library, before installed packages."""
    site_directories = _site_directories()
    position = len(sys.path)
    for index, existing in enumerate(sys.path):
        if existing and os.path.normcase(os.path.abspath(existing)) in site_directories:
            position = index
            break
    for entry in entries:
        if entry not in sys.path:
            sys.path.insert(position, entry)
            position += 1


def main(argv: list[str] | None = None) -> int:
    """Run the step described by the payload file and store its result."""
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 2:
        print("usage: python -m flowrunner.pyrunner <payload.json> <result.json>", file=sys.stderr)
        return 2
    _use_utf8_output()
    payload = json.loads(Path(arguments[0]).read_text(encoding="utf-8"))
    add_import_paths(payload.get("sys_path", []))

    func = resolve_target(payload["target"])
    kwargs = dict(payload.get("args") or {})
    if accepts_context(func):
        kwargs["context"] = payload.get("context", {})
    value = func(**kwargs)

    try:
        encoded = json.dumps({"output": value})
    except (TypeError, ValueError) as exc:
        print(f"flowrunner: return value of {payload['target']} is not JSON-serialisable: {exc}", file=sys.stderr)
        return EXIT_BAD_OUTPUT
    Path(arguments[1]).write_text(encoded, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
