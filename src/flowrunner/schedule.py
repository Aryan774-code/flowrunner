"""A small interval / cron-like scheduler.

Two trigger types are supported:

* :class:`IntervalTrigger` - "every 30s", "every 1h30m". Runs immediately,
  then at a fixed rate. Ticks missed because a run took too long are dropped
  rather than replayed in a burst.
* :class:`CronTrigger` - the classic five-field cron syntax (minute, hour,
  day of month, month, day of week) with ``*``, lists, ranges, steps, month
  and weekday names (``JAN``, ``MON-FRI``) and the shortcuts ``@hourly``,
  ``@daily``, ``@weekly``, ``@monthly`` and ``@yearly``.

:class:`Scheduler` drives a trigger in the foreground. The clock and the sleep
function are injectable so the loop can be tested without waiting.

Times are naive local times, whose ``fold`` tells the two passes through the
hour that is repeated when daylight saving time ends apart. Differences are
always taken between instants, never between wall-clock readings.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

from flowrunner.errors import ScheduleError

# ASCII: "\d" alone also takes digits of other scripts, which float() would convert.
_INTERVAL_PART = re.compile(r"(\d+(?:\.\d+)?)([smhd])", re.ASCII)
# float() alone would also take "1_0", "1e5", "inf" and "nan".
_PLAIN_NUMBER = re.compile(r"\d+(?:\.\d*)?|\.\d+", re.ASCII)
_UNIT_SECONDS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_MAX_INTERVAL = 36500 * 86400.0
#: Look at the clock at least this often while waiting: it may be adjusted, or the machine suspended.
_MAX_SLEEP = 60.0


def _instant(moment: datetime) -> datetime:
    """Convert a naive local (or an aware) time to UTC."""
    # Not astimezone(): older Pythons shift a time that daylight saving skips the wrong way.
    return datetime.fromtimestamp(moment.timestamp(), timezone.utc)


def parse_interval(value: str | int | float) -> float:
    """Convert ``"90s"``, ``"5m"``, ``"1h30m"`` or a number of seconds to seconds."""
    if isinstance(value, bool):
        raise ScheduleError(f"invalid interval: {value!r}")
    if isinstance(value, (int, float)):
        try:
            seconds = float(value)
        except OverflowError:  # an integer beyond the largest float
            raise ScheduleError(f"interval is too long: {str(value)[:20]}...") from None
    else:
        text = str(value).strip().lower().replace(" ", "")
        if _PLAIN_NUMBER.fullmatch(text):
            seconds = float(text)
        else:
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
    if seconds > _MAX_INTERVAL:
        raise ScheduleError(f"interval is too long: {value!r}")
    return seconds


_CRON_FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day", 1, 31), ("month", 1, 12), ("weekday", 0, 7))
_CRON_VALUE = r"[0-9]+|[A-Za-z]{3}"
#: No field needs more digits than this; longer numbers are refused before int() sees them.
_CRON_MAX_DIGITS = 4
_CRON_PART = re.compile(rf"(?:\*|({_CRON_VALUE})(?:-({_CRON_VALUE}))?)(?:/([0-9]+))?")
_CRON_NAMES = {
    "month": {name: number for number, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)},
    "weekday": {name: number for number, name in enumerate(("sun", "mon", "tue", "wed", "thu", "fri", "sat"))},
}
_CRON_SHORTCUTS = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}
# 29 February on a given weekday can be 40 years away (across 2100, not a leap year).
_CRON_HORIZON = timedelta(days=366 * 41)


def _parse_cron_field(text: str, name: str, low: int, high: int) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        match = _CRON_PART.fullmatch(part)
        if match is None:
            raise ScheduleError(f"invalid cron {name} field: {text!r}")
        start_text, end_text, step_text = match.groups()
        if any(token and token.isdigit() and len(token) > _CRON_MAX_DIGITS for token in match.groups()):
            raise ScheduleError(f"cron {name} field out of range ({low}-{high}): {text[:20]!r}...")
        step = int(step_text) if step_text else 1
        if start_text is None:  # "*"
            start, end = low, high
        else:
            start = _cron_value(start_text, name, text)
            end = _cron_value(end_text, name, text) if end_text else high if step_text else start
        # A step above the largest value ("*/61" minutes) is a typo, not "once an hour".
        if step < 1 or step > high or start > end or start < low or end > high:
            raise ScheduleError(f"cron {name} field out of range ({low}-{high}): {text!r}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


def _cron_value(token: str, name: str, text: str) -> int:
    """Turn one number or name (``7``, ``JUL``, ``sun``) into its number."""
    if token.isdigit():
        if not token.isascii():
            raise ScheduleError(f"invalid cron {name} field: {text!r}")
        return int(token)
    try:
        return _CRON_NAMES[name][token.lower()]
    except KeyError:
        raise ScheduleError(f"invalid cron {name} field: {text!r}") from None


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
        """Parse ``"*/15 9-17 * * 1-5"``, ``"0 9 * * MON-FRI"`` or ``"@hourly"``."""
        text = str(expression).strip()
        if text.startswith("@"):
            try:
                text = _CRON_SHORTCUTS[text.lower()]
            except KeyError:
                known = ", ".join(sorted(_CRON_SHORTCUTS))
                raise ScheduleError(f"unknown cron shortcut {expression!r} (available: {known})") from None
        fields = text.split()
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
            source=str(expression).strip() if str(expression).strip().startswith("@") else " ".join(fields),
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
        try:
            return self._search(moment)
        except OverflowError:  # past the last date Python can represent
            raise ScheduleError(f"cron expression {self.source!r} never matches") from None

    def _search(self, moment: datetime) -> datetime:
        candidate = moment.replace(second=0, microsecond=0) + timedelta(minutes=1)
        try:
            limit = candidate + _CRON_HORIZON
        except OverflowError:
            limit = datetime.max.replace(tzinfo=candidate.tzinfo)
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
        due = _instant(previous) + timedelta(seconds=self.seconds)
        if due <= _instant(now):
            return now
        return datetime.fromtimestamp(due.timestamp(), previous.tzinfo)  # sets `fold` where it matters

    def describe(self) -> str:
        return f"every {self.seconds:g}s"


@dataclass(frozen=True)
class CronTrigger:
    """Run at every minute matching a cron expression (local time).

    When clocks go forward, a time that does not exist that day runs shifted by
    the change (02:30 becomes 03:30). When they go back, an expression that
    names hours runs once, and one that covers every hour keeps its rhythm
    through the repeated hour.
    """

    expression: CronExpr

    def first(self, now: datetime) -> datetime:
        return self._next(now, now)

    def following(self, previous: datetime, now: datetime) -> datetime:
        if self._every_hour:
            return self._next(max(previous, now, key=_instant), now)
        return self._next(max(previous, now), now)  # by wall clock: not again in the repeated hour

    @property
    def _every_hour(self) -> bool:
        return len(self.expression.hours) == 24

    def _next(self, base: datetime, now: datetime) -> datetime:
        candidate = self.expression.next_after(base)
        if _instant(candidate) <= _instant(now):
            candidate = candidate.replace(fold=1)  # we are in the second pass already
        elif self._every_hour and _instant(candidate) - _instant(base) > candidate - base:
            # Clocks go back in between, so walk through real minutes to see the repeated ones.
            moment = _instant(base.replace(second=0, microsecond=0)) + timedelta(minutes=1)
            while moment < _instant(candidate):
                local = datetime.fromtimestamp(moment.timestamp(), base.tzinfo)
                if self.expression.matches(local):
                    return local
                moment += timedelta(minutes=1)
        return candidate

    def describe(self) -> str:
        return f"cron '{self.expression.source}'"


def make_trigger(*, every: str | int | float | None = None, cron: str | None = None) -> Trigger:
    """Build a trigger from exactly one of ``every`` and ``cron``."""
    if (every is None) == (cron is None):
        raise ScheduleError("a schedule needs exactly one of 'every' and 'cron'")
    if every is not None:
        return IntervalTrigger(parse_interval(every))
    expression = CronExpr.parse(str(cron))
    expression.next_after(datetime(2000, 1, 1))  # reject e.g. 31 February now, not when the scheduler starts
    return CronTrigger(expression)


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
        if max_runs is not None and max_runs < 1:
            raise ScheduleError(f"max_runs must be at least 1, got {max_runs}")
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
            delay = self._seconds_until(next_time)
            if delay > 0 and self._on_wait is not None:
                self._on_wait(next_time)
            while delay > 0:
                self._sleep(min(delay, _MAX_SLEEP))
                delay = self._seconds_until(next_time)
            self.job()
            runs += 1
            next_time = self.trigger.following(next_time, self._clock())
        return runs

    def _seconds_until(self, moment: datetime) -> float:
        return (_instant(moment) - _instant(self._clock())).total_seconds()
