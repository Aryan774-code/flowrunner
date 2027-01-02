# Security

## Reporting a problem

Please report security problems privately, through GitHub's private
vulnerability reporting: open the repository's **Security** tab and choose
**Report a vulnerability**
(<https://github.com/Aryan774-code/flowrunner/security/advisories/new>).
Do not open a public issue for something that could be misused.

Say which version you used, what you did and what happened. A small workflow
file that shows the problem helps most. This is a personal project without a
guaranteed response time. Only the latest release gets fixes.

## What flowrunner is

flowrunner runs the commands and Python functions named in a workflow file,
with the rights of the user who starts it. **A workflow file is a program.**
Running one you did not write is running somebody else's code. There is no
sandbox.

## What it protects against

- **`when` conditions cannot run code.** They are parsed with `ast` and
  interpreted by a walker that knows comparisons, `and`, `or`, `not`, lookups
  and literals only. There are no calls, no arithmetic and no attribute
  access on Python objects; nothing is passed to `eval`. Property tests feed
  it generated expressions to check that it stays inside that grammar.
- **YAML is loaded with the safe loader.** A workflow file cannot build
  Python objects while it is read.
- **Files beside a workflow cannot replace the standard library** for the
  process that starts a Python step: the workflow's directory is searched
  after it, and the task's working directory is not searched.
- **The `logs` command only opens files of tasks recorded for the run.** A
  task name given on the command line is never turned into a path, and
  `prune` removes a symbolic link in place of a run directory without
  following it.
- **Parameter names are checked** before they become environment variables.
- **Two processes cannot execute the same run**, as long as the file system
  provides working file locks.

## What it does not protect against

- **The steps themselves.** A `shell` or `python` step can do anything the
  user can. `validate` checks the structure of a file, not what its commands do.
- **Shell strings.** A `shell:` string is handed to the platform shell as
  written, and parameters reach it as environment variables. A command that
  uses them unquoted (`rm -rf $FLOWRUNNER_PARAM_DIR`) is open to whoever
  chooses the parameter. Prefer the list form or a Python step, and never
  build workflow files from untrusted input. The same holds for `${{ ... }}`
  placeholders: in a `shell:` string the value of a parameter or of another
  program's output becomes part of the command line. In the list form it is
  one argument, and no shell reads it, with one exception: batch files.
- **Batch files on Windows.** Windows starts a `.cmd` or `.bat` file through
  `cmd.exe`, also from the list form, and the file reads its arguments as part of
  its own commands. An argument with a `${{ ... }}` value in it is therefore
  refused, before anything is started, when it has a line break or one of
  `& | < > ^ % " )`. That is a short list for the usual ways a value becomes a
  command, not a promise about every batch file: one that uses delayed expansion
  (`!NAME!`) or passes its arguments on to another shell needs care of its own.
  A value without a space that holds `;`, `,` or `=` is not refused, but the batch file
  gets it as several arguments.
  What the author of the workflow wrote is passed on as it is. The same goes for
  any list that starts a shell itself (`[cmd, /c, ...]`, `[sh, -c, ...]`,
  `[powershell, -Command, ...]`): there a value is part of a command, and nothing
  is refused. Before 0.4.5 a value could run as a command in a batch file, and
  before 0.4.6 so could the name of the folder it is in: `C:\x&command&y`. Where
  you can, start the real `.exe` or Python for values you do not control.
- **Helper processes.** A `background: true` task runs whatever its command
  is, for as long as the run needs it. flowrunner starts no listener of its
  own; what address a helper listens on is up to the helper. The bundled
  example binds 127.0.0.1 only.
- **Secrets.** Parameters, task outputs and error messages are stored
  unencrypted in the SQLite file and the logs of the state directory, and
  printed by `status` and `logs`. Tasks inherit the whole environment of the
  process that started flowrunner. Do not pass secrets as parameters or
  return them from steps; let a step read them from a secret store.
- **Other users of the machine.** The state directory is created with the
  default permissions of the user. Anyone who can write to it, or to the
  workflow file or its step modules, controls what a run or resume executes.
- **Resource use.** There is no limit on memory, processor time, disk space
  or the number of processes a step starts, apart from the per-attempt
  `timeout`.
- **Tasks left behind by a killed runner.** If flowrunner itself is killed
  outright, tasks it had started may keep running. On Windows, background
  processes of a step are never stopped.
