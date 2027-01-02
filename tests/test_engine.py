"""End-to-end tests of the engine. Every task here is a real child process."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest
import yaml

from conftest import Project
from flowrunner.errors import FlowrunnerError, RunNotFoundError
from flowrunner.models import Status

def test_outputs_params_and_env_reach_the_steps(project: Project) -> None:
    summary = project.run(
        """
        name: plumbing
        env: {STAGE: workflow-level, SHARED: from-workflow}
        params: {region: north, rows: 5}
        tasks:
          total: {python: "steps:add", args: {a: 1, b: 2}}
          report: {python: "steps:describe", needs: total}
          stage: {python: "steps:read_env", args: {name: STAGE}, env: {STAGE: task-level}}
          shared: {python: "steps:read_env", args: {name: SHARED}}
          param: {python: "steps:read_env", args: {name: FLOWRUNNER_PARAM_REGION}}
        """,
        params={"rows": 9},
    )
    assert summary.ok
    assert summary.counts == {Status.SUCCESS: 5}

    tasks = project.tasks(summary.run_id)
    assert tasks["total"].output == 3
    assert tasks["report"].output == {
        "params": {"region": "north", "rows": 9},  # --param overrides the workflow default
        "outputs": {"total": 3},
        "attempt": 1,
        "statuses": {"total": Status.SUCCESS},
    }
    assert tasks["stage"].output == "task-level"  # task env beats workflow env
    assert tasks["shared"].output == "from-workflow"
    assert tasks["param"].output == "north"
    assert all(task.attempts == 1 and task.exit_code == 0 for task in tasks.values())
    assert project.store.get_run(summary.run_id).status == Status.SUCCESS


def test_independent_tasks_run_in_parallel(project: Project) -> None:
    # Each task only succeeds if it observes the other one running.
    summary = project.run(
        """
        max_parallel: 2
        tasks:
          left: {python: "steps:rendezvous", args: {me: left, other: right}}
          right: {python: "steps:rendezvous", args: {me: right, other: left}}
        """
    )
    assert summary.ok


def test_max_parallel_one_runs_tasks_one_at_a_time(project: Project) -> None:
    summary = project.run(
        """
        tasks:
          left: {python: "steps:rendezvous", args: {me: left, other: right, timeout: 1.0}}
          right: {python: "steps:rendezvous", args: {me: right, other: left, timeout: 1.0}}
        """,
        max_parallel=1,
    )
    # 'left' runs alone, so it never sees 'right' and gives up.
    assert summary.tasks == {"left": Status.FAILED, "right": Status.SUCCESS}


def test_retries_with_exponential_backoff(project: Project) -> None:
    summary = project.run(
        """
        tasks:
          flaky:
            python: steps:flaky
            args: {succeed_on: 3}
            retries: 3
            retry_delay: 0.01
            retry_backoff: 2
        """
    )
    assert summary.ok
    task = project.tasks(summary.run_id)["flaky"]
    assert task.attempts == 3
    assert task.output == 3

    events = project.events(summary.run_id)
    retries = [event for event in events if event["event"] == "task_retry"]
    assert [event["delay"] for event in retries] == [0.01, 0.02]
    assert "attempt 1 failed" in retries[0]["error"]
    assert [event["event"] for event in events][0] == "run_started"
    assert events[-1]["event"] == "run_finished" and events[-1]["status"] == Status.SUCCESS
    assert all(event["run_id"] == summary.run_id and "ts" in event for event in events)

    log = project.task_log(summary.run_id, "flaky")
    assert log.count("--- attempt") == 3
    assert "RuntimeError: attempt 2 failed" in log


def test_failures_block_downstream_but_not_independent_branches(project: Project) -> None:
    summary = project.run(
        """
        tasks:
          broken: {python: "steps:fail", args: {message: no luck}, retries: 1, retry_delay: 0}
          child: {python: "steps:add", args: {a: 1, b: 1}, needs: broken}
          grandchild: {python: "steps:add", args: {a: 1, b: 1}, needs: child}
          unrelated: {python: "steps:add", args: {a: 2, b: 2}}
          bad_output: {python: "steps:not_serialisable"}
          missing: {python: "no_such_module:func"}
        """
    )
    assert not summary.ok
    assert summary.tasks == {
        "broken": Status.FAILED,
        "child": Status.UPSTREAM_FAILED,
        "grandchild": Status.UPSTREAM_FAILED,
        "unrelated": Status.SUCCESS,
        "bad_output": Status.FAILED,
        "missing": Status.FAILED,
    }
    tasks = project.tasks(summary.run_id)
    assert tasks["broken"].attempts == 2
    assert tasks["broken"].exit_code == 1
    assert tasks["broken"].error == "exit code 1: RuntimeError: no luck"
    assert tasks["child"].error == "upstream failed: broken"
    assert tasks["child"].attempts == 0
    assert tasks["bad_output"].exit_code == 3
    assert "not JSON-serialisable" in tasks["bad_output"].error
    assert "ModuleNotFoundError" in tasks["missing"].error
    assert project.store.get_run(summary.run_id).status == Status.FAILED


def test_timeout_kills_the_task(project: Project) -> None:
    summary = project.run(
        """
        tasks:
          hang: {python: "steps:sleep", args: {seconds: 120}, timeout: 1}
        """
    )
    task = project.tasks(summary.run_id)["hang"]
    assert task.status == Status.FAILED
    assert task.error == "timed out after 1s"
    assert task.duration is not None and task.duration < 60


def test_when_conditions_skip_tasks_without_blocking_downstream(project: Project) -> None:
    summary = project.run(
        """
        params: {publish: false}
        tasks:
          total: {python: "steps:add", args: {a: 1, b: 2}}
          publish: {python: "steps:fail", needs: total, when: params.publish}
          big_only: {python: "steps:fail", needs: total, when: tasks.total.output > 100}
          after: {python: "steps:add", args: {a: 5, b: 5}, needs: [publish, big_only], when: tasks.publish.status == 'skipped'}
          broken_condition: {python: "steps:fail", needs: total, when: tasks.total.output > 'text'}
        """
    )
    assert summary.tasks == {
        "total": Status.SUCCESS,
        "publish": Status.SKIPPED,
        "big_only": Status.SKIPPED,
        "after": Status.SUCCESS,
        "broken_condition": Status.FAILED,
    }
    assert "could not evaluate condition" in project.tasks(summary.run_id)["broken_condition"].error


def test_shell_steps_as_command_line_and_argv(project: Project) -> None:
    workflow = {
        "env": {"GREETING": "hello from env"},
        "tasks": {
            # A string is handed to the platform shell ...
            "line": {"shell": f'"{sys.executable}" -c "import os; print(os.environ[\'GREETING\'])"'},
            # ... a list is executed directly, without a shell.
            "argv": {
                "shell": [
                    sys.executable,
                    "-c",
                    "import os; print(os.environ['FLOWRUNNER_TASK'], os.environ['FLOWRUNNER_ATTEMPT'])",
                ]
            },
            "exits": {"shell": [sys.executable, "-c", "import sys; print('bad input'); sys.exit(3)"]},
            "not_found": {"shell": ["flowrunner-test-no-such-program"]},
        },
    }
    summary = project.run(yaml.safe_dump(workflow))
    assert summary.tasks == {
        "line": Status.SUCCESS,
        "argv": Status.SUCCESS,
        "exits": Status.FAILED,
        "not_found": Status.FAILED,
    }
    assert "hello from env" in project.task_log(summary.run_id, "line")
    assert "argv 1" in project.task_log(summary.run_id, "argv")
    tasks = project.tasks(summary.run_id)
    assert tasks["exits"].exit_code == 3
    assert tasks["exits"].error == "exit code 3: bad input"
    assert tasks["not_found"].error.startswith("could not start process")
    assert tasks["line"].output is None


def test_blank_lines_around_a_shell_command_do_not_matter(project: Project) -> None:
    summary = project.run(yaml.safe_dump({"tasks": {"a": {"shell": "\n  \necho it ran\n\n", "capture": "text"}}}))
    assert "it ran" in project.tasks(summary.run_id)["a"].output


def test_line_breaks_that_a_placeholder_brings_into_a_shell_command(project: Project) -> None:
    summary = project.run(
        """
        tasks:
          several: {shell: "echo ${{ params.text }}"}
          one: {shell: "echo ${{ params.ends_in_a_line_break }}"}
        """,
        {"text": "one\necho two > two.txt", "ends_in_a_line_break": "one\n"},
    )
    several = project.tasks(summary.run_id)["several"]
    assert summary.tasks["one"] == Status.SUCCESS
    if os.name == "nt":
        assert several.status == Status.FAILED
        assert several.error.startswith("could not start process: 'shell' has more than one line")
        assert "'&&'" in several.error and several.exit_code is None
        assert not (project.root / "two.txt").exists()
        assert "one" not in project.task_log(summary.run_id, "several").splitlines()
    else:
        assert several.status == Status.SUCCESS
        assert (project.root / "two.txt").exists()


def make_program(folder: Path, name: str) -> None:
    """Put a small program that succeeds into ``folder``; it is started without its ``.exe`` on Windows."""
    folder.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe", folder / f"{name}.exe")
    else:
        (folder / name).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (folder / name).chmod(0o755)


@pytest.mark.parametrize("task", [
    {"shell": ["tools/flowrunner-test-tool"]},
    {"shell": ["./flowrunner-test-tool"], "cwd": "tools"},
    {"shell": ["../tools/flowrunner-test-tool"], "cwd": "elsewhere"},
])
def test_a_relative_program_is_found_from_the_working_directory_of_the_task(project: Project, task: dict) -> None:
    # Not from the directory flowrunner was started in, which is another one here.
    make_program(project.root / "tools", "flowrunner-test-tool")
    (project.root / "elsewhere").mkdir()
    summary = project.run(yaml.safe_dump({"tasks": {"a": task}}))
    assert summary.ok, project.tasks(summary.run_id)["a"].error


@pytest.mark.parametrize("name", ["PATH", pytest.param("Path", marks=pytest.mark.skipif(
    os.name != "nt", reason="another variable where names are case-sensitive"))])
def test_a_program_is_looked_up_with_the_path_of_the_task(project: Project, name: str) -> None:
    make_program(project.root / "tools", "flowrunner-test-tool")
    path = os.pathsep.join([str(project.root / "missing"), str(project.root / "tools"), os.environ["PATH"]])
    summary = project.run(yaml.safe_dump({
        "tasks": {
            "without": {"shell": ["flowrunner-test-tool"]},
            "with": {"shell": ["flowrunner-test-tool"], "env": {name: path}},
        },
    }))
    assert summary.tasks == {"without": Status.FAILED, "with": Status.SUCCESS}


@pytest.mark.skipif(os.name != "nt", reason="elsewhere there are no folders that come before the PATH")
def test_the_path_comes_before_the_folders_of_windows(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    system = Path(os.environ["SystemRoot"]) / "System32"
    for folder in ("alias", "tools"):
        (project.root / folder).mkdir()
    (project.root / "alias" / "whoami.exe").touch()  # as the Microsoft Store does for `python`
    shutil.copy(system / "hostname.exe", project.root / "tools" / "whoami.exe")
    monkeypatch.setenv("PATH", os.pathsep.join([str(project.root / "alias"), str(project.root / "tools"),
                                                os.environ["PATH"]]))
    summary = project.run(yaml.safe_dump({"tasks": {"a": {"shell": ["whoami"], "capture": "text"}}}))
    output = project.tasks(summary.run_id)["a"].output
    assert summary.ok and "\\" not in output  # the name of the computer, and not "domain\\user"


@pytest.mark.skipif(os.name != "nt", reason="Windows also looks in its own directories")
def test_a_program_of_windows_is_found_when_the_path_of_the_task_lacks_it(project: Project) -> None:
    summary = project.run(yaml.safe_dump({
        "tasks": {"a": {"shell": ["whoami"], "env": {"PATH": str(project.root)}}},
    }))
    assert summary.ok, project.tasks(summary.run_id)["a"].error


# -- values passed to batch files ------------------------------------------------------

on_windows = pytest.mark.skipif(os.name != "nt", reason="only Windows starts batch files through cmd.exe")
VALUE = "${{ params.value }}"


def write_batch_file(path: Path) -> None:
    """A batch file that says it ran and uses its first argument twice, the second time without quotes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"@echo off\r\necho ran> \"%~dp0ran.txt\"\r\necho got %1\r\necho bare %~1\r\necho next %~2\r\n")


