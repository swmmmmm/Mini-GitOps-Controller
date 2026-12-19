"""Проверка блокировки проекта."""

import os

import pytest

from minigitops.errors import ProjectLockError
from minigitops.lock import ProjectLock


def test_lock_acquires_writes_pid_and_releases(tmp_path):
    lock_file = tmp_path / "locks" / "demo.lock"
    lock = ProjectLock(lock_file, "demo")
    with lock:
        lock.acquire()
        assert lock_file.exists()
        assert lock_file.read_text(encoding="utf-8").strip() == str(os.getpid())
    lock.release()

    with ProjectLock(lock_file, "demo"):
        assert lock_file.exists()


def test_second_lock_for_same_project_fails(tmp_path):
    lock_file = tmp_path / "demo.lock"
    with ProjectLock(lock_file, "demo"):
        with pytest.raises(ProjectLockError, match="уже занят"):
            with ProjectLock(lock_file, "demo"):
                pass


def test_different_projects_do_not_block_each_other(tmp_path):
    with ProjectLock(tmp_path / "a.lock", "a"), ProjectLock(tmp_path / "b.lock", "b"):
        assert (tmp_path / "a.lock").exists()
        assert (tmp_path / "b.lock").exists()


def test_unwritable_lock_path_raises_project_lock_error(tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(ProjectLockError, match="не удалось открыть"):
        ProjectLock(blocker / "demo.lock", "demo").acquire()
