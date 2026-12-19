"""Взаимодействие с Docker SDK."""

import logging
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import docker
from docker.context import ContextAPI
from docker.errors import APIError, DockerException, ImageNotFound
from requests.exceptions import RequestException

from minigitops.diff import config_hash
from minigitops.errors import DockerClientError
from minigitops.models import ActualContainer, ServiceSpec, is_valid_name

log = logging.getLogger("minigitops")

LABEL_MANAGED = "minigitops.managed"
LABEL_PROJECT = "minigitops.project"
LABEL_SERVICE = "minigitops.service"
LABEL_HASH = "minigitops.config-hash"
LABEL_COMMIT = "minigitops.commit"


@contextmanager
def docker_errors() -> Iterator[None]:
    """Преобразует ошибки Docker SDK и HTTP-запросов в DockerClientError."""
    try:
        yield
    except (DockerException, RequestException) as error:
        raise DockerClientError(describe_docker_error(error)) from None


def describe_docker_error(error: Exception) -> str:
    """Возвращает текст ошибки Docker без содержимого поля command."""
    explanation = error.explanation if isinstance(error, APIError) else None
    text = str(explanation or error)
    # При ошибке запуска Docker может процитировать команду вместе с токеном.
    if 'exec: "' in text or "executable file" in text:
        return "не удалось запустить программу контейнера, проверьте поле command"
    return text


class DockerClient:
    """Операции с контейнерами одного проекта."""

    def __init__(self, project: str) -> None:
        self.project = project
        self._client: docker.DockerClient | None = None

    def connect(self) -> None:
        """Подключается через DOCKER_HOST, DOCKER_CONTEXT или текущий контекст Docker."""
        self.close()

        use_docker_host = bool(os.environ.get("DOCKER_HOST"))
        address = "" if use_docker_host else self._context_address()
        try:
            with docker_errors():
                if use_docker_host:
                    self._client = docker.from_env()
                else:
                    self._client = docker.DockerClient(base_url=address)
        except DockerClientError as error:
            raise DockerClientError(
                f"Docker недоступен, проверьте, запущен ли он: {error}"
            ) from None

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> "DockerClient":
        self.connect()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @staticmethod
    def _context_address() -> str:
        name = os.environ.get("DOCKER_CONTEXT")
        with docker_errors():
            context = ContextAPI.get_context(name)
        if context is None:
            raise DockerClientError(f"контекст Docker {name or 'по умолчанию'} не найден")
        # Контроллер поддерживает только локальные контексты Docker.
        address = context.Host or ""
        if not address.startswith(("unix://", "npipe://")):
            raise DockerClientError(
                f"контекст Docker {context.Name} указывает не на этот компьютер"
            )
        return address

    def list_containers(self) -> tuple[list[ActualContainer], set[str]]:
        """Возвращает контейнеры проекта и имена остальных контейнеров."""
        managed = []
        foreign_names = set()
        with docker_errors():
            containers = self._client.containers.list(all=True, ignore_removed=True)
        for container in containers:
            if self._is_managed(container.labels):
                managed.append(to_actual(container))
            else:
                foreign_names.add(container.name)
        return managed, foreign_names

    def _is_managed(self, labels: dict[str, str]) -> bool:
        return (
            labels.get(LABEL_MANAGED) == "true"
            and labels.get(LABEL_PROJECT) == self.project
            and is_valid_name(labels.get(LABEL_SERVICE, ""))
        )

    def ensure_image(self, image: str, should_stop: Callable[[], bool]) -> None:
        """Загружает отсутствующий образ и прерывает ожидание по запросу остановки."""
        with docker_errors():
            try:
                self._client.images.get(image)
                return
            except ImageNotFound:
                log.info("Скачивание образа %s", image)

        # Docker может долго не присылать сообщения о загрузке. Поток позволяет обработать Ctrl+C.
        errors = []

        def download() -> None:
            try:
                self._pull(image)
            except DockerClientError as error:
                errors.append(error)

        thread = threading.Thread(target=download, daemon=True)
        thread.start()
        while thread.is_alive():
            if should_stop():
                return
            thread.join(timeout=0.5)
        if errors:
            raise errors[0]

    def _pull(self, image: str) -> None:
        with docker_errors():
            for message in self._client.api.pull(image, stream=True, decode=True):
                # Docker может передать ошибку только в поле errorDetail сообщения.
                error = message.get("error") or message.get("errorDetail", {}).get("message")
                if error:
                    raise DockerClientError(error)
            # Старый контейнер можно заменить только после проверки нового образа.
            self._client.images.get(image)

    def create(self, service: str, spec: ServiceSpec, commit: str) -> str:
        """Возвращает ID созданного, ещё не запущенного контейнера."""
        with docker_errors():
            container = self._client.containers.create(
                image=spec.image,
                command=spec.command,
                name=f"{self.project}-{service}",
                environment=spec.env,
                ports=to_docker_ports(spec),
                restart_policy={"Name": spec.restart},
                labels={
                    LABEL_MANAGED: "true",
                    LABEL_PROJECT: self.project,
                    LABEL_SERVICE: service,
                    LABEL_HASH: config_hash(spec),
                    LABEL_COMMIT: commit,
                },
            )
        return container.id

    def start(self, container_id: str) -> None:
        """Запускает контейнер или снимает его с паузы."""
        with docker_errors():
            container = self._client.containers.get(container_id)
            if container.status == "paused":
                container.unpause()
            else:
                container.start()

    def remove(self, container_id: str) -> None:
        """Останавливает и удаляет контейнер по ID."""
        with docker_errors():
            container = self._client.containers.get(container_id)
            container.stop()
            # force=True нужен для контейнеров в состоянии dead
            container.remove(force=True)


def to_docker_ports(spec: ServiceSpec) -> dict[str, list[tuple[str, int]]]:
    """Группирует привязки хоста по портам контейнера для Docker SDK."""
    result: dict[str, list[tuple[str, int]]] = {}
    for host_port, container_port in spec.ports.items():
        result.setdefault(f"{container_port}/tcp", []).append((str(spec.bind), host_port))
    return result


def to_actual(container: Any) -> ActualContainer:
    bindings = container.attrs["HostConfig"].get("PortBindings") or {}
    ports = [
        f"{host['HostIp']}:{host['HostPort']}->{container_port}"
        for container_port, hosts in bindings.items()
        for host in hosts or []
    ]
    return ActualContainer(
        id=container.id,
        name=container.name,
        service=container.labels[LABEL_SERVICE],
        config_hash=container.labels.get(LABEL_HASH, ""),
        status=container.status,
        image=container.attrs["Config"]["Image"],
        ports=", ".join(ports),
        commit=container.labels.get(LABEL_COMMIT, ""),
    )
