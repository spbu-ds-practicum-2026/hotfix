import asyncio
import logging
from uuid import UUID, uuid4

import aio_pika
from config import ProcessingSettings
from worker.ports import (
    AckDecision,
    DeadLetter,
    DeadLetterSink,
    Delivery,
    MessageHandler,
)

logger = logging.getLogger("consumer")


def _message_uuid(message: aio_pika.abc.AbstractIncomingMessage) -> UUID:
    try:
        return UUID(str(message.message_id))
    except ValueError:
        return uuid4()


class QueueConsumer:
    """Читает очередь и подтверждает сообщения по решению обработчика."""

    def __init__(
        self,
        queue: aio_pika.abc.AbstractQueue,
        handler: MessageHandler,
        settings: ProcessingSettings,
        dead_letters: DeadLetterSink | None = None,
        name: str = "consumer",
    ) -> None:
        self._queue = queue
        self._handler = handler
        self._settings = settings
        self._dead_letters = dead_letters
        self._name = name
        self._deliveries: dict[UUID, int] = {}

    async def run(self, stop_event: asyncio.Event) -> None:
        consumer_tag = await self._queue.consume(self._on_message)
        await stop_event.wait()
        await self._queue.cancel(consumer_tag)

    async def _on_message(self, message: aio_pika.abc.AbstractIncomingMessage) -> None:
        delivery = Delivery(
            message_id=_message_uuid(message),
            body=message.body.decode("utf-8", errors="replace"),
            is_redelivered=bool(message.redelivered),
        )
        attempt = self._deliveries.get(delivery.message_id, 0) + 1
        try:
            decision = await self._handler.handle(delivery)
        except Exception:
            logger.exception(
                "handler failed consumer=%s eventId=%s attempt=%s",
                self._name,
                delivery.message_id,
                attempt,
            )
            decision = AckDecision.REQUEUE_WITH_DELAY

        if (
            decision is AckDecision.REQUEUE_WITH_DELAY
            and await self._delivery_limit_reached(delivery, attempt)
        ):
            decision = AckDecision.ACK
        elif decision is AckDecision.REQUEUE_WITH_DELAY:
            self._deliveries[delivery.message_id] = attempt
        else:
            self._deliveries.pop(delivery.message_id, None)

        logger.info(
            "message handled consumer=%s eventId=%s redelivered=%s attempt=%s decision=%s",
            self._name,
            delivery.message_id,
            delivery.is_redelivered,
            attempt,
            decision.value,
        )
        if decision is AckDecision.ACK:
            await message.ack()
        elif decision is AckDecision.REQUEUE_WITH_DELAY:
            await asyncio.sleep(self._settings.retry_base_delay_seconds)
            await message.nack(requeue=True)
        else:
            await message.reject(requeue=False)

    async def _delivery_limit_reached(self, delivery: Delivery, attempt: int) -> bool:
        """True, если сообщение отправлено в DLQ из-за превышения числа доставок."""
        if self._dead_letters is None or attempt < self._settings.max_delivery_attempts:
            return False
        self._deliveries.pop(delivery.message_id, None)
        logger.error(
            "delivery limit exceeded consumer=%s eventId=%s attempts=%s -> submission.dlq",
            self._name,
            delivery.message_id,
            attempt,
        )
        await self._dead_letters.send(
            DeadLetter(
                message_id=delivery.message_id,
                body=delivery.body,
                reason=f"max delivery attempts exceeded ({attempt})",
                submission_id=None,
                attempts=attempt,
            )
        )
        return True
