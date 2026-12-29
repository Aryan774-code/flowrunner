"""Run the flowrunner command line and die abruptly at a chosen point.

Used by ``crash_harness.py``. Every call that changes the state database and
every event that is logged counts as one step. With ``FLOWRUNNER_CRASH_AT=N``
the process ends itself at the start of step N, the way ``kill -9`` or a power
cut would: no clean-up code runs, nothing is flushed, and the tasks it started
are left behind. With ``FLOWRUNNER_CRASH_COUNT`` set to a file name, the number
of steps is written there when the command ends by itself.

This is test code. flowrunner itself has no such switch.
"""

from __future__ import annotations

import os
import signal
import sys
import threading
from typing import Any

from flowrunner import cli
from flowrunner.logs import EventLog
from flowrunner.store import Store

STORE_WRITES = ("create_run", "update_run", "update_task", "prepare_resume", "delete_run")
#: Exit code of a process that ended itself here on Windows, where there is no SIGKILL.
WINDOWS_EXIT_CODE = 70


def die() -> None:
    """End this process at once, without running any clean-up."""
    if os.name != "nt":
        os.kill(os.getpid(), signal.SIGKILL)
    os._exit(WINDOWS_EXIT_CODE)


def install(kill_at: int | None) -> list[int]:
    """Count the steps and die at step ``kill_at``. Returns the live counter."""
    counter = [0]
    lock = threading.Lock()

    def step() -> None:
        with lock:
            counter[0] += 1
            if counter[0] == kill_at:
                die()

    def wrap(owner: type, name: str) -> None:
        original = getattr(owner, name)

        def counted(self: Any, *args: Any, **kwargs: Any) -> Any:
            step()
            return original(self, *args, **kwargs)

        setattr(owner, name, counted)

    for name in STORE_WRITES:
        wrap(Store, name)
    wrap(EventLog, "emit")
    return counter


def main() -> int:
    kill_at = os.environ.get("FLOWRUNNER_CRASH_AT")
    counter = install(int(kill_at) if kill_at else None)
    code = cli.main(sys.argv[1:])
    count_file = os.environ.get("FLOWRUNNER_CRASH_COUNT")
    if count_file:
        with open(count_file, "w", encoding="utf-8") as handle:
            handle.write(str(counter[0]))
    return code


if __name__ == "__main__":
    sys.exit(main())
