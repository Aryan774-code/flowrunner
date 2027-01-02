"""Task logs: how attempts are stored and what ``flowrunner logs`` prints."""

from __future__ import annotations

import io
import os
import re
import shutil
import sys
from pathlib import Path

import pytest

from conftest import Project
from flowrunner.cli import main
from flowrunner.logs import attempt_sections, read_log
from flowrunner.models import Status
from test_capture import LEAVES_A_PROCESS

WORKFLOW = """
tasks:
  flaky: {python: "steps:flaky", args: {succeed_on: 2}, retries: 1, retry_delay: 0}
  gate: {python: "steps:require_file", args: {path: approved.flag}, needs: flaky, retries: 1, retry_delay: 0}
  last: {python: "steps:add", args: {a: 1, b: 1}, needs: gate}
"""


def logs(project: Project, *argv: str) -> int:
    return main(["logs", *argv, "--state-dir", str(project.state_dir)])


def headers(text: str) -> list[str]:
    return re.findall(r"^--- .* ---$|^==> .* <==$", text, flags=re.MULTILINE)


def test_logs_of_a_whole_run(project: Project, capsys: pytest.CaptureFixture[str]) -> None:
    run_id = project.run(WORKFLOW).run_id
    assert logs(project, run_id) == 0
    out = capsys.readouterr().out
    assert headers(out) == [
        "==> flaky <==", "--- attempt 1 ---", "--- attempt 2 ---",
        "==> gate <==", "--- attempt 1 ---", "--- attempt 2 ---",
        "==> last <==",
    ]
    assert "RuntimeError: attempt 1 failed" in out
    assert out.endswith("==> last <==\n(no log, status: upstream_failed)\n")


def test_logs_of_one_task_and_attempt_after_a_resume(project: Project, capsys: pytest.CaptureFixture[str]) -> None:
    run_id = project.run(WORKFLOW).run_id
    (project.root / "approved.flag").write_text("ok", encoding="utf-8")
    assert project.engine().resume(run_id).ok

    assert logs(project, run_id[:-1], "gate") == 0  # an id prefix is enough
    out = capsys.readouterr().out
    assert headers(out) == ["--- attempt 1 ---", "--- attempt 2 ---", "--- attempt 1 (resume 1) ---"]

    # Attempts are counted like in `status`: from the last time the task ran.
    assert logs(project, run_id, "gate", "--attempt", "1") == 0
    assert capsys.readouterr().out == "--- attempt 1 (resume 1) ---\n"
    assert logs(project, run_id, "gate", "--attempt", "2") == 2
    assert "task 'gate' has 1 attempt(s), there is no attempt 2" in capsys.readouterr().err

    # 'flaky' was kept by the resume, so its attempts are those of the first execution.
    assert logs(project, run_id, "flaky", "--attempt", "1") == 0
    out = capsys.readouterr().out
    assert headers(out) == ["--- attempt 1 ---"]
    assert "RuntimeError: attempt 1 failed" in out


