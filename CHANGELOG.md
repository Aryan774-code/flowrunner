# Changelog

## 0.4.6 - 2027-01-02

The first fix matters for security: update if a workflow starts `.cmd` or `.bat`
files on Windows.

### Fixed

- **The name of a folder can no longer run as a command on Windows.** With
  `shell: [./tool.cmd]` in a folder called `x&command&y`, `cmd.exe` ran `command`
  and not the file. For the same reason `.cmd` and `.bat` files did not start in
  ordinary folders such as `R&D`, `app(1)`, `a,b` or `v=1`. 0.4.4 brought this for
  programs with a relative path; with a full path it was always so. These folders
  now work, for helper processes too.
- **A process that a step left behind on Windows no longer writes into the next
  attempt.** With `capture`, its lines could become part of the output of the
  retry, and the task was a success. In the log it wrote over the lines of the next
  attempt, and `logs --attempt 2` said that there was no such attempt. A
  `ready: {log: ...}` check could take its lines for those of the new helper. With
  `capture` the same could happen on Linux and macOS, with a process in a session
  of its own.
- **A helper process is stopped as soon as nothing needs it.** When the last task
  that needed it was skipped, or not run because another one had failed, the helper
  went on until some other task ended.
- **`flowrunner logs ... | head` ends quietly on Windows too.** It printed
  `[Errno 22] Invalid argument` and ended with exit code 120.
- **`'path' in env` and `env.path` agree on Windows.** In `when`, `env.Path` found a
  variable whatever the case of its name, but `'Path' in env` did not.
- **`prune` no longer leaves the files of a run behind for good.** When a file was
  open in another program, or `prune` was stopped halfway, the run was gone from the
  database and no later `prune` found its directory. The files now go first.
- The page about surprises in YAML said that `1e3` is a number. It is text. The page
  now names two values that do change: `12:30` is read as 750, and `010` as 8.

### Changes you may notice

- On Windows, a `.cmd` or `.bat` file does not start when its path has the name of a
  variable between `%` signs in it, such as `C:\100%TEMP%\tool.cmd`. `cmd.exe` would
  put the value of the variable there. The message says so. Rename the folder.
- The program of a `shell:` list may have `&` and the like in it when it comes from a
  `${{ ... }}` value. The other items are checked as before.
- When `prune` cannot delete the files of a run, the run stays in `status`, and in
  `prune --json` it counts as `kept` and is not in `removed`. `problems` names it as
  before.
- While a step with `capture` runs, its output is in `<task>.stdout.1`. It gets the
  name `<task>.stdout` when the attempt has ended.
- On Windows, what a process that was left behind prints after the next attempt has
  started is not kept.

## 0.4.5 - 2027-01-02

The first fix matters for security: update if a workflow passes values to a `.cmd`
or `.bat` file on Windows.

### Fixed

- **A value can no longer run as a command in a batch file on Windows.** With
  `shell: [./tool.cmd, "${{ tasks.fetch.output }}"]`, an output such as
  `hello&del notes.txt` ran the second part, and the arguments after it were lost.
  The pages said that a value in a list is always one argument. That was not true
  for `.cmd` and `.bat` files, which Windows starts through `cmd.exe`. Such a value
  now fails the task before anything is started, for helper processes too. Both
  pages are corrected.
- **`logs`, `status`, `run` and the other commands keep every character when their
  output goes to a file or a pipe on Windows.** `₹ 250 ✓ 日本` became `? 250 ? ??`.
  The stored logs were always right.
- **The `env` of a task wins over the workflow's on Windows also when the names
  differ in case.** With `Region` in the workflow and `REGION` in the task, the task
  could get the value of the workflow.
- **`schedule` uses a changed `schedule:` block.** It read the file again before
  every run but kept the times it had started with. It now takes the new ones and
  prints a line that says so. An invalid file still keeps the old schedule.

### Changes you may notice

- On Windows, an item of a `shell:` list that has a `${{ ... }}` value in it and goes
  to a `.cmd` or `.bat` file must not have a line break or one of `& | < > ^ % " )`.
  The attempt fails with `could not start process`, and the message names the task
  and the placeholder. Some harmless values are refused too, such as `Q&A`,
  `Report (final)` or a web address with `&`. Start the real `.exe` or `python`
  instead. Arguments without a placeholder are passed as before.
