"""Проверка цикла синхронизации с имитацией Git и Docker."""

import logging
from unittest.mock import MagicMock

import pytest

from minigitops import controller as controller_module
from minigitops.controller import Controller, next_backoff
from minigitops.diff import config_hash
from minigitops.docker_client import DockerClient
from minigitops.errors import ConfigError, DockerClientError, GitSourceError, WorkdirError
from minigitops.git_source import GitSource
from minigitops.models import ActualContainer, ServiceSpec

SPEC = ServiceSpec(image="nginx:1.27")

CHANGING = {"create", "start", "remove"}


def config(*names: str) -> bytes:
    services = "".join(f"  {name}: {{image: 'nginx:1.27'}}\n" for name in names)
    return f"version: 1\nservices:\n{services}".encode()


def container(service: str, status: str = "running", old: bool = False) -> ActualContainer:
    hash_label = "old" if old else config_hash(SPEC)
    return ActualContainer(f"id-{service}", f"demo-{service}", service, hash_label, status)


@pytest.fixture
def git() -> MagicMock:
    git = MagicMock(spec=GitSource)
    git.read_config.return_value = ("a1b2c3d4e5", config("web"))
    return git


@pytest.fixture
def docker() -> MagicMock:
    docker = MagicMock(spec=DockerClient)
    docker.list_containers.return_value = ([], set())
    docker.create.side_effect = lambda service, spec, commit: f"new-{service}"
    return docker


@pytest.fixture
def controller(git, docker) -> Controller:
    return Controller(git, docker, "demo")


def changes(docker) -> list[tuple[str, str]]:
    return [(name, args[0]) for name, args, _ in docker.method_calls if name in CHANGING]


def test_nothing_to_do(controller, docker):
    docker.list_containers.return_value = ([container("web")], set())
    result = controller.sync_once()
    assert result.ok and result.total == 0
    assert changes(docker) == []


def test_order_of_actions(controller, git, docker):
    git.read_config.return_value = ("abc", config("a-start", "b-create", "c-recreate"))
    docker.list_containers.return_value = (
        [container("a-start", "exited"), container("c-recreate", old=True), container("d-delete")],
        set(),
    )

    assert controller.sync_once().done == 4

    assert changes(docker) == [
        ("remove", "id-d-delete"),
        ("remove", "id-c-recreate"),
        ("create", "c-recreate"),
        ("start", "new-c-recreate"),
        ("create", "b-create"),
        ("start", "new-b-create"),
        ("start", "id-a-start"),
    ]
    all_calls = [name for name, _, _ in docker.method_calls]
    assert all_calls.index("ensure_image") < all_calls.index("remove")


def test_one_failure_does_not_stop_others(controller, git, docker):
    git.read_config.return_value = ("abc", config("a", "b"))
    docker.create.side_effect = [DockerClientError("сбой"), "new-b"]
    result = controller.sync_once()
    assert (result.done, result.failed) == (1, 1)
    assert not result.ok and not result.interrupted


def test_old_container_survives_if_image_is_unavailable(controller, docker):
    docker.list_containers.return_value = ([container("web", old=True)], set())
    docker.ensure_image.side_effect = DockerClientError("нет образа")
    assert controller.sync_once().failed == 1
    assert changes(docker) == []


def test_second_start_attempt(controller, git, docker):
    """При обмене портами сервис a ждёт, пока b освободит порт."""
    git.read_config.return_value = ("abc", config("a", "b"))
    docker.list_containers.return_value = (
        [container("a", old=True), container("b", old=True)],
        set(),
    )
    docker.start.side_effect = [DockerClientError("порт занят"), None, None]

    result = controller.sync_once()

    assert result.ok and result.done == 2
    starts = [target for method, target in changes(docker) if method == "start"]
    assert starts == ["new-a", "new-b", "new-a"]


def test_second_start_attempt_fails(controller, docker):
    docker.start.side_effect = DockerClientError("порт занят")
    assert controller.sync_once().failed == 1
    assert docker.start.call_count == 2


def test_conflict_is_an_error(controller, docker, caplog):
    docker.list_containers.return_value = ([], {"demo-web"})
    assert controller.sync_once().failed == 1
    assert changes(docker) == []


def test_no_prune(git, docker):
    docker.list_containers.return_value = ([container("web"), container("old")], set())
    result = Controller(git, docker, "demo", prune=False).sync_once()
    assert result.ok
    assert changes(docker) == []


def test_invalid_config_does_not_touch_docker(controller, git, docker):
    git.read_config.return_value = ("abc", b"version: 1\nservices: {}")
    with pytest.raises(ConfigError):
        controller.sync_once()
    assert docker.method_calls == []


def test_stop_between_actions(controller, git, docker):
    git.read_config.return_value = ("abc", config("a", "b"))
    docker.list_containers.return_value = (
        [container("a", old=True), container("b", old=True)],
        set(),
    )
    docker.remove.side_effect = lambda container_id: controller.request_stop()

    result = controller.sync_once()

    assert result.interrupted and result.done == 1
    assert changes(docker) == [("remove", "id-a"), ("create", "a"), ("start", "new-a")]


def test_stop_during_image_download(controller, docker):
    docker.ensure_image.side_effect = lambda image, should_stop: controller.request_stop()
    assert controller.sync_once().interrupted
    assert changes(docker) == []


@pytest.fixture
def stop_after(controller, monkeypatch):
    def configure(cycles: int) -> None:
        waits = []

        def fake_wait(seconds: int) -> None:
            waits.append(seconds)
            if len(waits) >= cycles:
                controller.request_stop()

        monkeypatch.setattr(controller, "_wait", fake_wait)

    return configure