@on_windows
@pytest.mark.parametrize("value", [
    "hello&echo.x>PWNED.txt", "two words&echo.x>PWNED.txt", "a\nb", "a\rb", "a|b", "a<b", "a>b", "a^b", "%PATH%",
    'a"b', "x) else (echo.x",
])
def test_a_value_that_a_batch_file_would_run_is_refused(project: Project, value: str) -> None:
    write_batch_file(project.root / "tool.cmd")
    task = {"shell": ["./tool.cmd", "--title", f"v={VALUE}", "--prod"]}
    summary = project.run(yaml.safe_dump({"tasks": {"a": task}}), {"value": value})
    error = project.tasks(summary.run_id)["a"].error
    assert summary.tasks == {"a": Status.FAILED}
    assert error.startswith(f"could not start process: task 'a': the value of v={VALUE} in 'shell' has")
    assert "tool.cmd is a batch file" in error and "Start the real .exe or python" in error
    assert value not in error
    assert not (project.root / "ran.txt").exists() and not (project.root / "PWNED.txt").exists()


@on_windows
@pytest.mark.parametrize(("program", "env"), [
    ("tools/TOOL.BAT", {}), ("TOOL.Cmd", {"PATH": "tools"}), ("./tools/tool.cmd ", {}), ("${{ params.program }}", {}),
])
def test_a_batch_file_is_known_however_it_is_named(project: Project, program: str, env: dict) -> None:
    write_batch_file(project.root / "tools" / "tool.cmd")
    write_batch_file(project.root / "tools" / "tool.bat")
    summary = project.run(yaml.safe_dump({"tasks": {"a": {"shell": [program, VALUE], "env": env}}}),
                          {"value": "a&b", "program": "tools/tool.cmd"})
    assert "is a batch file" in str(project.tasks(summary.run_id)["a"].error)
    assert not (project.root / "tools" / "ran.txt").exists()