- On Windows, output that goes to a file or a pipe is UTF-8 and no longer in the code
  page of the system. A program that reads it has to expect UTF-8. Windows
  PowerShell 5.1 needs `[Console]::OutputEncoding = [Text.Encoding]::UTF8` for that.
  `PYTHONIOENCODING=cp1252` gives the old encoding back. Output on a console is as
  before, and so is `--json`, which is plain ASCII.
- On Windows, `env.Path` and `env.PATH` read the same variable in `when`.
- A running `schedule` follows edits of the `schedule:` block, from the run after the
  next one on. `--every` and `--cron` still win over the block.

## 0.4.4 - 2027-01-01

Most of these fixes are for Windows.

### Fixed

- **A `shell:` string with several lines no longer runs only its first line on
  Windows.** `cmd.exe` stops reading at the first line break, so a `shell: |`
  block with three commands ran one of them and the task was a success. Such a
  string is now refused on Windows, and the message says what to write instead. A
  string that began with a blank line ran nothing at all; it runs now. Linux and
  macOS always ran every line and still do.
- **The program of a `shell:` list is looked up for the task on Windows too.** A
  relative path such as `.venv/Scripts/python.exe` was searched from the directory
  flowrunner was started in, so it was not found, or the file of that name in
  another project ran. It is now relative to the task's `cwd`. A bare name such as
  `python` is looked up with the `PATH` the task runs with. A `PATH` in `env` was
  ignored, and in a virtual environment `python` was the one outside it.
- **`is` and `is not` in `when` compare values.** `tasks.build.status is 'success'`
  was false after a success, and `is not` was true, because the two strings were
  not the same object in memory.
- **`ready: {log: ...}` sees `\n` at the end of a line on Windows.** The pattern saw
  `\r\n`, so one that ended in `$` did not match, and a group such as `(?P<url>.+)`
  had a `\r` at its end.
- **Several flowrunner processes can start at once in a new state directory.** One of
  them could stop with `database is locked` without waiting. It now waits up to 30
  seconds, as it does everywhere else.

### Changes you may notice

- On Windows, `validate`, `run`, `resume` and `schedule` refuse a workflow that has a
  `shell:` string with more than one line. Put the commands on one line with `&&`
  between them, make them separate tasks, or write one command as a list. When the
  line break comes from a placeholder, the attempt fails and nothing is started.
- On Windows, a relative program in a `shell:` list is no longer searched from the
  directory flowrunner was started in, and the `PATH` comes before the folders of
  Windows and of the Python that runs flowrunner. So `[python, ...]` in an active
  virtual environment now runs the Python of that environment, with its packages.
- A condition with `is` or `is not` between two texts or numbers can give another
  result than before: the one it reads like.
- On Windows, a `ready: {log: ...}` pattern that contains `\r\n` does not match any
  more. Write `\n`, or `\r?\n` for older versions too.

## 0.4.3 - 2027-01-01

### Fixed

- **After a resume, a task waits for the helper even when the task between them is
  kept.** With `server <- a <- b`, where `a` had succeeded and `b` had not, the
  resume started `server` and `b` at the same moment, so `b` could fail because
  nothing answered yet. `b` now waits until `server` is ready, and is
  `upstream_failed` if `server` does not start.
- **`ready: {file: ...}` no longer takes a file of an earlier run for a sign that
  the helper is ready.** The next tasks started at once and could read the old
  file, for example the port of a server that was gone. The file now has to
  appear, or be written again, after the helper was started.

### Changes you may notice

- A helper that writes its `ready` file only when the file is missing is not ready
  when the file is already there, and fails after `timeout`. The error says so. Let
  it write the file each time, or delete the file first. flowrunner never deletes
  it.

## 0.4.2 - 2026-12-31

### Fixed

- **A leftover server is no longer taken for the helper.** With `ready: {port:
  ...}` or `ready: {http: ...}`, a program that already answered there, such as
  a server left behind by a killed run, made the helper look ready although it
  could not start. The next tasks talked to the old server and the run ended as
  a success. flowrunner now looks before it starts the helper; if something
  answers, the attempt fails with `helper process was not started: port 8765 on
  127.0.0.1 is already in use by another program`, and `retries` applies.
- **The example `multi_tool.yml` starts its demo site at once.** The site first
  looked up the name of the machine, which nothing needs. Where that lookup is
  slow, as it can be on macOS, the helper was not ready after 30 seconds.

### Changes you may notice

- A workflow whose helper joins a service that is already running (for example
  `docker compose up` for containers that are up) now fails if `ready` asks for
  the port or address of that service. Use `ready: {log: ...}` there, or leave
  `ready` out.