@pytest.mark.parametrize(
    "error", [GitSourceError("нет сети"), ConfigError("ошибка"), RuntimeError("неизвестно что")]
)
def test_run_continues_after_errors(controller, git, docker, stop_after, error):
    git.read_config.side_effect = [error, ("abc", config("web"))]
    stop_after(2)
    controller.run(5)
    assert changes(docker) == [("create", "web"), ("start", "new-web")]


def test_run_waits_for_docker(controller, docker, stop_after):
    docker.connect.side_effect = [DockerClientError("Docker недоступен"), None]
    stop_after(2)
    controller.run(5)
    assert changes(docker) == [("create", "web"), ("start", "new-web")]


def test_run_exits_if_workdir_is_wrong_at_start(controller, git, stop_after):
    git.read_config.side_effect = WorkdirError("чужие файлы")
    stop_after(5)
    with pytest.raises(WorkdirError):
        controller.run(5)
    assert git.read_config.call_count == 1


def test_run_survives_wrong_workdir_later(controller, git, stop_after):
    git.read_config.side_effect = [("abc", config("web")), WorkdirError("чужие файлы")]
    stop_after(2)
    controller.run(5)
    assert git.read_config.call_count == 2


def test_wait_checks_stop_flag_every_second(controller, monkeypatch):
    sleeps = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        controller.request_stop()

    monkeypatch.setattr(controller_module.time, "sleep", fake_sleep)
    controller._wait(1000)
    assert sleeps == [1]


@pytest.fixture
def journal(caplog, monkeypatch):
    # После тестов CLI нужно вернуть propagate для перехвата сообщений через caplog.
    monkeypatch.setattr(controller_module.log, "propagate", True)
    caplog.set_level(logging.INFO, logger="minigitops")
    return caplog


def test_cycle_without_changes_is_silent(controller, docker, journal):
    docker.list_containers.return_value = ([container("web")], set())
    controller.sync_once()
    assert journal.records == []


def test_restarting_container_gives_warning(controller, docker, journal):
    docker.list_containers.return_value = ([container("web", "restarting")], set())
    controller.sync_once()
    assert [record.levelname for record in journal.records] == ["WARNING"]


def test_env_and_command_are_not_logged(controller, git, journal):
    git.read_config.return_value = (
        "abc",
        b"version: 1\n"
        b"services:\n"
        b"  web: {image: 'nginx:1.27', env: {PASSWORD: qwerty}, command: [--token, asdfgh]}\n",
    )
    journal.set_level(logging.DEBUG, logger="minigitops")
    controller.sync_once()
    assert "web: CREATE" in journal.text
    assert "qwerty" not in journal.text
    assert "asdfgh" not in journal.text


@pytest.mark.parametrize("error", [GitSourceError("нет сети"), ConfigError("битый YAML")])
def test_fallback_self_heals_from_last_good_config(git, docker, monkeypatch, journal, error):
    ctrl = Controller(git, docker, "demo", fallback_last_good=True)
    git.read_config.side_effect = [("c111111", config("web")), error]
    # Между циклами контейнер удалили вручную.
    docker.list_containers.side_effect = [([container("web")], set()), ([], set())]

    waits = []

    def fake_wait(seconds: int) -> None:
        waits.append(seconds)
        if len(waits) >= 2:
            ctrl.request_stop()

    monkeypatch.setattr(ctrl, "_wait", fake_wait)
    ctrl.run(5)

    assert changes(docker) == [("create", "web"), ("start", "new-web")]
    assert "c111111" in journal.text


def test_fallback_does_nothing_before_first_good_config(git, docker, monkeypatch):
    ctrl = Controller(git, docker, "demo", fallback_last_good=True)
    git.read_config.side_effect = ConfigError("ошибка с самого старта")
    monkeypatch.setattr(ctrl, "_wait", lambda _: ctrl.request_stop())
    ctrl.run(5)
    assert docker.method_calls == []


def test_fallback_survives_docker_outage(git, docker, monkeypatch):
    ctrl = Controller(git, docker, "demo", fallback_last_good=True)
    git.read_config.side_effect = [("c111111", config("web")), GitSourceError("нет сети")]
    docker.connect.side_effect = [None, DockerClientError("Docker недоступен")]
    waits = []

    def fake_wait(seconds: int) -> None:
        waits.append(seconds)
        if len(waits) >= 2:
            ctrl.request_stop()

    monkeypatch.setattr(ctrl, "_wait", fake_wait)
    ctrl.run(5)
    assert len(waits) == 2


def test_next_backoff_sequence():
    assert next_backoff(10, 0, 60) == 10
    assert next_backoff(10, 1, 60) == 10
    assert next_backoff(10, 2, 60) == 20
    assert next_backoff(10, 3, 60) == 40
    assert next_backoff(10, 4, 60) == 60
    assert next_backoff(10, 5, 60) == 60
    assert next_backoff(10, 3, None) == 10


def test_run_applies_backoff_and_resets_after_recovery(controller, git, docker, monkeypatch):
    git.read_config.side_effect = [
        GitSourceError("err1"),
        GitSourceError("err2"),
        GitSourceError("err3"),
        ("abc", config("web")),
    ]
    waits = []

    def fake_wait(seconds: int) -> None:
        waits.append(seconds)
        if len(waits) >= 4:
            controller.request_stop()

    monkeypatch.setattr(controller, "_wait", fake_wait)
    controller.run(10, max_backoff=35)

    assert waits == [10, 20, 35, 10]
