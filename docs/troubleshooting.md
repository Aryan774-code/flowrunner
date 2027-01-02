# Troubleshooting

The errors a new user is most likely to meet, and what to do about each.
Messages are quoted as flowrunner prints them.

## Installing and starting

**`flowrunner: command not found`** (or `'flowrunner' is not recognized`).
The virtual environment is not active, or the package is not installed in it.
Activate it (`source .venv/bin/activate`, on Windows `.venv\Scripts\activate`)
and run `pip install -e .` in the clone. `python -m flowrunner` works wherever
the package is importable.

**`pip install flowrunner` installed something else.** This project is not on
PyPI. A package of that name there is not this one. Install from a clone or
from a release file, as the README describes.

**`requires a different Python`.** flowrunner needs Python 3.11 or newer.

## Workflow files

**`error: FILE: N problems found`.** `validate` lists every problem at once.
The usual ones:

| Message | Cause |
| --- | --- |
| `unknown key 'retrys'` | a typo; keys are checked strictly, see the [reference](reference.md#task-keys) |
| `duplicate key 'build' on line 12` | the same key twice in one mapping; YAML would silently keep the last |
| `exactly one of 'shell' and 'python' is required` | a task has neither or both |
| `'shell' has more than one line, and cmd.exe on Windows runs only the first one` | several commands in one `shell` string, on Windows; the message lists what to write instead |
| `needs unknown task 'x'` | a misspelt task id in `needs` |
| `dependency cycle: a -> b -> a` | the tasks need each other; the path is shown |
| `'python' must look like 'package.module:callable'` | a `:` separates module and function, not a `.` |
| `'when' refers to task 'x', which is not upstream of 'y'` | add `x` to the `needs` of `y` |
| `'trigger: always' requires 'needs'` | a trigger reacts to how the tasks in `needs` ended |

**`'-' is not supported in condition`.** A task id or key with a hyphen has
to be quoted in `when`: `tasks["my-task"].status`, not `tasks.my-task.status`.

**`parameter name 'my-param' is not valid`.** Parameter names become
environment variables: letters, digits and `_` only, not starting with a
digit, and no two that differ only in case.

**`invalid YAML`.** Often a `when` or `shell` value that starts with a quote,
`*`, `{` or `[`, or contains `: `. Put the whole value in quotes.

**A value is not what you wrote.** YAML reads `yes`, `no`, `on` and `off` as
booleans. Two more surprises: `12:30` is the number 750 (12 times 60 plus 30), and
`010` is 8, because a leading zero means base 8. Quote strings that look like
something else: `"12:30"`. The other way round, `1e3` is text and not a number,
so `timeout: 1e3` is refused; write `1000`.

## Running

**`ModuleNotFoundError` in a Python step.** Modules are imported relative to
the directory of the workflow file, not the directory you start flowrunner
in, and not the task's `cwd`. Put the module beside the workflow file or
install it. A module cannot have the name of a standard-library module
(`json.py`, `csv.py`, `logging.py`): the standard library wins.

**`exit code 3` and `is not JSON-serialisable`.** A Python step returned
something JSON cannot hold (a set, a `datetime`, an object). Return
dictionaries, lists, strings, numbers, booleans or `None`; pass paths to
large data instead of the data.

**`could not start process`.** For a `shell:` list the first item must be a
program that can be found: with a slash in it relative to the task's `cwd`,
otherwise in the `PATH` of the task. On Windows, commands built into the shell
(`echo`, `dir`) need the string form.

**`... is a batch file: cmd.exe could run a part of the value as a command`.** On
Windows a value from `${{ ... }}` was about to be passed to a `.cmd` or `.bat`
program with a character in it that `cmd.exe` does not take as plain text. Nothing
was started. Start the program behind the batch file (an `.exe`, or `node` or
`python` with the script) and the value arrives whole.

**`the path of the batch file in 'shell' has %NAME% in it`.** A folder on the way
to the `.cmd` or `.bat` file has the name of an environment variable between two
`%` signs. `cmd.exe` would put the value of the variable there and start another
file, or none. Nothing was started. Rename the folder.

**Wrong characters after `flowrunner logs ... | ...` or `> file` on Windows.**
flowrunner writes UTF-8 there. Windows PowerShell 5.1 reads the output of programs
in an older code page unless you run
`[Console]::OutputEncoding = [Text.Encoding]::UTF8` first. To get another
encoding, set `PYTHONIOENCODING`, for example to `cp1252`.

**`timed out after 30s`.** The limit is per attempt. Raise `timeout`, or
find out what the step was doing with `flowrunner logs RUN_ID TASK`.

**A shell step works on Linux and fails on Windows** (or the other way
round). A `shell:` string is given to the platform shell: `/bin/sh` on Linux
and macOS, `cmd.exe` on Windows, which takes one line only. Use a Python step or
the list form for workflows that have to run everywhere.

**A task was killed without warning on Windows.** That is how it works
there: no SIGTERM, no `grace_period`. See
[Stopping tasks](reference.md#stopping-tasks).

**A background process started by a step disappears** (Linux, macOS). The
process group of an attempt is stopped when the attempt ends. Start a process
that has to stay in a session of its own, see
[Stopping tasks](reference.md#stopping-tasks).

**`cannot fill in ${{ tasks.a.output.x }}: it has no value`.** The upstream
task printed no such field, was skipped, or has no output at all (a shell
step needs `capture: json` to have one). `flowrunner status RUN_ID --json`
shows every task's output.

**`standard output is not valid JSON (capture: json)`.** The program printed
something besides its JSON, often a progress line. Send progress to standard
error, or use the program's quiet option. `flowrunner logs RUN_ID TASK` shows
what it printed.

**`exit code 3 (standard output was not read; see the task's log)`.** A step
with `capture` ended with an exit code that does not count as success, so its
output was not used. `flowrunner logs RUN_ID TASK` shows what it printed. If
the tool documents that code as "finished, with a result to look at", name it
in `ok_exit_codes: [0, 3]`.

**`expected output file is missing`.** The step ended with exit code 0 but
did not write a file named in `produces`. Paths are relative to the task's
`cwd`, which defaults to the directory of the workflow file, not the
directory flowrunner was started in.

**`helper process was not ready after 30s`** or **`ended before it was
ready`.** The log of the task (`flowrunner logs RUN_ID TASK`) has what the
helper printed. Check the port or pattern in `ready`, whether the port is
already taken, and whether the program buffers its output (a `ready: {log:
...}` pattern only sees what has been flushed). If the message ends with `that
file was there before the helper started, and the helper has not written it`,
the file in `ready` is from an earlier run, and the helper only creates it when
it is missing. Let the helper write it each time, or delete it before the helper
starts.

**`helper process was not started: port ... is already in use by another
program`** or **`GET ... is already answered with a 2xx status by another
program`.** Something answered at the address in `ready` before the helper was
started, often a server left over from an earlier run. Stop it, or use another
port. A helper that is meant to join a service that is already running needs
`ready: {log: ...}` or no `ready` at all.

**A port is still in use after flowrunner was killed.** A runner that is
killed outright cannot stop its helper processes. Stop them yourself; to stop
a run from another program, send SIGINT or SIGTERM (Ctrl+Break on Windows),
see [integration](integration.md#stopping-a-run-from-another-program).

**`could not evaluate condition ...: TypeError`.** The condition compared
values that cannot be compared, usually `null` with a number because a key is
missing. Guard it: `tasks.a.output.rows and tasks.a.output.rows > 0`.

## Runs, resume and state

**`error: no run state found in .flowrunner`** or **`no run found with id`.**
State lives in `./.flowrunner` of the directory you were in when the run was
started. Change to that directory, or pass `--state-dir`, or set
`FLOWRUNNER_HOME`.

**`run id prefix '2026' is ambiguous`.** Give more characters of the id.

**`run ... is already being executed by another process`.** Somebody is
running or resuming that run right now. Wait, or stop that process first.

**`run ... already succeeded; nothing to resume`.** Start a new run.

**`status` says `interrupted`.** The process that executed the run is gone
(killed, crashed, power cut). `flowrunner resume RUN_ID` continues it. If the
runner was killed outright, the tasks it had started may still be running:
check for them first, or the resume starts a second copy.

**A resume did not repeat a task I wanted repeated.** Tasks that succeeded
are kept. Start a new run to repeat everything.

**`state database ... was written by a newer flowrunner`.** Upgrade
flowrunner, or use another state directory.

**`error: state database ...: database is locked`.** Another process held the
database for more than 30 seconds, or the state directory is on a network
file system without working locks. Keep the state directory on a local disk.

## Scheduling

**`cron expression needs 5 fields`.** There is no seconds field and no year.
Quote the expression on the command line: `--cron "*/15 * * * *"`.

**`cron ... field out of range`.** Also raised for a step larger than the
field (`*/61` minutes) and for a range written backwards (`FRI-MON`).

**A scheduled run did not happen.** Times are local times. The scheduler
runs in the foreground; runs missed while it was not running are not made up
for. Use the operating system's service manager to keep it alive.
