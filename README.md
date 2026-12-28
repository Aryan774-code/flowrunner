# flowrunner

A lightweight workflow automation engine for Python. Workflows are described in
YAML as a graph of tasks; flowrunner validates the graph, runs independent tasks
in parallel, retries and times out failing steps, records every state change in
SQLite, and can resume a failed run from the tasks that did not succeed.

It is a small, readable codebase with one runtime dependency,
meant for local automation, scheduled scripts and for learning how a DAG
scheduler works. It is not a replacement for Airflow, Prefect or Dagster.

## Why

Most automation starts as a script that calls other scripts. That works until a
step in the middle fails: you either re-run everything, or comment out the parts
that already finished. A full orchestration platform solves this, but brings a
server, a database and a deployment with it.

flowrunner sits in between. One YAML file, one command, one SQLite file:

- **Declared dependencies** instead of implicit ordering, so independent steps
  run concurrently and a mistake such as a cycle is caught before anything runs.
- **Durable run state**, so `flowrunner resume` continues where a run failed.
- **Retries, backoff and timeouts** as configuration, not hand-written loops.
- **Structured logs** (JSON lines) alongside readable console output.

## Features

- YAML workflows: tasks with `needs`, `shell` or `python` steps, `env`, `args`,
  `retries` with exponential backoff, `timeout`, conditional `when`.
- Strict validation with all problems reported at once: unknown and duplicate keys, unknown or
  self dependencies, dependency cycles (with the cycle path), invalid `when`
  expressions, invalid schedules.
- Topological scheduling with parallel execution, bounded by `max_parallel`.
- Per-run state in SQLite (standard library `sqlite3`).
- Resume: successful tasks are kept, including their outputs; the rest re-run.
- Trigger rules (`always`, `on_failure`) for clean-up and notification tasks.
- A per-run lock, so two processes cannot execute the same run at once.
- Python steps return JSON values that downstream steps and `when` conditions
  can read.
- A safe `when` evaluator built on `ast` (no `eval`).
- A foreground scheduler: fixed interval or five-field cron expressions, with
  month and weekday names and shortcuts such as `@hourly`.
