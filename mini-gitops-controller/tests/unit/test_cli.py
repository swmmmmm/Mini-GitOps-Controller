"""Проверка команд и кодов завершения."""

import signal
import sys
from unittest.mock import MagicMock

import pytest

from minigitops import cli
from minigitops.controller import Controller
from minigitops.docker_client import DockerClient
from minigitops.errors import DockerClientError, GitSourceError
from minigitops.lock import ProjectLock
from minigitops.models import ActualContainer

CONFIG = "version: 1\nservices:\n  web: {image: 'nginx:1.27', ports: {8080: 80}}\n"


@pytest.fixture(autouse=True)
def restore_signals():
    saved = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}
    yield
    for number, handler in saved.items():
        signal.signal(number, handler)


@pytest.fixture
def docker(monkeypatch) -> MagicMock:
    docker = MagicMock(spec=DockerClient)
    docker.list_containers.return_value = ([], set())
    docker.create.return_value = "new-id"
    monkeypatch.setattr(cli, "DockerClient", lambda project: docker)
    return docker


@pytest.fixture
def repo_args(infra, tmp_path) -> list[str]:
    infra.commit(CONFIG)
    return ["--repo", str(infra.path), "--workdir", str(tmp_path / "work"), "--project", "demo"]


def web_container(**changes) -> ActualContainer:
    fields = {
        "id": "id-1",
        "name": "demo-web",
        "service": "web",
        "config_hash": "old",
        "status": "running",
        "image": "nginx:1.27",
        "ports": "127.0.0.1:8080->80/tcp",
        "commit": "a1b2c3d4e5",
    }
    return ActualContainer(**(fields | changes))


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["unknown"],
        ["validate"],
        ["sync"],
        ["sync", "--repo", "x", "--project", "Bad_Name"],
        ["run", "--repo", "x", "--interval", "4"],
        ["run", "--repo", "x", "--interval", "abc"],
        ["status", "--log-level", "LOUD"],
    ],
)
def test_wrong_arguments(argv):
    with pytest.raises(SystemExit) as caught:
        cli.main(argv)
    assert caught.value.code == 2


def test_unavailable_log_file(tmp_path):
    with pytest.raises(SystemExit) as caught:
        cli.main(["status", "--log-file", str(tmp_path / "no-such-dir" / "app.log")])
    assert caught.value.code == 2


def test_validate_correct_file(tmp_path, capsys):
    file = tmp_path / "services.yaml"
    file.write_text(CONFIG, encoding="utf-8")
    assert cli.main(["validate", str(file)]) == 0
    assert "Конфигурация корректна, сервисов: 1" in capsys.readouterr().out


def test_validate_incorrect_file(tmp_path, capsys):
    file = tmp_path / "services.yaml"
    file.write_text(CONFIG.replace("8080", "99999"), encoding="utf-8")
    assert cli.main(["validate", str(file)]) == 3
    output = capsys.readouterr()
    assert output.out == ""
    assert "services.web.ports.99999: порт должен быть" in output.err


def test_validate_missing_file(tmp_path):
    assert cli.main(["validate", str(tmp_path / "nope.yaml")]) == 3


def test_plan_shows_changes_and_does_nothing(docker, repo_args, capsys):
    docker.list_containers.return_value = ([web_container(service="old-api")], set())
    assert cli.main(["plan", *repo_args]) == 0

    output = capsys.readouterr().out
    assert "  DELETE    old-api  сервиса нет в конфигурации" in output
    assert "  CREATE    web      контейнер отсутствует" in output
    assert "создать 1, пересоздать 0, запустить 0, удалить 1, конфликтов 0" in output
    docker.create.assert_not_called()
    docker.remove.assert_not_called()


def test_plan_with_conflict(docker, repo_args):
    docker.list_containers.return_value = ([], {"demo-web"})
    assert cli.main(["plan", *repo_args]) == 1


def test_sync_success(docker, repo_args, capsys):
    assert cli.main(["sync", *repo_args]) == 0
    assert "Выполнено: 1, ошибок: 0" in capsys.readouterr().out


def test_sync_failure(docker, repo_args):
    docker.create.side_effect = DockerClientError("сбой")
    assert cli.main(["sync", *repo_args]) == 1


def test_sync_docker_unavailable(docker, repo_args):
    docker.connect.side_effect = DockerClientError("Docker недоступен")
    assert cli.main(["sync", *repo_args]) == 1


def test_sync_invalid_config(docker, repo_args, infra):
    infra.commit("version: 1")
    assert cli.main(["sync", *repo_args]) == 3


def test_sync_interrupted(docker, repo_args, capsys):
    docker.ensure_image.side_effect = lambda *args, **kwargs: signal.raise_signal(signal.SIGINT)
    assert cli.main(["sync", *repo_args]) == 1
    assert "синхронизация прервана" in capsys.readouterr().out
    docker.create.assert_not_called()