@on_windows
@pytest.mark.parametrize("value", ["plain", "two words", "https://example.com/a?b=1", "C:\\Users\\me\\file.txt",
                                   "50 (net", "\u00e9t\u00e9", "!x!", "--flag=1", "[1, 2]"])
def test_an_ordinary_value_reaches_a_batch_file(project: Project, value: str) -> None:
    write_batch_file(project.root / "Program Files (x86)" / "tool.cmd")
    summary = project.run(yaml.safe_dump({"tasks": {"a": {"shell": ["${{ params.program }}", VALUE, "--prod"]}}}),
                          {"value": value, "program": "./Program Files (x86)/tool.cmd"})
    assert summary.ok, project.tasks(summary.run_id)["a"].error
    assert (project.root / "Program Files (x86)" / "ran.txt").exists()


@on_windows
def test_what_the_author_wrote_for_a_batch_file_is_passed_on(project: Project) -> None:
    write_batch_file(project.root / "tool.cmd")
    summary = project.run(yaml.safe_dump({"tasks": {
        "a": {"shell": ["./tool.cmd", "red & blue (50%)", VALUE], "capture": "text"}}}), {"value": "green"})
    output = project.tasks(summary.run_id)["a"].output
    assert summary.ok and 'got "red & blue (50%)"' in output and "next green" in output


