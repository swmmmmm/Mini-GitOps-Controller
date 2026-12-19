"""Демонстрационный сценарий с локальным Git и имитацией Docker."""

from dataclasses import dataclass

from minigitops.controller import Controller
from minigitops.diff import config_hash
from minigitops.errors import ConfigError, DockerClientError
from minigitops.git_source import GitSource
from minigitops.models import Action, ActualContainer, ServiceSpec

INITIAL_YAML = """\
version: 1
services:
  web:
    image: nginx:1.27-alpine
    ports:
      "8080": 80
    env:
      MODE: production
      DEBUG: "false"
    restart: unless-stopped
  echo:
    image: traefik/whoami:v1.10
    command: ["--port", "8000"]
    ports:
      "8090": 8000
"""


@dataclass
class _ContainerRecord:
    id: str
    name: str
    image: str
    status: str
    host_ports: set[int]
    ports_str: str
    managed: bool
    project: str = ""
    service: str = ""
    config_hash: str = ""
    commit: str = ""


class InMemoryDocker:
    """Модель Docker с проверкой конфликтов портов при запуске."""

    def __init__(self, project: str) -> None:
        self.project = project
        self._seq = 0
        self._records: dict[str, _ContainerRecord] = {}

    def connect(self) -> None:
        pass

    def close(self) -> None:
        pass

    def add_foreign(self, name: str, image: str = "nginx:1.27-alpine") -> str:
        self._seq += 1
        cid = f"foreign-{self._seq}"
        self._records[cid] = _ContainerRecord(
            id=cid,
            name=name,
            image=image,
            status="running",
            host_ports=set(),
            ports_str="",
            managed=False,
        )
        return cid

    def remove_by_name(self, name: str) -> None:
        for cid, rec in list(self._records.items()):
            if rec.name == name:
                del self._records[cid]
                return
        raise KeyError(name)

    def all_names(self) -> set[str]:
        return {rec.name for rec in self._records.values()}

    def by_name(self, name: str) -> _ContainerRecord:
        for rec in self._records.values():
            if rec.name == name:
                return rec
        raise KeyError(name)

    def list_containers(self) -> tuple[list[ActualContainer], set[str]]:
        managed: list[ActualContainer] = []
        foreign: set[str] = set()
        for rec in self._records.values():
            if rec.managed and rec.project == self.project:
                managed.append(
                    ActualContainer(
                        id=rec.id,
                        name=rec.name,
                        service=rec.service,
                        config_hash=rec.config_hash,
                        status=rec.status,
                        image=rec.image,
                        ports=rec.ports_str,
                        commit=rec.commit,
                    )
                )
            else:
                foreign.add(rec.name)
        return managed, foreign

    def ensure_image(self, image: str, should_stop) -> None:
        pass

    def create(self, service: str, spec: ServiceSpec, commit: str) -> str:
        self._seq += 1
        cid = f"c-{self._seq}"
        ports = ", ".join(
            f"{spec.bind}:{host}->{cont}/tcp" for host, cont in sorted(spec.ports.items())
        )
        self._records[cid] = _ContainerRecord(
            id=cid,
            name=f"{self.project}-{service}",
            image=spec.image,
            status="created",
            host_ports=set(spec.ports),
            ports_str=ports,
            managed=True,
            project=self.project,
            service=service,
            config_hash=config_hash(spec),
            commit=commit,
        )
        return cid

    def start(self, container_id: str) -> None:
        rec = self._records[container_id]
        used_ports = {
            port
            for other in self._records.values()
            if other.id != container_id and other.status == "running"
            for port in other.host_ports
        }
        if rec.host_ports & used_ports:
            raise DockerClientError("port is already allocated")
        rec.status = "running"

    def remove(self, container_id: str) -> None:
        del self._records[container_id]


def test_full_defense_scenario(infra, tmp_path):
    """Проверяет синхронизацию, восстановление и сохранность чужого контейнера."""
    infra.commit(INITIAL_YAML)
    docker = InMemoryDocker("demo")
    git = GitSource(str(infra.path), "main", "services.yaml", tmp_path / "work")
    controller = Controller(git, docker, "demo", fallback_last_good=True)

    manual_id = docker.add_foreign("manual")

    _, _, plan = controller.make_plan()
    assert [(item.service, item.action) for item in plan] == [
        ("echo", Action.CREATE),
        ("web", Action.CREATE),
    ]
    assert docker.all_names() == {"manual"}

    res = controller.sync_once()
    assert res.ok and res.done == 2
    assert docker.all_names() == {"manual", "demo-web", "demo-echo"}
    assert docker.by_name("demo-web").status == "running"
    assert docker.by_name("demo-echo").status == "running"

    res = controller.sync_once()
    assert res.ok and res.total == 0

    old_web_id = docker.by_name("demo-web").id
    old_echo_id = docker.by_name("demo-echo").id
    docker.remove_by_name("demo-web")
    res = controller.sync_once()
    assert res.ok and res.done == 1
    assert docker.by_name("demo-web").id != old_web_id
    assert docker.by_name("demo-echo").id == old_echo_id

    updated_yaml = INITIAL_YAML.replace("nginx:1.27-alpine", "nginx:1.28-alpine")
    infra.commit(updated_yaml)
    web_before = docker.by_name("demo-web").id
    res = controller.sync_once()
    assert res.ok and res.done == 1
    assert docker.by_name("demo-web").image == "nginx:1.28-alpine"
    assert docker.by_name("demo-web").id != web_before
    assert docker.by_name("demo-echo").id == old_echo_id

    # Проверяем восстановление по последнему корректному коммиту при ошибке порта.
    broken_yaml = updated_yaml.replace('"8080": 80', '"99999": 80')
    infra.commit(broken_yaml)
    try:
        controller.sync_once()
        raise AssertionError("должен был упасть с ConfigError")
    except ConfigError:
        pass
    assert docker.by_name("demo-web").status == "running"

    docker.remove_by_name("demo-web")
    controller._try_fallback(ConfigError("bad port"))
    assert docker.by_name("demo-web").image == "nginx:1.28-alpine"
    assert docker.by_name("demo-web").status == "running"

    only_web = """\
version: 1
services:
  web:
    image: nginx:1.28-alpine
    ports:
      "8080": 80
    env:
      MODE: production
      DEBUG: "false"
    restart: unless-stopped
"""
    infra.commit(only_web)
    res = controller.sync_once()
    assert res.ok and res.done == 1
    assert docker.all_names() == {"manual", "demo-web"}

    assert docker.by_name("manual").id == manual_id
    assert docker.by_name("manual").status == "running"


def test_port_swap_in_memory(infra, tmp_path):
    docker = InMemoryDocker("demo")
    git = GitSource(str(infra.path), "main", "services.yaml", tmp_path / "work")
    controller = Controller(git, docker, "demo")

    infra.commit(
        "version: 1\nservices:\n"
        "  a: {image: 'nginx:1.27', ports: {8080: 80}}\n"
        "  b: {image: 'nginx:1.27', ports: {8090: 80}}\n"
    )
    assert controller.sync_once().ok

    infra.commit(
        "version: 1\nservices:\n"
        "  a: {image: 'nginx:1.27', ports: {8090: 80}}\n"
        "  b: {image: 'nginx:1.27', ports: {8080: 80}}\n"
    )
    res = controller.sync_once()
    assert res.ok and res.done == 2
    assert docker.by_name("demo-a").host_ports == {8090}
    assert docker.by_name("demo-b").host_ports == {8080}
    assert docker.by_name("demo-a").status == "running"
    assert docker.by_name("demo-b").status == "running"
