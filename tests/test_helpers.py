"""Helper processes: ``background: true`` tasks that stay while other tasks need them.

The helper in these tests is a small TCP server on 127.0.0.1. Whether it is
running is decided by connecting to its port, which works the same way on
Linux, macOS and Windows; nothing here looks at process ids.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from conftest import Project
from flowrunner import engine as engine_module
from flowrunner.engine import _Helpers
from flowrunner.errors import WorkflowError
from flowrunner.executor import start_helper, stop_process_tree
from flowrunner.loader import parse_workflow
from flowrunner.logs import EventLog
from flowrunner.models import Ready, Status, Task

# Listens on 127.0.0.1 (port 0: any free port), says so, and accepts connections until stopped.
SERVER = '''
import os, socket, sys, time
from pathlib import Path

time.sleep(float(os.environ.get("START_DELAY", "0")))
server = socket.socket()
server.bind(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 0))
server.listen()
port = server.getsockname()[1]
with open("starts", "a") as handle:
    handle.write("x")
Path("server.port").write_text(str(port))
print(f"listening on {port}", flush=True)
if os.environ.get("EXIT_AFTER"):
    time.sleep(float(os.environ["EXIT_AFTER"]))
    sys.exit(0)
while True:
    connection, _ = server.accept()
    connection.close()
'''

# Succeeds only if something listens on the port given as the first argument.
USE = '''
import socket, sys, time
from pathlib import Path

socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=10).close()
Path("use.done").write_text("x")
if len(sys.argv) > 2 and not Path(sys.argv[2]).exists():
    sys.exit(f"{sys.argv[2]} is missing")
'''

# Waits until `use` is done, then succeeds only if the port in server.port closes within 20 seconds.
WATCH = '''
import socket, sys, time
from pathlib import Path

deadline = time.monotonic() + 30
while not Path("use.done").exists():
    if time.monotonic() > deadline:
        sys.exit("use never finished")
    time.sleep(0.02)
port = int(Path("server.port").read_text())
deadline = time.monotonic() + 20
while time.monotonic() < deadline:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except OSError:
        sys.exit(0)
    time.sleep(0.05)
sys.exit("the helper is still listening")
'''

# An HTTP server on 127.0.0.1 whose port is open at once, but whose /healthz answers 503 for a while.
HEALTH = '''
import sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import TCPServer

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            status = 200 if time.monotonic() >= healthy_at else 503
        else:
            status = 404
        with open("requests", "a") as handle:
            handle.write(f"{self.command} {self.path} {status}\\n")
        body = b"ok" if status == 200 else b"no"
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(HTTPServer):
    def server_bind(self):  # without the lookup of this machine's name, which can take 30 s on macOS
        TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


server = Server(("127.0.0.1", int(sys.argv[1])), Handler)
healthy_at = time.monotonic() + float(sys.argv[2])  # counted from the moment the port is open
Path("server.port").write_text(str(server.server_address[1]))
server.serve_forever()
'''

# Succeeds only if the address given as the first argument answers 200 right now.
GET = '''
import sys, urllib.request

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(sys.argv[1], timeout=10) as response:
    sys.exit(0 if response.status == 200 else 1)
'''

PY = {"py": sys.executable}
LISTENING = "listening on (?P<port>[0-9]+)"


@pytest.fixture
def served(project: Project) -> Project:
    for name, code in (("server.py", SERVER), ("use.py", USE), ("watch.py", WATCH), ("health.py", HEALTH),
                       ("get.py", GET)):
        (project.root / name).write_text(code, encoding="utf-8")
    return project


def is_open(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except OSError:
        return False
    return True


def wait_for(condition: Callable[[], bool], what: str, seconds: float = 30.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


def assert_closed(project: Project) -> int:
    """The server of this project must not listen any more. Return the port it had."""
    port = int((project.root / "server.port").read_text())
    wait_for(lambda: not is_open(port), "the helper's port to close", seconds=10)
    return port


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def helper_events(project: Project, run_id: str) -> list[dict[str, Any]]:
    return [event for event in project.events(run_id) if event["event"].startswith("helper_")]


def test_a_helper_serves_the_tasks_below_it_and_is_stopped_afterwards(served: Project) -> None:
    summary = served.run(
        f"""
        tasks:
          server:
            shell: ["${{{{ params.py }}}}", server.py]
            background: true
            ready: {{log: '{LISTENING}'}}
          use:
            needs: server
            shell: ["${{{{ params.py }}}}", use.py, "${{{{ tasks.server.output.port }}}}"]
          again:
            needs: use
            shell: ["${{{{ params.py }}}}", use.py, "${{{{ tasks.server.output.port }}}}"]
        """,
        PY,
    )
    assert summary.ok, served.tasks(summary.run_id)
    port = assert_closed(served)
    record = served.tasks(summary.run_id)["server"]
    assert (record.status, record.output, record.exit_code, record.attempts) == (
        Status.SUCCESS, {"port": str(port)}, None, 1)
    started, stopped = helper_events(served, summary.run_id)
    assert (started["event"], started["task"], started["level"]) == ("helper_started", "server", "info")
    assert isinstance(started["pid"], int) and stopped["pid"] == started["pid"]
    assert (stopped["event"], stopped["ended_early"], stopped["level"]) == ("helper_stopped", False, "info")
    names = [event["event"] for event in served.events(summary.run_id)]
    assert names.index("helper_stopped") < names.index("run_finished")
    assert "listening on" in served.task_log(summary.run_id, "server")


def test_ready_can_wait_for_a_port(served: Project) -> None:
    port = free_port()
    summary = served.run(
        """
        tasks:
          server:
            shell: ["${{ params.py }}", server.py, "${{ params.port }}"]
            env: {START_DELAY: "0.5"}
            background: true
            ready: {port: "${{ params.port }}", timeout: 30}
          use:
            needs: server
            shell: ["${{ params.py }}", use.py, "${{ params.port }}"]
        """,
        {**PY, "port": port},
    )
    assert summary.ok, served.tasks(summary.run_id)
    assert served.tasks(summary.run_id)["server"].output is None
    assert assert_closed(served) == port


def test_ready_can_wait_for_an_http_address_to_answer(served: Project) -> None:
    port = free_port()
    summary = served.run(
        """
        tasks:
          server:
            shell: ["${{ params.py }}", health.py, "${{ params.port }}", "2.5"]
            background: true
            ready: {http: "http://127.0.0.1:${{ params.port }}/healthz", timeout: 30}
          use:
            needs: server
            shell: ["${{ params.py }}", get.py, "http://127.0.0.1:${{ params.port }}/healthz"]
        """,
        {**PY, "port": port},
    )
    assert summary.ok, served.tasks(summary.run_id)
    assert served.tasks(summary.run_id)["server"].output is None
    requests = (served.root / "requests").read_text().splitlines()
    # The port was open long before the service was healthy: a port check would have let `use` start too early.
    assert requests[0] == "GET /healthz 503" and requests[-2:] == ["GET /healthz 200", "GET /healthz 200"]
    assert requests.count("GET /healthz 200") == 2  # the check that passed, and `use`
    assert assert_closed(served) == port


def test_an_http_address_that_never_answers_with_success_is_not_ready(served: Project) -> None:
    port = free_port()
    summary = served.run(
        """
        tasks:
          server:
            shell: ["${{ params.py }}", health.py, "${{ params.port }}", "0"]
            background: true
            ready: {http: "http://127.0.0.1:${{ params.port }}/missing", timeout: 4}
        """,
        {**PY, "port": port},
    )
    record = served.tasks(summary.run_id)["server"]
    assert record.status == Status.FAILED
    assert record.error == (f"helper process was not ready after 4s"
                            f" (waiting for GET http://127.0.0.1:{port}/missing to answer with a 2xx status)")
    assert "GET /missing 404" in (served.root / "requests").read_text()
    assert_closed(served)

    # Nothing listening at all is not ready either, and a placeholder has to give an address.
    summary = served.run(
        """
        tasks:
          sleeper:
            shell: ["${{ params.py }}", "-c", "import time; time.sleep(60)"]
            background: true
            ready: {http: "${{ params.url }}", timeout: 1}
        """,
        {**PY, "url": f"http://127.0.0.1:{free_port()}/"},
    )
    error = served.tasks(summary.run_id)["sleeper"].error
    assert error is not None and error.startswith("helper process was not ready after 1s (waiting for GET http://")
    summary = served.run(served.root.joinpath("workflow.yml").read_text(), {**PY, "url": "ftp://127.0.0.1/x"})
    record = served.tasks(summary.run_id)["sleeper"]
    assert record.status == Status.FAILED
    assert record.error == ("ready: http ${{ params.url }} gave 'ftp://127.0.0.1/x',"
                            " expected an address starting with http:// or https://")


@pytest.fixture
def leftover(served: Project) -> Iterator[int]:
    """A server that an earlier run has left behind. Yields its port."""
    port = free_port()
    process = subprocess.Popen([sys.executable, "health.py", str(port), "0"], cwd=served.root)
    try:
        wait_for(lambda: is_open(port), "the leftover server")
        yield port
    finally:
        process.kill()
        process.wait()


@pytest.mark.parametrize(("ready", "taken"), [
    ('{port: "${{ params.port }}"}', "port PORT on 127.0.0.1 is already in use"),
    ('{http: "http://127.0.0.1:${{ params.port }}/healthz"}',
     "GET http://127.0.0.1:PORT/healthz is already answered with a 2xx status"),
])
def test_a_leftover_server_is_not_taken_for_the_helper(served: Project, leftover: int, ready: str,
                                                       taken: str) -> None:
    summary = served.run(
        """
        tasks:
          server:
            shell: ["${{ params.py }}", "-c", "import time; open('started', 'w').close(); time.sleep(60)"]
            background: true
            ready: READY
            retries: 1
            retry_delay: 0
          use:
            needs: server
            shell: ["${{ params.py }}", "-c", "open('used', 'w').close()"]
        """.replace("READY", ready),
        {**PY, "port": leftover},
    )
    record = served.tasks(summary.run_id)["server"]
    assert summary.tasks == {"server": Status.FAILED, "use": Status.UPSTREAM_FAILED}
    assert record.error == f"helper process was not started: {taken} by another program".replace("PORT", str(leftover))
    assert (record.attempts, record.exit_code) == (2, None)
    assert helper_events(served, summary.run_id) == []
    assert not (served.root / "started").exists() and not (served.root / "used").exists()
    assert is_open(leftover)  # it is somebody else's program and is left alone


def test_a_helper_starts_behind_an_address_that_only_answers_with_an_error(served: Project, leftover: int) -> None:
    # Such as a proxy that says 502 until the service behind it is up.
    summary = served.run(
        """
        tasks:
          server:
            shell: ["${{ params.py }}", "-c", "import time; open('started', 'w').close(); time.sleep(60)"]
            background: true
            ready: {http: "http://127.0.0.1:${{ params.port }}/missing", timeout: 3}
        """,
        {**PY, "port": leftover},
    )
    assert (served.tasks(summary.run_id)["server"].error or "").startswith("helper process was not ready after 3s")
    assert (served.root / "started").exists()


def test_a_helper_is_retried_once_the_port_is_free(served: Project) -> None:
    port = free_port()
    old = subprocess.Popen([sys.executable, "health.py", str(port), "0"], cwd=served.root)
    try:
        wait_for(lambda: is_open(port), "the leftover server")
        threading.Timer(1.0, old.kill).start()
        summary = served.run(
            """
            tasks:
              server:
                shell: ["${{ params.py }}", server.py, "${{ params.port }}"]
                background: true
                ready: {port: "${{ params.port }}"}
                retries: 1
                retry_delay: 4
              use:
                needs: server
                shell: ["${{ params.py }}", use.py, "${{ params.port }}"]
            """,
            {**PY, "port": port},
        )
    finally:
        old.kill()
        old.wait()
    assert summary.ok, served.tasks(summary.run_id)
    assert served.tasks(summary.run_id)["server"].attempts == 2


def test_ready_can_wait_for_a_file_or_for_nothing(served: Project) -> None:
    summary = served.run(
        """
        tasks:
          server:
            shell: ["${{ params.py }}", server.py]
            env: {START_DELAY: "0.3"}
            background: true
            ready: {file: server.port}
          use:
            needs: server
            shell: ["${{ params.py }}", "-c", "import subprocess, sys; sys.exit(subprocess.call([sys.executable, 'use.py', open('server.port').read()]))"]
          no_check:
            shell: ["${{ params.py }}", "-c", "import time; time.sleep(60)"]
            background: true
        """,
        PY,
    )
    assert summary.tasks == {"server": Status.SUCCESS, "use": Status.SUCCESS, "no_check": Status.SUCCESS}
    assert_closed(served)
    stopped = [event["task"] for event in helper_events(served, summary.run_id) if event["event"] == "helper_stopped"]
    assert sorted(stopped) == ["no_check", "server"]


def test_a_helper_is_stopped_when_a_task_fails(served: Project) -> None:
    summary = served.run(
        f"""
        tasks:
          server:
            shell: ["${{{{ params.py }}}}", server.py]
            background: true
            ready: {{log: '{LISTENING}'}}
          use:
            needs: server
            shell: ["${{{{ params.py }}}}", use.py, "${{{{ tasks.server.output.port }}}}", missing-file]
          never:
            needs: use
            shell: ["${{{{ params.py }}}}", use.py, "${{{{ tasks.server.output.port }}}}"]
        """,
        PY,
    )
    assert summary.tasks == {"server": Status.SUCCESS, "use": Status.FAILED, "never": Status.UPSTREAM_FAILED}
    assert_closed(served)
    assert [event["event"] for event in helper_events(served, summary.run_id)] == ["helper_started", "helper_stopped"]


def test_a_helper_is_stopped_as_soon_as_nothing_below_it_is_left(served: Project) -> None:
    """`watch` is not below the helper; it only succeeds if the helper goes away while the run goes on."""
    summary = served.run(
        f"""
        tasks:
          server:
            shell: ["${{{{ params.py }}}}", server.py]
            background: true
            ready: {{log: '{LISTENING}'}}
          use:
            needs: server
            shell: ["${{{{ params.py }}}}", use.py, "${{{{ tasks.server.output.port }}}}"]
          watch:
            shell: ["${{{{ params.py }}}}", watch.py]
        """,
        PY,
    )
    assert summary.ok, served.tasks(summary.run_id)
    names = [(event["event"], event.get("task")) for event in served.events(summary.run_id)]
    assert names.index(("helper_stopped", "server")) < names.index(("task_succeeded", "watch"))


@pytest.mark.parametrize(("below", "states"), [
    ("use: {needs: server, python: 'steps:fail', when: params.go}", {"use": Status.SKIPPED}),
    ("use: {needs: server, python: 'steps:fail', trigger: on_failure}", {"use": Status.SKIPPED}),
    ("use: {needs: server, python: 'steps:fail', when: 'tasks.server.output.port < 1'}",
     {"use": Status.FAILED}),  # the port is a string, so the condition cannot be evaluated
    ("use: {needs: server, python: 'steps:fail'}\n  never: {needs: use, python: 'steps:fail'}",
     {"use": Status.FAILED, "never": Status.UPSTREAM_FAILED}),
])
def test_a_helper_is_stopped_when_what_is_left_below_it_does_not_run(
    served: Project, below: str, states: dict[str, str]
) -> None:
    """`watch` only succeeds if the helper goes away while the run goes on."""
    (served.root / "use.done").touch()  # `watch` need not wait for anything but the port
    watch = WATCH.replace('Path("use.done")', 'Path("server.port")')
    (served.root / "watch.py").write_text(watch, encoding="utf-8")
    summary = served.run(f"""
