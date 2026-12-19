"""Командная строка Mini GitOps. Результаты идут в stdout, журнал в stderr."""

import argparse
import logging
import signal
import sys
from pathlib import Path

from minigitops.config_loader import load_config
from minigitops.controller import Controller
from minigitops.docker_client import DockerClient
from minigitops.errors import ConfigError, DockerClientError, GitSourceError, MiniGitOpsError
from minigitops.git_source import GitSource
from minigitops.lock import ProjectLock
from minigitops.models import Action, is_valid_name

log = logging.getLogger("minigitops")

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_CONFIG = 3


def main(argv: list[str] | None = None) -> int:
    """Выполняет команду и возвращает код завершения."""
    # В консоли Windows часть символов может отсутствовать в текущей кодировке.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "max_backoff", None) is not None and args.max_backoff < args.interval:
        parser.error("--max-backoff не может быть меньше --interval")
    try:
        setup_logging(args.log_level, args.log_file)
    except OSError as error:
        parser.error(f"не удалось открыть --log-file: {error.strerror}")

    try:
        return args.handler(args)
    except MiniGitOpsError as error:
        log.error("%s", error, exc_info=log.isEnabledFor(logging.DEBUG))
        return EXIT_CONFIG if isinstance(error, ConfigError) else EXIT_FAILURE
    except KeyboardInterrupt:
        log.error("Прервано пользователем")
        return EXIT_FAILURE
    except Exception:
        log.exception("Непредвиденная ошибка")
        return EXIT_FAILURE


def cmd_validate(args: argparse.Namespace) -> int:
    """Проверяет локальный файл без обращения к Git и Docker."""
    try:
        data = Path(args.file).expanduser().read_bytes()
    except OSError as error:
        raise ConfigError(f"не удалось прочитать {args.file}: {error.strerror}") from None
    config = load_config(data)
    print(f"Конфигурация корректна, сервисов: {len(config.services)}")
    return EXIT_OK


def cmd_plan(args: argparse.Namespace) -> int:
    """Показывает план синхронизации без изменения контейнеров."""
    controller = create_controller(args)
    try:
        commit, _, plan = controller.make_plan()
    finally:
        controller.docker.close()
    print(f"Проект: {args.project}   Коммит: {commit[:7]}\n")

    changes = [item for item in plan if item.action is not Action.NOOP]
    if not changes:
        print("Изменений нет")
        return EXIT_OK

    width = max(len(item.service) for item in changes)
    for item in changes:
        print(f"  {item.action.name:<8}  {item.service:<{width}}  {item.reason}")

    count = {action: sum(item.action is action for item in changes) for action in Action}
    print(
        f"\nИтого: создать {count[Action.CREATE]}, пересоздать {count[Action.RECREATE]}, "
        f"запустить {count[Action.START]}, удалить {count[Action.DELETE]}, "
        f"конфликтов {count[Action.CONFLICT]}"
    )
    return EXIT_FAILURE if count[Action.CONFLICT] else EXIT_OK


def cmd_sync(args: argparse.Namespace) -> int:
    """Выполняет одну синхронизацию."""
    controller = create_controller(args)
    stop_on_signals(controller)
    with ProjectLock(project_lock_path(args), args.project):
        try:
            result = controller.sync_once()
        except GitSourceError:
            # Ctrl+C прерывает и дочерний процесс Git.
            if not controller.stop_requested:
                raise
            print("Синхронизация прервана")
            return EXIT_FAILURE
        finally:
            controller.docker.close()
    if result.total == 0:
        print("Изменений нет")
    else:
        note = ", синхронизация прервана" if result.interrupted else ""
        print(f"Выполнено: {result.done}, ошибок: {result.failed}{note}")
    return EXIT_OK if result.ok else EXIT_FAILURE


def cmd_run(args: argparse.Namespace) -> int:
    """Повторяет синхронизацию до Ctrl+C."""
    controller = create_controller(args)
    stop_on_signals(controller)
    with ProjectLock(project_lock_path(args), args.project):
        try:
            controller.run(args.interval, max_backoff=args.max_backoff)
        finally:
            controller.docker.close()
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    """Показывает контейнеры проекта."""
    docker = DockerClient(args.project)
    try:
        docker.connect()
        containers, _ = docker.list_containers()
    finally:
        docker.close()
    if not containers:
        print(f"В проекте {args.project} нет контейнеров")
        return EXIT_OK

    rows = [("СЕРВИС", "КОНТЕЙНЕР", "СТАТУС", "ОБРАЗ", "ПОРТЫ", "КОММИТ")]
    for item in sorted(containers, key=lambda container: container.service):
        rows.append(
            (item.service, item.name, item.status, item.image, item.ports or "-", item.commit[:7])
        )
    print_table(rows)
    return EXIT_OK


def cmd_destroy(args: argparse.Namespace) -> int:
    """Удаляет контейнеры проекта после подтверждения или с флагом --yes."""
    if not args.yes and not sys.stdin.isatty():
        log.error("Нет терминала для подтверждения, добавьте --yes")
        return EXIT_USAGE

    docker = DockerClient(args.project)
    try:
        docker.connect()
        containers, _ = docker.list_containers()
        containers = [item for item in containers if item.status != "removing"]
        if not containers:
            print(f"В проекте {args.project} нет контейнеров")
            return EXIT_OK

        print(f"Будут удалены контейнеры проекта {args.project}:")
        for item in containers:
            print(f"  {item.name}")
        if not args.yes and not confirm("Продолжить? [y/N]: "):
            print("Отменено, ничего не удалено")
            return EXIT_OK

        failed = 0
        for item in containers:
            try:
                docker.remove(item.id)
                print(f"{item.name}: удалён")
            except DockerClientError as error:
                log.error("%s: %s", item.name, error, exc_info=log.isEnabledFor(logging.DEBUG))
                failed += 1
        return EXIT_FAILURE if failed else EXIT_OK
    finally:
        docker.close()


