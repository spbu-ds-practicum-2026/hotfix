# **HTTP API Контракты (Domain)**

**Статус:** Черновик для согласования (Неделя 1\)  
**Владелец:** Участник №3 (Backend/Domain)

# **1\. Турнирная таблица (Standings)**

`GET /api/v1/contests/{contestId}/standings`**Описание:** Возвращает актуальную турнирную таблицу соревнования. При включенном режиме freeze возвращает замороженный снимок.

**Ответ (Успех 200):**{

  "contestId": "UUID",

  "frozen": false,

  "rows": \[

    {

      "rank": 1,

      "teamId": "UUID",

      "teamName": "Team Alpha",

      "solved": 2,

      "penalty": 70,

      "problems": \[

        {

          "problemId": "UUID",

          "attempts": 1,

          "accepted": true,

          "acceptedAt": "2026-10-15T10:20:00Z",

          "penalty": 20

        }

      \]

    }

  \]

}

# **2\. Управление заморозкой (Freeze)**

`POST /api/v1/contests/{contestId}/freeze`  
**Описание:** Включает режим freeze (заморозка турнирной таблицы) под блокировкой контеста и возвращает снимок `Standings` (`200 OK`). Повторный вызов идемпотентен и не изменяет снимок.

`POST /api/v1/contests/{contestId}/unfreeze`  
**Описание:** Выключает режим freeze, в одной транзакции пересчитывает таблицу до актуального состояния по накопленным посылкам и возвращает обновлённый `Standings` (`200 OK`).

# **3\. Сущности соревнования (Чтение)**

`GET /api/v1/contests`  
**Описание:** Возвращает список всех доступных соревнований со всех активных шардов (включая вычисляемое поле `state`: `upcoming` / `open` / `finished`).

`GET /api/v1/contests/{contestId}`  
**Описание:** Возвращает параметры соревнования (`contestId`, `name`, `startsAt`, `endsAt`, `isFrozen`, `state`). Для несуществующего соревнования возвращает `404 CONTEST_NOT_FOUND`, при недоступности шарда или миграции — `503 TEMPORARILY_UNAVAILABLE`.

`GET /api/v1/contests/{contestId}/teams`  
**Описание:** Возвращает список команд данного соревнования.

`GET /api/v1/contests/{contestId}/problems`  
**Описание:** Возвращает список задач для данного соревнования.