params: {{go: false}}
tasks:
  server:
    shell: ["${{{{ params.py }}}}", server.py]
    background: true
    ready: {{log: '{LISTENING}'}}
  {below}
  watch:
    shell: ["${{{{ params.py }}}}", watch.py]
""", PY)
    assert summary.tasks == {"server": Status.SUCCESS, "watch": Status.SUCCESS, **states}
    assert [event["event"] for event in helper_events(served, summary.run_id)] == ["helper_started", "helper_stopped"]


def test_a_helper_is_kept_for_a_task_that_runs_later(served: Project) -> None:
    """One task below the helper is skipped at once, the other one waits for something else first."""
    summary = served.run(
        f"""
        params: {{go: false}}
        tasks:
          server:
            shell: ["${{{{ params.py }}}}", server.py]
            background: true
            ready: {{log: '{LISTENING}'}}
          skipped: {{needs: server, python: "steps:fail", when: params.go}}
          before: {{needs: skipped, python: "steps:sleep", args: {{seconds: 0.5}}}}
          use:
            needs: [server, before]
            shell: ["${{{{ params.py }}}}", use.py, "${{{{ tasks.server.output.port }}}}"]
        """,
        PY,
    )
    assert summary.ok, served.tasks(summary.run_id)
    assert [event["event"] for event in helper_events(served, summary.run_id)] == ["helper_started", "helper_stopped"]


def test_a_helper_nothing_depends_on_stays_until_the_run_ends(served: Project) -> None:
    summary = served.run(
        f"""
        tasks:
          server:
            shell: ["${{{{ params.py }}}}", server.py]
            background: true
            ready: {{log: '{LISTENING}'}}
          unrelated:
            shell: ["${{{{ params.py }}}}", "-c", "import subprocess, sys, time; time.sleep(0.5); sys.exit(subprocess.call([sys.executable, 'use.py', open('server.port').read()]))"]
            retries: 20
            retry_delay: 0.1
        """,
        PY,
    )
    assert summary.ok, served.tasks(summary.run_id)
    names = [(event["event"], event.get("task")) for event in served.events(summary.run_id)]
    assert names.index(("task_succeeded", "unrelated")) < names.index(("helper_stopped", "server"))
    assert_closed(served)


def test_a_helper_that_ends_before_it_is_ready_fails_and_is_retried(served: Project) -> None:
    summary = served.run(
        """
        tasks:
          server:
            shell: ["${{ params.py }}", "-c", "import sys; print('cannot bind'); sys.exit(4)"]
            background: true
            ready: {log: never, timeout: 30}
            retries: 1
            retry_delay: 0
          use:
            needs: server
            shell: ["${{ params.py }}", use.py, "1"]
        """,
        PY,
    )
    record = served.tasks(summary.run_id)["server"]
    assert summary.tasks == {"server": Status.FAILED, "use": Status.UPSTREAM_FAILED}
    assert record.error == "helper process ended before it was ready (exit code 4): cannot bind"
    assert (record.attempts, record.exit_code) == (2, 4)
    assert helper_events(served, summary.run_id) == []


def test_a_helper_that_does_not_become_ready_in_time_is_stopped(served: Project) -> None:
    summary = served.run(
        """
        tasks:
          server:
            shell: ["${{ params.py }}", server.py]
            background: true
            ready: {file: never.txt, timeout: 5}
        """,
        PY,
    )
    record = served.tasks(summary.run_id)["server"]
    assert record.status == Status.FAILED
    assert record.error == "helper process was not ready after 5s (waiting for file never.txt)"
    assert_closed(served)


def test_a_helper_that_ended_by_itself_is_reported(served: Project) -> None:
    summary = served.run(
        f"""
        tasks:
          server:
            shell: ["${{{{ params.py }}}}", server.py]
            env: {{EXIT_AFTER: "2"}}
            background: true
            ready: {{log: '{LISTENING}'}}
          slow:
            needs: server
            shell: ["${{{{ params.py }}}}", "-c", "import time; time.sleep(5)"]
        """,
        PY,
    )
    assert summary.ok  # the helper task had succeeded; what needs it decides the run
    stopped = helper_events(served, summary.run_id)[-1]
    assert (stopped["event"], stopped["ended_early"], stopped["level"], stopped["exit_code"]) == (
        "helper_stopped", True, "warning", 0)
    assert "had already ended by itself" in stopped["message"]


def test_a_port_placeholder_has_to_give_a_port_number(served: Project) -> None:
    summary = served.run(
        """
        tasks:
          server:
            shell: ["${{ params.py }}", server.py]
            background: true
            ready: {port: "${{ params.port }}"}
        """,
        {**PY, "port": "eighty"},
    )
    record = served.tasks(summary.run_id)["server"]
    assert record.status == Status.FAILED and not (served.root / "starts").exists()
    assert record.error == "ready: port ${{ params.port }} gave 'eighty', expected a number from 1 to 65535"


# -- a ready file from an earlier run ------------------------------------------------------


def test_a_ready_file_of_an_earlier_run_does_not_count(served: Project) -> None:
    (served.root / "server.port").write_text("1", encoding="utf-8")
    summary = served.run(
        """
        tasks:
          server:
            shell: ["${{ params.py }}", server.py]
            env: {START_DELAY: "0.5"}
            background: true
            ready: {file: server.port}
          use:
            needs: server
            shell: ["${{ params.py }}", "-c", "import subprocess, sys; sys.exit(subprocess.call([sys.executable, 'use.py', open('server.port').read()]))"]
        """,
        PY,
    )
    assert summary.ok, served.tasks(summary.run_id)
    assert_closed(served)


def test_a_ready_file_that_the_helper_leaves_as_it_was_is_named_in_the_error(served: Project) -> None:
    kept = served.root / "kept.txt"
    kept.write_text("mine", encoding="utf-8")
    summary = served.run(
        """
        tasks:
          server:
            shell: ["${{ params.py }}", server.py]
            background: true
            ready: {file: kept.txt, timeout: 3}
        """,
        PY,
    )
    assert summary.tasks == {"server": Status.FAILED}
    error = served.tasks(summary.run_id)["server"].error
    assert error.startswith("helper process was not ready after 3s (waiting for ")
    assert error.endswith("; that file was there before the helper started, and the helper has not written it)")
    assert kept.read_text(encoding="utf-8") == "mine"  # never removed: it may be somebody's data


def test_a_ready_file_rewritten_with_the_same_text_counts(served: Project, tmp_path: Path) -> None:
    (served.root / "up").write_text("x", encoding="utf-8")
    code = "import time; time.sleep(0.3); open('up', 'w').write('x'); time.sleep(60)"
    task = Task(id="server", shell=(sys.executable, "-c", code), background=True,
                ready=Ready(file="up", timeout=30), grace_period=0)
    result, process = start_helper(task, env=dict(os.environ), cwd=served.root, log_path=tmp_path / "server.log",
                                   attempt=1, cancel=threading.Event())
    try:
        assert result.ok, result.error
        assert result.duration >= 0.3
    finally:
        if process is not None:
            process.kill()
            process.wait()


def start_one(project: Project, tmp_path: Path, shell: "str | tuple[str, ...]", ready: Ready) -> Any:
    """Start one helper, stop it again and return the result."""
    task = Task(id="server", shell=shell, background=True, ready=ready, grace_period=0)
    result, process = start_helper(task, env=dict(os.environ), cwd=project.root, log_path=tmp_path / "server.log",
                                   attempt=1, cancel=threading.Event())
    if process is not None:
        stop_process_tree(process, 0)
    return result


def test_ready_log_sees_plain_line_ends(project: Project, tmp_path: Path) -> None:
    # What print() writes on Windows; written as bytes, so that it is the same everywhere.
    code = (r"import sys, time; sys.stdout.buffer.write(b'url http://127.0.0.1:1/\r\nup\r\n');"
            " sys.stdout.flush(); time.sleep(60)")
    result = start_one(project, tmp_path, (sys.executable, "-c", code),
                       Ready(log=r"(?m)^url (?P<url>.*)$\nup$", timeout=10))
    assert result.ok, result.error
    assert result.output == {"url": "http://127.0.0.1:1/"}


@pytest.mark.skipif(os.name != "nt", reason="only cmd.exe stops at the first line")
def test_a_helper_command_with_several_lines_is_not_started_on_windows(project: Project, tmp_path: Path) -> None:
    result = start_one(project, tmp_path, "echo one > one.txt\necho two", Ready(log="two", timeout=10))
    assert not result.ok
    assert result.error.startswith("could not start process: 'shell' has more than one line")
    assert not (project.root / "one.txt").exists()


@pytest.mark.skipif(os.name != "nt", reason="only Windows starts batch files through cmd.exe")
def test_a_helper_batch_file_gets_no_value_it_would_run(project: Project) -> None:
    (project.root / "serve.cmd").write_bytes(b"@echo off\r\necho up %~1\r\nping -n 30 127.0.0.1 > nul\r\n")
    summary = project.run(
        """
        tasks:
          server:
            shell: [./serve.cmd, "${{ params.name }}"]
            background: true
            ready: {log: up, timeout: 20}
          use: {python: "steps:add", args: {a: 1, b: 1}, needs: server}
        """, {"name": "x&echo.x>PWNED.txt"})
    server = project.tasks(summary.run_id)["server"]
    assert server.status == Status.FAILED and "serve.cmd is a batch file" in server.error
    assert "PWNED" not in server.error and not (project.root / "PWNED.txt").exists()


@pytest.mark.skipif(os.name != "nt", reason="only Windows starts batch files through cmd.exe")
@pytest.mark.parametrize("folder", ["x&ver&y", "R&D", "plain"])
def test_a_helper_batch_file_starts_whatever_its_folder_is_called(
    project: Project, tmp_path: Path, folder: str
) -> None:
    (tmp_path / folder).mkdir()
    (tmp_path / folder / "serve.cmd").write_bytes(b"@echo off\r\necho up %~1\r\nping -n 30 127.0.0.1 > nul\r\n")
    result = start_one(project, tmp_path, (f"{folder}/serve.cmd", "here"), Ready(log=r"\A(?P<text>.*)\n", timeout=20))
    assert result.ok, result.error
    assert result.output == {"text": "up here"}


def test_a_line_of_an_earlier_start_does_not_make_a_helper_ready(project: Project, tmp_path: Path) -> None:
    """The first start ends and leaves a process behind, which then prints what `ready` waits for.

    Only on Windows: elsewhere that process is stopped, and the second start does not wait for it.
    """
    go, done = tmp_path / "go", tmp_path / "done"
    left = (f"import pathlib, time\nwhile not pathlib.Path({str(go)!r}).exists(): time.sleep(0.02)\n"
            f"print('old line' * 40 + '\\nlistening', flush=True)\npathlib.Path({str(done)!r}).touch()")
    first = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {left!r}]); sys.exit(1)"
    assert not start_one(project, tmp_path, (sys.executable, "-c", first), Ready(log="listening", timeout=20)).ok
    second = (f"import pathlib, time\npathlib.Path({str(go)!r}).touch()\n"
              f"deadline = time.monotonic() + LIMIT\n"
              f"while not pathlib.Path({str(done)!r}).exists() and time.monotonic() < deadline: time.sleep(0.02)\n"
              "print('my own line: listening', flush=True)\ntime.sleep(60)")
    second = second.replace("LIMIT", "20" if os.name == "nt" else "0")
    result = start_one(project, tmp_path, (sys.executable, "-c", second),
                       Ready(log=r"(?m)^(?P<line>.*listening)$", timeout=40))
    assert result.ok, result.error
    assert result.output == {"line": "my own line: listening"}


# -- resume ----------------------------------------------------------------------------


def test_a_resume_starts_the_helper_again_for_the_tasks_that_run(served: Project) -> None:
    workflow = served.load(
        f"""
        tasks:
          server:
            shell: ["${{{{ params.py }}}}", server.py]
            background: true
            ready: {{log: '{LISTENING}'}}
          use:
            needs: server
            shell: ["${{{{ params.py }}}}", use.py, "${{{{ tasks.server.output.port }}}}", go]
        """
    )
    engine = served.engine()
    first = engine.run(workflow, PY)
    assert first.tasks == {"server": Status.SUCCESS, "use": Status.FAILED}
    first_port = assert_closed(served)

    (served.root / "go").write_text("x", encoding="utf-8")
    second = engine.resume(first.run_id)
    assert second.ok, served.tasks(first.run_id)
    assert (served.root / "starts").read_text() == "xx"
    assert_closed(served)
    resumed = next(event for event in served.events(first.run_id) if event["event"] == "run_resumed")
    assert sorted(resumed["rerun"]) == ["server", "use"]
    assert [event["event"] for event in helper_events(served, first.run_id)] == [
        "helper_started", "helper_stopped", "helper_started", "helper_stopped"]
    assert isinstance(first_port, int)


def test_a_resume_leaves_a_helper_alone_that_nothing_needs_any_more(served: Project) -> None:
    workflow = served.load(
        f"""
        tasks:
          server:
            shell: ["${{{{ params.py }}}}", server.py]
            background: true
            ready: {{log: '{LISTENING}'}}
          use:
            needs: server
            shell: ["${{{{ params.py }}}}", use.py, "${{{{ tasks.server.output.port }}}}"]
          unrelated:
            shell: ["${{{{ params.py }}}}", "-c", "import pathlib, sys; sys.exit(not pathlib.Path('go').exists())"]
        """
    )
    engine = served.engine()
    first = engine.run(workflow, PY)
    assert first.tasks == {"server": Status.SUCCESS, "use": Status.SUCCESS, "unrelated": Status.FAILED}
    (served.root / "go").write_text("x", encoding="utf-8")
    assert engine.resume(first.run_id).ok
    assert (served.root / "starts").read_text() == "x"
    assert len(helper_events(served, first.run_id)) == 2


def test_a_resume_starts_the_helper_for_a_kept_task_that_is_run_again(served: Project) -> None:
    """`use` succeeded, but `optional` above it was skipped and runs now, so `use` is repeated."""
    workflow = served.load(
        f"""
        tasks:
          server:
            shell: ["${{{{ params.py }}}}", server.py]
            background: true
            ready: {{log: '{LISTENING}'}}
          optional:
            when: params.go
            shell: ["${{{{ params.py }}}}", "-c", "pass"]
          use:
            needs: [server, optional]
            shell: ["${{{{ params.py }}}}", use.py, "${{{{ tasks.server.output.port }}}}"]
          gate:
            shell: ["${{{{ params.py }}}}", "-c", "import sys; sys.exit(sys.argv[1] != 'true')", "${{{{ params.go }}}}"]
        """
    )
    engine = served.engine()
    first = engine.run(workflow, {**PY, "go": False})
    assert first.tasks == {"server": Status.SUCCESS, "optional": Status.SKIPPED, "use": Status.SUCCESS,
                           "gate": Status.FAILED}
    second = engine.resume(first.run_id, params={"go": True})
    assert second.ok, served.tasks(first.run_id)
    assert (served.root / "starts").read_text() == "xx"
    reset = [event for event in served.events(first.run_id) if event["event"] == "tasks_reset"]
    assert [event["rerun"] for event in reset] == [["use"]]
    assert_closed(served)


# The resumed tasks reach the helper only through `middle`, which succeeded and is kept.
CHAIN = """
tasks:
  server:
    shell: ["${{ params.py }}", "${{ params.server }}"]
    env: {START_DELAY: "1"}
    background: true
    ready: {file: server.port, timeout: 30}
  middle:
    needs: server
    shell: ["${{ params.py }}", "-c", "pass"]
  gate:
    needs: middle
    shell: ["${{ params.py }}", "-c", "import pathlib, sys; sys.exit(not pathlib.Path('go').exists())"]
  use:
    needs: gate
    shell: ["${{ params.py }}", "-c", "import subprocess, sys; sys.exit(subprocess.call([sys.executable, 'use.py', open('server.port').read()]))"]
