"""Проверка GitSource на локальном репозитории."""

from pathlib import Path

import pytest
from git import GitCommandError, Repo

from minigitops.errors import ConfigError, GitSourceError, WorkdirError
from minigitops.git_source import (
    GitSource,
    describe_git_error,
    git_environment,
    hide_credentials,
    normalize_repo,
)


@pytest.fixture
def workdir(tmp_path) -> Path:
    return tmp_path / "рабочий каталог" / "demo"


def source(infra, workdir, branch="main", path="services.yaml") -> GitSource:
    return GitSource(str(infra.path), branch, path, workdir)


def test_reads_first_and_next_commits(infra, workdir):
    git = source(infra, workdir)

    first = infra.commit("один")
    assert git.read_config() == (first, "один".encode())

    second = infra.commit("два")
    assert git.read_config() == (second, "два".encode())


def test_files_are_not_checked_out(infra, workdir):
    infra.commit("данные")
    source(infra, workdir).read_config()
    assert [item.name for item in workdir.iterdir()] == [".git"]


@pytest.mark.parametrize("path", ["конфиг dir/мой файл.yaml", r".\конфиг dir\мой файл.yaml"])
def test_path_inside_repo(infra, workdir, path):
    commit = infra.commit("данные", file="конфиг dir/мой файл.yaml")
    assert source(infra, workdir, path=path).read_config() == (commit, "данные".encode())


@pytest.mark.parametrize("path", ["missing.yaml", "conf", "conf/a.yaml/b", "../a.yaml"])
def test_missing_file(infra, workdir, path):
    infra.commit("данные", file="conf/a.yaml")
    with pytest.raises(ConfigError):
        source(infra, workdir, path=path).read_config()


def test_missing_branch(infra, workdir):
    infra.commit("данные")
    with pytest.raises(GitSourceError, match="ветка dev не найдена"):
        source(infra, workdir, branch="dev").read_config()


def test_deleted_branch(infra, workdir):
    infra.commit("данные")
    with Repo(infra.path) as repo:
        repo.create_head("dev")
        git = source(infra, workdir, branch="dev")
        git.read_config()
        repo.delete_head("dev", force=True)

    with pytest.raises(GitSourceError, match="ветка dev не найдена"):
        git.read_config()


def test_missing_repository(tmp_path, workdir):
    with pytest.raises(GitSourceError) as caught:
        GitSource(str(tmp_path / "nope"), "main", "services.yaml", workdir).read_config()
    # Недоступность диска с репозиторием может быть временной.
    assert not isinstance(caught.value, WorkdirError)


def test_workdir_with_foreign_files(infra, workdir):
    infra.commit("данные")
    workdir.mkdir(parents=True)
    (workdir / "diploma.docx").write_text("важный файл", encoding="utf-8")

    with pytest.raises(WorkdirError, match="посторонние файлы"):
        source(infra, workdir).read_config()
    assert (workdir / "diploma.docx").read_text(encoding="utf-8") == "важный файл"


def test_workdir_with_another_repository(infra, workdir):
    infra.commit("данные")
    Repo.init(workdir).close()
    with pytest.raises(WorkdirError, match="другой репозиторий"):
        source(infra, workdir).read_config()


def test_workdir_is_a_file(infra, tmp_path):
    file = tmp_path / "file"
    file.write_text("")
    with pytest.raises(WorkdirError):
        source(infra, file).read_config()


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/user/repo.git",
        "ssh://git@github.com/user/repo.git",
        "git@github.com:user/repo.git",
        "myserver:repo.git",
    ],
)
def test_urls_are_not_changed(url):
    assert normalize_repo(url) == url


def test_local_path_becomes_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert normalize_repo("./infra") == (tmp_path.resolve() / "infra").as_posix()
    assert normalize_repo("~/infra") == (Path.home().resolve() / "infra").as_posix()


def test_windows_path_is_not_ssh():
    """Буква диска Windows не должна распознаваться как имя SSH-сервера."""
    assert normalize_repo(r"C:\infra") != r"C:\infra"


def test_ssh_settings_of_user_are_kept(monkeypatch):
    monkeypatch.delenv("GIT_SSH", raising=False)
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    assert "BatchMode=yes" in git_environment()["GIT_SSH_COMMAND"]

    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i my-key")
    assert "GIT_SSH_COMMAND" not in git_environment()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("'https://user:pass@host/x.git'", "'https://***@host/x.git'"),
        ("https://user:p@ss/word@host/x.git", "https://***@host/x.git"),
        ("https://host/x.git", "https://host/x.git"),
    ],
)
def test_hide_credentials(text, expected):
    assert hide_credentials(text) == expected


def test_git_error_is_short_and_has_no_password():
    error = GitCommandError(["git", "fetch"], 128, "fatal: no access to\n'https://u:qwerty@host/'")
    text = describe_git_error(error)
    assert text.startswith("fatal: no access to 'https://***@host/")
    assert "qwerty" not in text
