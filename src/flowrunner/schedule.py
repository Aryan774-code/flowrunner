"""A small interval / cron-like scheduler.

Two trigger types are supported:

* :class:`IntervalTrigger` - "every 30s", "every 1h30m". Runs immediately,
  then at a fixed rate. Ticks missed because a run took too long are dropped
  rather than replayed in a burst.
* :class:`CronTrigger` - the classic five-field cron syntax (minute, hour,
  day of month, month, day of week) with ``*``, lists, ranges and steps.
  Month and weekday names are not supported.

:class:`Scheduler` drives a trigger in the foreground. The clock and the sleep
function are injectable so the loop can be tested without waiting.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from flowrunner.errors import ScheduleError

_INTERVAL_PART = re.compile(r"(\d+(?:\.\d+)?)([smhd])")
_UNIT_SECONDS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def parse_interval(value: str | int | float) -> float:
    """Convert ``"90s"``, ``"5m"``, ``"1h30m"`` or a number of seconds to seconds."""
    if isinstance(value, bool):
        raise ScheduleError(f"invalid interval: {value!r}")
    if isinstance(value, (int, float)):
        seconds = float(value)
    else:
        text = str(value).strip().lower().replace(" ", "")
        try:
            seconds = float(text)
        except ValueError:
            seconds, position = 0.0, 0
            for match in _INTERVAL_PART.finditer(text):
                if match.start() != position:
                    raise ScheduleError(f"invalid interval: {value!r}") from None
                seconds += float(match.group(1)) * _UNIT_SECONDS[match.group(2)]
                position = match.end()
            if position != len(text) or position == 0:
                raise ScheduleError(
                    f"invalid interval: {value!r} (expected e.g. 30s, 5m, 1h30m)"
                ) from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise ScheduleError(f"interval must be positive, got {value!r}")
    return seconds


_CRON_FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day", 1, 31), ("month", 1, 12), ("weekday", 0, 7))


def _parse_cron_field(text: str, name: str, low: int, high: int) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        base, _, step_text = part.partition("/")
        try:
            step = int(step_text) if step_text else 1
            if base == "*":
                start, end = low, high
            elif "-" in base:
                start_text, end_text = base.split("-", 1)
                start, end = int(start_text), int(end_text)
            else:
                start = int(base)
                end = high if step_text else start
        except ValueError:
            raise ScheduleError(f"invalid cron {name} field: {text!r}") from None
        if step < 1 or start > end or start < low or end > high:
            raise ScheduleError(f"cron {name} field out of range ({low}-{high}): {text!r}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class CronExpr:
    """A parsed five-field cron expression."""

    source: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    day_restricted: bool
    weekday_restricted: bool

    @classmethod
    def parse(cls, expression: str) -> "CronExpr":
        """Parse ``"*/15 9-17 * * 1-5"`` style expressions."""
        fields = str(expression).split()
        if len(fields) != 5:
            raise ScheduleError(
                f"cron expression needs 5 fields (minute hour day month weekday), got {expression!r}"
            )
        parsed = [
            _parse_cron_field(text, name, low, high)
            for text, (name, low, high) in zip(fields, _CRON_FIELDS)
        ]
        weekdays = frozenset(0 if day == 7 else day for day in parsed[4])  # 0 and 7 are Sunday
        return cls(
            source=" ".join(fields),
            minutes=parsed[0],
            hours=parsed[1],
            days=parsed[2],
            months=parsed[3],
            weekdays=weekdays,
            day_restricted=not fields[2].startswith("*"),
            weekday_restricted=not fields[4].startswith("*"),
        )

    def _day_matches(self, moment: datetime) -> bool:
        day_ok = moment.day in self.days
        weekday_ok = (moment.weekday() + 1) % 7 in self.weekdays  # cron: Sunday = 0
        if self.day_restricted and self.weekday_restricted:
            return day_ok or weekday_ok  # standard cron: either field may match
        return day_ok and weekday_ok

    def matches(self, moment: datetime) -> bool:
        """Return True when ``moment`` (to the minute) satisfies the expression."""
        return (
            moment.minute in self.minutes
            and moment.hour in self.hours
            and moment.month in self.months
            and self._day_matches(moment)
        )

    def next_after(self, moment: datetime) -> datetime:
        """Return the first matching minute strictly after ``moment``."""
        candidate = moment.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = candidate + timedelta(days=366 * 5)
        while candidate < limit:
            if candidate.month not in self.months:
                year, month = (candidate.year + 1, 1) if candidate.month == 12 else (candidate.year, candidate.month + 1)
                candidate = candidate.replace(year=year, month=month, day=1, hour=0, minute=0)
            elif not self._day_matches(candidate):
                candidate = candidate.replace(hour=0, minute=0) + timedelta(days=1)
            elif candidate.hour not in self.hours:
                candidate = candidate.replace(minute=0) + timedelta(hours=1)
            elif candidate.minute not in self.minutes:
                candidate += timedelta(minutes=1)
            else:
                return candidate
        raise ScheduleError(f"cron expression {self.source!r} never matches")


class Trigger(Protocol):
    """Decides when the next run should start."""

    def first(self, now: datetime) -> datetime:
        """Return the time of the first run."""
        ...

    def following(self, previous: datetime, now: datetime) -> datetime:
        """Return the run time after ``previous``, given the current time."""
        ...

    def describe(self) -> str:
        """Return a short human-readable description."""
        ...


@dataclass(frozen=True)
class IntervalTrigger:
    """Run immediately, then every ``seconds`` seconds."""

    seconds: float

    def first(self, now: datetime) -> datetime:
        return now

    def following(self, previous: datetime, now: datetime) -> datetime:
        return max(previous + timedelta(seconds=self.seconds), now)

    def describe(self) -> str:
        return f"every {self.seconds:g}s"


@dataclass(frozen=True)
class CronTrigger:
    """Run at every minute matching a cron expression (local time)."""

    expression: CronExpr

    def first(self, now: datetime) -> datetime:
        return self.expression.next_after(now)

    def following(self, previous: datetime, now: datetime) -> datetime:
        return self.expression.next_after(max(previous, now))

    def describe(self) -> str:
        return f"cron '{self.expression.source}'"


def make_trigger(*, every: str | int | float | None = None, cron: str | None = None) -> Trigger:
    """Build a trigger from exactly one of ``every`` and ``cron``."""
    if (every is None) == (cron is None):
        raise ScheduleError("a schedule needs exactly one of 'every' and 'cron'")
    if every is not None:
        return IntervalTrigger(parse_interval(every))
    return CronTrigger(CronExpr.parse(str(cron)))


class Scheduler:
    """Run ``job`` in the foreground whenever ``trigger`` fires.

    Runs never overlap: the next start time is computed after the job returns.
    An exception raised by the job propagates and stops the loop; callers that
    want to keep going should catch errors inside the job.
    """

    def __init__(
        self,
        trigger: Trigger,
        job: Callable[[], object],
        *,
        max_runs: int | None = None,
        clock: Callable[[], datetime] = datetime.now,
        sleep: Callable[[float], None] = time.sleep,
        on_wait: Callable[[datetime], None] | None = None,
    ) -> None:
        self.trigger = trigger
        self.job = job
        self.max_runs = max_runs
        self._clock = clock
        self._sleep = sleep
        self._on_wait = on_wait

    def run(self) -> int:
        """Loop until ``max_runs`` is reached (forever when it is ``None``)."""
        runs = 0
        next_time = self.trigger.first(self._clock())
        while self.max_runs is None or runs < self.max_runs:
            delay = (next_time - self._clock()).total_seconds()
            if delay > 0:
                if self._on_wait is not None:
                    self._on_wait(next_time)
                self._sleep(delay)
            self.job()
            runs += 1
            next_time = self.trigger.following(next_time, self._clock())
        return runs
