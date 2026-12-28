"""Tests for interval parsing, cron expressions and the scheduler loop."""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest

from flowrunner.errors import ScheduleError
from flowrunner.schedule import (
    CronExpr,
    CronTrigger,
    IntervalTrigger,
    Scheduler,
    Trigger,
    make_trigger,
    parse_interval,
)


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("30s", 30), ("5m", 300), ("1h30m", 5400), ("2d", 172800), ("1.5s", 1.5), (45, 45), ("10", 10), (" 2 M ", 120)],
)
def test_parse_interval(value: str | int, seconds: float) -> None:
    assert parse_interval(value) == seconds


@pytest.mark.parametrize("value", ["", "soon", "5x", "m5", "-3s", 0, "0s", "inf", True, "1e300", "99999999999d"])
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
    ["* * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *", "* * * * 8", "a * * * *", "*/0 * * * *", "5-1 * * * *",
     "*/ * * * *", "5/ * * * *", "+5 * * * *", "1_0 * * * *", "1-5-9 * * * *", ", * * * *"],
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


def test_cron_weekday_ranges_up_to_seven_and_steps() -> None:
    assert CronExpr.parse("0 0 * * 5-7").weekdays == frozenset({5, 6, 0})
    assert CronExpr.parse("0 0 * * 1-6/2").weekdays == frozenset({1, 3, 5})


def test_cron_finds_leap_days_across_a_century() -> None:
    assert CronExpr.parse("0 0 29 2 *").next_after(datetime(2097, 1, 1)) == datetime(2104, 2, 29)


def test_long_waits_look_at_the_clock_again() -> None:
    # The clock is moved an hour ahead during the first sleep (suspended laptop, manual change).
    fake = FakeTime(datetime(2026, 1, 1, 12, 0, 30))
    started: list[datetime] = []

    def sleep(seconds: float) -> None:
        fake.sleep(seconds + (3600 if not fake.sleeps else 0))

    Scheduler(CronTrigger(CronExpr.parse("0 14 * * *")), lambda: started.append(fake.now), max_runs=1,
              clock=fake.clock, sleep=sleep).run()
    assert started == [datetime(2026, 1, 1, 14, 0)]


@pytest.fixture
def new_york() -> Iterator[None]:
    """US Eastern time: clocks change on 8 March and 1 November 2026, at 02:00."""
    if not hasattr(time, "tzset"):
        pytest.skip("the process time zone cannot be changed on this platform")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", "EST5EDT,M3.2.0,M11.1.0")
        time.tzset()
        yield
    time.tzset()


def simulate(trigger: Trigger, start: datetime, runs: int) -> list[str]:
    """Return the local times at which a scheduler would start a five-second job."""
    now = [start.timestamp()]
    started: list[str] = []

    def job() -> None:
        started.append(time.strftime("%d %H:%M %Z", time.localtime(now[0])))
        now[0] += 5

    def sleep(seconds: float) -> None:
        now[0] += seconds

    Scheduler(trigger, job, max_runs=runs, clock=lambda: datetime.fromtimestamp(now[0]), sleep=sleep).run()
    return started


@pytest.mark.parametrize(
    ("option", "start", "expected"),
    [
        # Clocks go forward: 02:00 EST is 03:00 EDT.
        ({"cron": "30 3 * * *"}, datetime(2026, 3, 8), ["08 03:30 EDT", "09 03:30 EDT"]),
        ({"cron": "30 2 * * *"}, datetime(2026, 3, 8), ["08 03:30 EDT", "09 02:30 EDT"]),
        ({"cron": "*/30 * * * *"}, datetime(2026, 3, 8, 1, 10), ["08 01:30 EST", "08 03:00 EDT", "08 03:30 EDT"]),
        ({"every": "1h"}, datetime(2026, 3, 8, 0, 30), ["08 00:30 EST", "08 01:30 EST", "08 03:30 EDT", "08 04:30 EDT"]),
        # Clocks go back: 01:00-02:00 happens twice.
        ({"cron": "30 3 * * *"}, datetime(2026, 11, 1), ["01 03:30 EST", "02 03:30 EST"]),
        ({"cron": "30 1 * * *"}, datetime(2026, 11, 1), ["01 01:30 EDT", "02 01:30 EST"]),
        ({"cron": "*/30 * * * *"}, datetime(2026, 11, 1, 1, 10),
         ["01 01:30 EDT", "01 01:00 EST", "01 01:30 EST", "01 02:00 EST"]),
        ({"cron": "30 1 * * *"}, datetime(2026, 11, 1, 1, 10, fold=1), ["01 01:30 EST", "02 01:30 EST"]),
        ({"every": "1h"}, datetime(2026, 11, 1, 0, 30), ["01 00:30 EDT", "01 01:30 EDT", "01 01:30 EST", "01 02:30 EST"]),
    ],
)
def test_daylight_saving_time(new_york: None, option: dict[str, str], start: datetime, expected: list[str]) -> None:
    assert simulate(make_trigger(**option), start, len(expected)) == expected  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["1_0", "1_0s", "1e3", "nan", "NaN", "infinity", "+5", "0x10", "١٠"])
