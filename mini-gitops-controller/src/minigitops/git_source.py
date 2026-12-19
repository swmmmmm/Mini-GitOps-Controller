"""Чтение конфигурации из Git без извлечения файлов в рабочий каталог."""

import os
import posixpath
import re
from pathlib import Path

# Задаём до импорта GitPython, чтобы validate и status работали без Git.
os.environ.setdefault("GIT_PYTHON_REFRESH", "quiet")

from git import (  # noqa: E402
    Git,
    GitCommandError,
    GitCommandNotFound,
    GitError,
    InvalidGitRepositoryError,
    Repo,
)
from gitdb.exc import ODBError  # noqa: E402

from minigitops.errors import ConfigError, GitSourceError, WorkdirError  # noqa: E402


class GitSource:
    """Читает файл конфигурации из последнего коммита ветки."""

    def __init__(self, repo: str, branch: str, path: str, workdir: Path) -> None:
        self.url = normalize_repo(repo)
        self.branch = branch
        self.path = posixpath.normpath(path.replace("\\", "/"))
        self.workdir = workdir.expanduser().absolute()
        self._env = git_environment()

    def read_config(self) -> tuple[str, bytes]:
        """Возвращает хеш последнего коммита и содержимое файла конфигурации."""
        try:
            if self._copy_exists():
                self._fetch()
            else:
                self._clone()
            return self._read_file()
        except (GitError, ODBError, OSError, ValueError) as error:
            # Исходное исключение может содержать URL с паролем.
            raise GitSourceError(f"ошибка Git: {describe_git_error(error)}") from None

    def _copy_exists(self) -> bool:
        """Проверяет наличие локальной копии и отклоняет чужие каталоги."""
        if not self.workdir.exists():
            return False
        if not self.workdir.is_dir():
            raise WorkdirError(f"{self.workdir} - это файл, а не каталог")
        if not any(self.workdir.iterdir()):
            return False

        try:
            with self._open() as repo:
                origin = repo.git.config(
                    "--local", "--get", "remote.origin.url", with_exceptions=False
                )
        except InvalidGitRepositoryError:
            raise WorkdirError(
                f"в каталоге {self.workdir} лежат посторонние файлы; "
                "очистите его или укажите другой --workdir"
            ) from None

        if origin != self.url:
            raise WorkdirError(
                f"в каталоге {self.workdir} лежит другой репозиторий; "
                "удалите этот каталог или укажите другой --workdir"
            )
        return True

    def _open(self) -> Repo:
        """Используйте с with, чтобы на Windows не оставались заблокированные файлы."""
        repo = Repo(self.workdir)
        repo.git.update_environment(**self._env)
        return repo

    def _clone(self) -> None:
        self.workdir.parent.mkdir(parents=True, exist_ok=True)
        # В старых версиях GitPython метод clone_from ломает пути с кириллицей на Windows.
        Git().clone("--quiet", "--no-checkout", "--", self.url, str(self.workdir), env=self._env)

    def _fetch(self) -> None:
        with self._open() as repo:
            # Удалённая на сервере ветка должна исчезнуть и из локальной копии.
            repo.git.fetch("--prune", "origin")

    def _read_file(self) -> tuple[str, bytes]:
        with self._open() as repo:
            try:
                commit = repo.commit(f"refs/remotes/origin/{self.branch}")
            except ODBError:
                raise GitSourceError(f"ветка {self.branch} не найдена") from None

            try:
                file = commit.tree / self.path
            except KeyError:
                raise ConfigError(f"файл {self.path} не найден в репозитории") from None
            if file.type != "blob":
                raise ConfigError(f"{self.path} - это каталог, а не файл")

            return commit.hexsha, file.data_stream.read()


def normalize_repo(repo: str) -> str:
    """Приводит локальный путь к абсолютному для сравнения с remote.origin.url."""
    if "://" in repo:
        return repo
    # Два символа перед двоеточием отличают SSH-адрес от буквы диска Windows.
    if re.match(r"[^/\\:]{2,}:", repo):
        return repo
    return Path(repo).expanduser().resolve().as_posix()


def git_environment() -> dict[str, str]:
    """Настраивает таймауты Git и отключает интерактивный ввод."""
    env = {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "GCM_INTERACTIVE": "never",
        "GIT_HTTP_LOW_SPEED_LIMIT": "1",
        "GIT_HTTP_LOW_SPEED_TIME": "60",
    }
    if "GIT_SSH_COMMAND" not in os.environ and "GIT_SSH" not in os.environ:
        env["GIT_SSH_COMMAND"] = (
            "ssh -o BatchMode=yes"
            " -o ConnectTimeout=15"
            " -o ServerAliveInterval=15 -o ServerAliveCountMax=3"
        )
    return env


def describe_git_error(error: Exception) -> str:
    """Превращает исключение в короткое сообщение без паролей."""
    if isinstance(error, GitCommandNotFound):
        return "программа git не найдена, установите Git"
    if isinstance(error, GitCommandError):
        text = str(error.stderr).strip().removeprefix("stderr:").strip(" '")
        text = text or f"git завершился с кодом {error.status}"
    else:
        text = str(error)
    return hide_credentials(" ".join(text.split()))


def hide_credentials(text: str) -> str:
    """Скрывает учётные данные в URL репозитория."""
    return re.sub(r"://\S*@", "://***@", text)