"""


def test_a_resumed_task_waits_for_the_helper_above_a_kept_task(served: Project) -> None:
    workflow = served.load(CHAIN)
    engine = served.engine()
    params = {**PY, "server": "server.py"}
    first = engine.run(workflow, params)
    assert first.tasks == {"server": Status.SUCCESS, "middle": Status.SUCCESS, "gate": Status.FAILED,
                           "use": Status.UPSTREAM_FAILED}
    (served.root / "go").write_text("x", encoding="utf-8")
    second = engine.resume(first.run_id)
    assert second.ok, served.tasks(first.run_id)
    resumed = [(event["event"], event["task"]) for event in served.events(first.run_id)
               if event["event"] in ("helper_started", "task_started")]
    assert resumed[-3:] == [("helper_started", "server"), ("task_started", "gate"), ("task_started", "use")]
    assert ("task_started", "middle") not in resumed[3:]
    assert_closed(served)


def test_a_helper_that_fails_on_resume_blocks_the_tasks_below_a_kept_task(served: Project) -> None:
    workflow = served.load(CHAIN + """
  cleanup:
    needs: middle
    trigger: always
    shell: ["${{ params.py }}", "-c", "pass"]
  alarm:
    needs: gate
    trigger: on_failure
    shell: ["${{ params.py }}", "-c", "open('alarm', 'a').write('x')"]