def test_parse_interval_only_takes_plain_numbers(value: str) -> None:
    with pytest.raises(ScheduleError):
        parse_interval(value)


@pytest.mark.parametrize("expression", ["*/61 * * * *", "*/60 * * * *", "0 */24 * * *", "0 0 */32 * *", "0 0 * */13 *",
                                        "0 0 * * */8", "0-59/100 * * * *"])
def test_cron_rejects_steps_larger_than_the_field(expression: str) -> None:
    with pytest.raises(ScheduleError, match="out of range"):
        CronExpr.parse(expression)
    with pytest.raises(ScheduleError):
        make_trigger(cron=expression)


def test_cron_weekday_and_month_names() -> None:
    weekdays = CronExpr.parse("0 9 * * MON-FRI")
    assert weekdays.weekdays == frozenset({1, 2, 3, 4, 5})
    assert weekdays.weekday_restricted
    # Friday 1 January 2027, 10:00: the next working-day 09:00 is Monday the 4th.
    assert weekdays.next_after(datetime(2027, 1, 1, 10, 0)) == datetime(2027, 1, 4, 9, 0)

    assert CronExpr.parse("0 0 * * sun,Wed").weekdays == frozenset({0, 3})
    assert CronExpr.parse("0 0 1 JAN,jul-Sep *").months == frozenset({1, 7, 8, 9})
    assert CronExpr.parse("0 0 * * MON-FRI/2").weekdays == frozenset({1, 3, 5})
    assert CronExpr.parse("0 0 * * 1-FRI").weekdays == CronExpr.parse("0 0 * * 1-5").weekdays
    assert CronExpr.parse("30 6 * DEC SAT").next_after(datetime(2026, 12, 29)) == datetime(2027, 12, 4, 6, 30)


@pytest.mark.parametrize("expression", ["0 0 * * MONDAY", "0 0 * * XYZ", "0 0 * MON *", "0 0 * * JAN", "MON * * * *",
                                        "0 0 JAN * *", "0 0 * * FRI-MON", "0 0 * * MO"])
def test_cron_names_are_only_accepted_where_they_belong(expression: str) -> None:
    with pytest.raises(ScheduleError):
        CronExpr.parse(expression)


@pytest.mark.parametrize(
    ("shortcut", "same_as"),
    [("@hourly", "0 * * * *"), ("@daily", "0 0 * * *"), ("@midnight", "0 0 * * *"), ("@weekly", "0 0 * * 0"),
     ("@monthly", "0 0 1 * *"), ("@yearly", "0 0 1 1 *"), ("@annually", "0 0 1 1 *"), (" @Hourly ", "0 * * * *")],
)
def test_cron_shortcuts(shortcut: str, same_as: str) -> None:
    parsed, plain = CronExpr.parse(shortcut), CronExpr.parse(same_as)
    start = datetime(2026, 12, 29, 13, 45)
    assert parsed.next_after(start) == plain.next_after(start)
    assert (parsed.minutes, parsed.hours, parsed.days, parsed.months, parsed.weekdays) == (
        plain.minutes, plain.hours, plain.days, plain.months, plain.weekdays)
    assert make_trigger(cron=shortcut).describe() == f"cron '{shortcut.strip()}'"


@pytest.mark.parametrize("expression", ["@reboot", "@", "@every 5m", "@hourly * * * *"])
def test_unknown_cron_shortcuts_are_rejected(expression: str) -> None:
    with pytest.raises(ScheduleError, match="unknown cron shortcut"):
        CronExpr.parse(expression)


@pytest.mark.parametrize("max_runs", [0, -1])
def test_scheduler_rejects_a_run_count_below_one(max_runs: int) -> None:
    with pytest.raises(ScheduleError, match="max_runs must be at least 1"):
        Scheduler(IntervalTrigger(1), lambda: None, max_runs=max_runs)
