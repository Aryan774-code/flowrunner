"""The documentation is checked against the program.

* Every command-line option, workflow key, event name and exit code has to be
  named in ``docs/reference.md``.
* The ``$ flowrunner ...`` commands shown in the README and in the tutorial
  are run, in order, in a fresh copy of ``examples/``, and what they print is
  compared with what the page shows.
* Links between the documents have to point at files that exist.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import flowrunner
from flowrunner import cli, loader
from flowrunner.models import Status, TriggerRule

ROOT = Path(__file__).resolve().parent.parent
REFERENCE = (ROOT / "docs" / "reference.md").read_text(encoding="utf-8")
DOCUMENTS = ["README.md", "CONTRIBUTING.md", "SECURITY.md", "CHANGELOG.md", "docs/tutorial.md", "docs/reference.md",
             "docs/troubleshooting.md", "docs/architecture.md", "docs/integration.md"]


def subcommands() -> dict[str, argparse.ArgumentParser]:
    parser = cli.build_parser()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    raise AssertionError("the parser has no subcommands")


def all_options() -> list[tuple[str, str]]:
    """Every option string of every command, as (command, option)."""
    found = [("flowrunner", "--version")]
    for name, parser in subcommands().items():
        for action in parser._actions:
            found.extend((name, option) for option in action.option_strings if option not in ("-h", "--help"))
    return found


def test_the_parser_was_walked() -> None:
    options = all_options()
    assert set(subcommands()) == {"validate", "run", "status", "logs", "resume", "schedule", "prune"}
    assert ("run", "--param") in options and ("prune", "--dry-run") in options and len(options) > 20


@pytest.mark.parametrize(("command", "option"), all_options())
def test_every_option_is_in_the_reference(command: str, option: str) -> None:
    # In backquotes, and not as the beginning of a longer option.
    assert re.search(rf"`{re.escape(option)}[` =]", REFERENCE), (
        f"{command} {option} is missing from docs/reference.md"
    )


@pytest.mark.parametrize("command", sorted(subcommands()))
def test_every_command_is_in_the_reference_and_the_readme(command: str) -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"`flowrunner {command}" in REFERENCE
    assert f"`flowrunner {command}" in readme


@pytest.mark.parametrize("key", sorted(loader._WORKFLOW_KEYS | loader._TASK_KEYS))
def test_every_workflow_key_is_in_the_reference(key: str) -> None:
    assert re.search(rf"^\| `{key}` \|", REFERENCE, flags=re.MULTILINE), f"no table row for the key {key}"


def test_every_state_trigger_rule_and_exit_code_is_in_the_reference() -> None:
    states = [Status.PENDING, Status.RUNNING, Status.SUCCESS, Status.FAILED, Status.SKIPPED, Status.UPSTREAM_FAILED,
              cli.INTERRUPTED]
    for word in [*states, *TriggerRule.ALL]:
        assert f"`{word}`" in REFERENCE, word
    codes = {cli.EXIT_OK, cli.EXIT_RUN_FAILED, cli.EXIT_USAGE, cli.EXIT_INTERRUPTED}
    for code in codes:
        assert re.search(rf"^\| {code} \|", REFERENCE, flags=re.MULTILINE), f"exit code {code}"


def test_every_event_name_is_in_the_reference() -> None:
    source = (ROOT / "src" / "flowrunner" / "engine.py").read_text(encoding="utf-8")
    events = set(re.findall(r"log\.emit\(\s*\"(\w+)\"", source))
    assert len(events) >= 12
    for event in events:
        assert f"`{event}`" in REFERENCE, event


def test_every_environment_variable_is_in_the_reference() -> None:
    names: set[str] = set()
    for path in (ROOT / "src" / "flowrunner").glob("*.py"):
        names.update(re.findall(r"\"(FLOWRUNNER_[A-Z_]+)\"", path.read_text(encoding="utf-8")))
    assert {"FLOWRUNNER_HOME", "FLOWRUNNER_RUN_ID", "FLOWRUNNER_ATTEMPT"} <= names
    for name in names:
        assert name.rstrip("_") in REFERENCE, name


def test_the_readme_stays_short_and_links_to_the_documents() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert len(readme.splitlines()) <= 330  # 320 until 0.4.0 added the Stability section
    for target in ("docs/tutorial.md", "docs/reference.md", "docs/troubleshooting.md", "docs/integration.md",
                   "SECURITY.md", "CONTRIBUTING.md"):
        assert f"]({target})" in readme, target
    assert "/releases" in readme and "pip install flowrunner` by name" in readme
    assert not re.search(r"\b\d+ (tests|passed)\b", readme)  # counts go stale


@pytest.mark.parametrize("document", DOCUMENTS)
def test_links_between_the_documents_resolve(document: str) -> None:
    path = ROOT / document
    text = path.read_text(encoding="utf-8")
    headings = {
        target: _anchors((path.parent / target).resolve().read_text(encoding="utf-8"))
        for target in set(re.findall(r"\]\(([^)#:]+\.md)", text))
        if (path.parent / target).exists()
    }
    for target, anchor in re.findall(r"\]\(([^)#:\s]*)(?:#([^)\s]+))?\)", text):
        if not target:
            assert anchor in _anchors(text), f"{document}: no heading for #{anchor}"
            continue
        assert (path.parent / target).exists(), f"{document}: {target} does not exist"
        if anchor and target.endswith(".md"):
            assert anchor in headings[target], f"{document}: {target} has no heading for #{anchor}"


def _anchors(markdown: str) -> set[str]:
    """Heading anchors the way GitHub builds them."""
    anchors = set()
    for heading in re.findall(r"^#+ (.+)$", markdown, flags=re.MULTILINE):
        slug = re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")
        anchors.add(slug)
    return anchors


def test_the_documents_name_the_current_version() -> None:
    version = flowrunner.__version__
    assert f"## {version} - " in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"flowrunner {version}" in (ROOT / "docs" / "tutorial.md").read_text(encoding="utf-8")
    assert f"flowrunner-{version}-py3-none-any.whl" in (ROOT / "README.md").read_text(encoding="utf-8")


# -- the commands the pages show ---------------------------------------------------

RUN_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")


def console_commands(markdown: str) -> list[tuple[str, list[str]]]:
    """Return every ``$ flowrunner ...`` command of the console blocks with the output shown below it."""
    commands: list[tuple[str, list[str]]] = []
    for block in re.findall(r"```console\n(.*?)```", markdown, flags=re.DOTALL):
        for line in block.splitlines():
            if line.startswith("$ "):
                commands.append((line[2:], []))
            elif commands:
                commands[-1][1].append(line)
    return commands


def normalise(lines: list[str]) -> list[str]:
    """Remove what differs from run to run. Parallel tasks may print in any order, hence sorted."""
    result = []
    for line in lines:
        line = line.replace("\\", "/")
        line = RUN_ID.sub("RUN", line)
        line = re.sub(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", "DATE", line)
        line = re.sub(r"^\[\d{2}:\d{2}:\d{2}\]", "[TIME]", line)
        line = re.sub(r"\d+\.\d+s", "N.NNs", line)
        line = re.sub(r"\s+", " ", line).strip()
        # Whether the scheduler has to wait before the next run depends on the machine's speed.
        if line and not line.startswith("Next run at"):
            result.append(line)
    return sorted(result)


@pytest.mark.parametrize("document", ["README.md", "docs/tutorial.md"])
def test_the_commands_shown_print_what_the_page_says(tmp_path: Path, document: str) -> None:
    commands = console_commands((ROOT / document).read_text(encoding="utf-8"))
    assert len(commands) >= 4, "the page lost its console blocks"
    shutil.copytree(ROOT / "examples", tmp_path / "examples", ignore=shutil.ignore_patterns("output", "__pycache__"))
    env = {key: value for key, value in os.environ.items() if not key.startswith("FLOWRUNNER_")}
    env["PYTHONUTF8"] = "1"
    ids: dict[str, str] = {}  # run id on the page -> run id here
    for command, shown in commands:
        arguments = shlex.split(command)
        assert arguments[0] == "flowrunner", command
        arguments = [ids.get(argument, argument) for argument in arguments[1:]]
        result = subprocess.run([sys.executable, "-m", "flowrunner", *arguments], cwd=tmp_path, env=env,
                                capture_output=True, text=True, encoding="utf-8", timeout=300, check=False)
        printed = (result.stdout + result.stderr).splitlines()
        on_page, here = RUN_ID.search("\n".join(shown)), RUN_ID.search("\n".join(printed))
        if on_page and here:
            ids.setdefault(on_page.group(0), here.group(0))
        assert normalise(printed) == normalise(shown), f"{document}: `{command}` prints something else"
        expected = 1 if any(line.startswith("Resume with:") for line in shown) else 0
        assert result.returncode == expected, f"{document}: `{command}` ended with exit code {result.returncode}"


# -- the release workflow's helpers -------------------------------------------------


def run_changelog_script(*arguments: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "changelog_section.py"), *arguments],
                          capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)


def test_the_release_notes_are_the_changelog_section_of_the_version() -> None:
    result = run_changelog_script(flowrunner.__version__)
    assert result.returncode == 0, result.stderr
    assert "The name of a folder can no longer run as a command on Windows" in result.stdout
    assert "### Fixed" in result.stdout
    assert "## 0.4.5" not in result.stdout
    assert "A value can no longer run as a command in a batch file" not in result.stdout

    latest = run_changelog_script("0.4.1")
    assert latest.returncode == 0
    assert latest.stdout.startswith("Two additions for workflows that run other programs")
    assert "### Added" in latest.stdout
    assert "## 0.4.0" not in latest.stdout and "A release about working with other programs" not in latest.stdout

    before = run_changelog_script("0.4.0")
    assert before.returncode == 0 and before.stdout.startswith("A release about working with other programs")
    assert "## 0.3.0" not in before.stdout and "A release about proof" not in before.stdout

    earlier = run_changelog_script("0.3.0")
    assert earlier.returncode == 0 and earlier.stdout.startswith("A release about proof")
    assert "### Fixed" in earlier.stdout and "## 0.2.0" not in earlier.stdout


def test_a_version_without_a_changelog_section_stops_the_release() -> None:
    result = run_changelog_script("9.9.9")
    assert result.returncode == 1
    assert "no section for version 9.9.9" in result.stderr
    assert run_changelog_script("0.3").returncode == 1  # not a prefix match


def test_the_release_workflow_reads_the_version_the_way_the_package_writes_it() -> None:
    """The sed expression in release.yml has to find the version line."""
    source = (ROOT / "src" / "flowrunner" / "__init__.py").read_text(encoding="utf-8")
    assert re.findall(r'^__version__ = "(.*)"$', source, flags=re.MULTILINE) == [flowrunner.__version__]
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "src/flowrunner/__init__.py" in workflow and "contents: write" in workflow


def test_a_release_waits_for_the_tests() -> None:
    workflows = ROOT / ".github" / "workflows"
    release = (workflows / "release.yml").read_text(encoding="utf-8")
    tests = (workflows / "tests.yml").read_text(encoding="utf-8")
    assert "  workflow_call:" in tests
    assert "  tests:\n    uses: ./.github/workflows/tests.yml\n" in release
    assert "  release:\n    needs: tests " in release
