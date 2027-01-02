# flowrunner

A lightweight workflow automation engine for Python. Workflows are described in
YAML as a graph of tasks; flowrunner validates the graph, runs independent tasks
in parallel, retries and times out failing steps, records every state change in
SQLite, and can resume a failed run from the tasks that did not succeed.

It is a small, readable codebase with one runtime dependency,
meant for local automation, scheduled scripts and for learning how a DAG
scheduler works. It is not a replacement for Airflow, Prefect or Dagster.

## Documentation

| | |
| --- | --- |
| [Tutorial](docs/tutorial.md) | a five-minute walk-through with the bundled examples |
| [Reference](docs/reference.md) | every command, option, workflow key, state and exit code |
| [Integration](docs/integration.md) | the JSON output and exit codes other programs can rely on; workflows that run other programs |
| [Troubleshooting](docs/troubleshooting.md) | common errors and what to do |
| [Architecture](docs/architecture.md) | modules, design decisions, platform differences |
| [SECURITY.md](SECURITY.md) | how to report a problem; what is and is not protected |
| [CONTRIBUTING.md](CONTRIBUTING.md) | set-up, the checks to run, the rules |

## Why

Most automation starts as a script that calls other scripts. That works until a
step in the middle fails: you either re-run everything, or comment out the parts
that already finished. A full orchestration platform solves this, but brings a
server, a database and a deployment with it. flowrunner sits in between: one
YAML file, one command, one SQLite file.

## Features

- YAML workflows: tasks with `needs`, `shell` or `python` steps, `env`, `args`,
  `retries` with exponential backoff and jitter, `timeout`, conditional `when`.
- Strict validation with all problems reported at once: unknown and duplicate
  keys, unknown or self dependencies, dependency cycles (with the cycle path),
  invalid `when` expressions, invalid schedules.
