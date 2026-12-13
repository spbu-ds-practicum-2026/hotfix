# Verdict

Учебный стенд для контестов ICPC с асинхронной проверкой посылок через FakeJudge0, RabbitMQ и два шарда PostgreSQL.

## Запуск

Из корня репозитория запустите `docker compose up -d --build --wait`. Для запуска с настройками по умолчанию достаточно Docker Compose. Чтобы изменить настройки, скопируйте `.env.example` в `.env` перед запуском. Миграционный контейнер применит схему и загрузит контесты, команды и задачи.

| Компонент | Адрес |
|---|---|
| UI | [localhost:8080](http://localhost:8080) |
| API и Swagger | [localhost:8000/docs](http://localhost:8000/docs) |
| RabbitMQ Management | [localhost:15672](http://localhost:15672) |

Доступ к RabbitMQ по умолчанию предоставляется с пользователем `verdict` и паролем `change_me`. Чтобы проверить отправку, откройте любой `VERDICT Open Contest`, выберите команду и задачу и отправьте C++ с комментарием `// @judge: accepted`.

## Проверка

Все шесть сценариев из тестплана можно пройти по [инструкции для демонстрации](demonstration/demo.md).

Для тестов установите зависимости с помощью Python 3.12.

```bash
python -m pip install -r services/api/requirements.txt -r services/processing/requirements.txt -r services/frontend/requirements.txt
python -m pytest -q
```

Проект и его контракты описаны в [техническом решении](docs/tr.md) и [плане тестирования](docs/testplan.md).
