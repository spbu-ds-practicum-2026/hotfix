# VERDICT — модель данных (хранилище)

Схема PostgreSQL после миграций [0001](../storage/migrations/versions/0001_initial_schema.py) и [0002](../storage/migrations/versions/0002_migration_state_and_submitted_at.py).

## 1. Общие правила

- Идентификаторы везде `UUID`.
- Время: `TIMESTAMPTZ`, значения в UTC; в API и событиях ISO 8601 с `Z`.
- Таблицы и колонки: `snake_case`, таблицы во множественном числе. В JSON те же поля отдаются в `camelCase`.
- Суффиксы `_ms` и `_kb` обозначают миллисекунды и килобайты.
- Статусы, вердикты и состояние миграции хранятся как `VARCHAR` с ограничениями `CHECK`.
- Данные одного соревнования размещены вместе. Внешние ключи и транзакции локальны для шарда.

## 2. ER-диаграмма

```mermaid
erDiagram
    contests ||--o{ teams : "contest_id"
    contests ||--o{ problems : "contest_id"
    contests ||--o| standings : "contest_id"
    teams ||--o{ submissions : "(contest_id, team_id)"
    problems ||--o{ submissions : "(contest_id, problem_id)"
    teams ||--o{ idempotency_keys : "team_id"
    submissions ||--o| idempotency_keys : "submission_id"
    submissions ||--o{ outbox_events : "submission_id"

    contests { uuid contest_id PK
              varchar name
              timestamptz starts_at
              timestamptz ends_at
              boolean is_frozen
              varchar migration_state }
    teams { uuid team_id PK
            uuid contest_id FK
            varchar name }
    problems { uuid problem_id PK
               uuid contest_id FK
               varchar code
               varchar title
               int time_limit_ms
               int memory_limit_kb
               varchar test_config_reference }
    submissions { uuid submission_id PK
                  uuid contest_id
                  uuid team_id
                  uuid problem_id
                  uuid trace_id
                  text source_code
                  varchar language
                  varchar status
                  varchar verdict
                  bigint sequence
                  bigint fencing_token
                  int attempt_count
                  timestamptz lease_until
                  uuid worker_id
                  timestamptz next_attempt_at
                  text last_error
                  timestamptz submitted_at
                  timestamptz created_at
                  timestamptz updated_at }
    idempotency_keys { uuid team_id PK, FK
                       uuid idempotency_key PK
                       varchar payload_hash
                       uuid submission_id FK, UK
                       timestamptz created_at }
    outbox_events { uuid event_id PK
                    uuid submission_id FK
                    uuid trace_id
                    varchar event_type
                    varchar routing_key
                    int schema_version
                    jsonb payload
                    timestamptz created_at
                    timestamptz published_at
                    int attempt_count
                    text last_error }
    standings { uuid contest_id PK, FK
                boolean is_frozen
                jsonb rows
                bigint last_event_sequence
                timestamptz updated_at }
```

## 3. Где что хранится

| Сущность | Таблица | Владелец логики | Примечание |
|---|---|---|---|
| Соревнование | `contests` | №3 | `is_frozen` — флаг заморозки, `migration_state` — `ACTIVE` или `MIGRATING` |
| Команда | `teams` | №3 | принадлежит ровно одному соревнованию |
| Задача | `problems` | №3 | лимиты и `test_config_reference` читает worker №2 для Judge0 |
| Отправка и её состояние | `submissions` | №1 / №2 | `submitted_at` используется в ICPC, состояние включает статус, вердикт, `sequence`, аренду и `fencing_token` |
| Защита от дублей POST | `idempotency_keys` | №1 / №2 | ключ `(team_id, idempotency_key)` |
| События для RabbitMQ | `outbox_events` | №1 / №2 | см. `outbox.md` |
| Снимок турнирной таблицы | `standings` | №3 | строка на контест с `rows` в JSONB и флагом заморозки |

Отдельной таблицы `SubmissionAttempt/Lease` нет: lease и счётчик попыток помещаются в колонки `submissions` (`lease_until`, `worker_id`, `attempt_count`, `fencing_token`). История попыток сценариями курса не требуется.