- Topological scheduling with parallel execution, bounded by `max_parallel`.
- Resume: successful tasks are kept, including their outputs; the rest re-run.
  A run whose runner was killed can be resumed too, see
  [Measured: crash recovery](#measured-crash-recovery).
- Trigger rules (`always`, `on_failure`) for clean-up and notification tasks.
- A per-run lock, so two processes cannot execute the same run at once.
- Python steps return JSON values that downstream steps and `when` conditions
  can read; `when` is evaluated by a small interpreter built on `ast`, not `eval`.
- A foreground scheduler: fixed interval or five-field cron expressions, with
  month and weekday names and shortcuts such as `@hourly`.
- A graceful stop on Linux and macOS: a task that is timed out or cancelled
  gets SIGTERM and a grace period before it is killed, and background
  processes a step leaves behind are stopped with it. **On Windows a task is
  killed at once, without warning**; see
  [Stopping tasks](docs/reference.md#stopping-tasks).
- `flowrunner prune` to delete old runs and their logs.
- Runs other programs: `capture: json` makes a shell step's output the task's
  output, `${{ tasks.scrape.output.items }}` passes a field on,
  `ok_exit_codes: [0, 3]` accepts a tool's "partial result" exit code, `produces`
  fails a step that did not write its file, and `background: true` keeps a
  helper process (a local server, say) for the tasks that need it and stops
  it afterwards, also on failure and Ctrl+C.
- Can be run by other programs: `--json`, documented exit codes and
  `run_workflow()`. See [integration](docs/integration.md).

## Install

Requires Python 3.11 or newer; the only runtime dependency is PyYAML.
**Do not `pip install flowrunner` by name.** This project is not published on
PyPI; a package of that name there is a different project. Changes are listed in [CHANGELOG.md](CHANGELOG.md).

### Install a release

Download the wheel (`flowrunner-<version>-py3-none-any.whl`) from the
[Releases page](https://github.com/Aryan774-code/flowrunner/releases) and
install the file:

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install flowrunner-0.4.5-py3-none-any.whl
flowrunner --version
```

The examples are not part of the wheel. They are in the "Source code" archive
on the same page, and in the repository.

### Install from a clone

```bash
git clone https://github.com/Aryan774-code/flowrunner.git
cd flowrunner
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

`[dev]` adds pytest, pytest-cov, hypothesis, ruff, mypy, build and twine.
`python -m flowrunner` does the same as the `flowrunner` command.

## Quick start

The repository ships three example workflows that use only Python steps and the
standard library, so they run the same way on every platform and need no
network access, and a fourth that drives stand-in command-line programs
([integration](docs/integration.md)). The output below was captured from real
runs on Linux with Python 3.12; run ids, times and durations will differ. The
[tutorial](docs/tutorial.md) goes further: logs, trigger rules, scheduling and pruning.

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

Tasks on one level may run in parallel. An invalid file is rejected with
every problem listed, and exit code 2.

```console
$ flowrunner run examples/etl_pipeline.yml
[09:08:13] run                started etl_pipeline (20261229-033813-60ee7d): 6 task(s), max_parallel=3
[09:08:13] generate           started (attempt 1/1)
[09:08:13] generate           success in 0.07s
[09:08:13] clean              started (attempt 1/1)
[09:08:14] clean              success in 0.07s
[09:08:14] revenue_by_region  started (attempt 1/1)
[09:08:14] top_products       started (attempt 1/1)
[09:08:14] top_products       success in 0.04s
[09:08:14] revenue_by_region  success in 0.07s
[09:08:14] report             started (attempt 1/1)
[09:08:14] report             success in 0.03s
[09:08:14] archive            skipped: condition is false (params.archive)
[09:08:14] run                finished: success (1 skipped, 5 success) in 0.26s
Run 20261229-033813-60ee7d: success (1 skipped, 5 success) in 0.26s
```

`revenue_by_region` and `top_products` start together because both only need
`clean`. `archive` is skipped because `params.archive` is false.

The second example retries a flaky step and can simulate an outage:

```console
$ flowrunner run examples/retry_and_resume.yml --param simulate_outage=true
[09:08:14] run                started retry_and_resume (20261229-033814-ff51e3): 5 task(s), max_parallel=4
[09:08:14] load_rates         started (attempt 1/4)
[09:08:14] audit              started (attempt 1/1)
[09:08:14] load_rates         WARNING: attempt 1 failed (exit code 1: ConnectionError: simulated flaky source (attempt 1)); retrying in 0.2s
[09:08:14] load_rates         started (attempt 2/4)
[09:08:14] load_rates         WARNING: attempt 2 failed (exit code 1: ConnectionError: simulated flaky source (attempt 2)); retrying in 0.4s
[09:08:14] audit              success in 0.37s
[09:08:14] load_rates         started (attempt 3/4)
[09:08:15] load_rates         success in 0.78s
[09:08:15] convert_prices     started (attempt 1/1)
[09:08:15] convert_prices     success in 0.04s
[09:08:15] deliver            started (attempt 1/1)
[09:08:15] deliver            ERROR: failed: exit code 1: RuntimeError: simulated outage: delivery target unavailable
[09:08:15] summary            WARNING: not run: upstream failed (deliver)
[09:08:15] run                ERROR: finished: failed (1 failed, 3 success, 1 upstream_failed) in 0.86s
Run 20261229-033814-ff51e3: failed (1 failed, 3 success, 1 upstream_failed) in 0.86s
Inspect with: flowrunner status 20261229-033814-ff51e3
Resume with:  flowrunner resume 20261229-033814-ff51e3
```

The process exits with code 1. `audit` is independent of the failing chain, so
it still ran. `flowrunner status RUN_ID` shows the tasks of the run again.
Resuming re-runs only `deliver` and `summary`. The three tasks that succeeded
are kept, and their stored outputs are handed to the resumed steps:

```console
$ flowrunner resume 20261229-033814-ff51e3 --param simulate_outage=false
[09:08:15] run                resuming retry_and_resume (20261229-033814-ff51e3): 3 task(s) kept, 2 to run
[09:08:15] deliver            started (attempt 1/1)
[09:08:15] deliver            success in 0.03s
[09:08:15] summary            started (attempt 1/1)
[09:08:15] summary            success in 0.07s
[09:08:15] run                finished: success (5 success) in 0.11s
Run 20261229-033814-ff51e3: success (5 success) in 0.11s
```

## A workflow file

```yaml
name: nightly_report
params:
  rows: 200                           # override with --param rows=50
tasks:
  extract:
    python: mypackage.steps:extract   # module:callable, returns a JSON value
    args: {limit: 100}
    retries: 3
    timeout: 120
  notify:
    needs: extract
    shell: [python, notify.py, --ok]  # a list runs without a shell
    when: params.rows > 0 and tasks.extract.output.count > 0
  cleanup:
    needs: notify
    trigger: always                   # runs even if something above failed
    shell: rm -rf build/tmp
```

Every key, the `when` language, task states, trigger rules and the rules of a
resume are in the [reference](docs/reference.md).

## Commands

| Command | Purpose | Exit code |
| --- | --- | --- |
| `flowrunner validate FILE [--json]` | check a workflow, print the execution plan | 0 valid, 2 invalid |
| `flowrunner run FILE [-p K=V] [--max-parallel N] [-q] [--json]` | run once | 0 success, 1 failed |
| `flowrunner resume RUN_ID [-p K=V] [--json]` | continue a failed or interrupted run | 0 success, 1 failed, 2 if it is still being executed |
| `flowrunner status [RUN_ID] [--json] [-n N]` | list runs or show one run | 0 |
| `flowrunner logs RUN_ID [TASK] [--attempt N]` | print the output of every task, or of one | 0 |
| `flowrunner schedule FILE [--every 5m \| --cron EXPR] [--max-runs N]` | run repeatedly in the foreground | 0 if every run succeeded |
| `flowrunner prune (--keep N \| --older-than AGE) [--dry-run] [--json]` | delete old runs and their logs | 0 |

Usage errors, unknown runs and unknown tasks exit with 2, an interrupted
command (Ctrl+C, SIGTERM, SIGHUP, Ctrl+Break on Windows) with 130. State lives
in `./.flowrunner`; change it with `--state-dir` or `FLOWRUNNER_HOME`. All
options are in the [reference](docs/reference.md#commands).

## Stability

flowrunner stays at 0.x; there is no 1.0 promise. Within 0.4.x the JSON
shapes and exit codes in [docs/integration.md](docs/integration.md) will not
change, apart from new fields. Everything else may change in any release: text
output, workflow keys, the state directory, events and other Python names.

## Measured: crash recovery

The claim "a killed run can be resumed" is tested by killing the runner on
purpose. `tests/crash_harness.py` takes a workflow of eight tasks (a fan-out,
a step that is retried, a skipped task, a shell step, an alert and a
clean-up), runs it once without interruption, and then, for every kill point,
starts it afresh, kills the runner, resumes with the ordinary
`flowrunner resume`, and compares the result with the uninterrupted run: the
run status, each task's status, attempts, exit code, error and output, and
every file the steps wrote. It also checks that no task the resume kept was
executed again. A kill point is every write to the state database and every
logged event of a run (36 of them); the runner ends itself there with
SIGKILL, so no clean-up code runs.

| Where the runner was killed | Workflow that succeeds | Workflow with a failing task |
| --- | --- | --- |
| at each of the 36 steps of a run | 36 of 36 | 36 of 36 |
| at step 8, 20 or 32, and then the resume at each of its steps | 69 of 69 | 77 of 77 |
| from outside (`Popen.kill`) at 20 moments spread over a run | 20 of 20 | 20 of 20 |

In all, 258 of 258 kill points ended in the same state as the uninterrupted run.

One run of the harness on Linux (Python 3.12, Intel Core Ultra 9 185H),
version 0.3.0, repeated with the same counts on 0.4.0. They were also the same before the fixes of 0.3.0: no kill
point failed, so none of the fixes came out of these numbers. One related bug
was found by reading the code while the harness was written (a half-written
line in `events.jsonl` after a kill, see the changelog).

What this does and does not show:

- The workflows and their steps are synthetic and were written alongside the
  tool, for this test. The steps are short and safe to repeat (they replace
  their output files atomically). A step of yours that is not safe to repeat
  will be repeated all the same if the runner dies while it runs.
- A kill before the run is recorded (the first kill point) leaves nothing to
  resume; the harness then starts a new run. The runner is killed, not the
  machine: durability across a power cut rests on SQLite and was not tested.
- Tasks a killed runner leaves behind keep running; the harness waits for
  them. flowrunner does not stop them, see [Limitations](#limitations).
- The harness workflow has no helper process (`background: true`).
- Linux only for the full numbers. CI runs a sample of the kill points on
  every platform and all of them on one Linux job.

Reproduce with `python tests/crash_harness.py` (about seven minutes).

## Tests

`python -m pytest`, `ruff check .`, `mypy src` and `python -m build`; see
[CONTRIBUTING.md](CONTRIBUTING.md). The suite needs no network access. Besides
the example-based tests there are property tests (hypothesis) for cron,
intervals, the dependency graph, the `when` evaluator and parameter names, a
test that runs the commands of this page and of the tutorial and compares
their output, one that fails when a command-line option is missing from the
reference, and one that checks real `--json` output against the documented shapes.

GitHub Actions runs the tests on Ubuntu with Python 3.11 to 3.14, on Windows
and on macOS, with a coverage floor on Linux, plus ruff, mypy and a build.
The macOS job may fail, because GitHub has repeatedly cancelled it for lack of
runners, so a release may not have been tested there. A release runs the same
jobs first, except the macOS one.

## Limitations

- **Single machine, single process.** No distributed execution, no server, no
  web interface, no daemon. The scheduler runs in the foreground; use the
  operating system's service manager if it has to survive a reboot. Runs
  missed while it was not running are not made up for.
- **Windows kills tasks and helper processes at once.** There is no SIGTERM,
  no `grace_period` and no clean-up of processes a step leaves behind there.
  A test sends Ctrl+Break from another process on Windows; Ctrl+C typed at a
  console has no automated test.
- **The lock covers engines, not orphans.** If flowrunner itself is killed
  outright (`kill -9`, or `terminate()` on Windows), the lock is released at
  once, but tasks and helper processes it had started keep running, and a
  helper may still hold its port. `status` shows such a run as `interrupted`;
  stop what is left before resuming. The lock also relies on working file
  locks, which some network file systems do not provide.
- **Helper processes are not supervised.** One that dies is not restarted.
  `ready: {port: ...}` and `ready: {http: ...}` refuse to start a helper where
  another program already answers, but cannot tell the two apart later.
- **A resume repeats what was running**, so steps should be safe to repeat.
  It keeps successful tasks: if a clean-up task removes something an earlier,
  successful task created, that task is not repeated.
- **Process start-up cost.** Every step starts a new interpreter, and outputs
  travel as JSON through a file and the database: fine for steps that take
  seconds, wasteful for hundreds of tiny steps or for large data.
- **Attempt headers are plain text.** A task that prints a line looking exactly
  like `--- attempt 1 ---` confuses `logs --attempt`.
- **Task ids that differ only in case** (`build`, `Build`) share files on
  case-insensitive file systems (Windows, macOS by default). Avoid them there.
- **Cron is local time only**, has no `@reboot`, no seconds field and no
  `L`/`W`/`#` extensions. Timeouts are per attempt.
- **Shell strings are passed to the platform shell as written** (on Windows,
  one line only). Never build them from untrusted input: [SECURITY.md](SECURITY.md).

## License

MIT, see [LICENSE](LICENSE).
