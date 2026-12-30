"""The machine contract of docs/integration.md, checked against the program.

* What ``--json`` prints is one JSON document on standard output and nothing
  else there; it has the documented fields with the documented types.
* The examples on the page have the same shape, and every field is in a table.
* Exit codes: 0 success, 1 partial result, 2 bad usage or input error.
* The Python entry points return the same report.
* The bundled multi-tool example runs: a helper process, captured JSON passed
  on as arguments, expected output files.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import flowrunner
from flowrunner import FlowrunnerError, WorkflowError, cli, get_run, load_workflow, resume_run, run_workflow
from flowrunner.api import SCHEMA_VERSION
from flowrunner.logs import read_events

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "docs" / "integration.md").read_text(encoding="utf-8")

NULL = type(None)
ANY = (dict, list, str, int, float, bool, NULL)
TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}\+00:00")

RUN_STATES = {"success", "failed", "running", "pending", "interrupted"}
TASK_STATES = {"success", "failed", "skipped", "upstream_failed", "pending", "running", "interrupted"}

# Field -> the JSON types it may have. A report must have exactly these fields.
RUN_REPORT: dict[str, tuple[type, ...]] = {
    "schema_version": (int,), "id": (str,), "workflow": (str,), "workflow_path": (str, NULL), "status": (str,),
    "params": (dict,), "created_at": (str,), "started_at": (str, NULL), "finished_at": (str, NULL),
    "resumes": (int,), "tasks": (list,),
}
RUN_TASK: dict[str, tuple[type, ...]] = {
    "id": (str,), "status": (str,), "attempts": (int,), "exit_code": (int, NULL), "duration": (int, float, NULL),
    "error": (str, NULL), "output": ANY,
}
PLAN: dict[str, tuple[type, ...]] = {
    "schema_version": (int,), "valid": (bool,), "path": (str,), "workflow": (str,), "max_parallel": (int,),
    "schedule": (dict, NULL), "params": (dict,), "levels": (list,), "tasks": (list,),
}
PLAN_TASK: dict[str, tuple[type, ...]] = {
    "id": (str,), "kind": (str,), "needs": (list,), "trigger": (str,), "background": (bool,),
    "capture": (str, NULL), "produces": (list,), "ok_exit_codes": (list,),
}
#: What a plan's task had in 0.4.0. Fields may be added to it, never removed or changed.
PLAN_TASK_0_4_0 = ("id", "kind", "needs", "trigger", "background", "capture", "produces")
PROBLEMS: dict[str, tuple[type, ...]] = {
    "schema_version": (int,), "valid": (bool,), "path": (str,), "problems": (list,),
}
PRUNE_REPORT: dict[str, tuple[type, ...]] = {
    "schema_version": (int,), "dry_run": (bool,), "removed": (list,), "skipped": (list,), "kept": (int,),
    "problems": (list,),
}


def check_fields(data: Any, fields: dict[str, tuple[type, ...]]) -> None:
    assert isinstance(data, dict)
    assert set(data) == set(fields), set(data) ^ set(fields)
    for name, types in fields.items():
        value = data[name]
        if bool not in types:
            assert not isinstance(value, bool), f"{name} is a boolean"
        assert isinstance(value, types), f"{name} is {type(value).__name__}"
    assert data.get("schema_version", SCHEMA_VERSION) == SCHEMA_VERSION == 1


def strings(values: Any) -> bool:
    return isinstance(values, list) and all(isinstance(value, str) for value in values)


def check_run_report(report: Any) -> None:
    check_fields(report, RUN_REPORT)
    assert report["status"] in RUN_STATES
    assert re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}", report["id"])
    for name in ("created_at", "started_at", "finished_at"):
        assert report[name] is None or TIME.fullmatch(report[name]), name
    assert report["tasks"]
    for task in report["tasks"]:
        check_fields(task, RUN_TASK)
        assert task["status"] in TASK_STATES


def check_plan(plan: Any) -> None:
    check_fields(plan, PLAN)
    assert plan["valid"] is True
    assert all(strings(level) and level for level in plan["levels"])
    for task in plan["tasks"]:
        check_fields(task, PLAN_TASK)
        assert task["kind"] in ("shell", "python") and task["capture"] in ("json", "text", None)
        assert strings(task["needs"]) and strings(task["produces"])
        assert task["ok_exit_codes"] and all(type(code) is int for code in task["ok_exit_codes"])
    assert sorted(task["id"] for task in plan["tasks"]) == sorted(sum(plan["levels"], []))


def check_problems(data: Any) -> None:
    check_fields(data, PROBLEMS)
    assert data["valid"] is False and strings(data["problems"]) and data["problems"]


def check_prune_report(report: Any) -> None:
    check_fields(report, PRUNE_REPORT)
    assert strings(report["removed"]) and strings(report["skipped"]) and strings(report["problems"])


CHECKS = {"run-report": check_run_report, "plan": check_plan, "problems": check_problems,
          "prune-report": check_prune_report}


# -- the page ------------------------------------------------------------------------


def page_examples() -> list[tuple[str, Any]]:
    found = re.findall(r"<!-- example: ([\w-]+) -->\n```json\n(.*?)\n```", PAGE, flags=re.DOTALL)
    return [(kind, json.loads(text)) for kind, text in found]


def test_the_examples_on_the_page_have_the_documented_shape() -> None:
    examples = page_examples()
    assert sorted(kind for kind, _ in examples) == ["plan", "problems", "prune-report", "run-report", "run-report"]
    for kind, data in examples:
        CHECKS[kind](data)
    statuses = {data["status"] for kind, data in examples if kind == "run-report"}
    assert statuses == {"success", "failed"}  # one of each is shown


def test_every_json_block_on_the_page_is_a_checked_example() -> None:
    assert len(re.findall(r"```json\n", PAGE)) == len(page_examples())


@pytest.mark.parametrize("fields", [RUN_REPORT, RUN_TASK, PLAN, PROBLEMS, PRUNE_REPORT],
                         ids=["run report", "task", "plan", "problems", "prune report"])
def test_every_field_has_a_row_in_a_table(fields: dict[str, tuple[type, ...]]) -> None:
    for name in fields:
        assert re.search(rf"^\| `{name}` \|", PAGE, flags=re.MULTILINE), name


def test_the_fields_of_a_planned_task_are_named() -> None:
    sentence = PAGE[PAGE.index("Each task: `id`, `kind`"):PAGE.index("`flowrunner validate examples/multi_tool.yml")]
    for name in PLAN_TASK:
        assert f"`{name}`" in sentence, name


def test_the_page_names_every_exit_code_and_every_json_command() -> None:
    for code in (cli.EXIT_OK, cli.EXIT_RUN_FAILED, cli.EXIT_USAGE, cli.EXIT_INTERRUPTED):
        assert re.search(rf"^\| {code} \|", PAGE, flags=re.MULTILINE), code
    parser = cli.build_parser()
    subparsers = next(action for action in parser._actions if hasattr(action, "choices") and action.choices)
    with_json = {name for name, sub in subparsers.choices.items()
                 if any("--json" in action.option_strings for action in sub._actions)}
    assert with_json == {"run", "resume", "status", "validate", "prune"}
    for name in with_json:
        assert re.search(rf"^\| `flowrunner {name} .*--json` \|", PAGE, flags=re.MULTILINE), name
    assert f'"schema_version": {SCHEMA_VERSION}' in PAGE


# -- the program ---------------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """A copy of the examples, as a user has them after unpacking the source archive."""
    shutil.copytree(ROOT / "examples", tmp_path / "examples", ignore=shutil.ignore_patterns("output", "__pycache__"))
    return tmp_path


def flow(workspace: Path, *arguments: str) -> "subprocess.CompletedProcess[str]":
    env = {key: value for key, value in os.environ.items() if not key.startswith("FLOWRUNNER_")}
    env["FLOWRUNNER_HOME"] = str(workspace / "state")
    return subprocess.run([sys.executable, "-m", "flowrunner", *arguments], cwd=workspace, env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=300, check=False)


def only_json(result: "subprocess.CompletedProcess[str]") -> Any:
    """Standard output has to be one JSON document from the first to the last character."""
    assert result.stdout.endswith("\n")
    return json.loads(result.stdout)


PYTHON = f"python={sys.executable}"


def test_a_run_prints_its_report_and_nothing_else_on_standard_output(workspace: Path) -> None:
    result = flow(workspace, "run", "examples/multi_tool.yml", "--param", PYTHON, "--json")
    assert result.returncode == 0, result.stderr
    report = only_json(result)
    check_run_report(report)
    assert report["status"] == "success" and report["resumes"] == 0
    assert report["workflow"] == "multi_tool" and Path(report["workflow_path"]).is_absolute()
    assert report["params"] == {"python": sys.executable, "out": "output/multi_tool"}
    assert [task["id"] for task in report["tasks"]] == ["site", "scrape", "summarise", "digest"]
    # Progress is on standard error, in the same words as without --json.
    assert "started multi_tool" in result.stderr and "finished: success (4 success)" in result.stderr
    assert "Run " not in result.stderr  # the summary line for people is left out

    quiet = flow(workspace, "run", "examples/multi_tool.yml", "--param", PYTHON, "--json", "--quiet")
    assert quiet.returncode == 0 and quiet.stderr == ""
    check_run_report(only_json(quiet))

    # `status` gives the same report later, alone and in the list.
    shown = flow(workspace, "status", report["id"], "--json")
    assert shown.returncode == 0 and shown.stderr == ""
    assert only_json(shown) == report
    listed = only_json(flow(workspace, "status", "--json"))
    assert isinstance(listed, list) and len(listed) == 2 and listed[1] == report
    for entry in listed:
        check_run_report(entry)


def test_a_failed_run_is_a_partial_result_with_exit_code_1_and_resume_reports_the_same_shape(workspace: Path) -> None:
    result = flow(workspace, "run", "examples/multi_tool.yml", "--param", "python=no-such-interpreter", "--json")
    assert result.returncode == 1
    failed = only_json(result)
    check_run_report(failed)
    assert failed["status"] == "failed"
    assert {task["id"]: task["status"] for task in failed["tasks"]} == {
        "site": "failed", "scrape": "upstream_failed", "summarise": "upstream_failed", "digest": "upstream_failed"}
    assert failed["tasks"][0]["error"].startswith("could not start process: ")
    assert failed["tasks"][1]["error"] == "upstream failed: site"

    resumed = flow(workspace, "resume", failed["id"], "--param", PYTHON, "--json", "-q")
    assert resumed.returncode == 0, resumed.stderr
    report = only_json(resumed)
    check_run_report(report)
    assert (report["id"], report["status"], report["resumes"]) == (failed["id"], "success", 1)

    again = flow(workspace, "resume", failed["id"], "--json")  # nothing left to resume: an input error
    assert (again.returncode, again.stdout) == (2, "")
    assert "already succeeded" in again.stderr


def test_a_tool_that_ends_with_a_partial_result_code_keeps_its_report(workspace: Path) -> None:
    plan = only_json(flow(workspace, "validate", "examples/partial_result.yml", "--json"))
    check_plan(plan)
    assert [task["ok_exit_codes"] for task in plan["tasks"]] == [[0, 3], [0]]

    result = flow(workspace, "run", "examples/partial_result.yml", "--param", PYTHON, "--json")
    assert result.returncode == 0, result.stderr
    report = only_json(result)
    check_run_report(report)
    extract, review = report["tasks"]
    assert (extract["status"], extract["exit_code"], extract["error"]) == ("success", 3, None)
    assert extract["output"] == {
        "schema_version": 1, "status": "partial", "read": 2, "failed": 1, "total": 134.75,
        "failures": [{"record": "lantern=n/a", "reason": "the price is not a number"}]}
    assert (review["status"], review["exit_code"], review["output"]) == ("success", 0, "1 record(s) to look at")
    assert "extract            success in" in result.stderr and "(exit code 3)" in result.stderr

    # The same tool without the key: the task fails, and the reason is not a line of its JSON.
    text = (workspace / "examples" / "partial_result.yml").read_text(encoding="utf-8")
    assert text.count("    ok_exit_codes: [0, 3]") == 1
    (workspace / "examples" / "strict.yml").write_text(text.replace("    ok_exit_codes: [0, 3]", ""), encoding="utf-8")
    strict = flow(workspace, "run", "examples/strict.yml", "--param", PYTHON, "--json", "--quiet")
    assert strict.returncode == 1
    extract, review = only_json(strict)["tasks"]
    assert (extract["status"], extract["exit_code"], extract["output"]) == ("failed", 3, None)
    assert extract["error"] == ("exit code 3: 1 of 3 record(s) could not be read"
                                " (standard output was not read; see the task's log)")
    assert review["status"] == "upstream_failed"


def test_validate_prints_the_plan_or_the_problems(workspace: Path) -> None:
    result = flow(workspace, "validate", "examples/multi_tool.yml", "--json")
    assert result.returncode == 0 and result.stderr == ""
    plan = only_json(result)
    check_plan(plan)
    assert plan["levels"] == [["site"], ["scrape"], ["summarise"], ["digest"]]
    site = plan["tasks"][0]
    assert {name: site[name] for name in PLAN_TASK_0_4_0} == {
        "id": "site", "kind": "shell", "needs": [], "trigger": "all_success",
        "background": True, "capture": None, "produces": []}
    assert set(site) - set(PLAN_TASK_0_4_0) == {"ok_exit_codes"}  # added in 0.4.1
    assert [task["ok_exit_codes"] for task in plan["tasks"]] == [[0]] * 4
    assert plan["tasks"][1]["capture"] == "json"
    assert plan["tasks"][1]["produces"] == ["${{ params.out }}/items.jsonl"]

    (workspace / "bad.yml").write_text("tasks:\n  a: {shell: 'true', capture: xml}\n  b: {python: nope}\n",
                                       encoding="utf-8")
    bad = flow(workspace, "validate", "bad.yml", "--json")
    assert bad.returncode == 2
    problems = only_json(bad)
    check_problems(problems)
    assert problems["path"] == "bad.yml" and len(problems["problems"]) == 2
    assert all(problem in bad.stderr for problem in problems["problems"])

    missing = only_json(flow(workspace, "validate", "nowhere.yml", "--json"))
    check_problems(missing)
    assert missing["problems"][0].startswith("cannot read workflow file")


def test_prune_reports_what_it_removed(workspace: Path) -> None:
    empty = flow(workspace, "prune", "--keep", "0", "--json")
    assert empty.returncode == 0
    check_prune_report(only_json(empty))
    ids = []
    for _ in range(2):
        result = flow(workspace, "run", "examples/retry_and_resume.yml", "--json", "-q")
        ids.append(only_json(result)["id"])
    dry = only_json(flow(workspace, "prune", "--keep", "1", "--dry-run", "--json"))
    check_prune_report(dry)
    assert dry == {"schema_version": 1, "dry_run": True, "removed": [ids[0]], "skipped": [], "kept": 1,
                   "problems": []}
    real = flow(workspace, "prune", "--keep", "0", "--json")
    assert real.returncode == 0 and real.stderr == ""
    report = only_json(real)
    check_prune_report(report)
    assert (report["dry_run"], sorted(report["removed"]), report["kept"]) == (False, sorted(ids), 0)
    assert only_json(flow(workspace, "status", "--json")) == []


@pytest.mark.parametrize(("arguments", "message"), [
    (["run", "--json"], "the following arguments are required"),                # bad usage
    (["run", "examples/multi_tool.yml", "--json", "--no-such-option"], "unrecognized arguments"),
    (["run", "examples/multi_tool.yml", "--json", "--param", "novalue"], "expected KEY=VALUE"),
    (["run", "nowhere.yml", "--json"], "cannot read workflow file"),            # input error
    (["resume", "20200101-000000-abcdef", "--json"], "no run"),
    (["status", "20200101-000000-abcdef", "--json"], "no run"),
    (["prune", "--json"], "one of the arguments --keep --older-than is required"),
])
def test_bad_usage_and_input_errors_end_with_2_and_print_no_json(workspace: Path, arguments: list[str],
                                                                 message: str) -> None:
    result = flow(workspace, *arguments)
    assert result.returncode == 2
    assert result.stdout == ""
    assert message in result.stderr


def test_without_json_progress_stays_on_standard_output_as_before(workspace: Path) -> None:
    result = flow(workspace, "run", "examples/multi_tool.yml", "--param", PYTHON)
    assert result.returncode == 0 and result.stderr == ""
    assert "started multi_tool" in result.stdout and re.search(r"^Run \S+: success", result.stdout, flags=re.M)


# -- the bundled example ----------------------------------------------------------------


def test_the_multi_tool_example_proves_helper_capture_and_expected_files(workspace: Path) -> None:
    result = flow(workspace, "run", "examples/multi_tool.yml", "--param", PYTHON, "--json", "-q")
    assert result.returncode == 0, result.stderr
    tasks = {task["id"]: task for task in only_json(result)["tasks"]}
    run_id = only_json(result)["id"]

    # A helper process: it was reachable while the tasks below it ran, and is gone now.
    port = int(tasks["site"]["output"]["port"])
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
    events = read_events(workspace / "state" / "runs" / run_id / "events.jsonl")
    order = [(event["event"], event.get("task")) for event in events]
    assert order.index(("helper_started", "site")) < order.index(("task_started", "scrape"))
    assert order.index(("task_succeeded", "digest")) < order.index(("helper_stopped", "site"))

    # Captured JSON: the scraper's report is the task's output, and a field of it reached the next program.
    out = workspace / "examples" / "output" / "multi_tool"
    assert tasks["scrape"]["output"] == {"schema_version": 1, "pages_fetched": 4, "items": 3,
                                         "output": "output/multi_tool/items.jsonl"}
    assert tasks["summarise"]["output"] == {"schema_version": 1, "items": 3, "total": 159.75,
                                            "names": ["anvil", "lantern", "rope"]}
    log = (workspace / "state" / "runs" / run_id / "scrape.log").read_text(encoding="utf-8")
    assert "fetching /items/1" in log  # what the program wrote to standard error is in the log

    # Expected output files: they are there, with what the earlier tasks found.
    assert len((out / "items.jsonl").read_text(encoding="utf-8").splitlines()) == 3
    assert (out / "digest.md").read_text(encoding="utf-8") == (
        "# Digest\n\n- pages fetched: 4\n- items: 3\n- total: 159.75\n")


def test_the_example_fails_clearly_when_an_expected_file_is_missing(workspace: Path) -> None:
    digest = workspace / "examples" / "tools" / "fake_digest.py"
    digest.write_text("print('wrote nothing')\n", encoding="utf-8")
    result = flow(workspace, "run", "examples/multi_tool.yml", "--param", PYTHON, "--json", "-q")
    assert result.returncode == 1
    report = only_json(result)
    failed = report["tasks"][-1]
    assert (failed["id"], failed["status"], failed["exit_code"]) == ("digest", "failed", 0)
    assert failed["error"] == "expected output file is missing: output/multi_tool/digest.md"
    port = int(report["tasks"][0]["output"]["port"])
    with pytest.raises(OSError):  # the helper is stopped after a failure too
        socket.create_connection(("127.0.0.1", port), timeout=2).close()


def test_the_example_tools_listen_on_this_machine_only() -> None:
    for path in (ROOT / "examples" / "tools").glob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert "0.0.0.0" not in source and "INADDR_ANY" not in source, path.name
    assert '("127.0.0.1", args.port)' in (ROOT / "examples" / "tools" / "fake_site.py").read_text(encoding="utf-8")


# -- from Python -------------------------------------------------------------------------


def test_the_python_entry_points_return_the_run_report(workspace: Path) -> None:
    assert flowrunner.run_workflow is run_workflow and "run_workflow" in flowrunner.__all__
    state = workspace / "state"
    failed = run_workflow(workspace / "examples" / "multi_tool.yml", {"python": "no-such-interpreter"},
                          state_dir=state)
    check_run_report(failed)
    assert failed["status"] == "failed" and get_run(failed["id"], state_dir=state) == failed
    assert get_run(failed["id"][:15], state_dir=state)["id"] == failed["id"]  # a unique prefix will do

    report = resume_run(failed["id"], {"python": sys.executable}, state_dir=state, max_parallel=1)
    check_run_report(report)
    assert (report["status"], report["resumes"]) == ("success", 1)
    assert json.loads(json.dumps(report)) == report  # plain JSON data

    loaded = load_workflow(workspace / "examples" / "retry_and_resume.yml")
    lines: list[str] = []

    class Console:
        def write(self, text: str) -> int:
            lines.append(text)
            return len(text)

        def flush(self) -> None:
            pass

    again = run_workflow(loaded, state_dir=state, console=Console())  # type: ignore[arg-type]
    assert again["status"] == "success" and any("finished: success" in line for line in lines)


def test_the_python_entry_points_raise_for_what_the_command_line_answers_with_2(tmp_path: Path) -> None:
    with pytest.raises(WorkflowError, match="cannot read workflow file"):
        run_workflow(tmp_path / "nowhere.yml", state_dir=tmp_path / "state")
    with pytest.raises(FlowrunnerError, match="no run state found"):
        get_run("20200101-000000-abcdef", state_dir=tmp_path / "state")
    with pytest.raises(FlowrunnerError, match="no run state found"):
        resume_run("20200101-000000-abcdef", state_dir=tmp_path / "state")
    assert not (tmp_path / "state").exists()  # asking does not create a state directory


# -- signals -----------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="stands in for SIGBREAK with SIGUSR1, which Windows does not have;"
                    " on Windows the real Ctrl+Break is sent in test_helpers.py")
def test_ctrl_break_is_treated_like_ctrl_c_where_it_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    stand_in = signal.SIGUSR1
    monkeypatch.setattr(signal, "SIGBREAK", stand_in, raising=False)
    assert signal.getsignal(stand_in) == signal.SIG_DFL
    with cli._terminate_like_ctrl_c():
        assert signal.getsignal(stand_in) is signal.default_int_handler
        with pytest.raises(KeyboardInterrupt):
            os.kill(os.getpid(), stand_in)
            for _ in range(1000):  # the handler runs between two bytecodes
                pass
    assert signal.getsignal(stand_in) == signal.SIG_DFL


# -- the same through main(), in this process ---------------------------------------------


def test_main_writes_json_to_stdout_and_progress_to_stderr(workspace: Path, capsys: pytest.CaptureFixture[str],
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("FLOWRUNNER_HOME", str(workspace / "state"))

    assert cli.main(["validate", "examples/multi_tool.yml", "--json"]) == 0
    captured = capsys.readouterr()
    check_plan(json.loads(captured.out))
    assert captured.err == ""

    assert cli.main(["validate", "nowhere.yml", "--json"]) == 2
    captured = capsys.readouterr()
    check_problems(json.loads(captured.out))
    assert captured.err.startswith("error: nowhere.yml: cannot read workflow file")

    assert cli.main(["run", "examples/multi_tool.yml", "--param", "python=no-such-interpreter", "--json"]) == 1
    captured = capsys.readouterr()
    failed = json.loads(captured.out)
    check_run_report(failed)
    assert "ERROR: finished: failed" in captured.err

    assert cli.main(["resume", failed["id"], "--param", PYTHON, "--json", "--quiet"]) == 0
    captured = capsys.readouterr()
    check_run_report(json.loads(captured.out))
    assert captured.err == ""

    assert cli.main(["prune", "--keep", "0", "--json"]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    check_prune_report(report)
    assert report["removed"] == [failed["id"]] and captured.err == ""


def test_an_interrupted_run_still_prints_its_report_with_json(workspace: Path, capsys: pytest.CaptureFixture[str],
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """Ctrl+C is raised here by a task-started event, which is as good as a signal for main()."""
    from flowrunner.logs import EventLog

    monkeypatch.chdir(workspace)
    monkeypatch.setenv("FLOWRUNNER_HOME", str(workspace / "state"))
    emit = EventLog.emit

    def interrupt_after_the_helper(self: EventLog, event: str, message: str, **fields: Any) -> None:
        emit(self, event, message, **fields)
        if event == "helper_started":
            signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(EventLog, "emit", interrupt_after_the_helper)
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        code = cli.main(["run", "examples/multi_tool.yml", "--param", PYTHON, "--json", "-q"])
    finally:
        signal.signal(signal.SIGINT, previous)
    captured = capsys.readouterr()
    assert code == 130 and captured.err.strip() == "interrupted"
    report = json.loads(captured.out)
    check_run_report(report)
    assert report["status"] == "failed"
    events = read_events(workspace / "state" / "runs" / report["id"] / "events.jsonl")
    names = [event["event"] for event in events]
    assert names.index("run_interrupted") < names.index("helper_stopped") < names.index("run_finished")
    port = int(next(task for task in report["tasks"] if task["id"] == "site")["output"]["port"])
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
