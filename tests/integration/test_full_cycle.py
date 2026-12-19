"""Интеграционные тесты с изолированным проектом в настоящем Docker."""

import os
import socket
import uuid

import docker
import pytest

from minigitops.controller import Controller
from minigitops.docker_client import DockerClient
from minigitops.errors import DockerClientError
from minigitops.git_source import GitSource

pytestmark = pytest.mark.integration

IMAGE = os.environ.get("MINIGITOPS_TEST_IMAGE", "traefik/whoami:v1.10")


class Stand:
    def __init__(self, infra, workdir) -> None:
        self.infra = infra
        self.project = f"test-{uuid.uuid4().hex[:8]}"
        self.client = DockerClient(self.project)
        git = GitSource(str(infra.path), "main", "services.yaml", workdir)
        self.controller = Controller(git, self.client, self.project)

    def commit(self, **services: str) -> None:
        lines = [f"  {name}: {{image: '{IMAGE}', {rest}}}" for name, rest in services.items()]
        self.infra.commit("version: 1\nservices:\n" + "\n".join(lines) + "\n")

    def sync(self):
        return self.controller.sync_once()

    def containers(self) -> dict:
        managed, _ = self.client.list_containers()
        return {item.service: item for item in managed}

    def sdk_container(self, service: str):
        return self.client._client.containers.get(f"{self.project}-{service}")


@pytest.fixture
def stand(infra, tmp_path):
    stand = Stand(infra, tmp_path / "work")
    try:
        stand.client.connect()
    except DockerClientError as error:
        pytest.skip(str(error))
    yield stand
    for item in stand.client.list_containers()[0]:
        stand.client.remove(item.id)


def free_ports(count: int) -> list[int]:
    sockets = [socket.socket() for _ in range(count)]
    try:
        for item in sockets:
            item.bind(("127.0.0.1", 0))
        return [item.getsockname()[1] for item in sockets]
    finally:
        for item in sockets:
            item.close()


def test_create_and_repeat(stand):
    stand.commit(web="env: {MODE: test}")
    assert stand.sync().done == 1
    assert stand.containers()["web"].status == "running"

    result = stand.sync()
    assert result.ok and result.total == 0


def test_update_changes_only_one_service(stand):
    stand.commit(a="env: {V: '1'}", b="env: {V: '1'}")
    assert stand.sync().ok
    before = stand.containers()

    stand.commit(a="env: {V: '2'}", b="env: {V: '1'}")
    assert stand.sync().done == 1

    after = stand.containers()
    assert after["a"].id != before["a"].id
    assert after["b"].id == before["b"].id


def test_recovery(stand):
    stand.commit(removed="", stopped="", paused="")
    assert stand.sync().ok
    stand.sdk_container("removed").remove(force=True)
    stand.sdk_container("stopped").stop()
    stand.sdk_container("paused").pause()

    assert stand.sync().done == 3
    assert {item.status for item in stand.containers().values()} == {"running"}


def test_delete(stand):
    stand.commit(a="", b="")
    assert stand.sync().ok
    stand.commit(a="")
    assert stand.sync().done == 1
    assert set(stand.containers()) == {"a"}


def test_port_swap(stand):
    first, second = free_ports(2)
    stand.commit(a=f"ports: {{{first}: 80}}", b=f"ports: {{{second}: 80}}")
    assert stand.sync().ok

    stand.commit(a=f"ports: {{{second}: 80}}", b=f"ports: {{{first}: 80}}")
    assert stand.sync().ok

    containers = stand.containers()
    assert containers["a"].ports == f"127.0.0.1:{second}->80/tcp"
    assert containers["b"].ports == f"127.0.0.1:{first}->80/tcp"
    assert {item.status for item in containers.values()} == {"running"}


def test_foreign_container_is_untouched(stand):
    stand.commit(web="")
    stand.client.ensure_image(IMAGE, should_stop=lambda: False)
    foreign = docker.from_env().containers.run(IMAGE, name=f"{stand.project}-web", detach=True)
    try:
        result = stand.sync()
        assert result.failed == 1
        foreign.reload()
        assert foreign.status == "running"
        assert stand.containers() == {}
    finally:
        foreign.remove(force=True)
