"""Правила проверки конфигурации из раздела 5 ТЗ."""

from ipaddress import IPv4Address
from pathlib import Path

import pytest

from minigitops.config_loader import load_config
from minigitops.errors import ConfigError

EXAMPLE = Path(__file__).parents[2] / "examples" / "services.yaml"


def load(text: str):
    return load_config(text.encode("utf-8"))


def load_service(fields: str):
    config = load(f"version: 1\nservices:\n  web: {{image: 'nginx:1.27', {fields}}}\n")
    return config.services["web"]


def error_of(text: str) -> str:
    with pytest.raises(ConfigError) as caught:
        load(text)
    return str(caught.value)


def service_error(fields: str) -> str:
    return error_of(f"version: 1\nservices:\n  web: {{image: 'nginx:1.27', {fields}}}\n")


def test_example_file_is_valid():
    config = load_config(EXAMPLE.read_bytes())

    assert set(config.services) == {"web", "echo"}
    web = config.services["web"]
    assert web.ports == {8080: 80}
    assert web.env == {"MODE": "production", "DEBUG": "false"}
    assert config.services["echo"].command == ["--port", "8000"]


def test_optional_examples_can_be_enabled_together():
    text = EXAMPLE.read_text(encoding="utf-8")
    services = load(text.replace("\n  # ", "\n  ")).services

    assert set(services) == {"web", "echo", "preview", "cache", "mail", "heartbeat"}
    assert services["preview"].ports == {8081: 80, 8082: 80}
    assert services["cache"].bind == IPv4Address("127.0.0.1")
    assert services["mail"].restart == "no"
    assert services["heartbeat"].ports == {}


def test_default_values():
    spec = load_service("")

    assert spec.command is None
    assert spec.env == {}
    assert spec.ports == {}
    assert spec.bind == IPv4Address("127.0.0.1")
    assert spec.restart == "unless-stopped"


@pytest.mark.parametrize(
    "image",
    [
        "nginx:1.27-alpine",
        "traefik/whoami:v1.10",
        "ghcr.io/user/app:2.0",
        "localhost:5000/app:dev",
        "myhost:5000/team/app:dev",
        "nginx@sha256:" + "a" * 64,
        "nginx:latest@sha256:" + "a" * 64,
    ],
)
def test_valid_images(image):
    config = load(f"version: 1\nservices:\n  web: {{image: '{image}'}}\n")
    assert config.services["web"].image == image


def test_yaml_merge_is_not_a_duplicate_key():
    """Слияние через << допускает переопределение унаследованного поля."""
    config = load(
        "version: 1\n"
        "services:\n"
        "  a: &base {image: 'nginx:1.27', restart: always}\n"
        "  b: {<<: *base, restart: 'no'}\n"
    )
    assert config.services["b"].image == "nginx:1.27"
    assert config.services["b"].restart == "no"


def test_bom_and_crlf_are_accepted():
    data = EXAMPLE.read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8-sig")
    assert len(load_config(data).services) == 2


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "cp1251"])
def test_other_encodings_are_rejected(encoding):
    with pytest.raises(ConfigError, match="UTF-8"):
        load_config("version: 1  # версия".encode(encoding))


def test_utf16_without_bom_is_rejected():
    with pytest.raises(ConfigError, match="UTF-8"):
        load_config("version: 1".encode("utf-16-le"))


@pytest.mark.parametrize("text", ["", "# только комментарий", "просто текст", "- список"])
def test_file_without_fields(text):
    assert "файл пуст" in error_of(text)


def test_empty_services():
    assert "хотя бы один сервис" in error_of("version: 1\nservices: {}")


@pytest.mark.parametrize("version", ["true", "1.0", "'1'", "2"])
def test_wrong_version(version):
    text = error_of(f"version: {version}\nservices: {{web: {{image: 'nginx:1.27'}}}}")
    assert "version" in text


def test_missing_image():
    assert "services.web.image: обязательное поле" in error_of(
        "version: 1\nservices: {web: {restart: always}}"
    )


def test_unknown_field():
    assert "services.web.port: неизвестное поле" in service_error("port: {}")


def test_duplicate_key():
    text = error_of(
        "version: 1\nservices:\n  web: {image: 'nginx:1.27'}\n  web: {image: 'nginx:1.28'}\n"
    )
    assert "ключ указан повторно (строка 4, столбец 3)" in text


