# Architecture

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
| `executor.py` | runs one attempt as a subprocess, enforces the timeout, stops the process group; reads captured output, starts helper processes |
| `templates.py` | checks and fills in `${{ ... }}` placeholders, with the parser of `conditions.py` |
| `api.py` | the run report (`--json`) and `run_workflow`, `resume_run`, `get_run` |
| `pyrunner.py` | child-process entry point that imports and calls a Python step |
| `store.py` | SQLite schema and thread-safe access; resume bookkeeping |
| `logs.py` | JSON-lines event log with a console mirror; layout of the task logs |
| `locks.py` | per-run lock (`flock` / `msvcrt.locking`) and the probe `status` uses |
| `schedule.py` | interval and cron triggers, foreground scheduler loop |
| `cli.py` | argument parsing and output formatting |

## Design decisions

- **Threads schedule, processes execute.** Worker threads only wait on child
  processes, so the GIL is not a bottleneck and every step can be killed.
- **The scheduling loop is the only place that decides task states.** Workers
  report an attempt result; the loop persists it and works out what became
  runnable, skipped or blocked.
- **Every state change is committed immediately.** If the engine itself is
  killed, the database still describes what had finished, and `resume` treats
  tasks left in `running` as not done. `tests/crash_harness.py` kills the
  runner before every one of those writes and checks that a resume ends in
  the same state as an uninterrupted run.
- **The operating system holds the run lock.** `run` and `resume` lock an open
  file, so the lock disappears with the process, however it ends. There is no
  process id or time stamp that could be stale.
- **Resume re-reads the workflow file.** Fixing a step or the YAML and then
  resuming is the intended workflow; a `workflow_changed` warning is logged
  when the file differs from the one the run started with.

- **A helper process belongs to the scheduling loop, not to a worker.** A
  worker starts it and waits until it is ready; the loop stops it, in a
  `finally`, after the thread pool has shut down, so a helper that became
  ready during an interrupt is not missed. Nothing watches a helper while it
  runs: if it dies, the tasks that need it fail on their own.

## Platform differences

| | Linux | macOS | Windows |
| --- | --- | --- | --- |
| Run lock | `flock` | `flock` | `msvcrt.locking` |
| Each attempt in its own process group | yes | yes | no |
| Stop: SIGTERM, `grace_period`, SIGKILL | yes | yes | no: `taskkill /F /T` at once |
| Background processes stopped after an attempt | yes | yes | no; the next attempt gets a new log file with a copy of the old one |
| Helper processes stopped when the run ends | SIGTERM, `grace_period`, SIGKILL | the same | `taskkill /F /T` at once |
| Signals to flowrunner handled like Ctrl+C | SIGTERM, SIGHUP | SIGTERM, SIGHUP | Ctrl+Break |
| `shell:` string runs through | `/bin/sh` | `/bin/sh` | `cmd.exe`, one line only |
| The program of a `shell:` list is looked up by | the system, in the task's `cwd` and `PATH` | the same | flowrunner, in the same places; then Windows |

On macOS, signalling a process group that only holds processes which have
ended but have not been collected yet is refused with "operation not
permitted", where Linux reports success. The executor treats that answer as
"nobody left to stop".
