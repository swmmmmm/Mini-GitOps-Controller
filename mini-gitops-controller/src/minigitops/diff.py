"""Сравнение конфигурации из Git с состоянием Docker."""

import hashlib
import json

from minigitops.models import Action, ActualContainer, PlanItem, ServiceSpec


def config_hash(spec: ServiceSpec) -> str:
    """Вычисляет хеш конфигурации независимо от порядка ключей YAML."""
    data = json.dumps(spec.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def decide(
    spec: ServiceSpec | None,
    found: list[ActualContainer],
    expected_name: str,
    foreign_names: set[str],
) -> tuple[Action, str]:
    """Выбирает первое подходящее правило из раздела 4.4 ТЗ и возвращает причину."""
    if len(found) > 1:
        return Action.CONFLICT, "найдено несколько контейнеров сервиса"

    current = found[0] if found else None

    if current and current.status == "removing":
        return Action.NOOP, "контейнер удаляется"

    if spec is None:
        return Action.DELETE, "сервиса нет в конфигурации"

    if expected_name in foreign_names:
        return Action.CONFLICT, f"имя {expected_name} занято чужим контейнером"

    if current is None:
        return Action.CREATE, "контейнер отсутствует"

    if current.config_hash != config_hash(spec):
        return Action.RECREATE, "изменилась конфигурация"
    if current.name != expected_name:
        return Action.RECREATE, "изменено имя контейнера"
    if current.status == "dead":
        return Action.RECREATE, "контейнер неработоспособен"

    if current.status in {"created", "exited", "paused"}:
        return Action.START, f"статус {current.status}"

    # Непустая причина NOOP выводится как предупреждение.
    if current.status == "restarting":
        return Action.NOOP, "контейнер перезапускается, проверьте его журнал"
    return Action.NOOP, ""


def build_plan(
    desired: dict[str, ServiceSpec],
    managed: list[ActualContainer],
    foreign_names: set[str],
    project: str,
) -> list[PlanItem]:
    """Строит по одному действию для каждого сервиса из Git или Docker."""
    actual: dict[str, list[ActualContainer]] = {}
    for container in managed:
        actual.setdefault(container.service, []).append(container)

    plan = []
    for name in sorted(desired.keys() | actual.keys()):
        found = actual.get(name, [])
        action, reason = decide(desired.get(name), found, f"{project}-{name}", foreign_names)
        container = found[0] if len(found) == 1 else None
        plan.append(PlanItem(name, action, reason, container))
    return plan
