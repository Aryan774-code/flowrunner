# Changelog

## Unreleased

### Added

- `trigger: all_success | always | on_failure` per task, for clean-up and
  notification tasks. The default is the previous behaviour.
- `flowrunner logs RUN_ID [TASK] [--attempt N]` prints stored task output.
- A per-run lock held by the operating system: a run that is being executed can
  no longer be resumed by a second process.
- `context["statuses"]` for Python steps: the state of the upstream tasks.
- Example workflow `examples/cleanup_and_notify.yml`.

### Changed

- Log sections written after a resume are headed `--- attempt 1 (resume 1) ---`.
- `schedule` reports a workflow file that has become invalid and tries again at
  the next tick instead of exiting.
- Validation now rejects duplicate YAML keys, schedules that never fire, cron
  fields such as `*/` or `+5`, intervals over 100 years and environment names
  that are empty or contain `=`.

### Fixed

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