def test_logs_errors(project: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_id = project.run(WORKFLOW).run_id
    for argv, message in (
        (("1999",), "no run found with id '1999'"),
        ((run_id, "nope"), f"run {run_id} has no task 'nope' (tasks: flaky, gate, last)"),
        ((run_id, "../../../steps"), "has no task '../../../steps'"),
        ((run_id, "last", "--attempt", "1"), "task 'last' has no log (status: upstream_failed)"),
        ((run_id, "--attempt", "1"), "--attempt needs a TASK"),
    ):
        assert logs(project, *argv) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert message in captured.err

    assert main(["logs", "x", "--state-dir", str(tmp_path / "none")]) == 2
    assert "no run state found" in capsys.readouterr().err
    assert not (tmp_path / "none").exists()


def test_attempt_header_starts_on_its_own_line(project: Project) -> None:
    # The step's output does not end with a newline.
    (project.root / "partial.py").write_text("import sys\nsys.stdout.write('partial')\nsys.exit(1)\n", encoding="utf-8")
    command = f'"{sys.executable}" partial.py'
    summary = project.run(f"tasks: {{a: {{shell: '{command}', retries: 1, retry_delay: 0}}}}")
    assert project.task_log(summary.run_id, "a") == "--- attempt 1 ---\npartial\n--- attempt 2 ---\npartial"


@pytest.mark.skipif(os.name != "nt", reason="elsewhere such a process is stopped with its attempt")
@pytest.mark.parametrize("again", ["attempt", "resume"])
def test_a_process_left_by_an_earlier_attempt_does_not_write_into_a_later_section(
    project: Project, capsys: pytest.CaptureFixture[str], again: str
) -> None:
    (project.root / "step.py").write_text(LEAVES_A_PROCESS, encoding="utf-8")
    summary = project.run(f"""
        tasks:
          step: {{shell: ["${{{{ params.py }}}}", step.py], retries: {1 if again == "attempt" else 0}, retry_delay: 0}}
        """, {"py": sys.executable})
    header = "--- attempt 2 ---"
    if again == "resume":
        summary = project.engine().resume(summary.run_id)
        header = "--- attempt 1 (resume 1) ---"
    assert summary.ok, project.tasks(summary.run_id)["step"].error
    assert project.task_log(summary.run_id, "step").splitlines() == ["--- attempt 1 ---", "first", header, "result"]
    assert logs(project, summary.run_id, "step", "--attempt", "2" if again == "attempt" else "1") == 0
    assert capsys.readouterr().out == f"{header}\nresult\n"
    names = {path.name for path in (project.state_dir / "runs" / summary.run_id).iterdir()}
    assert names == {"events.jsonl", "run.lock", "step.log"}


def test_a_log_that_somebody_reads_gets_the_next_attempt(project: Project) -> None:
    """On Windows a log that is open cannot always be replaced; the attempt is then added to it as it is."""
    (project.root / "step.py").write_text(
        "import os, sys\nprint('attempt', os.environ['FLOWRUNNER_ATTEMPT'])\nsys.exit(1)\n", encoding="utf-8")
    summary = project.run('tasks: {step: {shell: ["${{ params.py }}", step.py]}}', {"py": sys.executable})
    path = project.state_dir / "runs" / summary.run_id / "step.log"
    with path.open("rb"):
        assert not project.engine().resume(summary.run_id).ok
    assert project.task_log(summary.run_id, "step").splitlines() == [
        "--- attempt 1 ---", "attempt 1", "--- attempt 1 (resume 1) ---", "attempt 1"]
    names = {found.name for found in path.parent.iterdir()}
    assert names == {"events.jsonl", "run.lock", "step.log"}


def test_programs_of_a_posix_shell_can_write_to_the_log(project: Project) -> None:
    """The programs of Git Bash write nothing to a handle that can only append."""
    shell = shutil.which("sh")
    if shell is None:
        pytest.skip("no sh here")
    summary = project.run('tasks: {a: {shell: ["${{ params.sh }}", "-c", "echo one; echo two | cat >&2"]}}', {"sh": shell})
    assert project.task_log(summary.run_id, "a").splitlines() == ["--- attempt 1 ---", "one", "two"]


def test_reading_logs_with_foreign_bytes_and_line_endings(tmp_path: Path) -> None:
    path = tmp_path / "a.log"
    path.write_bytes(b"--- attempt 1 ---\r\ncaf\xe9\r\n--- attempt 1 --- not a header\n--- attempt 2 ---\nend")
    first, second = attempt_sections(path)
    assert (first.attempt, second.attempt, first.end) == (1, 2, second.start)
    assert list(read_log(path, first)) == ["--- attempt 1 ---", "caf\ufffd", "--- attempt 1 --- not a header"]
    assert list(read_log(path, second)) == ["--- attempt 2 ---", "end"]
    assert list(read_log(path)) == [*read_log(path, first), *read_log(path, second)]


def test_console_that_cannot_encode_a_message_does_not_abort_the_run(project: Project) -> None:
    raw = io.BytesIO()
    console = io.TextIOWrapper(raw, encoding="ascii")
    summary = project.run(
        """
        tasks:
          a: {python: "steps:fail", args: {message: "caf\\u00e9"}}
          b: {python: "steps:add", args: {a: 1, b: 1}}
        """,
        console=console,
    )
    assert summary.tasks == {"a": Status.FAILED, "b": Status.SUCCESS}
    assert b"RuntimeError: caf?" in raw.getvalue()
    assert project.tasks(summary.run_id)["a"].error == "exit code 1: RuntimeError: caf\u00e9"


def test_python_steps_can_print_any_character(project: Project) -> None:
    (project.root / "speak.py").write_text("def hello():\n    print('caf\\u00e9 \\u2192')\n", encoding="utf-8")
    # What a redirected stream looks like on Windows, only stricter.
    summary = project.run("env: {PYTHONIOENCODING: ascii}\ntasks: {a: {python: 'speak:hello'}}")
    assert summary.ok
    assert "caf\u00e9 \u2192" in project.task_log(summary.run_id, "a")


def test_error_detail_comes_from_the_end_of_a_large_log(project: Project) -> None:
    (project.root / "chatty.py").write_text(
        "def run():\n    print('x' * 200_000)\n    raise RuntimeError('the reason')\n", encoding="utf-8"
    )
    summary = project.run("tasks: {a: {python: 'chatty:run'}}")
    assert project.tasks(summary.run_id)["a"].error == "exit code 1: RuntimeError: the reason"
