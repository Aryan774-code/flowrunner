# Changelog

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
