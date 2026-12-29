"""Shared fixtures: a throw-away project directory with step functions."""

from __future__ import annotations

import os
import textwrap
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, settings

from flowrunner.engine import Engine, RunSummary
from flowrunner.loader import load_workflow
from flowrunner.logs import read_events
from flowrunner.models import Workflow
from flowrunner.store import Store, TaskRecord

# Property tests: the same examples on every run in CI, so a red run can be repeated.
settings.register_profile("ci", derandomize=True, deadline=None, max_examples=200,
                          suppress_health_check=[HealthCheck.function_scoped_fixture])
settings.register_profile("dev", deadline=None, max_examples=100,
                          suppress_health_check=[HealthCheck.function_scoped_fixture])
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci" if os.environ.get("CI") else "dev"))

STEPS = '''
"""Step functions used by the test workflows."""
import os
import time
from pathlib import Path


def add(a, b):
    return a + b


def describe(context):
    return {"params": context["params"], "outputs": context["outputs"], "attempt": context["attempt"],
            "statuses": context["statuses"]}


def read_env(name):
    return os.environ.get(name)


def fail(message="boom"):
    raise RuntimeError(message)


def flaky(context, succeed_on=3):
    if context["attempt"] < succeed_on:
        raise RuntimeError(f"attempt {context['attempt']} failed")
    return context["attempt"]


def sleep(seconds):
    time.sleep(seconds)
    return seconds


def rendezvous(me, other, timeout=30.0):
    """Succeed only if the task called `other` is running at the same time."""
    Path(f"{me}.started").write_text("x")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if Path(f"{other}.started").exists():
            return True
        time.sleep(0.02)
    raise RuntimeError(f"{other} never started")


def count_call(path):
    """Append a line to `path` and return how many lines it now has."""
    with open(path, "a") as handle:
        handle.write("called\\n")
    return len(Path(path).read_text().splitlines())


def require_file(path):
    if not Path(path).exists():
        raise RuntimeError(f"{path} is missing")
    return "ok"


def not_serialisable():
    return {1, 2, 3}
'''


@dataclass
class Project:
    """A temporary directory holding ``steps.py``, a workflow file and run state."""

    root: Path
    store: Store

    @property
    def state_dir(self) -> Path:
        return self.root / ".flowrunner"

    def write(self, yaml_text: str, name: str = "workflow.yml") -> Path:
        path = self.root / name
        path.write_text(textwrap.dedent(yaml_text), encoding="utf-8")
        return path

    def load(self, yaml_text: str) -> Workflow:
        return load_workflow(self.write(yaml_text))

    def engine(self, **kwargs: Any) -> Engine:
        return Engine(self.store, self.state_dir, **kwargs)

    def run(self, yaml_text: str, params: dict[str, Any] | None = None, **kwargs: Any) -> RunSummary:
        return self.engine(**kwargs).run(self.load(yaml_text), params)

    def tasks(self, run_id: str) -> dict[str, TaskRecord]:
        return {record.task_id: record for record in self.store.get_tasks(run_id)}

    def events(self, run_id: str) -> list[dict[str, Any]]:
        return read_events(self.state_dir / "runs" / run_id / "events.jsonl")

    def task_log(self, run_id: str, task_id: str) -> str:
        return (self.state_dir / "runs" / run_id / f"{task_id}.log").read_text(encoding="utf-8")


@pytest.fixture
def project(tmp_path: Path) -> Iterator[Project]:
    (tmp_path / "steps.py").write_text(STEPS, encoding="utf-8")
    with Store(tmp_path / ".flowrunner" / "flowrunner.db") as store:
        yield Project(root=tmp_path, store=store)
