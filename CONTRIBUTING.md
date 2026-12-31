# Contributing

Bug reports and pull requests are welcome. For a security problem, see
[SECURITY.md](SECURITY.md) instead of opening an issue.

## Set-up

Python 3.11 or newer.

```bash
git clone https://github.com/Aryan774-code/flowrunner.git
cd flowrunner
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

## The checks

Run all of them before you push; CI runs the same ones.

```bash
python -m pytest                      # the test suite
python -m pytest --cov=flowrunner     # with a coverage report
ruff check .
mypy src
python -m build && twine check dist/*
```

The suite needs no network access. Most engine, command-line and log tests
start real child processes. The signal, process-group, closed-pipe and
daylight-saving tests need POSIX and are skipped on Windows.

Two parts of the suite can be turned up:

- **Crash recovery.** `tests/test_crash_recovery.py` tries a sample of kill
  points. `FLOWRUNNER_CRASH_FULL=1 python -m pytest tests/test_crash_recovery.py`
  tries all of them (a few minutes), and `python tests/crash_harness.py`
  prints the numbers the README quotes.
- **Property tests.** `tests/test_properties.py` uses
  [hypothesis](https://hypothesis.readthedocs.io/). Locally the examples are
  random; `HYPOTHESIS_PROFILE=ci` (set automatically when `CI` is set) makes
  them the same on every run.

## Rules

- **Every fix needs a test, and the test has to fail first.** Write the test,
  run it against the unfixed code, watch it fail, then fix. If hypothesis
  found the bug, add the failing input as a plain test to
  `tests/test_regressions.py`.
- **Every user-visible change needs documentation and a changelog entry.**
  `docs/reference.md` lists every command-line option and workflow key, and a
  test fails when one is missing. The console output in the README and in
  `docs/tutorial.md` is checked against the program by `tests/test_docs.py`.
- **No new runtime dependencies.** PyYAML is the only one.
- **Think about Windows and macOS.** Pass `encoding=` to every `open`, do not
  assume `/` in paths or `\n` in files, and keep in mind that file names are
  not case-sensitive there. See the table in
  [docs/architecture.md](docs/architecture.md#platform-differences).
- **Out of scope**, by design: several machines, a web interface, a
  background daemon, and catching up on missed scheduled runs.

## Releases

The version is written once, in `src/flowrunner/__init__.py`. Pushing a tag
`vX.Y.Z` that matches it makes `.github/workflows/release.yml` build the
package and publish a GitHub Release with the changelog section as notes. The
whole test workflow runs on the tag first, without the macOS job; if anything
fails, nothing is published. If that release was already published by hand,
the workflow leaves it as it is and only adds the files it lacks.
