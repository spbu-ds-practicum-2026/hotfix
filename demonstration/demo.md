# Демонстрация Verdict

Команды выполняются из корня проекта в Bash, в том числе в Git Bash на Windows. Для всех шести сценариев используйте отдельный экземпляр стенда с чистыми томами. Открытые демо-контесты получают своё окно при первой загрузке данных.

```bash
cp .env.example .env
docker compose up -d --build --wait
curl -fsS http://localhost:8000/health
```

Для ручных шагов ниже удобно получать идентификаторы из API. По умолчанию `body` формирует JSON для команды Alpha и задачи A.

```bash
api=http://localhost:8000/api/v1
pick() {
  python -c 'import json, sys; field, value, key = sys.argv[1:]; print(next(row[key] for row in json.load(sys.stdin) if row[field] == value))' "$@"
}
contest() {
  curl -fsS "$api/contests" | pick name "$1" contestId
}
body() {
  local cid="$1" team problem
  team=$(curl -fsS "$api/contests/$cid/teams" | pick name "${3:-Alpha}" teamId)
  problem=$(curl -fsS "$api/contests/$cid/problems" | pick code "${2:-A}" problemId)
  python -c 'import json,sys; c,t,p=sys.argv[1:]; print(json.dumps(dict(contestId=c, teamId=t, problemId=p, language="cpp", sourceCode="// @judge: accepted\nint main() { return 0; }")))' "$cid" "$team" "$problem"
}
key() {
  python -c 'import uuid; print(uuid.uuid4())'
}
submit() {
  curl -isS "$api/submissions" -H "Idempotency-Key: $1" -H "Content-Type: application/json" --data-binary "$2"
}
shard_sql() {
  docker compose exec "postgres_shard_$1" psql -U verdict -d verdict -v ON_ERROR_STOP=1 "${@:2}"
}
shard_of() {
  for shard in 0 1; do
    if [[ $(shard_sql "$shard" -Atc "SELECT 1 FROM contests WHERE contest_id = '$1'") == 1 ]]; then
      echo "$shard"
      return
    fi
  done
  return 1
}
```

При других настройках PostgreSQL подставьте пользователя и базу соответствующего шарда в `shard_sql`.

## E2E 1. Отправка через UI