## 0.4.1 - 2026-12-31

Two additions for workflows that run other programs, found by running real
tools under flowrunner. A workflow file that does not use the new keys runs
as before; the one thing that reads differently is listed first.

### Changes you may notice

- **The error of a failed step with `capture`** no longer ends with the last
  line of its standard output. A tool that printed indented JSON and ended
  with exit code 3 used to fail with `exit code 3: }`. Now it is
  `exit code 3 (standard output was not read; see the task's log)`, with the
  last line of standard error in between if there is one. Steps without
  `capture` are reported as before.
- **A task of `validate --json` has a new field, `ok_exit_codes`.** The other
  fields are unchanged.

### Added

- **`ok_exit_codes`** on a shell step: the exit codes that count as success
  (default `[0]`), for tools that have a code for "finished, but look at the
  result". With a listed code the task is a `success`, `capture` and
  `produces` apply as after exit code 0, and the run report has the real
  `exit_code`. Other codes fail the attempt and are retried as before. The
  progress line and the `task_succeeded` event name a code that is not 0.
  A non-empty list of integers from 0 to 255; not for Python steps or helper
  processes.
- **`ready: {http: URL}`** for a helper process: ready when a GET request to
  the address is answered with a 2xx status. For a service whose port is open
  before it can answer. Standard library only, proxy settings are not used.
- **`examples/partial_result.yml`** with a stand-in tool that ends with exit
  code 3 and a complete report.

## 0.4.0 - 2026-12-29

A release about working with other programs: a workflow can now drive
command-line tools properly, and flowrunner itself can be driven by a program
that reads JSON. Nothing changes for a workflow file that does not use the new
keys, with the exceptions listed first.

### Changes you may notice

- **`${{` is now special** in `shell`, in a task's `env`, in `cwd` and in the
  new `produces` and `ready`. A file that contains it there is checked as a
  placeholder, and `validate` rejects one that is not a reference such as
  `${{ params.name }}`. Write `$${{` for a literal `${{`.
- **Every object of `status --json` has a new field, `"schema_version": 1`.**
  The list is still a list and the other fields are unchanged.
- **Ctrl+Break on Windows** stops a run the way Ctrl+C does (tasks stopped,
  run recorded as failed, exit code 130). It used to end flowrunner on the
  spot.
- **`flowrunner.cli._run_as_dict` and `_is_interrupted`** moved to
  `flowrunner.api` as `run_report` and `is_interrupted`. They were private.

### Added

- **`capture: json` / `capture: text`** on a shell step: its standard output
  becomes the task's output, as the return value of a Python step does.
  Standard error still goes to the log. Output that is empty, not JSON, not
  UTF-8 or larger than 16 MiB fails the task.
- **Placeholders**: `${{ params.NAME }}` and `${{ tasks.ID.output.FIELD }}`
  are filled in when a task starts. A placeholder without a value fails the
  task instead of leaving a hole in the command, and `validate` rejects one
  that reads a task which is not upstream.
- **`produces`**: files a step has to leave behind. A missing one fails the
  task with `expected output file is missing: PATH`.
- **Helper processes**: `background: true` starts a command and leaves it
  running; `ready` (`port`, `file` or `log`, with a `timeout`) says when the
  tasks that need it may start. It is stopped when those tasks have ended and
  at the latest when the run ends: after a failure, on Ctrl+C, SIGTERM and
  SIGHUP, and on Ctrl+Break on Windows. A resume starts it again if a task
  below it runs. This is not a daemon: a helper never outlives its run,
  unless flowrunner itself is killed outright.
- **`--json`** on `run`, `resume`, `validate` and `prune`, next to the one
  `status` had: one JSON document on standard output, progress and errors on
  standard error. `run --json` also prints the report when the run was
  interrupted, so the caller knows what to resume.
- **`docs/integration.md`**: the JSON shapes with `schema_version`, the exit
  codes, how to stop a run from another program, and the keys above. A test
  checks real output against the page.
- **`run_workflow`, `resume_run` and `get_run`**, importable from
  `flowrunner`, return the same report as `--json`.
- **`examples/multi_tool.yml`** with four stand-in programs in
  `examples/tools/`: a helper process, captured JSON passed on as arguments,
  expected output files. It needs no network; the helper listens on
  127.0.0.1 only.
- Events `helper_started` and `helper_stopped`; the file
  `runs/<run-id>/<task>.stdout` for a task with `capture`.

### Not built

