"""An exclusive per-run lock held by the operating system.

Two processes must never execute the same run at once. The lock is taken on an
open file handle (``flock`` on POSIX, ``msvcrt.locking`` on Windows), not on
the existence or the content of the file. The kernel drops it when the holder
exits for any reason, including ``kill -9`` or a power cut, so there are no
stale locks to clean up and no process ids that could have been reused.

The empty lock file stays behind on purpose: deleting it would let a second
process lock a new file of the same name while the old one is still held.
"""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path

from flowrunner.errors import FlowrunnerError, RunLockedError

#: What the platforms report when somebody else holds the lock.
_HELD = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK}

if sys.platform == "win32":
    import msvcrt

    def _lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # may lie beyond the end of the empty file

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock(fd: int) -> None:
        # flock belongs to the open file, so it also excludes a second Engine
        # in the same process, which the lockf/fcntl variant would not.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class RunLock:
    """Context manager that holds the lock file of one run.

    Raises :class:`RunLockedError` immediately when another process (or another
    engine in this process) holds it; it never waits.
    """

    def __init__(self, path: Path, run_id: str) -> None:
        self.path = path
        self.run_id = run_id
        self._fd: int | None = None

    def acquire(self) -> None:
        """Take the lock or raise."""
        # File descriptors are not inherited by child processes (PEP 446), so a
        # task that outlives a crashed engine does not keep the lock alive.
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            _lock(fd)
        except OSError as exc:
            os.close(fd)
            if exc.errno in _HELD:
                raise RunLockedError(
                    f"run {self.run_id} is already being executed by another process;"
                    " wait for it to finish or stop it first"
                ) from exc
            raise FlowrunnerError(f"cannot lock {self.path}: {exc.strerror or exc}") from exc
        self._fd = fd

    def release(self) -> None:
        """Give the lock back. Safe to call more than once."""
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            _unlock(fd)
        finally:
            os.close(fd)

    def __enter__(self) -> "RunLock":
        self.acquire()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


def is_locked(path: Path) -> bool:
    """Return True when some process holds the run lock at ``path`` right now.

    Used to tell a run that is being executed from one whose runner died and
    left ``running`` behind in the database. Nothing is created, and a file
    that cannot be opened counts as not locked.
    """
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            _lock(fd)
        except OSError as exc:
            return exc.errno in _HELD
        _unlock(fd)
        return False
    finally:
        os.close(fd)
