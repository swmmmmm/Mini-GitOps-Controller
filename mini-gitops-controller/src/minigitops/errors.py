"""Ожидаемые ошибки Mini GitOps."""


class MiniGitOpsError(Exception):
    """Базовое исключение контроллера."""


class ConfigError(MiniGitOpsError):
    """Файл конфигурации не найден или содержит ошибку."""


class GitSourceError(MiniGitOpsError):
    """Не удалось получить данные из Git."""


class WorkdirError(GitSourceError):
    """Посторонние файлы или другой репозиторий в --workdir препятствуют запуску."""


class ProjectLockError(MiniGitOpsError):
    """Проект уже обслуживается другим запущенным экземпляром контроллера."""


class DockerClientError(MiniGitOpsError):
    """Docker недоступен или не смог выполнить операцию."""
