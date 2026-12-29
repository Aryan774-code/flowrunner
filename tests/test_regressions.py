"""Bugs found by the round 3 review and by the property tests, each with its failing input."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from conftest import Project
from flowrunner.cli import main
from flowrunner.errors import ScheduleError, WorkflowError
from flowrunner.loader import parse_workflow
from flowrunner import logs
from flowrunner.logs import EventLog, read_events, task_log_path
from flowrunner.schedule import CronExpr, parse_interval

# Found by hypothesis (test_interval_from_a_number_is_that_number_or_an_error):
# an integer too large for a float ended in OverflowError.
HUGE = 10**400


def test_an_interval_too_large_for_a_float_is_a_schedule_error() -> None:
    with pytest.raises(ScheduleError, match="too long"):
        parse_interval(HUGE)


def test_a_huge_interval_in_a_workflow_file_is_a_validation_problem() -> None:
    with pytest.raises(WorkflowError, match="schedule: interval is too long"):
        parse_workflow({"schedule": {"every": HUGE}, "tasks": {"a": {"shell": "true"}}})


# Found by hypothesis (test_interval_parsing_only_raises_schedule_errors), failing input '٣D':
# digits outside ASCII were accepted next to a unit, though not as a plain number.
@pytest.mark.parametrize("text", ["٣D", "٣s", "1h٣m", "１０s"])
def test_an_interval_with_non_ascii_digits_is_refused(text: str) -> None:
    with pytest.raises(ScheduleError, match="invalid interval"):
        parse_interval(text)


# Found in review: Python refuses to convert more than 4300 digits and raised ValueError.
@pytest.mark.parametrize("expression", ["9" * 5000 + " * * * *", "*/" + "9" * 5000 + " * * * *",
                                        "1-" + "9" * 5000 + " * * * *"])
def test_a_cron_number_with_thousands_of_digits_is_a_schedule_error(expression: str) -> None:
    with pytest.raises(ScheduleError, match="cron minute field"):
        CronExpr.parse(expression)
    with pytest.raises(WorkflowError, match="schedule: "):
        parse_workflow({"schedule": {"cron": expression}, "tasks": {"a": {"shell": "true"}}})


# Found in review: the search ran past the last date Python can represent (OverflowError).
@pytest.mark.parametrize("expression", ["* * * * *", "0 0 29 2 *", "0 0 1 1 *"])
def test_cron_at_the_end_of_time_is_a_schedule_error(expression: str) -> None:
    with pytest.raises(ScheduleError, match="never matches"):
        CronExpr.parse(expression).next_after(datetime(9999, 12, 31, 23, 59))


# Found in review: `validate` printed "schedule: cron None" when the unused key came first.
def test_an_empty_schedule_key_is_dropped(project: Project, capsys: pytest.CaptureFixture[str]) -> None:
    path = project.write("""
        schedule: {cron: null, every: 5m}
        tasks: {a: {shell: "true"}}
    """)
    assert main(["validate", str(path)]) == 0
    out = capsys.readouterr().out
    assert "schedule: every 5m" in out and "None" not in out


# Found in review: an empty --every or --cron was ignored and the file's own schedule used.
@pytest.mark.parametrize("option", ["--every", "--cron"])
def test_an_empty_schedule_option_is_an_error(project: Project, capsys: pytest.CaptureFixture[str],
                                              option: str) -> None:
    path = project.write("""
        schedule: {every: 5m}
        tasks: {a: {shell: "true"}}
    """)
    code = main(["schedule", str(path), option, "", "--max-runs", "1", "--state-dir", str(project.state_dir)])
    assert code == 2
    assert "error:" in capsys.readouterr().err
    assert project.store.list_runs() == []


# Found while building the crash harness: a runner killed in the middle of writing an
# event leaves half a line, and the next event was glued to it.
def test_events_after_a_torn_line_start_on_a_line_of_their_own(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_bytes(b'{"event": "run_started", "message": "ok"}\n{"ts": "2026-01-01T00:00:00", "eve')
    with EventLog(path, "run-1") as log:
        log.emit("run_resumed", "resuming")
    events = read_events(path)
    assert [event["event"] for event in events] == ["run_started", "run_resumed"]
    assert path.read_bytes().count(b"\n") == 3


def test_reading_events_skips_a_torn_last_line(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_bytes(b'{"event": "run_started"}\n{"event": "task_st')
    assert read_events(path) == [{"event": "run_started"}]


# Found in review (Windows): `nul.log` and `con.payload.json` are the devices NUL and CON
# there, so the output of a task with such an id was lost and a Python step could not return.
@pytest.mark.parametrize("task_id", ["nul", "CON", "aux", "Prn", "com1", "LPT9"])
def test_task_ids_that_are_windows_device_names_get_another_file_name(tmp_path: Path, task_id: str) -> None:
    assert logs.task_file_stem(task_id) == "~" + task_id
    assert task_log_path(tmp_path, task_id) == tmp_path / f"~{task_id}.log"


@pytest.mark.parametrize("task_id", ["null", "console", "com10", "com0x", "build", "_nul"])
def test_other_task_ids_keep_their_file_name(tmp_path: Path, task_id: str) -> None:
    assert logs.task_file_stem(task_id) == task_id
    assert task_log_path(tmp_path, task_id) == tmp_path / f"{task_id}.log"


def test_a_task_called_nul_runs_and_its_log_can_be_read(project: Project, capsys: pytest.CaptureFixture[str]) -> None:
    summary = project.run("""
        tasks:
          nul: {python: "steps:add", args: {a: 1, b: 2}}
    """)
    assert summary.ok
    assert project.tasks(summary.run_id)["nul"].output == 3
    run_dir = project.state_dir / "runs" / summary.run_id
    assert (run_dir / "~nul.log").exists() and not (run_dir / "nul.log").exists()
    assert not list(run_dir.glob("*.json"))  # payload and result files are removed again
    assert main(["logs", summary.run_id, "nul", "--state-dir", str(project.state_dir)]) == 0
    assert "--- attempt 1 ---" in capsys.readouterr().out