def test_syntax_error_shows_position():
    assert "строка 2" in error_of("version: 1\nservices: [")


def test_all_errors_are_reported_at_once():
    text = service_error("restart: maybe, env: {A: 1}")
    assert "services.web.restart" in text
    assert "services.web.env.A" in text


@pytest.mark.parametrize("name", ["a", "web-1", "1web", "a" * 32])
def test_valid_service_names(name):
    assert name in load(f"version: 1\nservices: {{'{name}': {{image: 'nginx:1.27'}}}}").services


@pytest.mark.parametrize("name", ["Web", "-web", "web-", "my_web", "веб", "a" * 33, "", "web\\n"])
def test_invalid_service_names(name):
    text = error_of(f'version: 1\nservices: {{"{name}": {{image: "nginx:1.27"}}}}')
    assert "имя сервиса" in text


def test_service_name_must_be_string():
    """YAML трактует on без кавычек как true."""
    assert "кавычки" in error_of("version: 1\nservices: {on: {image: 'nginx:1.27'}}")


def test_invalid_env_name():
    assert "имя переменной" in service_error("env: {1A: 'x'}")


@pytest.mark.parametrize("image", ["nginx", "nginx:latest", "myhost:5000/app"])
def test_image_without_exact_tag(image):
    text = error_of(f"version: 1\nservices: {{web: {{image: '{image}'}}}}")
    assert "конкретный тег" in text


@pytest.mark.parametrize("image", ["Nginx:1", "nginx:", "nginx 1", "nginx:1@sha256:abc", ""])
def test_malformed_image(image):
    text = error_of(f"version: 1\nservices: {{web: {{image: '{image}'}}}}")
    assert "некорректное имя образа" in text


@pytest.mark.parametrize("port", ["0", "65536", "'99999'", "-1", "true", "80.0", "'080'", "http"])
def test_invalid_port(port):
    assert "от 1 до 65535" in service_error(f"ports: {{{port}: 80}}")
    assert "от 1 до 65535" in service_error(f"ports: {{8080: {port}}}")


def test_same_port_as_string_and_number():
    assert "порт хоста указан дважды" in service_error("ports: {'8080': 80, 8080: 81}")


def test_same_host_port_in_two_services():
    text = error_of(
        "version: 1\n"
        "services:\n"
        "  a: {image: 'nginx:1.27', ports: {8080: 80}}\n"
        "  b: {image: 'nginx:1.27', ports: {'8080': 80}}\n"
    )
    assert "порты хоста используются повторно: [8080]" in text


def test_bind_address():
    assert load_service("bind: 0.0.0.0").bind == IPv4Address("0.0.0.0")


@pytest.mark.parametrize("bind", ["0", "localhost", "'::1'", "256.0.0.1", "true"])
def test_invalid_bind(bind):
    assert "IPv4-адрес" in service_error(f"bind: {bind}")


def test_restart_no_needs_quotes():
    assert load_service("restart: 'no'").restart == "no"
    assert "no пишите в кавычках" in service_error("restart: no")


def test_command_must_be_list():
    assert "нужен список" in service_error("command: 'sleep 10'")


@pytest.mark.parametrize("value", ["1", "true", "1.5", "null"])
def test_env_value_must_be_string(value):
    assert "services.web.env.DEBUG: нужна строка" in service_error(f"env: {{DEBUG: {value}}}")


@pytest.mark.parametrize(
    "env",
    [
        "{PASSWORD: *qwerty}",
        "{PASSWORD: 'qwerty}",
        "{PASSWORD: !!bool qwerty}",
        "{PASSWORD:qwerty}",  # Без пробела после двоеточия пароль входит в ключ.
        "{PASSWORD: [qwerty]}",
        "[PASSWORD=qwerty]",
        "{PASSWORD: qwerty, PASSWORD: qwerty}",
        "{PASSWORD: qwerty, DATE: 2026-99-99}",
    ],
)
def test_env_values_are_hidden(env):
    with pytest.raises(ConfigError) as caught:
        load(f"version: 1\nservices:\n  web:\n    image: nginx:1.27\n    env: {env}\n")

    assert "qwerty" not in str(caught.value)
    assert caught.value.__suppress_context__ or caught.value.__context__ is None
