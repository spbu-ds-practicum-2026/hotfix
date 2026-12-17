"""Ручной разбор очереди ``submission.dlq`` (ТР, «Известные ограничения прототипа»).

Запуск на стенде (из корня репозитория)::

    docker compose exec processing python -m dlq_tool list
    docker compose exec processing python -m dlq_tool republish --message-id <UUID>
    docker compose exec processing python -m dlq_tool republish --all

``list`` ничего не меняет: сообщения возвращаются в очередь. ``republish`` публикует тело события
обратно в exchange ``verdict.events`` (routing key определяется по телу) и только после
подтверждения брокера убирает сообщение из DLQ. Повторная публикация безопасна: потребители
идемпотентны (at-least-once).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

import aio_pika
from config import ConfigError, load_settings
from rabbitmq.names import (
    DEAD_LETTER_QUEUE,
    EXCHANGE_NAME,
    QUEUED_ROUTING_KEY,
    VERDICT_ROUTING_KEY,
)


def routing_key_for_body(body: str) -> str | None:
    """Определяет routing key по телу события; None, если тело не похоже на наше событие."""
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if (
        not isinstance(data, dict)
        or data.get("schemaVersion") != 1
        or "submissionId" not in data
    ):
        return None
    if data.get("status") == "COMPLETED" and "verdict" in data:
        return VERDICT_ROUTING_KEY
    return QUEUED_ROUTING_KEY


def describe(message: aio_pika.abc.AbstractIncomingMessage) -> str:
    headers = message.headers or {}
    return (
        f"messageId={message.message_id} submissionId={headers.get('x-submission-id') or '-'} "
        f"attempts={headers.get('x-attempts', '-')} reason={headers.get('x-reason', '-')}"
    )


async def _fetch_all(
    queue: aio_pika.abc.AbstractQueue, limit: int
) -> list[aio_pika.abc.AbstractIncomingMessage]:
    messages: list[aio_pika.abc.AbstractIncomingMessage] = []
    while len(messages) < limit:
        message = await queue.get(no_ack=False, fail=False)
        if message is None:
            break
        messages.append(message)
    return messages


async def run(args: argparse.Namespace) -> int:
    try:
        settings = load_settings()
    except ConfigError as error:
        print(str(error), file=sys.stderr)
        return 2
    connection = await aio_pika.connect_robust(
        host=settings.rabbitmq_host,
        port=settings.rabbitmq_port,
        login=settings.rabbitmq_user,
        password=settings.rabbitmq_password,
    )
    try:
        channel = await connection.channel()
        queue = await channel.declare_queue(DEAD_LETTER_QUEUE, durable=True)
        exchange = await channel.get_exchange(EXCHANGE_NAME)
        messages = await _fetch_all(queue, args.limit)
        print(
            f"в {DEAD_LETTER_QUEUE}: {len(messages)} сообщений (показано не более {args.limit})"
        )
        republished = 0
        for message in messages:
            body = message.body.decode("utf-8", errors="replace")
            print(describe(message))
            if args.command == "list":
                if args.verbose:
                    print(f"  body={body}")
                await message.nack(requeue=True)
                continue
            selected = args.all or str(message.message_id) == args.message_id
            routing_key = routing_key_for_body(body)
            if not selected:
                await message.nack(requeue=True)
            elif routing_key is None:
                print("  пропущено: тело не похоже на событие, разберите вручную")
                await message.nack(requeue=True)
            else:
                await exchange.publish(
                    aio_pika.Message(
                        body=message.body,
                        message_id=message.message_id,
                        content_type="application/json",
                        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                    ),
                    routing_key=routing_key,
                )
                await message.ack()
                republished += 1
                print(f"  опубликовано повторно: routingKey={routing_key}")
        if args.command == "republish":
            print(f"повторно опубликовано: {republished}")
        return 0
    finally:
        await connection.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dlq_tool", description=__doc__.splitlines()[0]
    )
    parser.add_argument(
        "--limit", type=int, default=100, help="сколько сообщений прочитать"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    list_parser = sub.add_parser("list", help="показать сообщения DLQ")
    list_parser.add_argument(
        "-v", "--verbose", action="store_true", help="показать тело"
    )
    republish = sub.add_parser("republish", help="опубликовать события обратно")
    group = republish.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--message-id", help="messageId (он же eventId) одного сообщения"
    )
    group.add_argument("--all", action="store_true", help="все сообщения")
    return parser


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run(build_parser().parse_args())))
