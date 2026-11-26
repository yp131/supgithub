"""Non-blocking process locks released by the OS when a process exits."""

import os
from contextlib import contextmanager
from pathlib import Path


class ProcessLockBusy(RuntimeError):
    pass


@contextmanager
def process_lock(path: Path, *, busy_message: str = "process_lock_busy"):
    with path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ProcessLockBusy(busy_message) from error
        yield
