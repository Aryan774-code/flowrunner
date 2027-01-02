# Reference

Everything flowrunner accepts: commands and options, exit codes, environment
variables, the workflow file, conditions, states and the state directory.
For a guided tour see the [tutorial](tutorial.md); for errors see
[troubleshooting](troubleshooting.md); for the JSON output and for workflows
that run other programs see [integration](integration.md).

## Commands

`python -m flowrunner` does the same as the `flowrunner` command.
`flowrunner --version` prints the version, `flowrunner --help` and
`flowrunner COMMAND --help` the usage.

| Command | Purpose |
| --- | --- |
| `flowrunner validate FILE` | check a workflow and print its execution plan |
| `flowrunner run FILE` | run a workflow once |
| `flowrunner resume RUN_ID` | continue a failed or interrupted run |
| `flowrunner status [RUN_ID]` | list recent runs, or show the tasks of one |
| `flowrunner logs RUN_ID [TASK]` | print the stored output of a run's tasks |
| `flowrunner schedule FILE` | run a workflow repeatedly, in the foreground |
| `flowrunner prune` | delete old runs and their logs |

`RUN_ID` may be shortened to any unique prefix.

### Options

| Option | Commands | Meaning |
| --- | --- | --- |
| `--state-dir DIR` | all but `validate` | where run state and logs live (default: `$FLOWRUNNER_HOME`, else `./.flowrunner`) |
| `-p`, `--param KEY=VALUE` | `run`, `resume`, `schedule` | set a run parameter; repeatable. The value is read as JSON when possible (`5`, `true`, `[1,2]`) and kept as a string otherwise |
| `--max-parallel N` | `run`, `resume`, `schedule` | at most N tasks at once (overrides `max_parallel` in the file; default 4) |
| `-q`, `--quiet` | `run`, `resume`, `schedule` | do not print per-task progress |
| `-n`, `--limit N` | `status` | number of runs to list (default 20) |
| `--json` | `run`, `resume`, `status`, `validate`, `prune` | print the result as JSON on standard output and everything else on standard error; the shapes are in [integration](integration.md) |
| `--attempt N` | `logs` | only attempt N of TASK, counted since the task last ran or was resumed |
| `--every INTERVAL` | `schedule` | interval such as `30s`, `5m`, `1h30m`, or a number of seconds |
| `--cron EXPR` | `schedule` | five-field cron expression or a shortcut such as `@daily` |
| `--max-runs N` | `schedule` | stop after N runs (default: until interrupted) |
| `--keep N` | `prune` | keep the N newest runs, delete the rest |
| `--older-than AGE` | `prune` | delete runs created more than AGE ago (`30d`, `12h`, `1d12h`) |
| `--dry-run` | `prune` | only list what would be deleted |
| `--version` | (top level) | print the version and exit |

`--every` and `--cron` exclude each other, and so do `--keep` and
`--older-than`, of which `prune` needs one. Counts must be at least 1
(`--keep` may be 0). Without `--every` or `--cron`, `schedule` uses the
`schedule:` block of the workflow file.

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | success: the workflow is valid, the run succeeded, every scheduled run succeeded, or the command had nothing to complain about |
| 1 | a run finished as `failed` (`run`, `resume`), or at least one scheduled run failed (`schedule`); also when the reader of the output went away (`flowrunner logs ... \| head`) |
| 2 | usage error, invalid workflow file, unknown run or task, a run that is still being executed by another process, or a state database that cannot be used |
| 130 | interrupted by Ctrl+C, SIGTERM or SIGHUP, or by Ctrl+Break on Windows |

### Environment variables

| Variable | Read or set | Meaning |
| --- | --- | --- |
| `FLOWRUNNER_HOME` | read | state directory, unless `--state-dir` is given |
| `FLOWRUNNER_RUN_ID` | set for tasks | id of the run |
| `FLOWRUNNER_WORKFLOW` | set for tasks | name of the workflow |
| `FLOWRUNNER_TASK` | set for tasks | id of the task |
| `FLOWRUNNER_ATTEMPT` | set for tasks | attempt number, from 1 |
| `FLOWRUNNER_PARAM_<NAME>` | set for tasks | one per run parameter, name in upper case |
| `PYTHONUNBUFFERED` | set for tasks | `1`, so output reaches the log as it is printed |