- A graceful stop: a task that is timed out or cancelled gets SIGTERM and a
  grace period before it is killed, and background processes a step leaves
  behind are stopped with it (POSIX; see [Stopping tasks](#stopping-tasks)).
- `flowrunner prune` to delete old runs and their logs.
- Written for Windows, macOS and Linux. See [Limitations](#limitations) for
  what has been tested where.

## Install

Requires Python 3.11 or newer. The project is not published on PyPI; install it
from a clone:

```bash
git clone https://github.com/Aryan774-code/flowrunner.git
cd flowrunner
python -m venv .venv

# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -e ".[dev]"
```

The only runtime dependency is [PyYAML](https://pypi.org/project/PyYAML/).
`[dev]` adds the tools the project is checked with: pytest, pytest-cov, ruff,
mypy, build and twine.

`python -m flowrunner` does the same as the `flowrunner` command.

## Quick start

The repository ships three example workflows that use only Python steps and the
standard library, so they run the same way on every platform and need no
network access. All output below was copied from real runs on Windows 11, and in
[Clean up and notify](#clean-up-and-notify) on Linux, with Python 3.14 (run ids, times and durations will differ on your machine).

### Validate

```console
$ flowrunner validate examples/etl_pipeline.yml
OK: etl_pipeline (examples/etl_pipeline.yml)
  6 task(s) in 5 level(s), max_parallel=3
  level 1: generate
  level 2: clean
  level 3: revenue_by_region, top_products
  level 4: report
  level 5: archive
```

Tasks on the same level do not depend on each other and may run in parallel.
An invalid file is rejected with every problem listed, and exit code 2:

```console
$ flowrunner validate bad.yml
error: bad.yml: 3 problems found
  - task 'lint': unknown key 'retrys'
  - task 'deploy': needs unknown task 'ghost'
  - dependency cycle: build -> test -> build
```

### Run

```console
$ flowrunner run examples/etl_pipeline.yml
[11:40:43] run                started etl_pipeline (20261228-061043-f4bd7e): 6 task(s), max_parallel=3
[11:40:43] generate           started (attempt 1/1)
[11:40:44] generate           success in 0.57s
[11:40:44] clean              started (attempt 1/1)
[11:40:45] clean              success in 1.44s
[11:40:45] revenue_by_region  started (attempt 1/1)
[11:40:45] top_products       started (attempt 1/1)
[11:40:48] revenue_by_region  success in 2.40s
[11:40:48] top_products       success in 2.60s
[11:40:48] report             started (attempt 1/1)
[11:40:49] report             success in 1.39s
[11:40:49] archive            skipped: condition is false (params.archive)
[11:40:49] run                finished: success (1 skipped, 5 success) in 6.05s
Run 20261228-061043-f4bd7e: success (1 skipped, 5 success) in 6.05s
```

`revenue_by_region` and `top_products` start together because both only need
`clean`. `archive` is skipped because its condition `params.archive` is false;
`--param archive=true` turns it on. The pipeline writes
`examples/output/etl/report.md`.

Most of each task's duration here is the start-up time of a new Python
interpreter on the machine the example was recorded on, not the work itself;
see [Limitations](#limitations).

### Fail, inspect, resume

The second example retries a flaky step and can simulate an outage:

```console
$ flowrunner run examples/retry_and_resume.yml --param simulate_outage=true
[11:40:51] run                started retry_and_resume (20261228-061051-0471ad): 5 task(s), max_parallel=4
[11:40:51] load_rates         started (attempt 1/4)
[11:40:51] audit              started (attempt 1/1)
[11:40:52] load_rates         WARNING: attempt 1 failed (exit code 1: ConnectionError: simulated flaky source (attempt 1)); retrying in 0.2s
[11:40:52] load_rates         started (attempt 2/4)
[11:40:54] audit              success in 3.15s
[11:40:54] load_rates         WARNING: attempt 2 failed (exit code 1: ConnectionError: simulated flaky source (attempt 2)); retrying in 0.4s
[11:40:55] load_rates         started (attempt 3/4)
[11:40:55] load_rates         success in 4.23s
[11:40:55] convert_prices     started (attempt 1/1)
[11:40:57] convert_prices     success in 2.21s
[11:40:57] deliver            started (attempt 1/1)
[11:40:58] deliver            ERROR: failed: exit code 1: RuntimeError: simulated outage: delivery target unavailable
[11:40:58] summary            WARNING: not run: upstream failed (deliver)
[11:40:58] run                ERROR: finished: failed (1 failed, 3 success, 1 upstream_failed) in 7.07s
Run 20261228-061051-0471ad: failed (1 failed, 3 success, 1 upstream_failed) in 7.07s
Inspect with: flowrunner status 20261228-061051-0471ad
Resume with:  flowrunner resume 20261228-061051-0471ad
```

The process exits with code 1. `audit` is independent of the failing chain, so
it still ran.

```console
$ flowrunner status 20261228-061051-0471ad
Run 20261228-061051-0471ad  workflow=retry_and_resume  status=failed  resumes=0
  created 2026-12-28 06:10:51 UTC, finished 2026-12-28 06:10:58 UTC
  params: {"simulate_outage": true, "output_dir": "output/resilience"}
  logs: .flowrunner\runs\20261228-061051-0471ad

TASK            STATUS           ATTEMPTS  DURATION  ERROR
load_rates      success          3         4.23s
convert_prices  success          1         2.21s
deliver         failed           1         0.57s     exit code 1: RuntimeError: simulated outage: delivery target unavailable
audit           success          1         3.15s
summary         upstream_failed  0         -         upstream failed: deliver
```

Resuming re-runs only `deliver` and `summary`. The three tasks that succeeded
are kept, and their stored outputs are handed to the resumed steps:

```console
$ flowrunner resume 20261228-061051-0471ad --param simulate_outage=false
[11:41:01] run                resuming retry_and_resume (20261228-061051-0471ad): 3 task(s) kept, 2 to run
[11:41:01] deliver            started (attempt 1/1)
[11:41:02] deliver            success in 0.56s
[11:41:02] summary            started (attempt 1/1)
[11:41:03] summary            success in 1.62s
[11:41:03] run                finished: success (5 success) in 2.20s
Run 20261228-061051-0471ad: success (5 success) in 2.20s

$ flowrunner status
RUN ID                  WORKFLOW          STATUS   CREATED (UTC)        TASKS
20261228-061051-0471ad  retry_and_resume  success  2026-12-28 06:10:51  5/5 done, 0 failed
20261228-061043-f4bd7e  etl_pipeline      success  2026-12-28 06:10:43  6/6 done, 0 failed
```

### Clean up and notify

The third example has a `cleanup` task with `trigger: always` and an `alert`
task with `trigger: on_failure`. Both succeed, and the run is still `failed`:

```console
$ flowrunner run examples/cleanup_and_notify.yml --param simulate_outage=true
[23:41:56] run                started cleanup_and_notify (20261228-181156-8ad6ae): 5 task(s), max_parallel=4
[23:41:56] load_rates         started (attempt 1/3)
[23:41:56] load_rates         WARNING: attempt 1 failed (exit code 1: ConnectionError: simulated flaky source (attempt 1)); retrying in 0.1s
[23:41:56] load_rates         started (attempt 2/3)
[23:41:56] load_rates         WARNING: attempt 2 failed (exit code 1: ConnectionError: simulated flaky source (attempt 2)); retrying in 0.2s
[23:41:56] load_rates         started (attempt 3/3)
[23:41:57] load_rates         success in 0.51s
[23:41:57] convert_prices     started (attempt 1/1)
[23:41:57] convert_prices     success in 0.07s
[23:41:57] deliver            started (attempt 1/1)
[23:41:57] deliver            ERROR: failed: exit code 1: RuntimeError: simulated outage: delivery target unavailable
[23:41:57] cleanup            started (attempt 1/1)
[23:41:57] alert              started (attempt 1/1)
[23:41:57] alert              success in 0.04s
[23:41:57] cleanup            success in 0.07s
[23:41:57] run                ERROR: finished: failed (1 failed, 4 success) in 0.74s
Run 20261228-181156-8ad6ae: failed (1 failed, 4 success) in 0.74s
Inspect with: flowrunner status 20261228-181156-8ad6ae
Resume with:  flowrunner resume 20261228-181156-8ad6ae
```

`logs` prints what a task wrote. Here `alert` used the statuses it was given:

```console
$ flowrunner logs 20261228-181156-8ad6ae alert
--- attempt 1 ---
run 20261228-181156-8ad6ae needs attention: deliver (failed)
```

A resume repeats `cleanup` after the repeated `deliver`, and skips `alert`
because nothing failed this time:

```console
$ flowrunner resume 20261228-181156-8ad6ae -p simulate_outage=false
[23:41:57] run                resuming cleanup_and_notify (20261228-181156-8ad6ae): 2 task(s) kept, 3 to run
[23:41:57] deliver            started (attempt 1/1)
[23:41:57] deliver            success in 0.07s
[23:41:57] alert              skipped: no dependency failed (trigger: on_failure)
[23:41:57] cleanup            started (attempt 1/1)
[23:41:57] cleanup            success in 0.07s
[23:41:57] run                finished: success (1 skipped, 4 success) in 0.15s
Run 20261228-181156-8ad6ae: success (1 skipped, 4 success) in 0.15s
```

### Schedule

```console
$ flowrunner schedule examples/retry_and_resume.yml --every 10s --max-runs 2 --quiet
Scheduling retry_and_resume (every 10s); press Ctrl+C to stop.
Run 20261228-061109-b1694b: success (5 success) in 8.58s
Next run at 2026-12-28 11:41:19
Run 20261228-061119-236a18: success (5 success) in 8.80s
Scheduler stopped after 2 run(s), 0 failed.
```

`--cron "*/15 9-17 * * 1-5"` uses a cron expression instead. A workflow can also
carry its own `schedule:` block, in which case no option is needed.

Cron expressions have five fields (minute, hour, day of month, month, weekday)
with `*`, lists, ranges and steps. Months and weekdays may be written as
three-letter names in any case: `0 9 * * MON-FRI`, `0 0 1 JAN,JUL *`. The
shortcuts `@hourly`, `@daily` (or `@midnight`), `@weekly`, `@monthly` and
`@yearly` (or `@annually`) stand for the usual expressions. A step that is
larger than its field, such as `*/61` in the minute field, is rejected.

The workflow file is read again before every run. If it is invalid at that
moment, or the run cannot be started or ends in an unexpected error (a full
disk, a locked database), the error is printed, the run counts as failed and
the scheduler goes on with the next one.

Cron times are local. On the day the clocks go forward, a time that does not
exist runs shifted by the change (02:30 becomes 03:30). When they go back, an
expression that names hours runs once, and one that covers every hour, such as
`*/15 * * * *`, also runs during the repeated hour. Intervals count real time.

## Workflow reference

```yaml
name: nightly_report          # optional, defaults to the file name
description: Free text.

env:                          # environment for every task
  STAGE: production
params:                       # defaults, overridden with --param KEY=VALUE
  rows: 200
max_parallel: 3               # default 4; --max-parallel overrides
schedule:                     # optional, used by `flowrunner schedule`
  every: 15m                  # or  cron: "0 6 * * MON-FRI", or cron: "@daily"

tasks:
  extract:
    python: mypackage.steps:extract   # module:callable
    args: {limit: 100}                # keyword arguments (python steps only)
    retries: 3                        # extra attempts after the first
    retry_delay: 1                    # seconds before the first retry (default 1)
    retry_backoff: 2                  # multiplier per retry (default 2)
    retry_max_delay: 60               # cap for the delay (default 60)
    retry_jitter: 0.2                 # spread each delay by up to 20% either way (default 0)
    timeout: 120                      # seconds per attempt; then the process tree is stopped
    grace_period: 10                  # seconds between SIGTERM and SIGKILL (default 5)

  compress:
    needs: extract                    # a task id or a list of ids
    shell: gzip -k data.csv           # a string runs through the platform shell
    cwd: build                        # relative to the workflow file
    env: {LEVEL: "9"}                 # task-level env wins over workflow env

  notify:
    needs: [extract, compress]
    shell: [python, notify.py, --ok]  # a list is executed directly, without a shell
    when: params.rows > 0 and tasks.extract.output.count > 0

  cleanup:
    needs: [extract, compress]
    trigger: always                   # all_success (default), always or on_failure
    shell: rm -rf build/tmp
```

Unknown and duplicate keys are errors, so typos do not pass silently. Numbers
must be finite: `timeout: .inf` is rejected.

`retry_jitter` is a share between 0 and 1. With `retry_delay: 10` and
`retry_jitter: 0.2` the first retry waits between 8 and 12 seconds, chosen at
random; the result never exceeds `retry_max_delay`.

### Python steps

A Python step is a plain function. Its `args` are passed as keyword arguments.
If it declares a parameter named `context`, it also receives a dictionary with
`run_id`, `workflow`, `task`, `attempt`, `params`, `workflow_dir`, `state_dir`,
`outputs` (the return values of its upstream tasks, direct and transitive) and
`statuses` (the state of the same tasks).

```python
def clean_orders(context: dict) -> dict:
    source = context["outputs"]["generate"]["path"]
    ...
    return {"path": target, "kept": kept, "dropped": dropped}
```

The return value must be JSON-serialisable; it becomes the task's `output`.
Modules are imported relative to the workflow file's directory, and anything
installed in the environment is importable as usual.

The workflow's directory is searched after the standard library and before
installed packages. A file beside the workflow that happens to be called
`json.py` or `csv.py` therefore cannot break a step, and for the same reason
a step module cannot have the name of a standard-library module. The task's
working directory (`cwd`) is not searched.

Each step runs in its own child process (the interpreter running
`flowrunner/pyrunner.py`), with the workflow file's directory as working
directory. That is what makes timeouts enforceable and keeps a crashing step
from taking the scheduler down.

Every task also gets `FLOWRUNNER_RUN_ID`, `FLOWRUNNER_WORKFLOW`,
`FLOWRUNNER_TASK`, `FLOWRUNNER_ATTEMPT` and one `FLOWRUNNER_PARAM_<NAME>`
variable per parameter, which is how shell steps read parameters.

### Parameters

Parameter names consist of letters, digits and `_` and do not start with a
digit, because each one becomes an environment variable. Two names that differ
only in case (`date`, `Date`) would become the same variable and are rejected.
Both rules are checked by `validate` and for `--param`.

In the environment a string is exported as it is and everything else as JSON:

| Parameter | `FLOWRUNNER_PARAM_...` |
| --- | --- |
| `region: north` | `north` |
| `rows: 200` | `200` |
| `archive: true` | `true` |
| `since: null` | `null` |
| `tags: [a, b]` | `["a", "b"]` |

### Stopping tasks

A task is stopped when its `timeout` passes or the run is interrupted (Ctrl+C,
SIGTERM, SIGHUP). On Linux and macOS every attempt runs in a process group of
its own. The whole group gets SIGTERM, then `grace_period` seconds (default 5)
to finish, then SIGKILL. A step can catch SIGTERM to clean up; `grace_period:
0` kills at once.

The group is also stopped after an attempt that ended by itself, so a
background process a step leaves behind (`server &`) does not outlive it. A
process that is meant to stay has to leave the group, for example with
`setsid`.

On Windows there is no grace period: the process tree is killed at once with
`taskkill`, and nothing is done after an attempt that ended by itself.

### Conditions

`when` is a boolean expression over three names:

| Name | Contents |
| --- | --- |
| `params` | run parameters |
| `env` | the environment the task would run with |
| `tasks` | upstream tasks: `tasks.<id>.status`, `.output`, `.attempts` |

Supported: `and`, `or`, `not`, comparisons (`== != < <= > >=`, `in`, `not in`,
`is`), attribute and index lookups, string/number/list literals and
`true`/`false`/`null`. There are no function calls and no arithmetic. A lookup
of a missing key gives `null`. A condition may only refer to tasks that are
upstream of it, which `validate` checks. A computed id (`tasks[params.x]`)
cannot be checked in advance and gives `null` if that task is not upstream.

A task id or key with a hyphen has to be quoted, because `tasks.my-task` would
read as a subtraction: write `tasks["my-task"].status == 'success'`.
`validate` says so when it meets the dotted form.

### Task states

| State | Meaning |
| --- | --- |
| `success` | finished with exit code 0 |
| `failed` | non-zero exit, timeout, or condition error, after all retries |
| `skipped` | `when` evaluated to false, or an `on_failure` task had nothing to react to; downstream tasks still run |
| `upstream_failed` | not run because a dependency failed |

A run is `success` when every task is `success` or `skipped`. A failure only
blocks the tasks that depend on it; unrelated branches continue.

### Trigger rules

`trigger` decides whether a task runs, given how the tasks in its `needs` ended:

| Rule | Runs when | Otherwise |
| --- | --- | --- |
| `all_success` (default) | every dependency is `success` or `skipped` | `upstream_failed` |
| `always` | the dependencies have ended, in any state | |
| `on_failure` | at least one dependency is `failed` or `upstream_failed` | `skipped` |

- **Direct dependencies count.** A failure further up still reaches an
  `on_failure` task, because the tasks in between become `upstream_failed`. It
  does not get past an `always` task that succeeded.
- **A skipped dependency is not a failure.**
- **Waiting.** `always` and `on_failure` tasks start only after everything
  upstream has ended, including indirect dependencies on other branches.
- **`when` comes second.** It is evaluated only if the trigger lets the task
  run, and can narrow it down: `when: tasks.deploy.status == 'failed'`.
- **The run status is not repaired.** A failed task makes the run `failed`,
  even if every clean-up task succeeded. A failing clean-up task also makes it
  `failed`.
- **`needs` is required** with `always` and `on_failure`. To react to anything
  in the workflow, list its final tasks.
- **Resume** decides these tasks again whenever one of their dependencies is
  decided again, even if they had succeeded, and repeats what depends on them.
  The same holds below a task that was skipped: if it runs this time (its
  `when` is true now), the tasks that follow it run again, even those that had
  succeeded. If it is skipped again, they are kept.
- **Ctrl+C** stops the run without starting clean-up tasks; they run when the
  run is resumed.

## CLI

| Command | Purpose | Exit code |
| --- | --- | --- |
| `flowrunner validate FILE` | check a workflow, print the execution plan | 0 valid, 2 invalid |
| `flowrunner run FILE [-p K=V] [--max-parallel N] [-q]` | run once | 0 success, 1 failed |
| `flowrunner status [RUN_ID] [--json] [-n N]` | list runs or show one run | 0 |
| `flowrunner prune (--keep N \| --older-than AGE) [--dry-run]` | delete old runs and their logs | 0 |
| `flowrunner logs RUN_ID [TASK] [--attempt N]` | print the output of every task, or of one | 0 |
| `flowrunner resume RUN_ID [-p K=V]` | continue a failed run | 0 success, 1 failed, 2 if it is still being executed |
| `flowrunner schedule FILE [--every 5m \| --cron EXPR] [--max-runs N]` | run repeatedly in the foreground | 0 if every run succeeded |

Usage errors, unknown runs and unknown tasks exit with 2, an interrupted command
(Ctrl+C, SIGTERM or SIGHUP) with 130. Counts must be at least 1: `--max-runs 0`,
`--max-parallel 0` and `status -n -1` are usage errors.

`status` shows a run as `interrupted` when the database still says `running`
but no process holds the run's lock, which is what a runner leaves behind when
it is killed outright or the machine goes down. Nothing is changed in the
database; `flowrunner resume` continues such a run.

`prune --keep 20` deletes all but the 20 newest runs, `prune --older-than 30d`
those created more than 30 days ago (`12h`, `1d12h` and so on work too). It
removes the rows from the database and the directory `runs/<run-id>/`. A run
that is being executed is skipped and named. `--dry-run` only lists.

`logs` prints every attempt, each below a `--- attempt N ---` line. Attempts
after a resume are counted from 1 again and marked `(resume 1)`. `--attempt N`
prints only that attempt from the last time the task ran, which is how `status`
counts them.

`RUN_ID` may be abbreviated to any unique prefix. `--param` values are parsed as
JSON when possible (`5`, `true`, `[1,2]`) and kept as strings otherwise.

State lives in `./.flowrunner` by default; change it with `--state-dir` or the
`FLOWRUNNER_HOME` environment variable:

```
.flowrunner/
  flowrunner.db                 SQLite: runs and task states
  runs/<run-id>/events.jsonl    structured event log
  runs/<run-id>/<task>.log      stdout and stderr of every attempt
  runs/<run-id>/run.lock        empty; locked while the run is being executed
```

An event looks like this (one JSON object per line):

```json
{"ts": "2026-12-28T06:10:52.233+00:00", "level": "warning", "run_id": "20261228-061051-0471ad", "event": "task_retry", "task": "load_rates", "message": "attempt 1 failed (exit code 1: ConnectionError: simulated flaky source (attempt 1)); retrying in 0.2s", "attempt": 1, "error": "exit code 1: ConnectionError: simulated flaky source (attempt 1)", "delay": 0.2}
```

Event names: `run_started`, `run_resumed`, `workflow_changed`, `task_started`,
`task_retry`, `task_succeeded`, `task_failed`, `task_skipped`,
`task_upstream_failed`, `tasks_reset`, `run_interrupted`, `run_finished`.

The database uses SQLite's write-ahead log, so `status` can read while a run
writes; expect `flowrunner.db-wal` and `flowrunner.db-shm` next to it. A
statement waits up to 30 seconds for another process. The schema version is
stored in the file, and a database written by a newer flowrunner is refused
instead of being misread.

## Architecture

```
workflow.yml
     |
     v
 loader.py ----> conditions.py   parse + validate `when` (ast whitelist)
     |     ----> dag.py          cycle detection, topological order, levels
     |     ----> schedule.py     interval / cron parsing
     v
 models.py       frozen dataclasses: Workflow, Task, RetryPolicy
     |
     v
 engine.py       scheduling loop + thread pool  <---->  store.py  (SQLite)
     |                                          ----->  logs.py   (events.jsonl + console)
     v
 executor.py     one attempt = one child process, timeout, process-tree kill
     |
     +--> shell step:   the command itself
     +--> python step:  python -P pyrunner.py payload.json result.json
```

| Module | Responsibility |
| --- | --- |
| `loader.py` | YAML to validated `Workflow`; collects all problems in one pass |
| `dag.py` | iterative DFS cycle detection, Kahn topological sort, execution levels |
| `conditions.py` | parses `when` with `ast` and interprets a whitelisted subset |
| `engine.py` | decides what is runnable, submits to a thread pool, records outcomes |
| `executor.py` | runs one attempt as a subprocess, enforces the timeout, stops the process group |
| `pyrunner.py` | child-process entry point that imports and calls a Python step |
| `store.py` | SQLite schema and thread-safe access; resume bookkeeping |
| `logs.py` | JSON-lines event log with a console mirror; layout of the task logs |
| `locks.py` | per-run lock (`flock` / `msvcrt.locking`) and the probe `status` uses |
| `schedule.py` | interval and cron triggers, foreground scheduler loop |
| `cli.py` | argument parsing and output formatting |

Design decisions worth knowing:

- **Threads schedule, processes execute.** Worker threads only wait on child
  processes, so the GIL is not a bottleneck and every step can be killed.
- **The scheduling loop is the only place that decides task states.** Workers
  report an attempt result; the loop persists it and works out what became
  runnable, skipped or blocked.
- **Every state change is committed immediately.** If the engine itself is
  killed, the database still describes what had finished, and `resume` treats
  tasks left in `running` as not done.
- **The operating system holds the run lock.** `run` and `resume` lock an open
  file, so the lock disappears with the process, however it ends. There is no
  process id or time stamp that could be stale.
- **Resume re-reads the workflow file.** Fixing a step or the YAML and then
  resuming is the intended workflow; a `workflow_changed` warning is logged
  when the file differs from the one the run started with.

## Tests

```bash
pip install -e ".[dev]"
python -m pytest                      # the test suite
python -m pytest --cov=flowrunner     # with a coverage report
ruff check .
mypy src
python -m build && twine check dist/*
```

The suite needs no network access. Most engine, CLI, log and trigger tests
start real child processes; `test_processes.py` runs competing, killed and
interrupted `flowrunner` processes. The signal, process-group, closed-pipe and
daylight-saving tests need POSIX and are skipped on Windows.

A GitHub Actions workflow (`.github/workflows/tests.yml`) runs on pushes to
`main` and on pull requests: the tests on Ubuntu with Python 3.11 to 3.14, on
Windows and on macOS, with a coverage floor on Linux, plus ruff, mypy and a
package build.

## Limitations

- **Single machine, single process.** There is no distributed execution and no
  server. The scheduler runs in the foreground; use the operating system's
  service manager if it has to survive a reboot.
- **Process start-up cost.** Every step starts a new interpreter. That is
  negligible for steps that take seconds or minutes and wasteful for hundreds
  of millisecond-sized steps.
- **Outputs travel as JSON** through a file and the SQLite database. Pass paths
  to large data rather than the data itself.
- **The lock covers engines, not orphans.** If flowrunner itself is killed
  outright (`kill -9`), the lock is released at once, but tasks it had started
  may keep running. `status` shows such a run as `interrupted`; check for the
  tasks before resuming. The lock also relies on working file locks, which
  some network file systems do not provide.
- **Background processes are stopped with their step** on Linux and macOS (see
  [Stopping tasks](#stopping-tasks)). On Windows they are not, and a task gets
  no warning before it is killed.
- **Clean-up and resume.** A resume keeps successful tasks. If a clean-up task
  removes something an earlier, successful task created, that task is not
  repeated. Let the clean-up remove only what the repeated tasks create, or
  start a new run.
- **Attempt headers are plain text.** A task that prints a line looking exactly
  like `--- attempt 1 ---` confuses `logs --attempt`; `logs` without it still
  prints everything.
- **Task ids that differ only in case** (`build`, `Build`) share files on
  case-insensitive file systems (Windows, macOS by default). Avoid them there.
- **Cron is local time only**, has no `@reboot`, no seconds field and no
  `L`/`W`/`#` extensions, and there is no catch-up for runs missed while the
  scheduler was not running.
- **Timeouts are per attempt** and are checked about ten times a second.
- **Platform coverage.** Development and local test runs happen on Linux. The
  Windows and macOS runs happen only in GitHub Actions. Ctrl+C has no
  automated test on Windows, and the graceful stop does not exist there.
- **Shell strings are passed to the platform shell as written.** Do not build
  them from untrusted input; prefer the list form or a Python step.

## Roadmap

Ideas, in rough order of usefulness; none of them is implemented:

- Matrix / fan-out tasks generated from a list.
- A run-level timeout.
- An optional read-only HTML status page generated from the SQLite file.

## License

MIT, see [LICENSE](LICENSE).