- Nothing watches a helper process while it runs, and nothing stops one that
  a killed flowrunner left behind. Both are described under Limitations in
  the README.
- `logs` and `schedule` have no JSON mode.

## 0.3.0 - 2026-12-29

A release about proof: a review of 0.2.0, a crash recovery harness, property
tests, documentation that is checked against the program, and downloadable
releases.

### Changes you may notice

- **Intervals accept ASCII digits only.** `٣s` and `１０s` were read as 3 and
  10 seconds next to a unit and are now refused, as they already were when
  written without a unit.
- **An empty `--every ""` or `--cron ""`** is an error. It used to be ignored,
  and the `schedule:` block of the file was used instead.
- **Task ids that are device names on Windows** (`nul`, `con`, `prn`, `aux`,
  `com1`, `lpt1` and so on) get a leading `~` in their file names
  (`runs/<run-id>/~nul.log`), on every platform. On Windows the output of
  such a task was lost and a Python step with such an id could not return a
  value. Logs of such tasks written by 0.2.0 on Linux or macOS are not found
  by `flowrunner logs` any more.
- **`flowrunner.logs.read_events`** leaves out a line that is not a JSON
  object instead of raising.

### Fixed

- A runner that was killed while it wrote an event left half a line in
  `events.jsonl`, and the first event of the resume was glued to it, which
  made both unreadable. New events now start on a line of their own.
- `events.jsonl` is written with `\n` line endings on every platform.
- An interval that is too large for a floating-point number
  (`every: 1000...0` with hundreds of digits) and a cron field with thousands
  of digits ended in a traceback instead of a validation error.
- A cron search starting in the last months of the year 9999 raised
  `OverflowError` instead of "never matches".
- `validate` printed `schedule: cron None` for
  `schedule: {cron: null, every: 5m}`.

### Added

- `tests/crash_harness.py`: kills the runner at every database write and
  logged event of a run, resumes, and compares the final state with an
  uninterrupted run; also kills the resume, and kills from outside. The
  README reports the numbers. A sample runs in the normal test suite.
- Property tests (hypothesis) for cron, intervals, cycle detection and
  ordering, the `when` evaluator, parameter names, retry delays, task logs
  and whole workflow files. `hypothesis` joins the `dev` extra.
- `docs/tutorial.md`, `docs/reference.md`, `docs/troubleshooting.md`,
  `docs/architecture.md`, `SECURITY.md` and `CONTRIBUTING.md`. The README is
  shorter and links to them.
- Tests that run the commands shown in the README and the tutorial and
  compare the output, and that fail when a command-line option, workflow key,
  event name or exit code is missing from the reference.
- A release workflow: pushing a tag `vX.Y.Z` that matches the package version
  builds the wheel and the source archive and publishes them as a GitHub
  Release, with this file's section as notes. The README explains how to
  install a release.

### Documentation

- Windows: the fact that tasks are killed at once, without SIGTERM or
  `grace_period`, is stated in the feature list, the reference, the
  troubleshooting page and the limitations.
- macOS has no `setsid` command; the reference says how to keep a background
  process alive there.
- The macOS CI job may fail without failing the run. GitHub has cancelled it
  repeatedly for lack of runners, so no macOS test run has completed yet.

## 0.2.0 - 2026-12-29

### Changes you may notice

These fixes change what existing workflows do:

- **Parameters in the environment.** Lists, mappings and `null` are exported
  as JSON (`["a", "b"]`, `null`) instead of Python's notation (`['a', 'b']`,
  `None`). Strings, numbers and booleans are exported as before.
- **Parameter names** must consist of letters, digits and `_` and must not
  start with a digit. Names such as `my-param` or `a=b` are rejected by
  `validate` and `--param`, and so are two names that differ only in case.
- **Python steps** find the workflow's directory after the standard library,
  no longer before it, and the task's working directory is not searched. A
  step module that has the name of a standard-library module is no longer
  importable; rename it.
- **Stopping a task** (timeout, Ctrl+C) sends SIGTERM first and SIGKILL after
  `grace_period` seconds (default 5) on Linux and macOS. A task that ignores
  SIGTERM therefore takes up to 5 seconds longer to stop.
- **Background processes** that a step leaves in its process group are stopped
  when the attempt ends, on Linux and macOS. Start a process that is meant to
  stay with `setsid`.
- **Resume** runs the successful tasks below a previously skipped task again
  if that task runs this time.
