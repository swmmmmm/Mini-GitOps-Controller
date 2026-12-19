"""Загрузка services.yaml без вывода значений конфигурации в журнал."""

import re
from typing import Any

import yaml
from pydantic import ValidationError

from minigitops.errors import ConfigError
from minigitops.models import ENV_KEY_PATTERN, NAME_PATTERN, PORT_MESSAGE, DesiredState


def load_config(data: bytes) -> DesiredState:
    """Возвращает проверенную конфигурацию или вызывает ConfigError."""
    raw = _parse_yaml(_decode(data))

    if not isinstance(raw, dict):
        raise ConfigError("файл пуст или в нём нет полей version и services")

    try:
        return DesiredState.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(_describe_validation_error(error)) from None


def _decode(data: bytes) -> str:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = None

    # UTF-16 без BOM иногда декодируется как UTF-8 с нулевыми символами.
    if text is None or "\0" in text:
        raise ConfigError("файл не в кодировке UTF-8, сохраните его в UTF-8")
    return text


class UniqueKeyLoader(yaml.SafeLoader):
    """Отклоняет повторные ключи до того, как PyYAML перезапишет их значения."""

    def compose_mapping_node(self, anchor: Any) -> yaml.MappingNode:
        node = super().compose_mapping_node(anchor)
        seen = set()
        for key_node, _ in node.value:
            if not isinstance(key_node, yaml.ScalarNode):
                continue
            # У ключа слияния << нет обычного скалярного значения.
            if key_node.tag == "tag:yaml.org,2002:merge":
                key = "<<"
            else:
                key = self.construct_object(key_node)
            if key in seen:
                raise ConfigError(f"ключ указан повторно ({_position(key_node.start_mark)})")
            seen.add(key)
        return node


def _parse_yaml(text: str) -> Any:
    try:
        return yaml.load(text, Loader=UniqueKeyLoader)
    except ConfigError:
        raise
    except yaml.YAMLError as error:
        # Текст ошибки PyYAML может содержать фрагмент файла с секретами.
        mark = getattr(error, "problem_mark", None)
        place = f" ({_position(mark)})" if mark else ""
        raise ConfigError(
            f"ошибка синтаксиса YAML{place}, проверьте отступы, двоеточия и кавычки"
        ) from None
    except Exception:
        # Например, при разборе несуществующей даты PyYAML вызывает ValueError.
        raise ConfigError(
            "в YAML есть недопустимое значение, например несуществующая дата; "
            "возьмите такие значения в кавычки"
        ) from None


def _position(mark: yaml.Mark) -> str:
    return f"строка {mark.line + 1}, столбец {mark.column + 1}"


MESSAGES = {
    "missing": "обязательное поле не указано",
    "extra_forbidden": "неизвестное поле, проверьте написание",
    "string_type": "нужна строка, возьмите значение в кавычки",
    "dict_type": "нужен словарь вида «ключ: значение»",
    "model_type": "нужен словарь вида «ключ: значение»",
    "list_type": 'нужен список, например ["--port", "8000"]',
    "too_short": "опишите хотя бы один сервис",
    "greater_than_equal": PORT_MESSAGE,
    "less_than_equal": PORT_MESSAGE,
    "ip_v4_address": "нужен IPv4-адрес, например 127.0.0.1",
}

PATTERN_MESSAGES = {
    NAME_PATTERN: (
        "имя сервиса: от 1 до 32 символов, строчные латинские буквы, цифры и дефис "
        "(не в начале и не в конце)"
    ),
    ENV_KEY_PATTERN: "имя переменной: латинские буквы, цифры и _, первой не может быть цифра",
}


def _describe_validation_error(error: ValidationError) -> str:
    """Собирает все ошибки проверки в одно сообщение."""
    lines = []
    for item in error.errors(include_input=False, include_url=False):
        place = _describe_location(item["loc"])
        text = _describe_problem(item)
        lines.append(f"{place}: {text}" if place else text)
    return "\n  ".join(["ошибка в конфигурации:", *lines])


def _describe_problem(item: Any) -> str:
    kind = item["type"]
    if kind == "value_error":
        return str(item["ctx"]["error"])
    if kind == "string_pattern_mismatch":
        return PATTERN_MESSAGES[item["ctx"]["pattern"]]
    if kind == "literal_error":
        text = "допустимые значения: " + item["ctx"]["expected"].replace(" or ", " или ")
        if item["loc"][-1] == "restart":
            text += '; no пишите в кавычках: "no"'
        return text
    return MESSAGES.get(kind, item["msg"])


def _describe_location(location: tuple[Any, ...]) -> str:
    parts = []
    for part in location:
        if part == "[key]":
            continue
        # Без пробела после двоеточия пароль может оказаться частью ключа.
        if re.fullmatch(r"[A-Za-z0-9_-]+", str(part)):
            parts.append(str(part))
        else:
            parts.append("<недопустимое имя>")
    return ".".join(parts)