## 4. Ограничения

| Таблица | Ограничение | Зачем |
|---|---|---|
| `contests` | `ends_at > starts_at` | корректный интервал |
| `contests` | `migration_state IN ('ACTIVE', 'MIGRATING')`, по умолчанию `ACTIVE` | блокировка записи при переносе |
| `teams` | `UNIQUE (contest_id, team_id)` | цель составного FK из `submissions` |
| `problems` | `UNIQUE (contest_id, code)` | код задачи уникален внутри соревнования |
| `problems` | `UNIQUE (contest_id, problem_id)`, `time_limit_ms > 0`, `memory_limit_kb > 0` | составной FK и разумные лимиты |
| `submissions` | `FOREIGN KEY (contest_id, team_id) → teams` | команда обязана быть из того же соревнования |
| `submissions` | `FOREIGN KEY (contest_id, problem_id) → problems` | задача обязана быть из того же соревнования |
| `submissions` | `octet_length(source_code) BETWEEN 1 AND 65536` | лимит из контракта, в байтах UTF-8 |
| `submissions` | `language IN ('CPP')` | только C++ |
| `submissions` | `status IN (QUEUED, PROCESSING, RETRYING, COMPLETED, SYSTEM_ERROR)` | |
| `submissions` | `verdict IS NULL OR verdict IN (...)` | пять вердиктов контракта |
| `submissions` | `(status = 'COMPLETED') = (verdict IS NOT NULL)` | вердикт есть тогда и только тогда, когда статус COMPLETED |
| `submissions` | `sequence >= 1`, `fencing_token >= 0`, `attempt_count >= 0` | |
| `idempotency_keys` | `PRIMARY KEY (team_id, idempotency_key)` | область ключа из контракта; гонки решает БД |
| `idempotency_keys` | `UNIQUE (submission_id)` | один ключ на отправку |
| `idempotency_keys` | `payload_hash ~ '^[0-9a-f]{64}$'` | SHA-256 в hex |
| `idempotency_keys` | FK на `submissions` — `DEFERRABLE INITIALLY DEFERRED` | см. `outbox.md`, порядок вставок |

Триггер `trg_submissions_set_updated_at` обновляет `updated_at` при любом `UPDATE submissions`.
Миграция 0002 присваивает существующим посылкам `submitted_at = created_at` и заполняет отсутствующие строки `standings`. Seed создаёт строку вместе с контестом. Доменный репозиторий блокирует её через `SELECT … FOR UPDATE` и проверяет `migration_state` в той же транзакции. При `MIGRATING` пересчёт и заморозка получают `ContestMigratingError`.

## 5. Индексы

| Индекс | Для чего |
|---|---|
| `ix_submissions_contest_id_status` | поиск отправок соревнования по статусу (очередь, зависшие) |
| `ix_submissions_contest_id_team_id_problem_id_created_at` | поиск попыток команды по задаче, в ключе индекса используется `created_at` |
| `ix_submissions_processing_lease_until` | Watchdog ищет истёкшие аренды посылок в `PROCESSING` |
| `ix_submissions_retrying_next_attempt_at` | Watchdog ищет наступившие повторы в `RETRYING` |
| `ix_outbox_events_unpublished_created_at` (частичный, `WHERE published_at IS NULL`) | publisher читает только неопубликованные события, индекс остаётся маленьким |
| `ix_outbox_events_submission_id` | события конкретной отправки |
| уникальные ограничения и PK | создают индексы автоматически |

## 6. Поля на границах сервисов

- API принимает язык `cpp`, в БД хранится `CPP`.
- `submittedAt` в `submission.verdict.v1` берётся из `submissions.submitted_at`. Домен упорядочивает попытки по `submitted_at` и `submission_id`.
- `attemptId` для логов worker вычисляется из `submission_id` и `fencing_token` при захвате. Поля событий описаны в [Transactional Outbox](outbox.md).
- `sequence` относится к отдельной посылке. Домен пересчитывает таблицу по сохранённым вердиктам, поэтому дубли и перестановка событий дают тот же результат.