def test_sync_interrupted_during_git(docker, repo_args, monkeypatch, capsys):
    """Ctrl+C завершает и сам git, но его ошибку пользователь не видит."""

    def interrupted_git(self):
        signal.raise_signal(signal.SIGINT)
        raise GitSourceError("git остановлен")

    monkeypatch.setattr(cli.GitSource, "read_config", interrupted_git)
    assert cli.main(["sync", *repo_args]) == 1
    output = capsys.readouterr()
    assert "Синхронизация прервана" in output.out
    assert "git остановлен" not in output.err


def test_run_stops_on_ctrl_c(docker, repo_args):
    docker.start.side_effect = lambda container_id: signal.raise_signal(signal.SIGINT)
    assert cli.main(["run", *repo_args]) == 0
    docker.start.assert_called_once()


def test_run_with_foreign_files_in_workdir(docker, repo_args, tmp_path):
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "file.txt").write_text("")
    assert cli.main(["run", *repo_args]) == 1


def test_second_ctrl_c_interrupts_immediately():
    controller = Controller(MagicMock(), MagicMock(), "demo")
    cli.stop_on_signals(controller)

    signal.raise_signal(signal.SIGINT)
    assert controller.stop_requested

    with pytest.raises(KeyboardInterrupt):
        signal.raise_signal(signal.SIGINT)


def test_keyboard_interrupt_exit_code(docker):
    docker.connect.side_effect = KeyboardInterrupt
    assert cli.main(["status"]) == 1


def test_unexpected_error_exit_code(docker, capsys):
    docker.connect.side_effect = RuntimeError("что-то пошло не так")
    assert cli.main(["status"]) == 1
    assert "Traceback" in capsys.readouterr().err


def test_status(docker, capsys):
    docker.list_containers.return_value = ([web_container()], set())
    assert cli.main(["status", "--project", "demo"]) == 0
    row = capsys.readouterr().out.splitlines()[1].split()
    assert row == ["web", "demo-web", "running", "nginx:1.27", "127.0.0.1:8080->80/tcp", "a1b2c3d"]


def test_status_of_empty_project(docker):
    assert cli.main(["status"]) == 0


@pytest.fixture
def terminal(monkeypatch):
    def configure(answer: str) -> None:
        monkeypatch.setattr(sys, "stdin", MagicMock(isatty=lambda: True))
        monkeypatch.setattr("builtins.input", lambda question: answer)

    return configure


def test_destroy_without_terminal(docker, monkeypatch):
    monkeypatch.setattr(sys, "stdin", MagicMock(isatty=lambda: False))
    assert cli.main(["destroy"]) == 2
    docker.remove.assert_not_called()


@pytest.mark.parametrize(("answer", "removed"), [("y", 1), ("да", 1), ("n", 0), ("", 0)])
def test_destroy_asks_for_confirmation(docker, terminal, answer, removed):
    docker.list_containers.return_value = ([web_container()], set())
    terminal(answer)
    assert cli.main(["destroy"]) == 0
    assert docker.remove.call_count == removed


def test_destroy_removes_all_copies(docker):
    """Несколько контейнеров одного сервиса удаляются все, ошибка одного не мешает."""
    docker.list_containers.return_value = ([web_container(), web_container(id="id-2")], set())
    docker.remove.side_effect = [DockerClientError("сбой"), None]
    assert cli.main(["destroy", "--yes"]) == 1
    assert docker.remove.call_count == 2


def test_log_file(docker, repo_args, tmp_path):
    log_file = tmp_path / "журнал.log"
    assert cli.main(["sync", *repo_args, "--log-file", str(log_file)]) == 0
    assert "web: CREATE, контейнер отсутствует" in log_file.read_text(encoding="utf-8")


def test_run_rejects_max_backoff_smaller_than_interval():
    with pytest.raises(SystemExit) as caught:
        cli.main(["run", "--repo", "x", "--interval", "20", "--max-backoff", "10"])
    assert caught.value.code == 2


def test_run_accepts_reliability_flags(docker, repo_args):
    docker.start.side_effect = lambda container_id: signal.raise_signal(signal.SIGINT)
    code = cli.main(
        ["run", *repo_args, "--interval", "5", "--max-backoff", "30", "--fallback-last-good"]
    )
    assert code == 0
    docker.close.assert_called()


def test_sync_fails_when_project_lock_is_held(docker, repo_args, tmp_path, capsys):
    lock_file = tmp_path / "demo.lock"
    with ProjectLock(lock_file, "demo"):
        assert cli.main(["sync", *repo_args]) == 1
    assert "уже занят" in capsys.readouterr().err
    docker.create.assert_not_called()