def resolve_workdir(args: argparse.Namespace) -> Path:
    return args.workdir or Path.home() / ".minigitops" / args.project


def project_lock_path(args: argparse.Namespace) -> Path:
    workdir = resolve_workdir(args).expanduser()
    return workdir.parent / f"{args.project}.lock"


def create_controller(args: argparse.Namespace) -> Controller:
    """Собирает контроллер из аргументов командной строки."""
    workdir = resolve_workdir(args)
    return Controller(
        git=GitSource(args.repo, args.branch, args.path, workdir),
        docker=DockerClient(args.project),
        project=args.project,
        prune=not args.no_prune,
        fallback_last_good=getattr(args, "fallback_last_good", False),
    )


def stop_on_signals(controller: Controller) -> None:
    """Первый сигнал запрашивает штатную остановку, повторный прерывает процесс."""

    def handler(signum: int, frame: object) -> None:
        controller.request_stop()
        signal.signal(signal.SIGINT, signal.default_int_handler)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def confirm(question: str) -> bool:
    """Требует явного согласия пользователя."""
    try:
        answer = input(question)
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes", "д", "да")


def print_table(rows: list[tuple[str, ...]]) -> None:
    widths = [max(len(cell) for cell in column) for column in zip(*rows, strict=True)]
    for row in rows:
        cells = [cell.ljust(width) for cell, width in zip(row, widths, strict=True)]
        print("  ".join(cells).rstrip())


def setup_logging(level: str, log_file: str | None) -> None:
    """Направляет журнал в stderr и при необходимости в файл."""
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file:
        path = Path(log_file).expanduser()
        handlers.append(logging.FileHandler(path, encoding="utf-8"))

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    for handler in handlers:
        handler.setFormatter(formatter)

    # Отладочные сообщения сторонних библиотек могут содержать секреты.
    log.handlers = handlers
    log.setLevel(level)
    log.propagate = False


def project_name(value: str) -> str:
    if not is_valid_name(value):
        raise argparse.ArgumentTypeError(
            "от 1 до 32 символов: строчные латинские буквы, цифры и дефис "
            "(не в начале и не в конце)"
        )
    return value


def interval_seconds(value: str) -> int:
    if not value.isdecimal() or int(value) < 5:
        raise argparse.ArgumentTypeError("нужно целое число не меньше 5")
    return int(value)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="подробность журнала (по умолчанию INFO)",
    )
    common.add_argument("--log-file", metavar="FILE", help="дополнительно писать журнал в файл")

    project = argparse.ArgumentParser(add_help=False)
    project.add_argument(
        "--project",
        type=project_name,
        default="default",
        metavar="NAME",
        help="имя проекта (по умолчанию default)",
    )

    source = argparse.ArgumentParser(add_help=False)
    source.add_argument("--repo", required=True, help="URL или локальный путь к репозиторию")
    source.add_argument("--branch", default="main", help="ветка (по умолчанию main)")
    source.add_argument(
        "--path",
        default="services.yaml",
        help="путь к конфигурации внутри репозитория (по умолчанию services.yaml)",
    )
    source.add_argument(
        "--workdir",
        type=Path,
        metavar="DIR",
        help="каталог для копии репозитория (по умолчанию ~/.minigitops/<проект>)",
    )
    source.add_argument(
        "--no-prune", action="store_true", help="не удалять контейнеры, которых нет в Git"
    )

    parser = argparse.ArgumentParser(
        prog="minigitops",
        description="Приводит контейнеры Docker к конфигурации из Git.",
    )
    commands = parser.add_subparsers(title="команды", metavar="КОМАНДА", required=True)

    validate = commands.add_parser(
        "validate", parents=[common], help="проверить локальный YAML-файл"
    )
    validate.add_argument("file", metavar="FILE", help="путь к файлу")
    validate.set_defaults(handler=cmd_validate)

    plan = commands.add_parser(
        "plan", parents=[source, project, common], help="показать план без выполнения"
    )
    plan.set_defaults(handler=cmd_plan)

    sync = commands.add_parser(
        "sync", parents=[source, project, common], help="выполнить одну синхронизацию"
    )
    sync.set_defaults(handler=cmd_sync)

    run = commands.add_parser(
        "run", parents=[source, project, common], help="запустить постоянную синхронизацию"
    )
    run.add_argument(
        "--interval",
        type=interval_seconds,
        default=30,
        metavar="SEC",
        help="пауза между циклами в секундах, минимум 5 (по умолчанию 30)",
    )
    run.add_argument(
        "--max-backoff",
        type=interval_seconds,
        default=None,
        metavar="SEC",
        help="максимальная пауза при повторных ошибках (экспоненциальный backoff)",
    )
    run.add_argument(
        "--fallback-last-good",
        action="store_true",
        help="при ошибке Git/YAML поддерживать контейнеры по последнему корректному коммиту",
    )
    run.set_defaults(handler=cmd_run)

    status = commands.add_parser(
        "status", parents=[project, common], help="показать контейнеры проекта"
    )
    status.set_defaults(handler=cmd_status)

    destroy = commands.add_parser(
        "destroy", parents=[project, common], help="удалить все контейнеры проекта"
    )
    destroy.add_argument("--yes", action="store_true", help="не запрашивать подтверждение")
    destroy.set_defaults(handler=cmd_destroy)

    return parser
