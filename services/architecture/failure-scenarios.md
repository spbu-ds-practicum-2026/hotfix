# Отказы и перебалансировка PostgreSQL

## D4. Остановка шарда 1

На отдельном стенде с Compose из корня проекта:

```bash
cp -n .env.example .env
docker compose up -d --build api
docker compose --profile rebalance up -d --wait postgres_shard_2
python -m pip install -r services/api/requirements.txt pytest pytest-asyncio
POSTGRES_TEST_SHARDS=1 POSTGRES_TEST_COMPOSE=1 +  python -m pytest -m integration -s tests/integration_tests/test_storage_postgres.py +  -k outage_and_recovery
docker compose logs --tail=50 postgres_shard_1 api
```

Тест создаёт временную БД на каждом из трёх серверов и поднимает API через `TestClient`. Во время проверки он выполняет `docker compose stop postgres_shard_1`, затем `docker compose start postgres_shard_1`. При запуске в CI используются контейнеры PostgreSQL из workflow и команды `docker stop` / `docker start`. Если опубликованные порты отличаются от 5433–5435, передайте тесту соответствующие `POSTGRES_SHARD_<N>_PORT`.

| Проверка | Ожидание | Получено на PostgreSQL 16.13 |
|---|---|---|
| POST в контест шарда 1 после остановки | `503 TEMPORARILY_UNAVAILABLE` | `503 TEMPORARILY_UNAVAILABLE` |
| POST и GET посылки контеста шарда 0 | `202` и `200` | `202` и `200` |
| GET списка контестов при отказе шарда 1 | `200`, только контесты доступного шарда | `200`, один контест шарда 0 |
| Повтор POST после запуска шарда 1 с тем же ключом | `202`, следующий повтор даёт тот же ID, ключ сохранён один раз | `202`, один ID и один ключ |
| GET списка после восстановления | `200`, доступны оба контеста | `200`, два контеста |

Фрагмент локального прогона с остановкой и запуском отдельного процесса PostgreSQL через `pg_ctl`:

```text
server stopped
shard 1 stopped: POST=503 TEMPORARILY_UNAVAILABLE, shard 0 POST=202, GET list=200 partial
server started
shard 1 started: POST same key=202, replay returns same ID, GET list=200 full
```

При отказе всех шардов список возвращает `503`. Прототип хранит по одной активной копии и восстанавливает доступ к данным остановленного шарда после его запуска. Репликация и автоматический failover не предусмотрены.

## D5. Добавление и удаление шарда 2

После запуска базового стенда:

```bash
docker compose --profile rebalance up -d --wait postgres_shard_2
export PYTHONPATH=services/storage/src
export POSTGRES_SHARD_2_HOST=127.0.0.1 POSTGRES_SHARD_2_PORT=5435
export POSTGRES_SHARD_2_DB=verdict POSTGRES_SHARD_2_USER=verdict POSTGRES_SHARD_2_PASSWORD=change_me
python -m storage.cli migrate --shard 2
export POSTGRES_SHARD_2_COMPOSE_HOST=postgres_shard_2
docker compose up -d --no-deps --force-recreate api processing

python -m storage.cli rebalance add-shard 2 --dry-run
python -m storage.cli rebalance add-shard 2
export ACTIVE_SHARDS=postgres_shard_0,postgres_shard_1,postgres_shard_2
docker compose up -d --no-deps --force-recreate api processing

python -m storage.cli rebalance remove-shard 2 --dry-run
python -m storage.cli rebalance remove-shard 2
export ACTIVE_SHARDS=postgres_shard_0,postgres_shard_1
unset POSTGRES_SHARD_2_COMPOSE_HOST
docker compose up -d --no-deps --force-recreate api processing
docker compose --profile rebalance stop postgres_shard_2
```

Для стенда с другими опубликованными портами и учётными данными подставьте значения своего `.env`. До завершения переноса держите источник и приёмник включёнными и запускайте повтор с исходным `ACTIVE_SHARDS`. После успешного переноса закрепите новый состав кольца в `.env` сервисов.

Для воспроизведения прерывания запустите:

```bash
POSTGRES_TEST_SHARDS=1 python -m pytest -m integration -s +  tests/sharding_tests/test_rebalancer_postgres.py
```

Тесты вызывают dry run, затем запускают Rebalancer отдельным процессом. Для add-shard процесс принудительно завершается внутри транзакции копирования после вставки посылок. Для remove-shard он завершается после коммита копии и перед её активацией. Затем повторяется команда с тем же составом кольца. Проверяются изменившиеся владельцы, counts и контрольные суммы строк, отсутствие оставшихся строк на источнике, повтор POST со старым ключом, `503` на записи и `200` на чтении во время `MIGRATING`. Отдельный тест запускает worker, переносит контест во время проверки и подтверждает ровно один вердикт после новой попытки Watchdog.

Лог PostgreSQL 16.13 из прогона тестов:

```text
add-shard: moved=2, unchanged=4, resume=copied_and_deleted, all counts and checksums match
remove-shard: moved=2, unchanged=4, resume=already_copied_deleted, all counts and checksums match
```

В режиме dry run данные остались на исходных шардах. После каждого переноса два контеста сменили шард, четыре остались на прежнем. Число строк и контрольные суммы совпали для посылок, ключей, outbox, standings, команд и задач. Повтор с исходным ключом вернул прежний `submissionId`, а повторный запуск после успешного переноса не запланировал новых перемещений.
