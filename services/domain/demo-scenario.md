# Демо-сценарий standings и freeze/unfreeze

Описание демо-данных из `seed.py` и шагов проверки заморозки на локальном стенде (`API: http://localhost:8000`, `Frontend: http://localhost:8080`).

---

## 1. Подготовленный контест с эталонным рейтингом ICPC

При запуске стенда миграционный контейнер загружает демо-контест **«VERDICT Demo Contest»** (`state: "finished"`, окно `2026-10-16T09:00:00Z` – `2026-10-16T14:00:00Z`).

| Сущность | Название / код | UUID (`storage.seed.seed_ids`) |
|---|---|---|
| Контест | `VERDICT Demo Contest` | `ab5d057f-b8b1-564b-83a7-837e8b1b607f` |
| Команда 1 | `Alpha` | `e67f9e77-0da4-55b3-8ae0-96e6c09b0fd5` |
| Команда 2 | `Beta` | `cf213a2d-6b2d-5905-8a27-c3c5edcd6cf5` |
| Задача A | `A` — Sum of Two Numbers | `22e549cd-46f2-5bc0-8388-4a6b7a61bd93` |
| Задача B | `B` — Shortest Path | `be2335f5-8b38-51d2-821f-78d0817f68b0` |

### Посылки в seed и расчёт эталонного рейтинга

| Посылка | Команда | Задача | Минута от старта | Статус / Вердикт | Вклад в рейтинг |
|---|---|---|---|---|---|
| `s1` | Alpha | A | 12 (`09:12`) | `COMPLETED` / `ACCEPTED` | решена (1 попытка), штраф **12** |
| `s2` | Beta | A | 20 (`09:20`) | `COMPLETED` / `WRONG_ANSWER` | +1 неверная попытка до `ACCEPTED` (+20 мин) |
| `s3` | Beta | A | 45 (`09:45`) | `COMPLETED` / `ACCEPTED` | решена (2 попытки), штраф `45 + 20 =` **65** |
| `s4` | Alpha | B | 65 (`10:05`) | `COMPLETED` / `TIME_LIMIT_EXCEEDED` | задача не решена → 0 штрафа |
| `s5` | Alpha | B | 80 (`10:20`) | `SYSTEM_ERROR` / `null` | сбой инфраструктуры → не учитывается |
| `s6` | Alpha | B | 90 (`10:30`) | `PROCESSING` → `COMPLETED / WRONG_ANSWER` | после возврата по истёкшей аренде задача остаётся нерешённой |
| `s7` | Beta | B | 100 (`10:40`) | `QUEUED` → `COMPLETED / WRONG_ANSWER` | после обработки задача остаётся нерешённой |

### Ожидаемый ответ `GET /api/v1/contests/ab5d057f-b8b1-564b-83a7-837e8b1b607f/standings`

```bash
curl -s http://localhost:8000/api/v1/contests/ab5d057f-b8b1-564b-83a7-837e8b1b607f/standings
```

- **Место 1 — `Alpha`:** `solved = 1`, `penalty = 12`
- **Место 2 — `Beta`:** `solved = 1`, `penalty = 65` (ниже `Alpha` по tie-break при равном числе решённых задач)
- `frozen = false`

---

## 2. Пошаговая демонстрация `freeze` и `unfreeze`

Для живой отправки решений используется **«VERDICT Open Contest 1»** (`state: "open"`). Его окно задаётся при первой загрузке демо-данных.

| Сущность | Название / код | UUID |
|---|---|---|
| Контест | `VERDICT Open Contest 1` | `bfa7523f-3c57-5475-810e-a71997dcfb33` |
| Команда 1 | `Alpha` | `8b66f108-25f7-5d64-b4a4-13170de44d87` |
| Команда 2 | `Beta` | `b57216b9-d3a2-512a-8e23-f0548d33f2b8` |
| Задача A | `A` — Sum of Two Numbers | `11408214-bfef-533e-8ecd-16f40be1f365` |
| Задача B | `B` — Shortest Path | `ed41d2a3-d4cb-5b5b-87ec-b0d503c95d7d` |

### Шаг 1. Отправка решения до заморозки

Команда `Alpha` отправляет успешное решение по задаче `A`:

```bash
curl -s -X POST http://localhost:8000/api/v1/submissions \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: 10000000-0000-4000-8000-000000000001" \
  -d '{
    "contestId": "bfa7523f-3c57-5475-810e-a71997dcfb33",
    "teamId": "8b66f108-25f7-5d64-b4a4-13170de44d87",
    "problemId": "11408214-bfef-533e-8ecd-16f40be1f365",
    "language": "cpp",
    "sourceCode": "// @judge: accepted\nint main() { return 0; }"
  }'
```

Ожидаемый результат после обработки посылки:
- `GET /api/v1/contests/bfa7523f-3c57-5475-810e-a71997dcfb33/standings` возвращает `frozen: false`, у команды `Alpha` — `solved: 1`, у `Beta` — `solved: 0`.

### Шаг 2. Включение заморозки (`freeze`)

Организатор включает режим заморозки турнирной таблицы:

```bash
curl -s -X POST http://localhost:8000/api/v1/contests/bfa7523f-3c57-5475-810e-a71997dcfb33/freeze
```

Ожидаемый результат:
- Ответ `200 OK` со снимком таблицы и `"frozen": true`.
- В `GET /api/v1/contests/bfa7523f-3c57-5475-810e-a71997dcfb33` поле `"isFrozen": true` (в UI отображается баннер замороженной таблицы).
- Повторный вызов `POST .../freeze` идемпотентен: возвращает `200 OK` и не изменяет сохранённый снимок.

### Шаг 3. Отправка и проверка решения во время заморозки

Команда `Beta` отправляет успешное решение по задаче `B`, пока таблица заморожена:

```bash
curl -s -X POST http://localhost:8000/api/v1/submissions \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: 10000000-0000-4000-8000-000000000002" \
  -d '{
    "contestId": "bfa7523f-3c57-5475-810e-a71997dcfb33",
    "teamId": "b57216b9-d3a2-512a-8e23-f0548d33f2b8",
    "problemId": "ed41d2a3-d4cb-5b5b-87ec-b0d503c95d7d",
    "language": "cpp",
    "sourceCode": "// @judge: accepted\nint main() { return 0; }"
  }'
```

Ожидаемый результат:
1. Проверка посылки продолжается в штатном режиме: запрос `GET /api/v1/submissions/{submissionId}` показывает `"status": "COMPLETED"`, `"verdict": "ACCEPTED"` (участник видит собственный вердикт).
2. Публичная таблица `GET /api/v1/contests/bfa7523f-3c57-5475-810e-a71997dcfb33/standings` **не меняется**: `"frozen": true`, у команды `Beta` по-прежнему `"solved": 0`.

### Шаг 4. Снятие заморозки (`unfreeze`)

Организатор размораживает турнирную таблицу:

```bash
curl -s -X POST http://localhost:8000/api/v1/contests/bfa7523f-3c57-5475-810e-a71997dcfb33/unfreeze
```

Ожидаемый результат:
- В одной транзакции под блокировкой контеста снимается флаг `is_frozen` и пересчитываются строки по всем завершённым посылкам.
- Ответ `200 OK` (и последующий `GET .../standings`) содержит `"frozen": false`, а у обеих команд `Alpha` и `Beta` теперь отражены решённые задачи (`"solved": 1`).
