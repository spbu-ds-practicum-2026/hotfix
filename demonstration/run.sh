#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
python_bin=${DEMO_PYTHON:-python}

live_test() {
  VERDICT_DEMO=1 "$python_bin" -m pytest -vs "tests/demo_tests/test_live_stand.py::$1"
}

with_processing_stopped() (
  docker compose stop processing
  trap 'status=$?; docker compose start processing || status=$?; exit "$status"' EXIT
  "$@"
)

case "${1:-help}" in
  setup)
    if [[ ! -e .env ]]; then
      cp .env.example .env
    fi
    docker compose up -d --build --wait
    ;;
  deps)
    "$python_bin" -m pip install \
      -r services/api/requirements.txt \
      -r services/processing/requirements.txt \
      -r services/frontend/requirements.txt
    ;;
  e2e-1)
    live_test test_e2e_1_submit_through_ui
    ;;
  e2e-2)
    live_test test_e2e_2_replay_and_contest_end
    ;;
  e2e-3)
    live_test test_e2e_3_standings_convergence_redelivery_and_freeze
    ;;
  integration-1)
    with_processing_stopped docker compose run --rm --no-deps api \
      python -m storage.scripts.check_atomicity
    "$python_bin" -m pytest -vs tests/processing_tests/test_outbox_publisher.py
    live_test test_integration_1_outbox_survives_broker_outage
    live_test test_integration_1_publisher_crash_after_confirm
    ;;
  integration-2)
    contest_id=$(docker compose exec -T api python -c \
      'from storage.seed.seed import OPEN_CONTESTS; print(OPEN_CONTESTS[4].contest_id)')
    MSYS_NO_PATHCONV=1 with_processing_stopped docker compose run --rm --no-deps \
      -e "DEMO_CONTEST_ID=$contest_id" processing \
      python /app/services/processing/examples/stale_worker.py
    "$python_bin" -m pytest -vs tests/failure_tests/test_judge0_failure.py
    ;;
  integration-3)
    docker compose --profile rebalance up -d --wait postgres_shard_2
    POSTGRES_TEST_SHARDS=1 "$python_bin" -m pytest -vs \
      'tests/sharding_tests/test_rebalancer_postgres.py::test_rebalance_checksums_and_killed_process[add-shard]'
    ;;
  help|-h|--help)
    cat <<'HELP'
Использование: bash demonstration/run.sh <команда>

  deps            Установить Python-зависимости для тестов
  setup           Запустить стенд с Docker Compose
  e2e-1           Отправить посылку через форму UI и получить вердикт
  e2e-2           Проверить повтор запроса и окончание контеста
  e2e-3           Проверить ICPC, сходимость таблицы, повтор события и freeze
  integration-1   Проверить атомарность и восстановление RabbitMQ
  integration-2   Показать истечение аренды Worker и исчерпание попыток FakeJudge0
  integration-3   Проверить прерванный перенос на третьем шарде во временной базе

Ручной показ: demonstration/demo.md
HELP
    ;;
  *)
    printf 'Неизвестная команда: %s\nИспользуйте: bash demonstration/run.sh --help\n' "$1" >&2
    exit 2
    ;;
esac
