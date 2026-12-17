"""Сценарий: повторная доставка ``submission.queued.v1`` не удваивает результат.

Запуск на стенде (worker при этом работает):

    docker compose exec processing python /app/services/processing/examples/redelivery.py

Что делает: создаёт посылку через API, ждёт COMPLETED, затем публикует в брокер ещё два события
``submission.queued.v1`` для той же посылки (дубликаты с новыми eventId). Ожидается, что
``fencing_token`` и вердикт не изменятся: повторное сообщение подтверждается без обработки
(захват возможен только из статуса QUEUED).
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime
from uuid import uuid4

import _stand
import aio_pika
from config import load_settings
from rabbitmq.names import EXCHANGE_NAME, QUEUED_ROUTING_KEY
from storage.shard_router.router import ShardRouter


async def main() -> int:
    settings = load_settings()
    router = ShardRouter.from_environment()
    submission_id = _stand.create_submission("@judge: accepted")
    print(f"создана посылка {submission_id}")
    _stand.wait_for_status(submission_id, {"COMPLETED", "SYSTEM_ERROR"})

    repository = await router.find_repository_for_submission(submission_id)
    before = await repository.get_submission_by_id(submission_id)
    print(
        f"до дубликатов: status={before.status.value} verdict={before.verdict} fencingToken={before.fencing_token}"
    )

    connection = await aio_pika.connect_robust(
        host=settings.rabbitmq_host,
        port=settings.rabbitmq_port,
        login=settings.rabbitmq_user,
        password=settings.rabbitmq_password,
    )
    channel = await connection.channel()
    exchange = await channel.get_exchange(EXCHANGE_NAME)
    for copy in (1, 2):
        event = {
            "eventId": str(uuid4()),
            "schemaVersion": 1,
            "traceId": str(before.trace_id),
            "occurredAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "submissionId": str(submission_id),
            "sequence": 1,
        }
        await exchange.publish(
            aio_pika.Message(
                body=json.dumps(event).encode(),
                message_id=event["eventId"],
                content_type="application/json",
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            ),
            routing_key=QUEUED_ROUTING_KEY,
        )
        print(f"опубликован дубликат №{copy}: eventId={event['eventId']}")
    await connection.close()

    await asyncio.sleep(5)
    after = await repository.get_submission_by_id(submission_id)
    print(
        f"после дубликатов: status={after.status.value} verdict={after.verdict} fencingToken={after.fencing_token}"
    )
    await router.dispose()

    same = (before.fencing_token, before.verdict, before.status) == (
        after.fencing_token,
        after.verdict,
        after.status,
    )
    print(
        "РЕЗУЛЬТАТ:",
        "OK - дубликаты не изменили посылку" if same else "ОШИБКА - посылка изменилась",
    )
    print(
        "Подробности: docker compose logs processing | grep",
        submission_id,
        "(ищите claim not acquired)",
    )
    return 0 if same else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
