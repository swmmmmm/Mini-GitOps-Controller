"""Файловая блокировка для команд sync и run."""

import os
from pathlib import Path
from typing import IO

from minigitops.errors import ProjectLockError

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class ProjectLock:
    """Занимает проект без ожидания освобождения блокировки."""

    def __init__(self, path: Path, project: str) -> None:
        self.path = path.expanduser()
        self.project = project
        self._file: IO[str] | None = None

    def acquire(self) -> None:
        if self._file is not None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = self.path.open("a+", encoding="utf-8")
        except OSError as error:
            raise ProjectLockError(
                f"не удалось открыть файл блокировки {self.path}: {error.strerror}"
            ) from None

        try:
            _lock_fd(handle)
        except OSError:
            handle.close()
            raise ProjectLockError(
                f"проект {self.project} уже занят другим процессом ({self.path})"
            ) from None

        try:
            handle.seek(0)
            handle.truncate()
            handle.write(f"{os.getpid()}\n")
            handle.flush()
        except OSError:
            pass
        self._file = handle

    def release(self) -> None:
        if self._file is None:
            return
        handle = self._file
        self._file = None
        try:
            _unlock_fd(handle)
        except OSError:
            pass
        finally:
            handle.close()

    def __enter__(self) -> "ProjectLock":
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


def _lock_fd(handle: IO[str]) -> None:
    if os.name == "nt":
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(" ")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(handle: IO[str]) -> None:
    if os.name == "nt":
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
