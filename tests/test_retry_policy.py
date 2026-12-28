"""Retry delays: backoff, cap and jitter."""

from __future__ import annotations

import random

import pytest

from flowrunner.errors import WorkflowError
from flowrunner.loader import parse_workflow
from flowrunner.models import RetryPolicy


def test_without_jitter_the_delay_is_exact() -> None:
    policy = RetryPolicy(retries=3, delay=2, backoff=3, max_delay=100)
    assert [policy.delay_before(attempt) for attempt in (1, 2, 3, 4)] == [0.0, 2.0, 6.0, 18.0]


def test_jitter_stays_within_its_bounds() -> None:
    policy = RetryPolicy(retries=5, delay=10, backoff=1, max_delay=1000, jitter=0.25)
    assert policy.delay_before(2, rng=lambda: 0.0) == pytest.approx(7.5)
    assert policy.delay_before(2, rng=lambda: 0.5) == pytest.approx(10.0)
    assert policy.delay_before(2, rng=lambda: 1.0) == pytest.approx(12.5)
    assert policy.delay_before(1, rng=lambda: 1.0) == 0.0  # nothing to wait for before the first attempt

    generator = random.Random(7)
    samples = [policy.delay_before(2, rng=generator.random) for _ in range(2000)]
    assert 7.5 <= min(samples) < 8.0 and 12.0 < max(samples) <= 12.5
    assert len(set(samples)) > 1000


def test_jitter_never_exceeds_the_cap_or_goes_below_zero() -> None:
    capped = RetryPolicy(retries=5, delay=50, backoff=2, max_delay=60, jitter=1.0)
    assert capped.delay_before(2, rng=lambda: 1.0) == 60.0
    assert capped.delay_before(5, rng=lambda: 1.0) == 60.0
    assert capped.delay_before(2, rng=lambda: 0.0) == 0.0
    assert RetryPolicy(retries=1, delay=0, jitter=1.0).delay_before(2, rng=lambda: 1.0) == 0.0


def test_default_random_source_is_used() -> None:
    policy = RetryPolicy(retries=1, delay=4, jitter=0.5)
    assert all(2.0 <= policy.delay_before(2) <= 6.0 for _ in range(200))


def test_retry_jitter_is_read_from_the_workflow_and_validated() -> None:
    workflow = parse_workflow({"tasks": {"a": {"shell": "echo", "retries": 2, "retry_jitter": 0.3}}})
    assert workflow.tasks["a"].retry.jitter == 0.3
    assert parse_workflow({"tasks": {"a": {"shell": "echo"}}}).tasks["a"].retry.jitter == 0.0
    for bad in (-0.1, 1.5, float("inf"), float("nan"), "half", True):
        with pytest.raises(WorkflowError, match="'retry_jitter' must be a number >= 0 and <= 1"):
            parse_workflow({"tasks": {"a": {"shell": "echo", "retry_jitter": bad}}})
