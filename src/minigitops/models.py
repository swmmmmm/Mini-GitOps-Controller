"""Модели конфигурации, контейнеров и плана синхронизации."""

import re
from collections import Counter
from dataclasses import dataclass
from enum import Enum
from ipaddress import IPv4Address
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

NAME_PATTERN = r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$"
ENV_KEY_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*$"

# Формат Docker-образа — [реестр/]путь[:тег][@sha256:хеш].
IMAGE_RE = re.compile(
    r"(?:(?:localhost|[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+|[a-zA-Z0-9-]+(?=:))(?::[0-9]+)?/)?"
    r"[a-z0-9]+(?:(?:\.|__?|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:\.|__?|-+)[a-z0-9]+)*)*"
    r"(?::(?P<tag>[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}))?"
    r"(?P<digest>@sha256:[a-f0-9]{64})?"
)


def is_valid_name(value: str) -> bool:
    # Символ $ допускает перевод строки в конце имени.
    return re.fullmatch(NAME_PATTERN, value) is not None


PORT_MESSAGE = "порт должен быть целым числом от 1 до 65535"


def parse_port(value: Any) -> int:
    """Принимает целое число или его десятичную запись без ведущих нулей."""
    # bool наследует int, поэтому здесь нужна точная проверка типа.
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,4}", value):
        return int(value)
    raise ValueError(PORT_MESSAGE)


def require_int(value: Any) -> Any:
    if type(value) is not int:
        raise ValueError("укажите целое число")
    return value


def require_str(value: Any) -> Any:
    """Исключает преобразование числа 0 в адрес 0.0.0.0, открывающий порт для сети."""
    if not isinstance(value, (str, IPv4Address)):
        raise ValueError("укажите IPv4-адрес строкой, например 127.0.0.1")
    return value


Port = Annotated[int, BeforeValidator(parse_port), Field(ge=1, le=65535)]
Name = Annotated[str, Field(pattern=NAME_PATTERN)]
EnvKey = Annotated[str, Field(pattern=ENV_KEY_PATTERN)]


class ServiceSpec(BaseModel):
    """Описание одного сервиса из services.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    image: str
    command: list[str] | None = None
    env: dict[EnvKey, str] = Field(default_factory=dict)
    ports: dict[Port, Port] = Field(default_factory=dict)  # хост -> контейнер
    bind: Annotated[IPv4Address, BeforeValidator(require_str)] = IPv4Address("127.0.0.1")
    restart: Literal["no", "always", "unless-stopped", "on-failure"] = "unless-stopped"

    @field_validator("image")
    @classmethod
    def require_pinned_image(cls, value: str) -> str:
        """Требует digest или конкретный тег образа."""
        match = IMAGE_RE.fullmatch(value)
        if match is None:
            raise ValueError("некорректное имя образа")
        if not match["digest"] and match["tag"] in (None, "latest"):
            raise ValueError("укажите конкретный тег образа, не latest")
        return value

    @field_validator("ports", mode="before")
    @classmethod
    def unique_ports_in_service(cls, value: Any) -> Any:
        """Выявляет совпадения ключей вроде 8080 и «8080» до преобразования в числа."""
        if isinstance(value, dict) and len({str(port) for port in value}) < len(value):
            raise ValueError("порт хоста указан дважды")
        return value


class DesiredState(BaseModel):
    """Проверенная конфигурация проекта."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Annotated[Literal[1], BeforeValidator(require_int)]
    # Пустой список сервисов привёл бы к удалению всех контейнеров проекта.
    services: dict[Name, ServiceSpec] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_host_ports(self) -> "DesiredState":
        used = Counter(port for spec in self.services.values() for port in spec.ports)
        repeated = sorted(port for port, count in used.items() if count > 1)
        if repeated:
            raise ValueError(f"порты хоста используются повторно: {repeated}")
        return self


class Action(str, Enum):
    """Действие над сервисом в плане синхронизации."""

    CREATE = "create"
    START = "start"  # В том числе снятие с паузы.
    RECREATE = "recreate"
    DELETE = "delete"
    CONFLICT = "conflict"
    NOOP = "noop"


@dataclass(frozen=True)
class ActualContainer:
    """Контейнер нашего проекта, найденный в Docker."""

    id: str
    name: str
    service: str
    config_hash: str
    status: str
    image: str = ""
    ports: str = ""
    commit: str = ""


@dataclass(frozen=True)
class PlanItem:
    """Действие для одного сервиса и причина его выбора."""

    service: str
    action: Action
    reason: str = ""
    container: ActualContainer | None = None  # Только при единственном совпадении.
