"""Синхронизация контейнеров Docker с конфигурацией из Git."""

import logging
import time
from dataclasses import dataclass

from minigitops.config_loader import load_config
from minigitops.diff import build_plan
from minigitops.docker_client import DockerClient
from minigitops.errors import (
    ConfigError,
    DockerClientError,
    GitSourceError,
    MiniGitOpsError,
    WorkdirError,
)
from minigitops.git_source import GitSource
from minigitops.models import Action, DesiredState, PlanItem

log = logging.getLogger("minigitops")

# Сначала освобождаем порты удаляемых сервисов.
EXECUTION_ORDER = [Action.DELETE, Action.RECREATE, Action.CREATE, Action.START]


@dataclass
class SyncResult:
    """Результат цикла с учётом конфликтов и прерванных операций."""

    total: int
    done: int = 0
    failed: int = 0

    @property
    def interrupted(self) -> bool:
        """Показывает, остались ли действия, к которым контроллер не приступил."""
        return self.done + self.failed < self.total

    @property
    def ok(self) -> bool:
        return self.done == self.total


def next_backoff(interval: int, consecutive_errors: int, max_backoff: int | None) -> int:
    """Удваивает паузу со второй ошибки подряд до предела max_backoff."""
    if consecutive_errors <= 1 or max_backoff is None or max_backoff <= interval:
        return interval
    return min(max_backoff, interval * (2 ** (consecutive_errors - 1)))