- **Validation is stricter**: infinite numbers, cron steps larger than their
  field (`*/61`), and intervals written as `1_0`, `1e3`, `inf` or `nan` are
  rejected. `--max-runs`, `--max-parallel`, `status -n` and `logs --attempt`
  must be at least 1.
- **`status`** shows `interrupted` instead of `running` for a run whose runner
  is gone, also in `--json`.
- **The state database** switches to SQLite's write-ahead log, so
  `flowrunner.db-wal` and `flowrunner.db-shm` appear beside it. Older
  databases are adopted as they are.

### Added

- `flowrunner prune --keep N | --older-than AGE [--dry-run]` deletes old runs
  and their log directories and skips runs that are being executed.
- Graceful stop: SIGTERM, the new per-task `grace_period`, then SIGKILL; the
  process group is cleaned up after every attempt (POSIX only).
- Cron month and weekday names (`0 9 * * MON-FRI`) and the shortcuts
  `@hourly`, `@daily`, `@midnight`, `@weekly`, `@monthly`, `@yearly` and
  `@annually`.
- `retry_jitter` (0 to 1) spreads retry delays at random.
- `status` recognises runs whose runner was killed by probing the run lock.
- The `tasks_reset` event, written when a resume withdraws kept results.
- The state database stores a schema version and refuses a file written by a
  newer flowrunner.
- A `py.typed` marker; project URLs and Python 3.11 to 3.14 classifiers.
- CI: Python 3.11 to 3.14 on Ubuntu, one Windows and one macOS run, ruff,
  mypy, a coverage floor and a package build.

- `trigger: all_success | always | on_failure` per task, for clean-up and
  notification tasks. The default is the previous behaviour.
- `flowrunner logs RUN_ID [TASK] [--attempt N]` prints stored task output.
- A per-run lock held by the operating system: a run that is being executed can
  no longer be resumed by a second process.
- `context["statuses"]` for Python steps: the state of the upstream tasks.
- Example workflow `examples/cleanup_and_notify.yml`.

### Changed

- The version is written in one place, `flowrunner.__version__`.
- SQLite: a 30 second busy timeout and write-ahead logging.
- `schedule` keeps going when a run cannot be started or ends in an unexpected
  error; the error is printed and the run counts as failed.
- The CI workflow runs on pushes to `main` and on pull requests only.
- Log sections written after a resume are headed `--- attempt 1 (resume 1) ---`.
- `schedule` reports a workflow file that has become invalid and tries again at
  the next tick instead of exiting.
- Validation now rejects duplicate YAML keys, schedules that never fire, cron
  fields such as `*/` or `+5`, intervals over 100 years and environment names
  that are empty or contain `=`.

### Fixed

- A parameter name containing `=` made every task fail to start, and names
  that differ only in case silently overwrote each other in the environment.
- A file such as `json.py` beside the workflow replaced the standard library
  module in Python steps and made them fail.
- After a resume, tasks below a skipped task kept their old result although
  the skipped task now ran.
- `retry_delay: .inf`, `timeout: .inf`, the cron step `*/61` and the interval
  `"1_0"` passed `validate`.
- `when: tasks.my-task.status == ...` was reported as unsupported syntax; the
  message now says to write `tasks["my-task"]`.
- A run whose runner was killed stayed `running` in `status` for ever.
- `schedule` exited on an unexpected error in one run, and `--max-runs 0`
  ended at once with exit code 0.
- Ctrl+C started the tasks that were still waiting for a free worker.
- SIGTERM and SIGHUP left running tasks behind and the run marked `running`;
  they are now handled like Ctrl+C.
- A closed output pipe (`flowrunner run ... | head`) or a console that cannot
  encode a message aborted the run.
- Daylight saving time: cron runs could start an hour early or late, and
  intervals could fire twice at once or skip an hour.
- Cron expressions for 29 February "never matched" around the year 2100.
- Large `retry_backoff` or `retry_max_delay` values ended a task with an
  internal `OverflowError` instead of retrying.
- YAML dates in `params` were compared as dates in a run but as strings after a
  resume. They are strings in both now.
- `when: tasks[params.x]...` could read tasks that are not upstream, with a
  result that depended on timing.
- A task id could end with a newline, which ended up in the log file name.
- The header of the next attempt was glued to output without a final newline.
- Python steps could crash when printing characters outside the platform's
  default encoding; task output is now written as UTF-8.
- The error detail of a failed task was found by loading its whole log.
- Files that are not UTF-8, impossible dates, a damaged state database and an
  unusable state directory produced tracebacks instead of error messages.
