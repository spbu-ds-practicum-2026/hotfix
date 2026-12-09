"""Исключения слоя хранения. Вызывающий код (API, worker) ловит только их, а не ошибки SQLAlchemy."""


class StorageError(Exception):
    """Базовая ошибка слоя хранения."""


class StorageUnavailableError(StorageError):
    """База недоступна или оборвала соединение. API должен ответить 503 TEMPORARILY_UNAVAILABLE."""


class ContestMigratingError(StorageUnavailableError):
    """Контест переносится на другой шард (migration_state = MIGRATING).

    Наследует StorageUnavailableError: API отвечает 503 TEMPORARILY_UNAVAILABLE, worker возвращает
    сообщение в очередь с задержкой (NACK), Watchdog и пересчёт standings пропускают такой контест.
    """


class ContestUnavailableError(StorageUnavailableError):
    """Контеста нет на выбранном шарде (например, он только что перенесён). Повторить запрос позже."""


class IdempotencyKeyReusedError(StorageError):
    """Тот же (team_id, idempotency_key), но другое тело запроса. API: 409 IDEMPOTENCY_KEY_REUSED."""


class DuplicateRecordError(StorageError):
    """Нарушена уникальность (например, повторный submission_id или event_id). Транзакция откачена."""


class ReferenceNotFoundError(StorageError):
    """Ссылка на несуществующую команду или задачу (либо они из другого соревнования).

    reference принимает значения "team" или "problem": API мапит их на TEAM_NOT_FOUND / PROBLEM_NOT_FOUND.
    """

    def __init__(self, reference: str, message: str) -> None:
        super().__init__(message)
        self.reference = reference


class ContestNotFoundError(StorageError):
    """Контест не найден."""


class TeamNotFoundError(ReferenceNotFoundError):
    def __init__(self) -> None:
        super().__init__("team", "Команда не найдена в этом соревновании")


class ProblemNotFoundError(ReferenceNotFoundError):
    def __init__(self) -> None:
        super().__init__("problem", "Задача не найдена в этом соревновании")


class ContestNotOpenError(StorageError):
    """Время отправки вне окна контеста."""