""")
    engine = served.engine()
    first = engine.run(workflow, {**PY, "server": "server.py"})
    assert first.tasks["middle"] == first.tasks["cleanup"] == first.tasks["alarm"] == Status.SUCCESS
    (served.root / "go").write_text("x", encoding="utf-8")
    second = engine.resume(first.run_id, params={"server": "missing.py"})
    assert second.tasks == {"server": Status.FAILED, "middle": Status.SUCCESS, "gate": Status.UPSTREAM_FAILED,
                            "use": Status.UPSTREAM_FAILED, "cleanup": Status.SUCCESS, "alarm": Status.SUCCESS}
    assert served.tasks(first.run_id)["gate"].error == "upstream failed: server"
    third = engine.resume(first.run_id, params={"server": "server.py"})
    assert third.ok, served.tasks(first.run_id)
    assert_closed(served)


# -- interrupting ------------------------------------------------------------------------

HOLD_WORKFLOW = f"""
tasks:
  server:
    shell: ["${{{{ params.py }}}}", server.py]
    background: true
    ready: {{log: '{LISTENING}'}}
  hold:
    needs: server
    shell: ["${{{{ params.py }}}}", "-c", "import pathlib, time; pathlib.Path('holding').write_text('x'); [time.sleep(0.02) for _ in iter(lambda: pathlib.Path('release').exists(), True)]", "${{{{ tasks.server.output.port }}}}"]
    timeout: 120
