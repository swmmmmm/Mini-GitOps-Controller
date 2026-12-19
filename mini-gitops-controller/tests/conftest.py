"""Временный Git-репозиторий для тестов."""

from pathlib import Path

import pytest
from git import Actor, Repo

AUTHOR = Actor("Test", "test@example.com")


class InfraRepo:
    def __init__(self, path: Path) -> None:
        self.path = path
        with Repo.init(path, initial_branch="main"):
            pass

    def commit(self, text: str, file: str = "services.yaml") -> str:
        target = self.path / file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        with Repo(self.path) as repo:
            repo.index.add([file])
            return repo.index.commit("update", author=AUTHOR, committer=AUTHOR).hexsha


@pytest.fixture
def infra(tmp_path: Path) -> InfraRepo:
    """Путь намеренно содержит кириллицу, пробелы и знак #."""
    return InfraRepo(tmp_path / "Проекты C#" / "моя инфра")