A task's environment is the environment flowrunner was started in, then the
workflow's `env`, then the task's `env`, then the variables above. Later ones
win. On Windows `Path` and `PATH` are the same variable, also in `when`.

On Windows, output that goes to a file or a pipe is UTF-8, unless
`PYTHONIOENCODING` names another encoding. Elsewhere it has the encoding of the
locale, which is nearly always UTF-8.

## Workflow file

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

  server:
    shell: [python, -m, http.server, "8765", --bind, 127.0.0.1]
    background: true                  # a helper process: stays while tasks need it
    ready: {port: 8765, timeout: 30}  # or  file: PATH,  log: REGEX  or  http: URL

  fetch:
    needs: server
    shell: [python, fetch.py, --out, "${{ params.rows }}.json", --json]
    capture: json                     # standard output becomes the task's output (or: text)
    produces: "${{ params.rows }}.json"   # a file, or a list of files, that has to exist afterwards
    ok_exit_codes: [0, 3]             # exit codes that count as success (default: [0])
```

### Top-level keys

| Key | Type | Meaning |
| --- | --- | --- |
| `name` | string | name of the workflow; defaults to the file name without extension |
| `description` | string | free text |
| `env` | mapping of name to scalar | environment for every task |
| `params` | mapping | default run parameters |
| `max_parallel` | integer from 1 | tasks that may run at once (default 4) |
| `schedule` | mapping | exactly one of `every` and `cron` |
| `tasks` | mapping | task id to definition; required and not empty |

### Task keys

| Key | Type | Meaning |
| --- | --- | --- |
| `shell` | string or list of strings | command; a string goes through the platform shell, a list is executed directly |
| `python` | `module:callable` | a Python function to call; exactly one of `shell` and `python` is required |
| `args` | mapping | keyword arguments of a `python` step |
| `needs` | task id or list | tasks that have to end first |
| `env` | mapping of name to scalar | environment for this task |
| `cwd` | path | working directory, relative to the workflow file (default: its directory) |
| `description` | string | free text |
| `retries` | integer from 0 | extra attempts after the first (default 0) |
| `retry_delay` | number from 0 | seconds before the first retry (default 1) |
| `retry_backoff` | number from 1 | multiplier for each further retry (default 2) |
| `retry_max_delay` | number from 0 | cap for the delay (default 60) |
| `retry_jitter` | number 0 to 1 | random spread of each delay, as a share (default 0) |
| `timeout` | number above 0 | seconds per attempt (default: none) |
| `grace_period` | number from 0 | seconds between SIGTERM and SIGKILL (default 5; not on Windows) |
| `when` | expression | run only if true, see [Conditions](#conditions) |
| `trigger` | `all_success`, `always`, `on_failure` | see [Trigger rules](#trigger-rules) |
| `capture` | `json` or `text` | shell steps: standard output becomes the task's output, see [Running other programs](#running-other-programs) |
| `produces` | path or list of paths | files, relative to `cwd`, that have to exist when the step has ended successfully |
| `ok_exit_codes` | list of integers 0 to 255 | shell steps: the exit codes that count as success (default `[0]`); the list replaces the default, so name 0 as well if it should stay a success |
| `background` | boolean | shell steps: start a helper process and leave it running while tasks need it (default false) |
| `ready` | mapping | with `background`: one of `port`, `file`, `log`, `http`, plus `host` (with `port`, default `127.0.0.1`) and `timeout` (seconds, default 30) |

A task id starts with a letter or `_` and consists of letters, digits, `_`
and `-`. Unknown and duplicate keys are errors, so typos do not pass
silently. Numbers must be finite: `timeout: .inf` is rejected. `validate`
reports every problem in one pass.

A `shell` string has to be one line on Windows, because `cmd.exe` runs only the
first line of several. `validate` and `run` refuse more than one there. Put the
commands on one line with `&&` between them (`shell: >` folds lines into one),
make them separate tasks, or write one command as a list. Blank lines do not
count. When a placeholder brings in the line break, the attempt fails and nothing
is started. The same happens when a placeholder in a `shell` list gives a `.cmd` or
`.bat` program a [value it could run](integration.md#passing-values-on---), and when
the path of such a program has the name of a variable between `%` signs in it.

The first item of a `shell` list is the program. With a slash in it
(`.venv/Scripts/python.exe`) it is relative to the task's `cwd`; a bare name
(`python`) is looked up with the `PATH` the task runs with. On Windows, only the
ending `.exe` may be left out, and a program that is not in that `PATH` is looked
for in the usual places of Windows.

With `retry_delay: 10` and `retry_jitter: 0.2` the first retry waits between
8 and 12 seconds, chosen at random; the result never exceeds `retry_max_delay`.

### Running other programs

These keys are explained with examples in
[integration](integration.md#running-other-programs-from-a-workflow); in short:

- **`capture: json`** reads the standard output of a shell step as one JSON
  document (UTF-8, at most 16 MiB) and makes it the task's output;
  `capture: text` keeps it as a string. Standard error goes to the log, and
  standard output is copied there when the step has ended. Output that is
  empty or not JSON fails the task.
- **`ok_exit_codes: [0, 3]`** names the exit codes of a shell step that count
  as success, for a tool that has a code for "finished, but look at the
  result". With one of them the step succeeds, `capture` and `produces` apply
  as they do after exit code 0, and the run report has the real `exit_code`.
  Any other code fails the attempt, and `retries` applies. Not for Python
  steps and not for helper processes.
- **`${{ params.NAME }}` and `${{ tasks.ID.output.FIELD }}`** are replaced
  when a task starts, in `shell`, the task's `env`, `cwd`, `produces` and
  `ready: {port, file, http}`. Strings are inserted as they are, other values as
  JSON. A placeholder without a value fails the task; one that reads a task
  which is not upstream is rejected by `validate`. `$${{` is a literal `${{`.
  `when` is evaluated before placeholders are filled in, and sees the task's
  `env` values as they are written in the file.
- **`produces`** fails the task with `expected output file is missing: PATH`
  when a file is not there. Only existence is checked.
- **`background: true`** makes the task `success` as soon as its process is
  ready (`ready`), and stops the process when every task below it has ended,
  or at the end of the run if nothing is below it: also after a failure, on
  Ctrl+C and on SIGTERM. `timeout`, `capture` and `produces` cannot be
  combined with it. `ready: {log: REGEX}` makes the named groups of the match
  the task's output; `ready: {http: URL}` waits until a GET request to the
  address is answered with a 2xx status. `ready: {file: PATH}` waits until the
  file appears or is written again: a file that was there before the helper
  started does not count, and is never removed.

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

Each step runs in its own child process (the interpreter running
`flowrunner/pyrunner.py`), with the workflow file's directory as working
directory unless `cwd` says otherwise. Modules are imported relative to the
workflow file's directory. That directory is searched after the standard
library and before installed packages, so a file beside the workflow called
`json.py` cannot break a step, and for the same reason a step module cannot
have the name of a standard-library module. The task's `cwd` is not searched.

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

A resume uses the parameters the run was started with; `--param` on `resume`
changes them for the tasks that run again.

### Conditions

`when` is a boolean expression over three names:

| Name | Contents |
| --- | --- |
| `params` | run parameters |
| `env` | the environment the task would run with |
| `tasks` | upstream tasks: `tasks.<id>.status`, `.output`, `.attempts` |

Supported: `and`, `or`, `not`, comparisons (`== != < <= > >=`, `in`, `not in`,
`is`, `is not`), attribute and index lookups, string, number and list literals
and `true`, `false`, `null`. There are no function calls and no arithmetic.
`is` is true for two equal values of the same type (whole numbers and decimals
count as one type); `null`, `true` and `false` are only themselves, so `1 is true`
is false where `1 == true` is true.
A lookup of a missing key gives `null`. A condition may only refer to tasks
that are upstream of it, which `validate` checks. A computed id
(`tasks[params.x]`) cannot be checked in advance and gives `null` if that
task is not upstream.

A task id or key with a hyphen has to be quoted, because `tasks.my-task` would
read as a subtraction: write `tasks["my-task"].status == 'success'`.

A condition that cannot be evaluated when the task is due (comparing `null`
with a number, say) makes the task `failed`.

### Task states

| State | Meaning |
| --- | --- |
| `pending` | not decided yet |
| `running` | an attempt is being executed |
| `success` | finished with exit code 0, or with one of its `ok_exit_codes` (and its `capture` and `produces` checks passed); for a helper process: it became ready |
| `failed` | an exit code that does not count as success, timeout, cancellation, a failed `capture` or `produces` check, after all retries; a condition error or a placeholder without a value |
| `skipped` | `when` was false, or an `on_failure` task had nothing to react to; downstream tasks still run |
| `upstream_failed` | not run because a dependency failed |

A run is `success` when every task is `success` or `skipped`, otherwise
`failed`. A failure only blocks the tasks that depend on it; unrelated
branches continue.

`status` shows a run or task as `interrupted` when the database still says
`running` (or `pending`) but no process holds the run's lock. That is what a
runner leaves behind when it is killed outright or the machine goes down.
Nothing is changed in the database; `flowrunner resume` continues such a run.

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
- **Ctrl+C** stops the run without starting clean-up tasks; they run when the
  run is resumed.

### Resume

`flowrunner resume RUN_ID` reads the workflow file again, so a fix made to it
or to a step takes effect; a `workflow_changed` warning is logged when the
file differs from the one the run started with. Tasks that succeeded are kept
together with their outputs. Everything else is decided again: failed,
blocked, skipped, interrupted and newly added tasks.

- `always` and `on_failure` tasks are decided again whenever one of their
  dependencies is, even if they had succeeded, and what depends on them is
  repeated.
- Below a task that was skipped: if it runs this time (its `when` is true
  now), the tasks that follow it run again, even those that had succeeded. If
  it is skipped again, they are kept.
- A helper process (`background: true`) is started again if a task below it
  is going to run.
- A run that succeeded cannot be resumed; that is a usage error.
- A step that was running when its runner was killed is run again from the
  start, so steps should be safe to repeat. See
  [crash recovery](../README.md#measured-crash-recovery).

### Stopping tasks

A task is stopped when its `timeout` passes or the run is interrupted (Ctrl+C,
SIGTERM, SIGHUP; on Windows Ctrl+C and Ctrl+Break). A helper process
(`background: true`) is stopped the same way when the tasks below it have
ended, and at the latest when the run ends, however it ends.

**Linux and macOS.** Every attempt runs in a process group of its own. The
whole group gets SIGTERM, then `grace_period` seconds (default 5) to finish,
then SIGKILL. A step can catch SIGTERM to clean up; `grace_period: 0` kills at
once. The group is also stopped after an attempt that ended by itself, so a
background process a step leaves behind (`server &`) does not outlive it. A
process that is meant to stay has to leave the group by starting a session of
its own: `setsid server &` on Linux; macOS has no `setsid` command, so start
it from Python with `subprocess.Popen(..., start_new_session=True)`.

**Windows.** There is no warning and no grace period. A task that is timed
out or cancelled is killed at once, together with the processes it started
(`taskkill /F /T`), and `grace_period` is ignored. A step cannot clean up
after itself, so do that in a later task with `trigger: always`. Nothing is
done after an attempt that ended by itself: background processes it started
keep running.

## Schedules

`every` takes a number of seconds or a text such as `30s`, `5m`, `1h30m` or
`1d12h` (units `s`, `m`, `h`, `d`; at most 100 years). The first run starts
at once. Intervals count real time; a tick that is missed because a run took
too long is dropped, not made up for.

`cron` takes five fields (minute, hour, day of month, month, weekday) with
`*`, lists (`1,15`), ranges (`9-17`) and steps (`*/15`, `10-50/10`). Months
and weekdays may be written as three-letter English names in any case:
`0 9 * * MON-FRI`, `0 0 1 JAN,JUL *`. Weekday 0 and 7 are both Sunday. When
both the day of month and the weekday are restricted, either may match, as in
cron. A step larger than its field (`*/61` minutes) is rejected, and so is an
expression that can never match (`0 0 31 2 *`).

| Shortcut | Stands for |
| --- | --- |
| `@hourly` | `0 * * * *` |
| `@daily`, `@midnight` | `0 0 * * *` |
| `@weekly` | `0 0 * * 0` |
| `@monthly` | `0 0 1 * *` |
| `@yearly`, `@annually` | `0 0 1 1 *` |

Cron times are local. On the day the clocks go forward, a time that does not
exist runs shifted by the change (02:30 becomes 03:30). When they go back, an
expression that names hours runs once, and one that covers every hour, such as
`*/15 * * * *`, also runs during the repeated hour.

The workflow file is read again before every run. A changed `schedule:` block is
used from that run on: the run that was already planned still starts at its old
time, and a line says what the new schedule is. `--every` and `--cron` win over
the block, and when the block is removed the old schedule stays. If the file is
invalid at that moment, or the run cannot be started or ends in an unexpected error (a full
disk, a locked database), the error is printed, the run counts as failed and
the scheduler goes on with the next one. Runs never overlap. There is no
catch-up for runs missed while the scheduler was not running.

## State directory

```
.flowrunner/
  flowrunner.db                 SQLite: runs and task states
  runs/<run-id>/events.jsonl    structured event log
  runs/<run-id>/<task>.log      stdout and stderr of every attempt
  runs/<run-id>/<task>.stdout   with `capture`: stdout of the last attempt that ended
  runs/<run-id>/run.lock        empty; locked while the run is being executed
```

The database uses SQLite's write-ahead log, so `status` can read while a run
writes; expect `flowrunner.db-wal` and `flowrunner.db-shm` next to it while it
is open. Opening it, and every statement, waits up to 30 seconds for another
process. The schema version is stored in the file, and a database written by a
newer flowrunner is refused instead of being misread.

A task whose id is a device name on Windows (`nul`, `con`, `prn`, `aux`,
`com1`, `lpt1` and so on) has its files named with a leading `~`
(`~nul.log`), on every platform.

### Task logs

`<task>.log` holds every attempt, each below a `--- attempt N ---` line.
Attempts after a resume are counted from 1 again and marked `(resume 1)`.
`logs --attempt N` prints only that attempt from the last time the task ran,
which is how `status` counts them.

On Windows a process that a step leaves behind keeps running. What it prints
goes to the log of its own attempt until the next attempt starts, and is lost
after that.

### Events

One JSON object per line:

```json
{"ts": "2026-12-28T06:10:52.233+00:00", "level": "warning", "run_id": "20261228-061051-0471ad", "event": "task_retry", "task": "load_rates", "message": "attempt 1 failed (exit code 1: ConnectionError: simulated flaky source (attempt 1)); retrying in 0.2s", "attempt": 1, "error": "exit code 1: ConnectionError: simulated flaky source (attempt 1)", "delay": 0.2}
```

Event names: `run_started`, `run_resumed`, `workflow_changed`, `task_started`,
`task_retry`, `task_succeeded` (with `exit_code` when it is not 0), `task_failed`, `task_skipped`,
`task_upstream_failed`, `tasks_reset`, `run_interrupted`, `run_finished`,
`helper_started` (with `pid`), `helper_stopped` (with `pid`, `exit_code`,
`ended_early`).

If a runner is killed while it writes an event, the file can hold one line
that is cut short. The next event starts on a new line, and
`flowrunner.logs.read_events` leaves the broken line out; other readers
should skip lines that are not valid JSON.

### `prune`

`prune --keep 20` deletes all but the 20 newest runs, `prune --older-than 30d`
those created more than 30 days ago. It removes the rows from the database
and the directory `runs/<run-id>/`. A run that is being executed is skipped
and named. `--dry-run` only lists. The files go first: when one of them cannot
be deleted, or `prune` is stopped halfway, the run stays in the database and the
next `prune` tries again. A directory in `runs/` that has files in it but no run
in the database is left alone, because it may not be flowrunner's. Versions up
to 0.4.5 could leave one behind; delete it by hand.