1. Откройте [UI](http://localhost:8080), выберите `VERDICT Open Contest 3`, команду Alpha и задачу A. Добавьте к коду комментарий `// @judge: accepted` и нажмите «Отправить решение».
2. Откройте посылку. После автоматического обновления видны `COMPLETED` и `ACCEPTED`. Скопируйте идентификатор из адреса страницы.
3. Выполните `docker compose logs api processing | grep "<submissionId>"`. Для этого идентификатора видны HTTP `202`, `published` с `submission.queued.v1`, затем `claimed` и `result written`.

## E2E 2. Повтор и окончание контеста

```bash
cid=$(contest 'VERDICT Open Contest 2')
request=$(body "$cid")
original_key=$(key)
submit "$original_key" "$request"
submit "$original_key" "$request"
changed=$(python -c 'import json,sys; body=json.loads(sys.argv[1]); body["sourceCode"] += "\n// changed"; print(json.dumps(body))' "$request")
submit "$original_key" "$changed"
shard_sql "$(shard_of "$cid")" -c "UPDATE contests SET ends_at = now() WHERE contest_id = '$cid'"
submit "$original_key" "$request"
submit "$(key)" "$request"
```

Сохраните `submissionId` из первого ответа. Все повторы исходного тела с исходным ключом вернут `202` и этот же идентификатор. Изменённое тело даёт `409 IDEMPOTENCY_KEY_REUSED`, свежий ключ после окончания даёт `409 CONTEST_NOT_OPEN`. Страница контеста показывает «завершён». В standings появляются итоговые результаты после завершения проверок и применения вердиктов.

## E2E 3. Сходимость, повтор события и freeze

1. Откройте таблицу `VERDICT Demo Contest`. Alpha занимает первое место с одной решённой задачей и штрафом 12, Beta занимает второе с одной решённой задачей и штрафом 65.
2. Для `VERDICT Open Contest 1` сначала откройте standings. У обеих команд должно быть 0 решённых задач. Запомните ответ. В отдельной сессии SQL на шарде этого контеста удерживайте блокировку до шага 4.

   ```sql
   BEGIN;
   SELECT contest_id FROM standings WHERE contest_id = '<contestId>' FOR UPDATE;
   ```

3. В основном терминале выполните `cid=$(contest 'VERDICT Open Contest 1'); submit "$(key)" "$(body "$cid" A)"`. Сохраните `submissionId`. Дождитесь `COMPLETED / ACCEPTED` по `GET /submissions/{submissionId}`. Публичные строки по `GET /contests/{contestId}/standings` по-прежнему совпадают с исходными.
4. Выполните `COMMIT` в отдельной SQL-сессии. Перечитывайте standings до появления решённой задачи A у Alpha. Извлеките тот же вердикт из outbox.

   ```sql
   SELECT event_id, payload FROM outbox_events
   WHERE submission_id = '<submissionId>' AND routing_key = 'submission.verdict.v1';
   ```

5. В RabbitMQ Management откройте **Exchanges → verdict.events → Publish message**. Укажите routing key `submission.verdict.v1`, вставьте `payload` целиком и передайте сохранённый UUID в свойстве `message_id`. Дождитесь второй записи `verdict applied` с тем же `eventId` в логах `processing`. Строки standings и их порядок совпадут с результатом после шага 4.
6. Включите freeze командой `curl -fsS -X POST "$api/contests/$cid/freeze"` и отправьте задачу B командой `submit "$(key)" "$(body "$cid" B)"`. Дождитесь её `ACCEPTED`. У публичной таблицы `frozen: true`, строки и порядок сохраняются.
7. Снимите freeze командой `curl -fsS -X POST "$api/contests/$cid/unfreeze"`. У Alpha теперь две решённые задачи, `frozen: false`.

## Интеграция 1. Откат и восстановление RabbitMQ

```bash
docker compose stop processing
bash services/scripts/check-atomicity.sh
docker compose start processing
```

Скрипт выводит `[PASS]` для отката посылки и ключа при ошибке вставки события. Затем остановите только RabbitMQ, отправьте посылку в `VERDICT Open Contest 4` и сохраните `submissionId`.

```bash
cid=$(contest 'VERDICT Open Contest 4')
docker compose stop rabbitmq
submit "$(key)" "$(body "$cid")"
```

Проверьте на шарде контеста первую запись outbox запросом ниже. Пока RabbitMQ остановлен, API отвечает `202`, у события `published_at IS NULL`.

```sql
SELECT event_id, published_at FROM outbox_events
WHERE submission_id = '<submissionId>' AND routing_key = 'submission.queued.v1';
```

Выполните `docker compose start rabbitmq`. Повторяйте запрос до появления `published_at` у исходного `event_id`. В логах `processing` для того же события будет `published`. Запрос посылки через API покажет `COMPLETED`.

## Интеграция 2. Истёкшая аренда и исчерпание попыток

```bash
cid=$(contest 'VERDICT Open Contest 5')
docker compose stop processing
MSYS_NO_PATHCONV=1 docker compose run --rm --no-deps -e DEMO_CONTEST_ID="$cid" processing python /app/services/processing/examples/stale_worker.py
docker compose start processing
python -m pytest -v -rs tests/failure_tests/test_judge0_failure.py
```

Скрипт выводит оба fencing token, отклонение результата старого worker, один итоговый `ACCEPTED` и одну запись `submission.verdict.v1` в SQL. Pytest проверяет `SYSTEM_ERROR` после исчерпания попыток и отсутствие вклада в standings.

## Интеграция 3. Добавление шарда и повтор переноса

1. В `.env` раскомментируйте `POSTGRES_SHARD_2_HOST`, `POSTGRES_SHARD_2_PORT`, `POSTGRES_SHARD_2_DB`, `POSTGRES_SHARD_2_USER`, `POSTGRES_SHARD_2_PASSWORD` и `POSTGRES_SHARD_2_COMPOSE_HOST`. Оставьте два активных шарда до конца переноса.

   ```bash
   docker compose --profile rebalance up -d --wait postgres_shard_2
   bash services/scripts/migrate-all.sh --shard 2
   docker compose up -d --no-deps --force-recreate api processing
   bash services/scripts/rebalance.sh add-shard 2 --dry-run
   ```

2. Сохраните план. При настройках по умолчанию первым переезжает `VERDICT Open Contest 1`, а для контроля подходит `VERDICT Open Contest 3`. Установите `cid=$(contest 'VERDICT Open Contest 1')`. Отправьте решение в переезжающий контест, например через `body "$cid" A Beta`, и сохраните тело, ключ и `submissionId`. Дождитесь `ACCEPTED` и появления решения в standings. Остановите `processing`.
3. В отдельном терминале откройте `docker compose exec postgres_shard_2 psql -U verdict -d verdict`. Выполните `BEGIN; LOCK TABLE contests IN SHARE MODE;`. Запустите в третьем терминале `bash services/scripts/rebalance.sh add-shard 2` и на исходном шарде дождитесь `migration_state = 'MIGRATING'` для первого контеста из плана.
4. Пока действует блокировка, запросите standings и сохранённую посылку по API. В переезжающий контест попробуйте отправить с новым ключом и получите `503 TEMPORARILY_UNAVAILABLE`. В контрольный контест отправьте с новым ключом и получите `202`.
5. Прервите команду переноса через Ctrl+C. В SQL-сессии целевого шарда выполните `ROLLBACK`. Снимите исходные SQL-снимки всех трёх шардов, затем повторите `bash services/scripts/rebalance.sh add-shard 2` и снимите итоговые. Запрос контрольных сумм можно извлечь прямо из тестплана.

   ```bash
   snapshot_dir=$(mktemp -d)
   tr -d '\r' < docs/testplan.md | awk '/^```sql$/ { sql=1; next } /^```$/ && sql { exit } sql' > "$snapshot_dir/checksums.sql"
   snapshot() (
     set -euo pipefail
     local phase="$1" shard
     for shard in 0 1 2; do
       docker compose exec -T "postgres_shard_$shard" psql -XqAt -U verdict -d verdict -c 'SELECT contest_id FROM contests ORDER BY contest_id' > "$snapshot_dir/$phase-shard-$shard.txt"
       docker compose exec -T "postgres_shard_$shard" psql -XqAt -v ON_ERROR_STOP=1 -F ',' -U verdict -d verdict < "$snapshot_dir/checksums.sql"
     done | sort > "$snapshot_dir/$phase.csv"
   )
   snapshot before
   bash services/scripts/rebalance.sh add-shard 2
   snapshot after
   diff -u "$snapshot_dir/before.csv" "$snapshot_dir/after.csv"
   ```

6. Сверьте списки `before-shard-*.txt` и `after-shard-*.txt` с dry-run. Каждый контест присутствует ровно на одном шарде, перемещения совпадают с планом, а `diff` контрольных сумм пуст. В `.env` задайте напечатанное значение `ACTIVE_SHARDS` и пересоздайте `api` и `processing` командой `docker compose up -d --no-deps --force-recreate api processing`. Через API прочитайте сохранённую посылку и standings. Повтор исходного запроса возвращает прежний `submissionId`.

## Автоматические проверки

Из корня проекта в Bash или Git Bash запустите `bash demonstration/run.sh --help`. Команды `deps` и `setup` готовят окружение. Команды `e2e-1`–`e2e-3` и `integration-1`–`integration-3` запускаются по отдельности. `integration-3` выполняет перенос во временных базах, а команды для показа переноса на самом стенде приведены выше.

На чистом запущенном стенде live-тесты проходят E2E 1–3, остановку брокера и падение publisher-процесса после broker confirm. Сначала установите зависимости по README. Если нужен и ручной прогон, используйте отдельный свежий экземпляр данных для каждого прогона.

```bash
VERDICT_DEMO=1 python -m pytest -vs tests/demo_tests/test_live_stand.py
```

Проверки PostgreSQL создают временную базу на каждом шарде и удаляют её после теста. Запущенный третий шард требуется для этих проверок.

```bash
POSTGRES_TEST_SHARDS=1 python -m pytest -vs tests/integration_tests/test_storage_postgres.py tests/sharding_tests/test_rebalancer_postgres.py
```

Чтобы включить проверку остановки PostgreSQL на изолированном Compose-стенде, добавьте `POSTGRES_TEST_COMPOSE=1` к последней команде.
