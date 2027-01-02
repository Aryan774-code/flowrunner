# Running flowrunner from another program, and other programs from flowrunner

This page is the contract for programs that start flowrunner and read what it
prints. The JSON shapes and exit codes described here will not change within
0.4.x (see [Stability](../README.md#stability)). The second half shows how a
workflow drives other command-line programs: captured JSON output, exit
codes that count as success, values passed on to later tasks, helper
processes and expected output files.

Everything else is in the [reference](reference.md).

## The rules

- A command with `--json` writes **one JSON document and nothing else** to
  standard output. Progress, warnings and error messages go to standard
  error. `--quiet` turns the progress lines off.
- Every JSON object carries `"schema_version": 1`. The number changes only
  when a field is removed or changes its meaning. New fields may be added
  without a new number, so ignore fields you do not know.
- When a command fails before there is a result (exit code 2), standard
  output is empty, with one exception: `validate --json` prints the problems
  it found.
- Text output without `--json` is for people and is not part of the contract.

| Command | Prints |
| --- | --- |
| `flowrunner run FILE --json` | a [run report](#run-report) |
| `flowrunner resume RUN_ID --json` | a run report |
| `flowrunner status RUN_ID --json` | a run report |
| `flowrunner status --json` | a list of run reports, newest first (`[]` when there are none) |
| `flowrunner validate FILE --json` | a [plan](#plan) |
| `flowrunner prune ... --json` | a [prune report](#prune-report) |

`logs` and `schedule` have no JSON mode. `logs` prints task output as it was
written, in UTF-8 when it goes to a file or a pipe; `schedule` runs until it is stopped. To read what a scheduled run
did, use `status --json`.

## Exit codes

| Code | Name | When |
| --- | --- | --- |
| 0 | success | the run succeeded; the workflow is valid; the command had nothing to complain about |
| 1 | partial result | the run finished as `failed`: at least one task failed or could not run. With `--json` the run report is still printed and says which |
| 2 | bad usage or input error | unknown option or missing argument; workflow file missing or invalid; unknown run or task; a run that another process is executing; an unusable state database. Nothing ran |
| 130 | interrupted | Ctrl+C, SIGTERM or SIGHUP, or Ctrl+Break on Windows. Tasks and helper processes were stopped. With `--json` the run report is still printed, so the caller knows which run to resume |

Bad usage and input errors share code 2, as they did in 0.3.0; the message on
standard error tells them apart.

## Run report

Printed by `run --json`, `resume --json` and `status RUN_ID --json`, and
returned by the [Python functions](#from-python).

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | integer | `1` |
| `id` | string | run id, for `resume`, `status` and `logs` |
| `workflow` | string | name of the workflow |
| `workflow_path` | string or null | absolute path of the workflow file |
| `status` | string | `success`, `failed`, `running`, `pending` or `interrupted` |
| `params` | object | the run parameters: defaults merged with `--param` |
| `created_at` | string | ISO 8601 time in UTC |
| `started_at` | string or null | when this run, or its latest resume, started |
| `finished_at` | string or null | when it ended; null while it runs |
| `resumes` | integer | how often the run was resumed |
| `tasks` | list | one object per task, in the order of the workflow file |

Each task:

| Field | Type | Meaning |
| --- | --- | --- |
| `id` | string | task id |
| `status` | string | `success`, `failed`, `skipped`, `upstream_failed`, `pending`, `running` or `interrupted` |
| `attempts` | integer | attempts made since the task was last started or resumed; 0 if it never ran |
| `exit_code` | integer or null | exit code of the last attempt; null if nothing ran to an end, and for a helper process. Not 0 for a `success` that ended with another of its [`ok_exit_codes`](#exit-codes-that-count-as-success-ok_exit_codes) |
| `duration` | number or null | seconds, all attempts and waits together |
| `error` | string or null | why the task failed or did not run |
| `output` | any JSON value | return value of a Python step, captured standard output of a shell step (`capture`), named groups of `ready: {log: ...}`; null otherwise |

After `run` and `resume` the status is `success` or `failed`. `running`,
`pending` and `interrupted` only appear in `status`, for a run that is being
executed or has lost its runner.

`flowrunner resume 20261229-144901-f4d460 --param python=python3 --json`, after a
first attempt with an interpreter that does not exist (exit code 0):

<!-- example: run-report -->
```json
{
  "schema_version": 1,
  "id": "20261229-144901-f4d460",
  "workflow": "multi_tool",
  "workflow_path": "/home/you/project/examples/multi_tool.yml",
  "status": "success",
  "params": {
    "python": "python3",
    "out": "output/multi_tool"
  },
  "created_at": "2026-12-29T14:49:01.601+00:00",
  "started_at": "2026-12-29T14:49:01.733+00:00",
  "finished_at": "2026-12-29T14:49:02.073+00:00",
  "resumes": 1,
  "tasks": [
    {
      "id": "site",
      "status": "success",
      "attempts": 1,
      "exit_code": null,
      "duration": 0.102,
      "error": null,
      "output": {
        "port": "37191"
      }
    },
    {
      "id": "scrape",
      "status": "success",
      "attempts": 1,
      "exit_code": 0,
      "duration": 0.104,
      "error": null,
      "output": {
        "schema_version": 1,
        "pages_fetched": 4,
        "items": 3,
        "output": "output/multi_tool/items.jsonl"
      }
    },
    {
      "id": "summarise",
      "status": "success",
      "attempts": 1,
      "exit_code": 0,
      "duration": 0.035,
      "error": null,
      "output": {
        "schema_version": 1,
        "items": 3,
        "total": 159.75,
        "names": [
          "anvil",
          "lantern",
          "rope"
        ]
      }
    },
    {
      "id": "digest",
      "status": "success",
      "attempts": 1,
      "exit_code": 0,
      "duration": 0.035,
      "error": null,
      "output": null
    }
  ]
}
```

The first attempt, `flowrunner run examples/multi_tool.yml --param python=no-such-interpreter --json`,
ended with exit code 1 and this report:

<!-- example: run-report -->
```json
{
  "schema_version": 1,
  "id": "20261229-144901-f4d460",
  "workflow": "multi_tool",
  "workflow_path": "/home/you/project/examples/multi_tool.yml",
  "status": "failed",
  "params": {
    "python": "no-such-interpreter",
    "out": "output/multi_tool"
  },
  "created_at": "2026-12-29T14:49:01.601+00:00",
  "started_at": "2026-12-29T14:49:01.602+00:00",
  "finished_at": "2026-12-29T14:49:01.610+00:00",
  "resumes": 0,
  "tasks": [
    {
      "id": "site",
      "status": "failed",
      "attempts": 1,
      "exit_code": null,
      "duration": 0.002,
      "error": "could not start process: [Errno 2] No such file or directory: 'no-such-interpreter'",
      "output": null
    },
    {
      "id": "scrape",
      "status": "upstream_failed",
      "attempts": 0,
      "exit_code": null,
      "duration": null,
      "error": "upstream failed: site",
      "output": null
    },
    {
      "id": "summarise",
      "status": "upstream_failed",
      "attempts": 0,
      "exit_code": null,
      "duration": null,
      "error": "upstream failed: scrape",
      "output": null
    },
    {
      "id": "digest",
      "status": "upstream_failed",
      "attempts": 0,
      "exit_code": null,
      "duration": null,
      "error": "upstream failed: scrape, summarise",
      "output": null
    }
  ]
}
```

Standard error had the progress lines:

```
[20:19:01] run                started multi_tool (20261229-144901-f4d460): 4 task(s), max_parallel=4
[20:19:01] site               started (attempt 1/1)
[20:19:01] site               ERROR: failed: could not start process: [Errno 2] No such file or directory: 'no-such-interpreter'
[20:19:01] scrape             WARNING: not run: upstream failed (site)
[20:19:01] summarise          WARNING: not run: upstream failed (scrape)
[20:19:01] digest             WARNING: not run: upstream failed (scrape, summarise)
[20:19:01] run                ERROR: finished: failed (1 failed, 3 upstream_failed) in 0.01s
```

## Plan

Printed by `validate --json` for a valid file (exit code 0).

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | integer | `1` |
| `valid` | boolean | `true` |
| `path` | string | the workflow file; absolute when the file is valid |
| `workflow` | string | name of the workflow |
| `max_parallel` | integer | tasks that may run at once |
| `schedule` | object or null | the `schedule` block |
| `params` | object | default parameters |
| `levels` | list of lists of strings | task ids by level: every task of a level can start once the levels before it have ended |
| `tasks` | list | one object per task, in the order of the file |

Each task: `id`, `kind` (`shell` or `python`), `needs` (list of ids),
`trigger`, `background` (boolean), `capture` (`json`, `text` or null),
`produces` (list of paths as written, placeholders not filled in) and
`ok_exit_codes` (list of integers, `[0]` unless the task says otherwise; new
in 0.4.1).

`flowrunner validate examples/multi_tool.yml --json`:

<!-- example: plan -->
```json
{
  "schema_version": 1,
  "valid": true,
  "path": "/home/you/project/examples/multi_tool.yml",
  "workflow": "multi_tool",
  "max_parallel": 4,
  "schedule": null,
  "params": {
    "python": "python",
    "out": "output/multi_tool"
  },
  "levels": [
    [
      "site"
    ],
    [
      "scrape"
    ],
    [
      "summarise"
    ],
    [
      "digest"
    ]
  ],
  "tasks": [
    {
      "id": "site",
      "kind": "shell",
      "needs": [],
      "trigger": "all_success",
      "background": true,
      "capture": null,
      "produces": [],
      "ok_exit_codes": [
        0
      ]
    },
    {
      "id": "scrape",
      "kind": "shell",
      "needs": [
        "site"
      ],
      "trigger": "all_success",
      "background": false,
      "capture": "json",
      "produces": [
        "${{ params.out }}/items.jsonl"
      ],
      "ok_exit_codes": [
        0
      ]
    },
    {
      "id": "summarise",
      "kind": "shell",
      "needs": [
        "scrape"
      ],
      "trigger": "all_success",
      "background": false,
      "capture": "json",
      "produces": [],
      "ok_exit_codes": [
        0
      ]
    },
    {
      "id": "digest",
      "kind": "shell",
      "needs": [
        "scrape",
        "summarise"
      ],
      "trigger": "all_success",
      "background": false,
      "capture": null,
      "produces": [
        "${{ params.out }}/digest.md"
      ],
      "ok_exit_codes": [
        0
      ]
    }
  ]
}
```

For an invalid file the exit code is 2, the message goes to standard error
and standard output has the problems as data:

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | integer | `1` |
| `valid` | boolean | `false` |
| `path` | string | the file as it was given |
| `problems` | list of strings | one entry per problem, the same texts as in the message |

`flowrunner validate bad.yml --json`:

<!-- example: problems -->
```json
{
  "schema_version": 1,
  "valid": false,
  "path": "bad.yml",
  "problems": [
    "task 'a': 'capture' must be one of json, text"
  ]
}
```

## Prune report

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | integer | `1` |
| `dry_run` | boolean | whether `--dry-run` was given |
| `removed` | list of strings | ids of the runs that were removed, or would be |
| `skipped` | list of strings | ids of runs that are being executed and were left alone |
| `kept` | integer | runs that remain |
| `problems` | list of strings | run directories that could not be deleted, usually because a program has a file in them open. The run is still recorded and not in `removed`, and the next `prune` tries again. In the rare case that only the empty directory is left, the run is in `removed` too |

`flowrunner prune --keep 1 --dry-run --json`:

<!-- example: prune-report -->
```json
{
  "schema_version": 1,
  "dry_run": true,
  "removed": [
    "20261229-144901-f4d460"
  ],
  "skipped": [],
  "kept": 1,
  "problems": []
}
```

## Stopping a run from another program

Send the signal and wait for flowrunner to exit; it stops its tasks and
helper processes first, records the run as `failed` and exits with 130. The
run can then be resumed.

| Platform | How |
| --- | --- |
| Linux, macOS | SIGINT or SIGTERM: `process.send_signal(signal.SIGINT)` or `process.terminate()` |
| Windows | start flowrunner with `creationflags=subprocess.CREATE_NEW_PROCESS_GROUP` and send `process.send_signal(signal.CTRL_BREAK_EVENT)` |

Do not kill flowrunner outright (SIGKILL, or `terminate()` and `kill()` on
Windows, which are the same thing there). It cannot clean up then: the tasks
and helper processes it started keep running, and nothing records how they
ended. `status` shows such a run as `interrupted`, and `resume` continues it,
but a helper process left over from the killed runner is still there and may
hold the port the new one wants. Stop it yourself before resuming; with
`ready: {port: ...}` or `ready: {http: ...}` the resumed run fails as long as
it answers.

## From Python

```python
from flowrunner import run_workflow, resume_run, get_run

report = run_workflow("examples/multi_tool.yml", {"python": "python3"}, state_dir=".flowrunner")
if report["status"] != "success":
    report = resume_run(report["id"], state_dir=".flowrunner")
print(get_run(report["id"], state_dir=".flowrunner")["tasks"][1]["output"])
```

| Function | Does |
| --- | --- |
| `run_workflow(workflow, params=None, *, state_dir=".flowrunner", max_parallel=None, console=None)` | runs a workflow file (or a loaded `Workflow`) and waits for it |
| `resume_run(run_id, params=None, *, state_dir=".flowrunner", max_parallel=None, console=None)` | continues a failed or interrupted run |
| `get_run(run_id, *, state_dir=".flowrunner")` | reads a stored run |

Each returns a run report as a dictionary. A run that fails is not an
exception. `console` takes a text stream such as `sys.stderr` for the
progress lines; nothing is printed without it. Errors are
`flowrunner.WorkflowError` (invalid file) and other subclasses of
`flowrunner.FlowrunnerError` (unknown run, a run that already succeeded, a run
that is being executed); an interrupt is a `KeyboardInterrupt`.
`FLOWRUNNER_HOME` is not read: pass `state_dir`.

## Running other programs from a workflow

The bundled [`examples/multi_tool.yml`](../examples/multi_tool.yml) uses
everything below with four small stand-in programs; the reports above are
from it. A smaller workflow with the same parts:

```yaml
name: fetch_and_report
params:
  out: build

tasks:
  site:                                   # a helper process
    shell: [python, -m, http.server, "8765", --bind, 127.0.0.1]
    background: true
    ready: {port: 8765, timeout: 30}

  scrape:                                 # prints JSON, which becomes its output
    needs: site
    shell: [scraper, --url, "http://127.0.0.1:8765", --out, "${{ params.out }}/items.jsonl", --json]
    capture: json
    produces: "${{ params.out }}/items.jsonl"

  report:                                 # gets a field of that output as an argument
    needs: scrape
    shell: [reporter, --items, "${{ tasks.scrape.output.items }}", --out, "${{ params.out }}/report.md"]
    produces: ["${{ params.out }}/report.md"]
```

### Captured output: `capture`

`capture: json` on a shell step sends its standard output to
`runs/<run-id>/<task>.stdout` instead of the log. When the step has ended
with exit code 0 (or another of its
[`ok_exit_codes`](#exit-codes-that-count-as-success-ok_exit_codes)), the
file is read as one JSON document (UTF-8), and that
value is the task's `output`: in the run report, in `when` conditions, in the
`context["outputs"]` of Python steps and in placeholders. The task fails,
with the reason as its error, if the output is empty, is not valid JSON
(`NaN` and `Infinity` are not), is not UTF-8 or is larger than 16 MiB.
While the step runs, the file has a number at the end of its name
(`<task>.stdout.1`). On Windows that file stays as long as a process the step
left behind has it open.

`capture: text` keeps standard output as a string instead: decoded as UTF-8
(bytes that are not are replaced), line ends as `\n`, without the line break
at the end.

Standard error still goes to the task's log, so let the program print its
progress there. Standard output is copied to the log when the step has ended,
after everything standard error wrote. A step that fails has no output; its
error is `exit code N`, with the last line of standard error if there is one,
and `(standard output was not read; see the task's log)`.

On Windows a program may write another encoding than UTF-8 to a file. JSON
written with ASCII escapes (the default of Python's `json.dumps`) is safe
everywhere; otherwise set `PYTHONUTF8: "1"` or the program's own option in
the task's `env`.

### Exit codes that count as success: `ok_exit_codes`

Some tools have an exit code for "finished, the result is complete, but look
at it", and print their whole JSON all the same. By default every code but 0
fails the task, and a failed task has no output. `ok_exit_codes` names the
codes that count as success:

```yaml
tasks:
  invoices:
    shell: [invoice-extract, invoices/, --json, --quiet]
    capture: json
    ok_exit_codes: [0, 3]                 # 3: partial result, the JSON says which files failed

  review:
    needs: invoices
    when: tasks.invoices.output.status == "partial"
    shell: [notify, "${{ tasks.invoices.output.failed }} invoice(s) need a look"]
```

- With one of the listed codes the step is a `success`: `capture` reads its
  standard output and `produces` is checked, exactly as after exit code 0.
- The run report keeps the real code: `"status": "success", "exit_code": 3`.
  The progress line says `success in 0.10s (exit code 3)`, and the
  `task_succeeded` event has `exit_code`. Whether a partial result is good
  enough is for the tasks below to decide, from the output (`when`) or from
  `tasks.ID.status`; flowrunner does not pass the exit code on by itself.
- Any other code fails the attempt, and `retries` applies to it.
- The list replaces the default: with `ok_exit_codes: [3]`, exit code 0 is a
  failure (`exit code 0, which is not in 'ok_exit_codes' (3)`).
- A non-empty list of integers from 0 to 255, for shell steps only, and not
  together with `background: true`. `validate --json` shows it for every
  task (`[0]` unless the file says otherwise).

The bundled [`examples/partial_result.yml`](../examples/partial_result.yml)
runs a stand-in tool that ends with exit code 3.

### Passing values on: `${{ ... }}`

A placeholder is replaced when the task is about to start:

| Placeholder | Value |
| --- | --- |
| `${{ params.NAME }}` | a run parameter |
| `${{ tasks.ID.output }}` | the output of an upstream task |
| `${{ tasks.ID.output.FIELD }}`, `${{ tasks.ID.output.list[0].name }}` | part of it |
| `${{ tasks["my-task"].output.FIELD }}` | an id or key with a hyphen has to be quoted |
| `${{ tasks.ID.status }}`, `${{ tasks.ID.attempts }}` | state of an upstream task |

Placeholders are filled in in `shell` (the string, or each item of the list),
in the values of the task's `env`, in `cwd`, in `produces` and in
`ready: {port: ..., file: ..., http: ...}`. They are not filled in anywhere else: not in
`when` (which reads the same values without the braces), not in `args` (a
Python step gets them through `context`) and not in the top-level `env`.

- A string is inserted as it is, anything else as JSON: `true`, `5`,
  `["a", "b"]`.
- A placeholder without a value fails the task before anything is started:
  `cannot fill in ${{ tasks.scrape.output.port }}: it has no value`. That is
  the case for a missing key, an index beyond the end, and a task that was
  skipped or produced no output.
- Only upstream tasks can be read. `validate` rejects a placeholder that
  names a task which is not in `needs`, directly or through other tasks, and
  one that is not a plain reference: there are no operators and no functions.
- `when` is decided first. A task that is skipped does not need its values.
- Write `$${{` for a literal `${{`.
- In an argument list a value is exactly one argument, whatever it contains,
  unless the program is a batch file on Windows (see below). In a `shell` *string* the value becomes part of a command line
  that a shell reads, so a value with spaces or shell syntax is split or run.
  Use the list form for anything that comes from another program.
- On Windows a `.cmd` or `.bat` program is run by `cmd.exe`, which could run a part
  of a value as a command. An item of the list that had a placeholder fails the
  task before anything is started when it has a line break or one of
  `& | < > ^ % " )` in it. The message names the task and the placeholder, not the
  value. Such a file also splits an argument without spaces at `,`, `;` and `=`.
  Start the real `.exe` or `python` instead: `[node, path/to/cli.js, ...]`, not
  `[tool.cmd, ...]`.
  The folder of the file may have any name (`R&D`, `app (1)`), with one
  exception: when its path has the name of an environment variable between two
  `%` signs in it, `cmd.exe` would put the value there, so the task fails before
  anything is started.

### Helper processes: `background`

`background: true` starts the command and leaves it running. The task
becomes `success` as soon as the helper can be used, and the tasks that need
it start. `ready` says how to tell:

| `ready` | The helper is ready when |
| --- | --- |
| `port: 8765` | a TCP connection to that port can be opened (on `host`, default `127.0.0.1`) |
| `file: PATH` | the file exists (relative to the task's `cwd`) |
| `log: REGEX` | the regular expression matches what the helper has printed so far (lines end in `\n`, on Windows too). Its named groups become the task's output, as strings: `log: 'port (?P<port>\d+)'` gives `${{ tasks.site.output.port }}` |
| `http: URL` | a GET request to the address (`http://` or `https://`) is answered with a 2xx status: `http: "http://127.0.0.1:8765/healthz"` (new in 0.4.1) |
| (nothing) | it has started and is still running 0.3 seconds later |

`timeout` (default 30 seconds) is how long to wait. If the helper ends before
it is ready, or is not ready in time, the attempt fails (the helper is
stopped) and `retries` applies.

`port` and `http` only show that something answers there, not that it is the
helper. So flowrunner looks once before it starts the helper: if the port
already accepts a connection, or the address already gives a 2xx answer, the
helper is not started and the attempt fails with `helper process was not
started: port 8765 on 127.0.0.1 is already in use by another program`. A
program that takes the port in the moment after that look is not noticed.
`log` does not depend on the port, and with a helper that picks a free port
itself (`--port 0`) nothing can collide. (Up to version 0.4.1 there was no such
look, and a leftover server was taken for the helper.)

`http` is for a service that listens before it can answer. The address is
asked as it is written, about ten times a second, each request waiting up to
2 seconds; anything but a 2xx answer (a refused connection, a 503, a
certificate that cannot be verified) means "not yet". Redirects are followed,
proxy settings from the environment are not used, and nothing is sent but the
GET.

**When it is stopped.** As soon as every task that needs it, directly or
through other tasks, has ended, in whatever state: also when the last of them
was skipped or not run. A helper that no task needs is stopped when the run
ends. In every case it is stopped before flowrunner exits: when a task failed,
when the run was interrupted with Ctrl+C or a signal, and when flowrunner itself
runs into an error. The exception is flowrunner being killed outright, see
[above](#stopping-a-run-from-another-program).

**How.** On Linux and macOS the helper runs in a process group of its own;
the group gets SIGTERM, then `grace_period` seconds (default 5), then
SIGKILL. A second Ctrl+C during that wait kills at once. On Windows the
helper and the processes it started are killed at once (`taskkill /F /T`).

**What else to know.**

- A helper that ends by itself while tasks still need it does not fail the
  run directly; the tasks that cannot reach it do. A `helper_stopped` event
  with `"ended_early": true` and level `warning` records it.
- On `resume`, a helper is started again if any task below it is going to
  run. The tasks get its new output (a new port, say).
- `timeout`, `capture`, `produces` and `ok_exit_codes` cannot be combined
  with `background`, and it is for shell steps only. `validate` says so.
- Events: `helper_started` (with `pid`) and `helper_stopped` (with `pid`,
  `exit_code`, `ended_early`).
- This is not a service manager: a helper lives inside one run and is never
  restarted when it dies.

### Expected files: `produces`

`produces` names files, relative to the task's `cwd`, that have to exist when
the step has ended with exit code 0 (or another of its `ok_exit_codes`). If one is missing, or is a directory,
the task fails with `expected output file is missing: PATH` and `retries`
applies. It works for shell and Python steps.

Only existence is checked. A file left over from an earlier run satisfies it,
so delete old output first if that matters, or write to a directory named
after `FLOWRUNNER_RUN_ID`.
