import asyncio
import os
import signal
from uuid import UUID

import aio_pika
from config import load_settings
from outbox.publisher import OutboxPublisher
from rabbitmq.publisher import AioPikaPublisher
from rabbitmq.topology import declare_topology
from storage.repositories import StorageUnavailableError
from storage.shard_router.router import ShardRouter


async def _run() -> None:
    settings = load_settings()
    router = ShardRouter.from_environment()
    target_event_id = os.getenv("VERDICT_TEST_EVENT_ID")
    target = UUID(target_event_id) if target_event_id else None
    kill_after_confirm = os.getenv("VERDICT_TEST_KILL_AFTER_CONFIRM") == "1"

    if kill_after_confirm:
        original_publish = AioPikaPublisher.publish_with_confirm

        async def publish_with_confirm(
            self: AioPikaPublisher,
            routing_key: str,
            message_id: UUID,
            body: str,
            timeout_seconds: float,
        ) -> bool:
            confirmed = await original_publish(
                self, routing_key, message_id, body, timeout_seconds
            )
            if confirmed and (target is None or message_id == target):
                print(
                    f"broker confirm received eventId={message_id}; killing publisher",
                    flush=True,
                )
                os.kill(os.getpid(), signal.SIGKILL)
            return confirmed

        AioPikaPublisher.publish_with_confirm = publish_with_confirm

    connection = await aio_pika.connect(
        host=settings.rabbitmq_host,
        port=settings.rabbitmq_port,
        login=settings.rabbitmq_user,
        password=settings.rabbitmq_password,
        timeout=settings.publisher_confirm_timeout_seconds,
    )
    try:
        async with connection:
            channel = await connection.channel(on_return_raises=True)
            topology = await declare_topology(channel)
            publisher = OutboxPublisher(
                router.all_repositories(),
                AioPikaPublisher(topology.exchange),
                settings,
                (StorageUnavailableError,),
            )
            await publisher.publish_pending()
    finally:
        await router.dispose()


if __name__ == "__main__":
    asyncio.run(_run())
