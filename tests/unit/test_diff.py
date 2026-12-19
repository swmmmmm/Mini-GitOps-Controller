"""Проверка хеша и правил выбора действий из раздела 4.4 ТЗ."""

import pytest

from minigitops.diff import build_plan, config_hash
from minigitops.models import Action, ActualContainer, ServiceSpec

SPEC = ServiceSpec(image="nginx:1.27")


def container(**changes) -> ActualContainer:
    fields = {
        "id": "id-1",
        "name": "demo-web",
        "service": "web",
        "config_hash": config_hash(SPEC),
        "status": "running",
    }
    return ActualContainer(**(fields | changes))


def plan_for(managed, desired=None, foreign_names=()):
    desired = {"web": SPEC} if desired is None else desired
    plan = build_plan(desired, managed, set(foreign_names), "demo")
    assert len(plan) == 1
    return plan[0]


def test_hash_does_not_depend_on_key_order():
    first = ServiceSpec(image="nginx:1.27", env={"A": "1", "B": "2"}, ports={80: 80, 81: 81})
    second = ServiceSpec(ports={81: 81, 80: 80}, env={"B": "2", "A": "1"}, image="nginx:1.27")
    assert config_hash(first) == config_hash(second)


@pytest.mark.parametrize(
    "change",
    [
        {"image": "nginx:1.28"},
        {"command": ["sleep", "1"]},
        {"env": {"A": "1"}},
        {"ports": {8080: 80}},
        {"bind": "0.0.0.0"},
        {"restart": "always"},
    ],
)
def test_hash_changes_with_every_field(change):
    changed = ServiceSpec(**({"image": "nginx:1.27"} | change))
    assert config_hash(changed) != config_hash(SPEC)


@pytest.mark.parametrize("desired", [{"web": SPEC}, {}])
def test_rule_1_several_containers(desired):
    """Конфликт, даже если сервиса уже нет в Git."""
    step = plan_for([container(), container(id="id-2", name="copy")], desired)
    assert step.action is Action.CONFLICT
    assert step.container is None


@pytest.mark.parametrize("desired", [{"web": SPEC}, {}])
def test_rule_2_container_is_being_removed(desired):
    step = plan_for([container(status="removing")], desired)
    assert step.action is Action.NOOP
    assert step.reason


def test_rule_3_service_is_not_in_git():
    step = plan_for([container()], desired={})
    assert step.action is Action.DELETE
    assert step.container.id == "id-1"


def test_rule_3_goes_before_rule_4():
    """Лишний контейнер удаляется, даже если его прежнее имя занял чужой."""
    step = plan_for([container(name="renamed")], desired={}, foreign_names=["demo-web"])
    assert step.action is Action.DELETE


@pytest.mark.parametrize("managed", [[], [container(name="renamed")]])
def test_rule_4_name_is_taken_by_foreign_container(managed):
    step = plan_for(managed, foreign_names=["demo-web"])
    assert step.action is Action.CONFLICT
    assert "demo-web" in step.reason


def test_rule_5_container_is_missing():
    assert plan_for([]).action is Action.CREATE


@pytest.mark.parametrize(
    "change", [{"config_hash": "old"}, {"name": "renamed"}, {"status": "dead"}]
)
def test_rule_6_container_is_wrong(change):
    assert plan_for([container(**change)]).action is Action.RECREATE


@pytest.mark.parametrize("status", ["created", "exited", "paused"])
def test_rule_7_container_is_not_running(status):
    assert plan_for([container(status=status)]).action is Action.START


def test_rule_8_container_is_running():
    step = plan_for([container()])
    assert step.action is Action.NOOP
    assert step.reason == ""


def test_rule_8_restarting_gives_warning():
    step = plan_for([container(status="restarting")])
    assert step.action is Action.NOOP
    assert step.reason


def test_plan_covers_all_services_in_order():
    """Новые, существующие и лишние сервисы попадают в один план."""
    plan = build_plan(
        {"web": SPEC, "api": SPEC}, [container(), container(service="old")], set(), "demo"
    )
    assert [(step.service, step.action) for step in plan] == [
        ("api", Action.CREATE),
        ("old", Action.DELETE),
        ("web", Action.NOOP),
    ]
