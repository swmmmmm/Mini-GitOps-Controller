"""Тесты клиента с имитацией Docker SDK."""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
from docker.errors import APIError, DockerException, ImageNotFound

from minigitops import docker_client
from minigitops.docker_client import DockerClient, docker_errors, to_docker_ports
from minigitops.errors import DockerClientError
from minigitops.models import ServiceSpec


@pytest.fixture
def sdk() -> MagicMock:
    return MagicMock()


@pytest.fixture
def client(sdk) -> DockerClient:
    client = DockerClient("demo")
    client._client = sdk
    return client


def never_stop() -> bool:
    return False


@pytest.fixture
def connection(monkeypatch) -> SimpleNamespace:
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    context = SimpleNamespace(Name="desktop", Host="unix:///run/user/docker.sock")
    fakes = SimpleNamespace(
        context=context,
        get_context=MagicMock(return_value=context),
        from_env=MagicMock(),
        from_address=MagicMock(),
    )
    monkeypatch.setattr(docker_client.ContextAPI, "get_context", fakes.get_context)
    monkeypatch.setattr(docker_client.docker, "from_env", fakes.from_env)
    monkeypatch.setattr(docker_client.docker, "DockerClient", fakes.from_address)
    return fakes


def test_docker_host_has_priority(connection, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "unix:///custom.sock")
    DockerClient("demo").connect()
    connection.from_env.assert_called_once_with()
    connection.from_address.assert_not_called()


def test_context_is_used_without_docker_host(connection, monkeypatch):
    monkeypatch.setenv("DOCKER_CONTEXT", "desktop")
    DockerClient("demo").connect()
    connection.get_context.assert_called_once_with("desktop")
    connection.from_address.assert_called_once_with(base_url="unix:///run/user/docker.sock")


def test_remote_context_is_rejected(connection):
    connection.context.Host = "ssh://user@server"
    with pytest.raises(DockerClientError, match="не на этот компьютер"):
        DockerClient("demo").connect()


def test_unknown_context_is_rejected(connection):
    connection.get_context.return_value = None
    with pytest.raises(DockerClientError, match="не найден"):
        DockerClient("demo").connect()


def test_docker_is_not_running(connection):
    connection.from_address.side_effect = DockerException("connection refused")
    with pytest.raises(DockerClientError, match="Docker недоступен"):
        DockerClient("demo").connect()


def fake_container(name: str, **labels: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=f"id-{name}",
        name=name,
        status="running",
        labels={f"minigitops.{key}": value for key, value in labels.items()},
        attrs={
            "Config": {"Image": "nginx:1.27"},
            "HostConfig": {
                "PortBindings": {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8080"}]}
            },
        },
    )


def test_own_and_foreign_containers(client, sdk):
    sdk.containers.list.return_value = [
        fake_container("demo-web", managed="true", project="demo", service="web", commit="abc"),
        fake_container("manual"),
        fake_container("other", managed="true", project="other", service="web"),
        fake_container("no-service", managed="true", project="demo"),
        fake_container("bad-service", managed="true", project="demo", service="Bad Name"),
        fake_container("not-managed", managed="false", project="demo", service="web"),
    ]

    managed, foreign_names = client.list_containers()

    assert len(managed) == 1
    assert managed[0].service == "web"
    assert managed[0].ports == "127.0.0.1:8080->80/tcp"
    assert managed[0].commit == "abc"
    assert foreign_names == {"manual", "other", "no-service", "bad-service", "not-managed"}


def test_ports_are_reversed_and_grouped():
    spec = ServiceSpec(image="nginx:1.27", ports={8080: 80, 8081: 80, 8443: 443}, bind="0.0.0.0")
    assert to_docker_ports(spec) == {
        "80/tcp": [("0.0.0.0", 8080), ("0.0.0.0", 8081)],
        "443/tcp": [("0.0.0.0", 8443)],
    }


def test_create_sets_name_and_labels(client, sdk):
    client.create("web", ServiceSpec(image="nginx:1.27", restart="no"), "abc")

    options = sdk.containers.create.call_args.kwargs
    assert options["name"] == "demo-web"
    assert options["restart_policy"] == {"Name": "no"}
    assert options["labels"]["minigitops.managed"] == "true"
    assert options["labels"]["minigitops.project"] == "demo"
    assert options["labels"]["minigitops.service"] == "web"
    assert options["labels"]["minigitops.commit"] == "abc"
    assert len(options["labels"]["minigitops.config-hash"]) == 64


def test_paused_container_is_unpaused(client, sdk):
    container = sdk.containers.get.return_value
    container.status = "paused"
    client.start("id-1")
    container.unpause.assert_called_once_with()
    container.start.assert_not_called()


def test_remove_uses_id(client, sdk):
    client.remove("id-1")
    sdk.containers.get.assert_called_once_with("id-1")


def test_existing_image_is_not_pulled(client, sdk):
    client.ensure_image("nginx:1.27", never_stop)
    sdk.api.pull.assert_not_called()


def test_missing_image_is_pulled(client, sdk):
    sdk.images.get.side_effect = [ImageNotFound("no image"), MagicMock()]
    sdk.api.pull.return_value = [{"status": "Downloading"}, {"status": "Done"}]
    client.ensure_image("nginx:1.27", never_stop)
    sdk.api.pull.assert_called_once()


@pytest.mark.parametrize("message", [{"error": "denied"}, {"errorDetail": {"message": "denied"}}])
def test_pull_error(client, sdk, message):
    sdk.images.get.side_effect = ImageNotFound("no image")
    sdk.api.pull.return_value = [{"status": "Downloading"}, message]
    with pytest.raises(DockerClientError, match="denied"):
        client.ensure_image("nginx:1.27", never_stop)


def test_pull_can_be_interrupted(client, sdk):
    """Остановка прерывает ожидание даже без сообщений от Docker."""
    release = threading.Event()

    def silent_pull(*args, **kwargs):
        release.wait(timeout=30)
        return []

    sdk.images.get.side_effect = ImageNotFound("no image")
    sdk.api.pull.side_effect = silent_pull
    try:
        client.ensure_image("nginx:1.27", should_stop=lambda: True)
        assert not release.is_set()
    finally:
        release.set()


@pytest.mark.parametrize(
    "error",
    [DockerException("сбой"), requests.ConnectionError("сбой"), APIError("x", None, "сбой")],
)
def test_errors_are_converted(error):
    with pytest.raises(DockerClientError, match="сбой"), docker_errors():
        raise error


def test_command_is_hidden_in_errors():
    text = 'OCI runtime create failed: exec: "server --token=qwerty": executable file not found'
    with pytest.raises(DockerClientError) as caught, docker_errors():
        raise APIError("500", None, text)
    assert "qwerty" not in str(caught.value)
    assert "command" in str(caught.value)


def test_close_and_context_manager(connection):
    sdk_instance = MagicMock()
    connection.from_address.return_value = sdk_instance
    with DockerClient("demo") as client:
        assert client._client is sdk_instance
    sdk_instance.close.assert_called_once_with()
    assert client._client is None