#: Folder names that mean something to cmd.exe. The first ones would run a command of their own.
ODD_FOLDERS = ["x&ver&y", "R&D", "R & D", "app(1)", "a,b", "a;b", "v=1", "a^b", "a%b", "50% off 20%", "!x!", "it's",
               "Prog (x86)", "\u00e9t\u00e9"]


@on_windows
@pytest.mark.parametrize("folder", [*ODD_FOLDERS, "plain"])
def test_a_batch_file_starts_whatever_its_folder_is_called(project: Project, folder: str) -> None:
    write_batch_file(project.root / folder / "tool.cmd")
    write_batch_file(project.root / folder.replace(";", "") / "tool.cmd")  # PATH has a ";" between its folders
    program = str(project.root / folder / "tool.cmd")
    summary = project.run(yaml.safe_dump({"tasks": {
        "cwd": {"shell": ["./tool.cmd", VALUE, "two"], "cwd": folder, "capture": "text"},
        "cwd_filled_in": {"shell": [".\\tool.cmd", "one", "two"], "cwd": "${{ params.folder }}", "capture": "text"},
        "relative": {"shell": [f"{folder}/tool.cmd", "one", "two"], "capture": "text"},
        "absolute": {"shell": [program, "one", "two"], "capture": "text"},
        "slashes": {"shell": [program.replace("\\", "/"), "one", "two"], "capture": "text"},
        "filled_in": {"shell": ["${{ params.program }}", "one", "two"], "capture": "text"},
        "found": {"shell": ["tool.cmd", "one", "two"], "env": {"PATH": folder.replace(";", "")}, "capture": "text"},
        "no_arguments": {"shell": ["./tool.cmd"], "cwd": folder},
    }}), {"value": "one", "folder": folder, "program": program})
    tasks = project.tasks(summary.run_id)
    no_arguments = tasks.pop("no_arguments")
    assert {name: (task.error, task.output) for name, task in tasks.items()} == {
        name: (None, "got one\nbare one\nnext two") for name in tasks}
    assert no_arguments.error is None
    assert (project.root / folder / "ran.txt").exists()