class Controller:
    """Приводит контейнеры проекта к состоянию, описанному в Git."""

    def __init__(
        self,
        git: GitSource,
        docker: DockerClient,
        project: str,
        prune: bool = True,
        fallback_last_good: bool = False,
    ) -> None:
        self.git = git
        self.docker = docker
        self.project = project
        self.prune = prune
        self.fallback_last_good = fallback_last_good
        self.stop_requested = False
        self._last_good: tuple[str, DesiredState] | None = None

    def request_stop(self) -> None:
        """Запрашивает остановку после завершения текущего действия."""
        self.stop_requested = True

    def make_plan(self) -> tuple[str, DesiredState, list[PlanItem]]:
        """Возвращает коммит, конфигурацию и план без изменения контейнеров."""
        commit, data = self.git.read_config()
        desired = load_config(data)
        self._last_good = (commit, desired)
        plan = self._plan_from_state(desired)
        return commit, desired, plan

    def _plan_from_state(self, desired: DesiredState) -> list[PlanItem]:
        self.docker.connect()
        managed, foreign_names = self.docker.list_containers()

        plan = build_plan(desired.services, managed, foreign_names, self.project)
        if not self.prune:
            plan = [item for item in plan if item.action is not Action.DELETE]

        for item in plan:
            if item.action is Action.NOOP and item.reason:
                log.warning("%s: %s", item.service, item.reason)
        return plan

    def sync_once(self) -> SyncResult:
        """Строит и применяет план одного цикла."""
        commit, desired, plan = self.make_plan()
        return self._apply_plan(commit, desired, plan)

    def _apply_plan(self, commit: str, desired: DesiredState, plan: list[PlanItem]) -> SyncResult:
        changes = [item for item in plan if item.action is not Action.NOOP]

        level = logging.INFO if changes else logging.DEBUG
        log.log(level, "Коммит %s, сервисов: %d", commit[:7], len(desired.services))
        result = self._execute(changes, desired, commit)
        log.log(
            level,
            "Синхронизация %s: выполнено %d, ошибок %d",
            "прервана" if result.interrupted else "завершена",
            result.done,
            result.failed,
        )
        return result

    def _execute(self, changes: list[PlanItem], desired: DesiredState, commit: str) -> SyncResult:
        """Продолжает обработку остальных сервисов при ошибке одного из них."""
        result = SyncResult(total=len(changes))

        for item in changes:
            if item.action is Action.CONFLICT:
                log.error("%s: CONFLICT, %s", item.service, item.reason)
                result.failed += 1

        queue = [item for action in EXECUTION_ORDER for item in changes if item.action is action]

        # При сбое загрузки нового образа старый контейнер должен остаться запущенным.
        ready = []
        for item in queue:
            if self.stop_requested:
                break
            if self._prepare_image(item, desired):
                ready.append(item)
            else:
                result.failed += 1

        start_later = []
        for item in ready:
            if self.stop_requested:
                break
            log.info("%s: %s, %s", item.service, item.action.name, item.reason)
            try:
                if item.action in (Action.DELETE, Action.RECREATE):
                    self.docker.remove(item.container.id)

                if item.action in (Action.CREATE, Action.RECREATE):
                    spec = desired.services[item.service]
                    container_id = self.docker.create(item.service, spec, commit)
                    if not self._try_start(item.service, container_id):
                        start_later.append((item.service, container_id))
                        continue

                if item.action is Action.START:
                    self.docker.start(item.container.id)
            except DockerClientError as error:
                self._log_failure(item.service, error)
                result.failed += 1
            else:
                log.info("%s: готово", item.service)
                result.done += 1

        # При обмене портами первый сервис может запуститься лишь после замены второго.
        for service, container_id in start_later:
            if self.stop_requested:
                break
            try:
                self.docker.start(container_id)
            except DockerClientError as error:
                self._log_failure(service, error)
                result.failed += 1
            else:
                log.info("%s: готово, запущен со второй попытки", service)
                result.done += 1

        return result

    def _prepare_image(self, item: PlanItem, desired: DesiredState) -> bool:
        if item.action not in (Action.CREATE, Action.RECREATE):
            return True
        image = desired.services[item.service].image
        try:
            self.docker.ensure_image(image, should_stop=lambda: self.stop_requested)
            return True
        except DockerClientError as error:
            self._log_failure(item.service, error, f"не удалось получить образ {image}: ")
            return False

    def _try_start(self, service: str, container_id: str) -> bool:
        try:
            self.docker.start(container_id)
            return True
        except DockerClientError as error:
            log.warning("%s: не запустился, повтор в конце цикла: %s", service, error)
            return False

    @staticmethod
    def _log_failure(service: str, error: Exception, prefix: str = "") -> None:
        show_traceback = log.isEnabledFor(logging.DEBUG)
        log.error("%s: %s%s", service, prefix, error, exc_info=show_traceback)

    def run(self, interval: int, max_backoff: int | None = None) -> None:
        """Повторяет синхронизацию до запроса остановки."""
        log.info(
            "Контроллер запущен: проект %s, пауза %d с, остановка - Ctrl+C", self.project, interval
        )
        first_cycle = True
        consecutive_errors = 0
        while not self.stop_requested:
            try:
                result = self.sync_once()
                consecutive_errors = 0 if result.ok else consecutive_errors + 1
            except MiniGitOpsError as error:
                # При запуске чужой рабочий каталог требует вмешательства пользователя.
                if first_cycle and isinstance(error, WorkdirError):
                    raise
                if not self.stop_requested:
                    log.error("%s", error, exc_info=log.isEnabledFor(logging.DEBUG))
                    consecutive_errors += 1
                    self._try_fallback(error)
            except Exception:
                log.exception("Непредвиденная ошибка")
                consecutive_errors += 1
            first_cycle = False
            delay = next_backoff(interval, consecutive_errors, max_backoff)
            if delay > interval and not self.stop_requested:
                log.info(
                    "Повторная ошибка (#%d): следующая попытка через %d с",
                    consecutive_errors,
                    delay,
                )
            self._wait(delay)
        log.info("Контроллер остановлен")

    def _try_fallback(self, error: MiniGitOpsError) -> None:
        """При ошибке Git или YAML использует последнюю проверенную конфигурацию из памяти."""
        if (
            not self.fallback_last_good
            or self._last_good is None
            or not isinstance(error, (GitSourceError, ConfigError))
        ):
            return
        commit, desired = self._last_good
        log.warning("Используется последняя корректная конфигурация (коммит %s)", commit[:7])
        try:
            plan = self._plan_from_state(desired)
            self._apply_plan(commit, desired, plan)
        except MiniGitOpsError as fallback_error:
            if not self.stop_requested:
                log.error("%s", fallback_error, exc_info=log.isEnabledFor(logging.DEBUG))
        except Exception:
            log.exception("Непредвиденная ошибка при работе по сохранённой конфигурации")

    def _wait(self, seconds: int) -> None:
        deadline = time.monotonic() + seconds
        while not self.stop_requested:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(1, remaining))