"""

if os.name == "nt":
    # The only signal one Windows process can send another without killing it outright.
    STOP_SIGNALS = ["CTRL_BREAK_EVENT"]
else:
    STOP_SIGNALS = ["SIGINT", "SIGTERM"]


@pytest.mark.parametrize("name", STOP_SIGNALS)
def test_interrupting_a_run_stops_its_helper_and_resume_starts_it_again(served: Project, name: str) -> None:
    served.write(HOLD_WORKFLOW)
    # SIGINT is ignored in processes started from a background shell job; undo that.
    code = ("import signal, sys; signal.signal(signal.SIGINT, signal.default_int_handler);"
            "from flowrunner.cli import main; sys.exit(main(sys.argv[1:]))")
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0  # type: ignore[attr-defined]
    runner = subprocess.Popen(
        [sys.executable, "-c", code, "run", "workflow.yml", "--json", "--param", f"py={sys.executable}",
         "--state-dir", str(served.state_dir)],
        cwd=served.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        creationflags=flags,
    )
    try:
        wait_for((served.root / "holding").exists, "the task below the helper", seconds=60)
        port = int((served.root / "server.port").read_text())
        assert is_open(port)
        runner.send_signal(getattr(signal, name))
        out, err = runner.communicate(timeout=60)
    finally:
        if runner.poll() is None:
            runner.kill()
            runner.communicate()

    assert runner.returncode == 130, out + err
    assert err.strip().splitlines()[-1] == "interrupted"
    wait_for(lambda: not is_open(port), "the helper's port to close", seconds=10)
    report = json.loads(out)  # with --json the caller still learns which run to resume
    assert report["status"] == "failed"
    assert {task["id"]: task["status"] for task in report["tasks"]} == {"server": "success", "hold": "failed"}
    events = [event["event"] for event in served.events(report["id"])]
    assert events.index("run_interrupted") < events.index("helper_stopped") < events.index("run_finished")

    (served.root / "release").write_text("x", encoding="utf-8")
    assert served.engine().resume(report["id"]).ok
    assert (served.root / "starts").read_text() == "xx"
    assert_closed(served)


def test_ctrl_c_while_a_helper_is_starting_stops_it(served: Project, tmp_path: Path) -> None:
    task = Task(id="server", shell=(sys.executable, "server.py"), background=True,
                ready=Ready(file="never.txt", timeout=60))
    cancel = threading.Event()

    def cancel_once_it_listens() -> None:
        wait_for((served.root / "server.port").exists, "the helper to listen", seconds=60)
        cancel.set()

    threading.Thread(target=cancel_once_it_listens, daemon=True).start()
    result, process = start_helper(task, env=dict(os.environ), cwd=served.root, log_path=tmp_path / "server.log",
                                   attempt=1, cancel=cancel)
    assert process is None
    assert (result.ok, result.cancelled, result.error) == (False, True, "cancelled")
    assert_closed(served)


def test_a_second_ctrl_c_ends_the_patience_with_helpers(served: Project, tmp_path: Path,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    helpers = _Helpers()
    for task_id in ("one", "two"):
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        helpers.add(task_id, process, 30.0)
    asked: list[int] = []
    killed: list[int] = []
    real_kill = engine_module.kill_process_tree

    def impatient(process: "subprocess.Popen[bytes]", grace: float) -> None:
        asked.append(process.pid)
        raise KeyboardInterrupt

    def kill(process: "subprocess.Popen[bytes]") -> None:
        killed.append(process.pid)
        real_kill(process)

    monkeypatch.setattr(engine_module, "stop_process_tree", impatient)
    monkeypatch.setattr(engine_module, "kill_process_tree", kill)
    with EventLog(tmp_path / "events.jsonl", "run") as log:
        served.engine()._stop_helpers(helpers, helpers.ids(), log, "test")  # must not raise
    assert len(asked) == 1 and len(killed) == 2  # the first was asked nicely, then both were killed
    assert helpers.ids() == []


# -- validation --------------------------------------------------------------------------


def problems(task: dict) -> list[str]:
    with pytest.raises(WorkflowError) as caught:
        parse_workflow({"tasks": {"t": task}})
    return caught.value.problems


def test_background_and_ready_are_validated() -> None:
    assert problems({"shell": "x", "background": "yes"}) == ["task 't': 'background' must be true or false"]
    assert problems({"python": "m:f", "background": True}) == ["task 't': 'background' is only valid for shell steps"]
    assert problems({"shell": "x", "ready": {"port": 80}}) == [
        "task 't': 'ready' is only valid together with 'background: true'"]
    combined = problems({"shell": "x", "background": True, "timeout": 5, "capture": "json", "produces": "f"})
    assert [problem.split(":")[1].strip() for problem in combined] == [
        "'timeout' cannot be combined with 'background", "'capture' cannot be combined with 'background",
        "'produces' cannot be combined with 'background"]

    def ready(spec: object) -> list[str]:
        return problems({"shell": "x", "background": True, "ready": spec})

    assert ready("port 80") == ["task 't': 'ready' must be a mapping with one of 'port', 'file', 'log' and 'http'"]
    assert ready({"prot": 80}) == ["task 't': ready: unknown key 'prot'"]
    assert ready({"port": 80, "file": "f"}) == [
        "task 't': ready: only one of 'port', 'file', 'log' and 'http' may be given, got port, file"]
    assert ready({"log": "x", "http": "http://127.0.0.1:1/"}) == [
        "task 't': ready: only one of 'port', 'file', 'log' and 'http' may be given, got log, http"]
    for bad in ("127.0.0.1:8000", "ftp://127.0.0.1/", "http://", "http:///healthz", 8000, "", "http://127.0.0.1:x/",
                "http://exa mple/"):
        assert ready({"http": bad}) == [
            "task 't': ready: 'http' must be an address starting with http:// or https://"
            " or a ${{ ... }} placeholder"], bad
    assert ready({"http": "http://127.0.0.1:8000/", "host": "localhost"}) == [
        "task 't': ready: 'host' is only used together with 'port'"]
    assert ready({"http": "http://127.0.0.1:${{ tasks.other.output.port }}/"}) == [
        "task 't': 'ready: http' refers to task 'other', which is not defined"]
    for bad in (0, 65536, True, "80", 8.5):
        assert ready({"port": bad}) == [
            "task 't': ready: 'port' must be a number from 1 to 65535 or a ${{ ... }} placeholder"], bad
    assert ready({"file": "f", "host": "localhost"}) == ["task 't': ready: 'host' is only used together with 'port'"]
    assert ready({"port": 80, "host": ""}) == ["task 't': ready: 'host' must be a host name or address"]
    assert ready({"file": 5}) == ["task 't': ready: 'file' must be a file path"]
    assert ready({"log": "("})[0].startswith("task 't': ready: 'log' is not a valid regular expression: ")
    assert ready({"log": 5}) == ["task 't': ready: 'log' must be a regular expression"]
    assert ready({"port": 80, "timeout": 0}) == ["task 't': ready: 'timeout' must be a number > 0"]

    task = parse_workflow({"tasks": {"t": {"shell": "x", "background": True, "grace_period": 1, "retries": 2,
                                           "ready": {"port": 8080, "host": "localhost", "timeout": 5}}}}).tasks["t"]
    assert task.background and task.ready == Ready(port=8080, host="localhost", timeout=5.0)
    polled = parse_workflow({"tasks": {"t": {"shell": "x", "background": True,
                                             "ready": {"http": "https://localhost:8443/healthz"}}}}).tasks["t"]
    assert polled.ready == Ready(http="https://localhost:8443/healthz")
    assert polled.ready.describe() == "GET https://localhost:8443/healthz to answer with a 2xx status"
    plain = parse_workflow({"tasks": {"t": {"shell": "x", "background": True}}}).tasks["t"]
    assert plain.ready is None and Ready().describe() == "the process to start"
    assert not parse_workflow({"tasks": {"t": {"shell": "x", "background": False}}}).tasks["t"].background
