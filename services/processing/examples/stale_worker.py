"""Сценарий: «опоздавший» worker не перезаписывает результат новой попытки (fencing token).

Реальный worker должен быть остановлен, иначе он заберёт посылку сам::

    docker compose stop processing
    docker compose run --rm --no-deps processing python /app/services/processing/examples/stale_worker.py
    docker compose start processing     # событие из outbox дойдёт позже и будет подтверждено без обработки

Ход: worker A захватывает посылку (fencingToken=1) с короткой арендой и «зависает»; аренда истекает;
Watchdog возвращает посылку в очередь; worker B захватывает её (fencingToken=2) и пишет вердикт;
worker A «оживает» и пытается записать результат с токеном 1 - запись отклоняется (stale_token).
"""

from __future__ import annotations

import asyncio
import sys
import time
from uuid import uuid4

import _stand
from config import load_settings
from contracts.statuses import Verdict
from sqlalchemy import text
from storage.shard_router.router import ShardRouter
from worker.ports import WriteResultOutcome
from worker.shared_store import ShardedWorkerStore

LEASE_SECONDS = 2


async def main() -> int:
    settings = load_settings()
    router = ShardRouter.from_environment()
    store = ShardedWorkerStore(router)

    submission_id = _stand.create_submission("@judge: accepted")
    print(f"создана посылка {submission_id}")

    claim_a = await store.claim_submission(submission_id, uuid4(), LEASE_SECONDS)
    if claim_a is None:
        raise SystemExit(
            "worker A не получил аренду. Остановите фоновый processing перед запуском."
        )
    print(
        f"worker A захватил посылку: fencingToken={claim_a.fencing_token}, аренда {LEASE_SECONDS} с"
    )
    print("worker A «завис»: аренда не продлевается...")
    await asyncio.sleep(LEASE_SECONDS + 1)

    recovered = await store.recover_expired(
        settings.outbox_batch_size, settings.max_retry_attempts
    )
    print(f"Watchdog: восстановлено посылок = {len(recovered)}")
    claim_b = None
    deadline = time.monotonic() + 60
    while claim_b is None and time.monotonic() < deadline:
        await store.enqueue_due_retries(settings.outbox_batch_size)
        claim_b = await store.claim_submission(submission_id, uuid4(), 30)
        if claim_b is None:
            await asyncio.sleep(1)
    if claim_b is None:
        print("ОШИБКА: worker B не смог захватить посылку за 60 с")
        return 1
    print(f"worker B захватил посылку: fencingToken={claim_b.fencing_token}")

    outcome_b = await (claim_b.store or store).write_result(
        submission_id, claim_b.fencing_token, Verdict.ACCEPTED
    )
    print(f"worker B записал ACCEPTED: {outcome_b.value}")
    outcome_a = await (claim_a.store or store).write_result(
        submission_id, claim_a.fencing_token, Verdict.WRONG_ANSWER
    )
    print(
        f"worker A (токен {claim_a.fencing_token}) пытается записать WRONG_ANSWER: {outcome_a.value}"
    )

    repository = await router.find_repository_for_submission(submission_id)
    record = await repository.get_submission_by_id(submission_id)
    print(
        f"итог в БД: status={record.status.value} verdict={record.verdict} fencingToken={record.fencing_token}"
    )
    shard_id = await router.find_shard_for_contest(record.contest_id)
    async with router.engine(shard_id).connect() as connection:
        verdict_events = await connection.scalar(
            text(
                "SELECT count(*) FROM outbox_events WHERE submission_id = :sid "
                "AND routing_key = 'submission.verdict.v1'"
            ),
            {"sid": submission_id},
        )
    print(f"событий submission.verdict.v1: {verdict_events}")
    await router.dispose()

    ok = (
        outcome_b is WriteResultOutcome.SUCCESS
        and outcome_a is WriteResultOutcome.STALE_TOKEN
        and record.verdict is not None
        and record.verdict.value == "ACCEPTED"
        and claim_b.fencing_token > claim_a.fencing_token
        and verdict_events == 1
    )
    print(
        "РЕЗУЛЬТАТ:",
        "OK - устаревший токен отброшен, результат один" if ok else "ОШИБКА",
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
