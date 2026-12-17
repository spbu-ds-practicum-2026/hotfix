import asyncio
import logging
import signal
from uuid import uuid4

import aio_pika
from config import ConfigError, ProcessingSettings, load_settings
from domain.repository import (
    ContestMigratingError,
    DomainContestNotFoundError,
    ShardedDomainRepository,
    SqlDomainRepository,
)
from judge0.fake_judge0 import FakeJudge0
from outbox.publisher import OutboxPublisher
from rabbitmq.consumer import QueueConsumer
from rabbitmq.dead_letter import AioPikaDeadLetterSink
from rabbitmq.publisher import AioPikaPublisher
from rabbitmq.topology import declare_topology
from sqlalchemy import create_engine
from sqlalchemy.exc import InterfaceError, OperationalError
from standings.handler import VerdictEventHandler
from storage.repositories import StorageUnavailableError
from storage.shard_router.router import ShardRouter
from worker.handler import SubmissionHandler
from worker.runtime import sleep_until_stopped
from worker.shared_store import ShardedWorkerStore
from worker.watchdog import Watchdog

logger = logging.getLogger("processing")
STORAGE_ERRORS = (StorageUnavailableError,)


async def run_broker_session(
    settings: ProcessingSettings,
    shard_router: ShardRouter,
    store: ShardedWorkerStore,
    domain_repository: ShardedDomainRepository,
    stop_event: asyncio.Event,
) -> None:
    connection = await aio_pika.connect(
        host=settings.rabbitmq_host,
        port=settings.rabbitmq_port,
        login=settings.rabbitmq_user,
        password=settings.rabbitmq_password,
        timeout=settings.publisher_confirm_timeout_seconds,
    )
    async with connection:
        channel = await connection.channel(on_return_raises=True)
        await channel.set_qos(prefetch_count=settings.prefetch_count)
        topology = await declare_topology(channel)
        dead_letters = AioPikaDeadLetterSink(channel)
        handler = SubmissionHandler(
            store, FakeJudge0(), dead_letters, settings, uuid4(), STORAGE_ERRORS
        )
        outbox = OutboxPublisher(
            shard_router.all_repositories(),
            AioPikaPublisher(topology.exchange),
            settings,
            STORAGE_ERRORS,
        )
        consumer = QueueConsumer(
            topology.queued_queue,
            handler,
            settings,
            dead_letters,
            name="submission.queued",
        )
        verdict_handler = VerdictEventHandler(
            domain_repository.recalculate_contest,
            dead_letters,
            retryable_errors=(
                StorageUnavailableError,
                ContestMigratingError,
                DomainContestNotFoundError,
                OperationalError,
                InterfaceError,
            ),
        )
        verdict_consumer = QueueConsumer(
            topology.verdict_queue,
            verdict_handler,
            settings,
            dead_letters,
            name="submission.verdict",
        )

        tasks = [
            asyncio.create_task(outbox.run_forever(stop_event)),
            asyncio.create_task(consumer.run(stop_event)),
            asyncio.create_task(verdict_consumer.run(stop_event)),
            asyncio.create_task(stop_event.wait()),
        ]
        logger.info("RabbitMQ connected, declared topology and started consumers")
        try:
            done, _ = await asyncio.wait(
                [*tasks, asyncio.ensure_future(channel.closed())],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    try:
        settings = load_settings()
    except ConfigError as error:
        raise SystemExit(str(error)) from error

    shard_router = ShardRouter.from_environment()
    store = ShardedWorkerStore(shard_router)
    watchdog = Watchdog(store, settings, STORAGE_ERRORS)

    # Standings: события вердиктов -> пересчёт таблицы под блокировкой контеста (синхронный psycopg).
    sync_engines = {
        shard_id: create_engine(
            shard.url.set(drivername="postgresql+psycopg"), pool_pre_ping=True
        )
        for shard_id, shard in shard_router.settings.shards.items()
    }
    domain_repository = ShardedDomainRepository(
        {
            shard_id: SqlDomainRepository(engine)
            for shard_id, engine in sync_engines.items()
        },
        shard_selector=shard_router.shard_for_contest,
    )
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_shutdown(*_args: object) -> None:
        loop.call_soon_threadsafe(stop_event.set)

    for signal_number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signal_number, request_shutdown)

    watchdog_task = asyncio.create_task(watchdog.run_forever(stop_event))
    try:
        while not stop_event.is_set():
            try:
                await run_broker_session(
                    settings,
                    shard_router,
                    store,
                    domain_repository,
                    stop_event,
                )
            except (
                aio_pika.exceptions.AMQPError,
                aio_pika.exceptions.ChannelInvalidStateError,
                OSError,
            ) as error:
                logger.warning("RabbitMQ unavailable: %s", error)
            await sleep_until_stopped(stop_event, settings.retry_base_delay_seconds)
    finally:
        stop_event.set()
        await watchdog_task
        await shard_router.dispose()
        for engine in sync_engines.values():
            engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
