"""Tests for interval parsing, cron expressions and the scheduler loop."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from flowrunner.errors import ScheduleError
from flowrunner.schedule import CronExpr, CronTrigger, IntervalTrigger, Scheduler, make_trigger, parse_interval


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("30s", 30), ("5m", 300), ("1h30m", 5400), ("2d", 172800), ("1.5s", 1.5), (45, 45), ("10", 10), (" 2 M ", 120)],
)
def test_parse_interval(value: str | int, seconds: float) -> None:
    assert parse_interval(value) == seconds


@pytest.mark.parametrize("value", ["", "soon", "5x", "m5", "-3s", 0, "0s", "inf", True])
def test_parse_interval_rejects_invalid_values(value: str | int) -> None:
    with pytest.raises(ScheduleError):
        parse_interval(value)


def test_cron_every_fifteen_minutes() -> None:
    cron = CronExpr.parse("*/15 * * * *")
    assert cron.minutes == frozenset({0, 15, 30, 45})
    assert cron.next_after(datetime(2026, 3, 1, 10, 7, 30)) == datetime(2026, 3, 1, 10, 15)
    assert cron.next_after(datetime(2026, 3, 1, 10, 45)) == datetime(2026, 3, 1, 11, 0)


def test_cron_lists_ranges_and_steps() -> None:
    cron = CronExpr.parse("0,30 9-11 * * *")
    assert cron.matches(datetime(2026, 3, 1, 9, 30))
    assert not cron.matches(datetime(2026, 3, 1, 12, 0))
    assert CronExpr.parse("10-30/10 * * * *").minutes == frozenset({10, 20, 30})
    assert CronExpr.parse("50/5 * * * *").minutes == frozenset({50, 55})


def test_cron_weekdays_only() -> None:
    cron = CronExpr.parse("0 9 * * 1-5")
    friday_after_nine = datetime(2026, 1, 2, 9, 0)  # 2 January 2026 is a Friday
    assert cron.next_after(friday_after_nine) == datetime(2026, 1, 5, 9, 0)  # Monday


def test_cron_sunday_can_be_written_as_zero_or_seven() -> None:
    sunday = datetime(2026, 1, 4, 0, 0)
    assert CronExpr.parse("0 0 * * 0").matches(sunday)
    assert CronExpr.parse("0 0 * * 7").matches(sunday)


def test_cron_day_of_month_and_weekday_are_ored_when_both_are_restricted() -> None:
    cron = CronExpr.parse("0 0 13 * 5")
    assert cron.matches(datetime(2026, 1, 13, 0, 0))  # a Tuesday, but the 13th
    assert cron.matches(datetime(2026, 1, 2, 0, 0))  # a Friday, not the 13th
    assert not cron.matches(datetime(2026, 1, 14, 0, 0))


def test_cron_rolls_over_months_and_years() -> None:
    cron = CronExpr.parse("30 6 1 1 *")
    assert cron.next_after(datetime(2026, 1, 1, 6, 30)) == datetime(2027, 1, 1, 6, 30)
    leap_day = CronExpr.parse("0 0 29 2 *")
    assert leap_day.next_after(datetime(2026, 1, 1)) == datetime(2028, 2, 29)


@pytest.mark.parametrize(
    "expression",
    ["* * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *", "* * * * 8", "a * * * *", "*/0 * * * *", "5-1 * * * *"],
)
def test_cron_rejects_invalid_expressions(expression: str) -> None:
    with pytest.raises(ScheduleError):
        CronExpr.parse(expression)


def test_cron_that_never_matches_raises() -> None:
    with pytest.raises(ScheduleError, match="never matches"):
        CronExpr.parse("0 0 31 2 *").next_after(datetime(2026, 1, 1))


def test_make_trigger_needs_exactly_one_option() -> None:
    assert isinstance(make_trigger(every="10s"), IntervalTrigger)
    assert isinstance(make_trigger(cron="* * * * *"), CronTrigger)
    with pytest.raises(ScheduleError):
        make_trigger()
    with pytest.raises(ScheduleError):
        make_trigger(every="10s", cron="* * * * *")


class FakeTime:
    """A controllable clock whose ``sleep`` simply moves time forward."""

    def __init__(self, start: datetime) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def clock(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)


def test_interval_scheduler_runs_immediately_then_at_a_fixed_rate() -> None:
    fake = FakeTime(datetime(2026, 1, 1, 12, 0, 0))
    started: list[datetime] = []

    def job() -> None:
        started.append(fake.now)
        fake.now += timedelta(seconds=2)  # the job itself takes two seconds

    runs = Scheduler(IntervalTrigger(10), job, max_runs=3, clock=fake.clock, sleep=fake.sleep).run()

    assert runs == 3
    assert started == [datetime(2026, 1, 1, 12, 0, 0), datetime(2026, 1, 1, 12, 0, 10), datetime(2026, 1, 1, 12, 0, 20)]
    assert fake.sleeps == [8, 8]


def test_interval_scheduler_does_not_replay_missed_ticks() -> None:
    fake = FakeTime(datetime(2026, 1, 1, 12, 0, 0))
    started: list[datetime] = []

    def slow_job() -> None:
        started.append(fake.now)
        fake.now += timedelta(seconds=25)  # longer than the interval

    Scheduler(IntervalTrigger(10), slow_job, max_runs=3, clock=fake.clock, sleep=fake.sleep).run()

    assert started == [datetime(2026, 1, 1, 12, 0, 0), datetime(2026, 1, 1, 12, 0, 25), datetime(2026, 1, 1, 12, 0, 50)]
    assert fake.sleeps == []


def test_cron_scheduler_waits_for_matching_minutes() -> None:
    fake = FakeTime(datetime(2026, 1, 1, 12, 7, 20))
    started: list[datetime] = []
    announced: list[datetime] = []
    trigger = CronTrigger(CronExpr.parse("*/30 * * * *"))

    Scheduler(trigger, lambda: started.append(fake.now), max_runs=2, clock=fake.clock, sleep=fake.sleep,
              on_wait=announced.append).run()

    assert started == [datetime(2026, 1, 1, 12, 30), datetime(2026, 1, 1, 13, 0)]
    assert announced == started