@on_windows
@pytest.mark.parametrize("folder", ["a%FR_SET%b", "%fr_set%", "a%CD%b", "%x%FR_SET%y"])
def test_a_batch_file_in_a_folder_that_cmd_would_rename_is_not_started(
    project: Project, folder: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FR_SET", "other")
    write_batch_file(project.root / folder / "tool.cmd")
    write_batch_file(project.root / folder.upper().replace("%FR_SET%", "other") / "tool.cmd")
    (project.root / folder / "step.py").write_text("print('fine')", encoding="utf-8")
    summary = project.run(yaml.safe_dump({"tasks": {
        "batch": {"shell": ["./tool.cmd"], "cwd": folder},
        "python": {"shell": [sys.executable, "step.py"], "cwd": folder},
    }}))
    assert summary.tasks == {"batch": Status.FAILED, "python": Status.SUCCESS}
    error = project.tasks(summary.run_id)["batch"].error
    assert error.startswith("could not start process: task 'batch': the path of the batch file in 'shell' has %")
    assert "Rename the folder" in error
    assert not list(project.root.rglob("ran.txt"))


@on_windows
def test_percent_signs_around_no_variable_are_part_of_the_name(project: Project) -> None:
    write_batch_file(project.root / "a%FR_NOT_SET%b" / "tool.cmd")
    assert project.run("tasks: {a: {shell: [./tool.cmd], cwd: 'a%FR_NOT_SET%b'}}").ok
    assert (project.root / "a%FR_NOT_SET%b" / "ran.txt").exists()


def test_any_other_program_gets_a_value_whole(project: Project) -> None:
    value = 'a&b|c<d>e^f%PATH%"g"(h)\nnext line'
    code = "import json, sys; print(json.dumps(sys.argv[1:]))"
    summary = project.run(yaml.safe_dump({"tasks": {
        "a": {"shell": [sys.executable, "-c", code, VALUE, "--prod"], "capture": "json"}}}), {"value": value})
    assert project.tasks(summary.run_id)["a"].output == [value, "--prod"]


# -- names of environment variables ------------------------------------------------------


@on_windows
def test_the_env_of_a_task_wins_whatever_the_case_of_its_name(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FR_REGION", "process")
    summary = project.run(
        """
        env: {Fr_Region: workflow, flowrunner_task: mine}
        tasks:
          task: {python: "steps:read_env", args: {name: FR_REGION}, env: {FR_REGION: task}}
          workflow: {python: "steps:read_env", args: {name: FR_REGION}}
          own: {python: "steps:read_env", args: {name: FLOWRUNNER_TASK}}
          exact: {python: "steps:add", args: {a: 1, b: 1}, when: "env.Fr_Region == 'workflow'"}
          upper: {python: "steps:add", args: {a: 1, b: 1}, when: "env.FR_REGION == 'workflow'"}
          unset: {python: "steps:add", args: {a: 1, b: 1}, when: "env.FR_REGION_2 or env[0]"}
        """
    )
    tasks = project.tasks(summary.run_id)
    assert [tasks[name].output for name in ("task", "workflow", "own")] == ["task", "workflow", "own"]
    assert [summary.tasks[name] for name in ("exact", "upper", "unset")] == ["success", "success", "skipped"]


@on_windows
@pytest.mark.parametrize(("condition", "expected"), [
    ("'FR_REGION' in env", "success"), ("'Fr_Region' in env", "success"), ("'fr_region' in env", "success"),
    ("'fr_region' not in env", "skipped"), ("'FR_REGION_2' in env", "skipped"), ("5 in env", "skipped"),
])
def test_in_env_finds_a_name_whatever_its_case(project: Project, condition: str, expected: str) -> None:
    summary = project.run(yaml.safe_dump({"env": {"Fr_Region": "eu"}, "tasks": {
        "a": {"python": "steps:add", "args": {"a": 1, "b": 1}, "when": condition}}}))
    assert summary.tasks == {"a": expected}


@pytest.mark.skipif(os.name == "nt", reason="one variable on Windows")
def test_names_that_differ_in_case_are_two_variables_elsewhere(project: Project) -> None:
    summary = project.run(
        """
        env: {Fr_Region: workflow}
        tasks:
          a: {python: "steps:read_env", args: {name: Fr_Region}, env: {FR_REGION: task}}
          b: {python: "steps:add", args: {a: 1, b: 1}, when: "env.fr_region"}
        """
    )
    assert project.tasks(summary.run_id)["a"].output == "workflow"
    assert summary.tasks["b"] == Status.SKIPPED


WITH_GATE = """
name: gated
tasks:
  first: {python: "steps:count_call", args: {path: first.calls}}
  gate: {python: "steps:require_file", args: {path: approved.flag}, needs: first}
  last: {python: "steps:describe", needs: gate}
  side: {python: "steps:count_call", args: {path: side.calls}}
"""


def test_resume_reruns_only_what_did_not_succeed(project: Project) -> None:
    failed = project.run(WITH_GATE)
    assert failed.tasks == {
        "first": Status.SUCCESS,
        "gate": Status.FAILED,
        "last": Status.UPSTREAM_FAILED,
        "side": Status.SUCCESS,
    }

    (project.root / "approved.flag").write_text("ok", encoding="utf-8")  # fix the cause
    resumed = project.engine().resume(failed.run_id)

    assert resumed.run_id == failed.run_id
    assert resumed.ok
    assert set(resumed.tasks.values()) == {Status.SUCCESS}
    # The tasks that had succeeded were not executed a second time ...
    assert (project.root / "first.calls").read_text().splitlines() == ["called"]
    assert (project.root / "side.calls").read_text().splitlines() == ["called"]
    # ... and their stored outputs were still handed to downstream steps.
    #     ('side' is not upstream of 'last', so it is deliberately absent.)
    assert project.tasks(failed.run_id)["last"].output["outputs"] == {"first": 1, "gate": "ok"}

    run = project.store.get_run(failed.run_id)
    assert run.status == Status.SUCCESS
    assert run.resumes == 1
    resumed_event = next(event for event in project.events(failed.run_id) if event["event"] == "run_resumed")
    assert resumed_event["rerun"] == ["gate", "last"]

    with pytest.raises(FlowrunnerError, match="already succeeded"):
        project.engine().resume(failed.run_id)


def test_resume_can_fail_again_and_accepts_id_prefix_and_new_params(project: Project) -> None:
    failed = project.run(
        """
        params: {fixed: false}
        tasks:
          always: {python: "steps:count_call", args: {path: always.calls}}
          maybe: {python: "steps:fail", needs: always, when: not params.fixed}
        """
    )
    assert failed.tasks == {"always": Status.SUCCESS, "maybe": Status.FAILED}

    again = project.engine().resume(failed.run_id)
    assert again.tasks == {"always": Status.SUCCESS, "maybe": Status.FAILED}

    fixed = project.engine().resume(failed.run_id[:-2], params={"fixed": True})
    assert fixed.tasks == {"always": Status.SUCCESS, "maybe": Status.SKIPPED}
    assert fixed.ok
    run = project.store.get_run(failed.run_id)
    assert run.resumes == 2
    assert run.params == {"fixed": True}
    assert (project.root / "always.calls").read_text().splitlines() == ["called"]


def test_resume_unknown_run(project: Project) -> None:
    with pytest.raises(RunNotFoundError):
        project.engine().resume("20000101-000000-ffffff")


def test_very_long_retry_delays_do_not_break_the_task(project: Project) -> None:
    # The uncapped delay of the third attempt, 0.001 * 1e200 ** 2, does not fit in a float.
    summary = project.run(
        """
        tasks:
          a: {python: "steps:flaky", args: {succeed_on: 4}, retries: 3, retry_delay: 0.001,
              retry_backoff: 1.0e+200, retry_max_delay: 0.002}
        """
    )
    assert summary.ok


def test_date_parameters_compare_the_same_in_a_run_and_its_resume(project: Project) -> None:
    text = """
        params: {day: 2026-01-02}
        tasks:
          gate: {python: "steps:require_file", args: {path: approved.flag}}
          dated: {python: "steps:add", args: {a: 1, b: 1}, when: "params.day == '2026-01-02'"}
        """
    failed = project.run(text)
    assert failed.tasks["dated"] == Status.SUCCESS
    assert project.store.get_run(failed.run_id).params == {"day": "2026-01-02"}


def test_parameters_that_are_not_json_are_reported(project: Project) -> None:
    with pytest.raises(FlowrunnerError, match="cannot be stored as JSON"):
        project.run("params: {nested: {2026-01-02: x}}\ntasks: {a: {python: 'steps:fail'}}")
    assert project.store.list_runs() == []


def test_a_condition_cannot_see_tasks_that_are_not_upstream(project: Project) -> None:
    # The loader cannot check a computed task id, and 'b' may be in any state here.
    summary = project.run(
        """
        params: {which: b}
        tasks:
          a: {python: "steps:fail", when: "tasks[params.which].status == 'pending'"}
          b: {python: "steps:add", args: {a: 1, b: 1}}
        """
    )
    assert summary.tasks == {"a": Status.SKIPPED, "b": Status.SUCCESS}


def test_null_byte_in_a_command_is_a_normal_failure(project: Project) -> None:
    summary = project.run('tasks: {a: {shell: ["echo", "a\\0b"]}}')
    assert project.tasks(summary.run_id)["a"].error.startswith("could not start process")


SHADOW = "raise RuntimeError('this file must never be imported instead of the standard library')\n"


@pytest.mark.parametrize("name", ["json", "inspect", "io", "importlib", "pathlib", "csv"])
def test_a_file_named_like_a_standard_module_does_not_break_python_steps(project: Project, name: str) -> None:
    (project.root / f"{name}.py").write_text(SHADOW, encoding="utf-8")
    (project.root / "uses_stdlib.py").write_text(
        "import csv, json\n\n\ndef dump():\n    return json.dumps({'ok': csv.QUOTE_ALL})\n", encoding="utf-8"
    )
    summary = project.run('tasks: {dump: {python: "uses_stdlib:dump"}}')
    assert summary.ok, project.task_log(summary.run_id, "dump")
    assert project.tasks(summary.run_id)["dump"].output == '{"ok": 1}'


def test_python_steps_are_not_shadowed_from_the_task_cwd_either(project: Project) -> None:
    (project.root / "sub").mkdir()
    (project.root / "sub" / "json.py").write_text(SHADOW, encoding="utf-8")
    summary = project.run('tasks: {add: {python: "steps:add", args: {a: 1, b: 2}, cwd: sub}}')
    assert summary.ok, project.task_log(summary.run_id, "add")
    assert project.tasks(summary.run_id)["add"].output == 3


def test_modules_beside_the_workflow_still_win_over_installed_packages(project: Project) -> None:
    # `yaml` is installed (flowrunner needs it); a local module of that name is the user's choice.
    (project.root / "yaml.py").write_text("MARK = 'local'\n", encoding="utf-8")
    (project.root / "which.py").write_text("import yaml\n\n\ndef mark():\n    return yaml.MARK\n", encoding="utf-8")
    summary = project.run('tasks: {mark: {python: "which:mark"}}')
    assert summary.ok, project.task_log(summary.run_id, "mark")
    assert project.tasks(summary.run_id)["mark"].output == "local"


CHAIN = """
params: {go: false}
tasks:
  a: {python: "steps:count_call", args: {path: a.calls}, when: params.go}
  b: {python: "steps:count_call", args: {path: b.calls}, needs: a}
  c: {python: "steps:require_file", args: {path: marker}, needs: b}
  side: {python: "steps:count_call", args: {path: side.calls}}
"""


def calls(project: Project, name: str) -> int:
    path = project.root / f"{name}.calls"
    return len(path.read_text().splitlines()) if path.exists() else 0


def test_resume_reruns_what_follows_a_task_that_was_skipped_and_now_runs(project: Project) -> None:
    failed = project.run(CHAIN)
    assert failed.tasks == {"a": Status.SKIPPED, "b": Status.SUCCESS, "c": Status.FAILED, "side": Status.SUCCESS}
    (project.root / "marker").write_text("x", encoding="utf-8")

    resumed = project.engine().resume(failed.run_id, params={"go": True})

    assert resumed.ok
    assert set(resumed.tasks.values()) == {Status.SUCCESS}
    assert (calls(project, "a"), calls(project, "b")) == (1, 2)  # b ran again, after a
    assert calls(project, "side") == 1  # not below a: kept
    tasks = project.tasks(failed.run_id)
    assert tasks["b"].output == 2 and tasks["b"].attempts == 1
    events = project.events(failed.run_id)
    reset = next(event for event in events if event["event"] == "tasks_reset")
    assert (reset["task"], reset["rerun"]) == ("a", ["b"])
    started = [event["task"] for event in events if event["event"] == "task_started"]
    assert started[-3:] == ["a", "b", "c"]  # c waited for the decision about a


def test_resume_keeps_what_follows_a_task_that_is_skipped_again(project: Project) -> None:
    failed = project.run(CHAIN)
    (project.root / "marker").write_text("x", encoding="utf-8")

    resumed = project.engine().resume(failed.run_id)

    assert resumed.tasks == {"a": Status.SKIPPED, "b": Status.SUCCESS, "c": Status.SUCCESS, "side": Status.SUCCESS}
    assert (calls(project, "a"), calls(project, "b")) == (0, 1)
    assert not [event for event in project.events(failed.run_id) if event["event"] == "tasks_reset"]


def test_resume_blocks_what_follows_a_skipped_task_that_now_fails(project: Project) -> None:
    failed = project.run(
        """
        params: {go: false}
        tasks:
          a: {python: "steps:fail", when: params.go}
          b: {python: "steps:count_call", args: {path: b.calls}, needs: a}
          c: {python: "steps:fail", needs: b}
        """
    )
    assert failed.tasks == {"a": Status.SKIPPED, "b": Status.SUCCESS, "c": Status.FAILED}

    resumed = project.engine().resume(failed.run_id, params={"go": True})

    assert resumed.tasks == {"a": Status.FAILED, "b": Status.UPSTREAM_FAILED, "c": Status.UPSTREAM_FAILED}
    assert calls(project, "b") == 1
    assert project.tasks(failed.run_id)["b"].output is None


def test_resume_withdraws_results_through_several_levels(project: Project) -> None:
    failed = project.run(
        """
        params: {go: false}
        tasks:
          gate: {python: "steps:count_call", args: {path: gate.calls}, when: params.go}
          one: {python: "steps:count_call", args: {path: one.calls}, needs: gate}
          two: {python: "steps:count_call", args: {path: two.calls}, needs: one}
          three: {python: "steps:require_file", args: {path: marker}, needs: two}
        """
    )
    assert failed.tasks["three"] == Status.FAILED
    (project.root / "marker").write_text("x", encoding="utf-8")
    resumed = project.engine().resume(failed.run_id, params={"go": True})
    assert resumed.ok
    assert [calls(project, name) for name in ("gate", "one", "two")] == [1, 2, 2]
