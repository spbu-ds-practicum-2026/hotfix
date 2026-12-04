import asyncio
import functools
import logging
import signal
from uuid import uuid4

import aio_pika
from config import ConfigError, load_settings
from domain.repository import (
    ContestMigratingError,
    ContestNotFoundError,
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
from standings.recalculation import recalculate_contest
from storage.repositories import StorageUnavailableError
from storage.shard_router.router import ShardRouter
from worker.handler import SubmissionHandler
from worker.shared_store import ShardedWorkerStore
from worker.watchdog import Watchdog


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    try:
        settings = load_settings()
    except ConfigError as error:
        raise SystemExit(str(error)) from error

    shard_router = ShardRouter.from_environment()
    connection = await aio_pika.connect_robust(
        host=settings.rabbitmq_host,
        port=settings.rabbitmq_port,
        login=settings.rabbitmq_user,
        password=settings.rabbitmq_password,
    )
    channel = await connection.channel()
    await channel.set_qos(prefetch_count=settings.prefetch_count)
    topology = await declare_topology(channel)

    unavailable_errors = (StorageUnavailableError,)
    store = ShardedWorkerStore(shard_router)
    dead_letters = AioPikaDeadLetterSink(channel)
    handler = SubmissionHandler(
        store,
        FakeJudge0(),
        dead_letters,
        settings,
        uuid4(),
        unavailable_errors,
    )
    outbox = OutboxPublisher(
        shard_router.all_repositories(),
        AioPikaPublisher(topology.exchange),
        settings,
        unavailable_errors,
    )
    watchdog = Watchdog(store, settings, unavailable_errors)
    consumer = QueueConsumer(
        topology.queued_queue, handler, settings, dead_letters, name="submission.queued"
    )

    # Standings: события вердиктов -> пересчёт таблицы под блокировкой контеста (синхронный psycopg).
    sync_engines = {
        shard_id: create_engine(
            shard.url.set(drivername="postgresql+psycopg"), pool_pre_ping=True
        )
        for shard_id, shard in shard_router.settings.shards.items()
    }
    domain_repository = ShardedDomainRepository(
        {shard_id: SqlDomainRepository(engine) for shard_id, engine in sync_engines.items()},
        shard_selector=shard_router.shard_for_contest,
    )
    verdict_handler = VerdictEventHandler(
        functools.partial(recalculate_contest, domain_repository),
        dead_letters,
        retryable_errors=(
            StorageUnavailableError,
            ContestMigratingError,
            ContestNotFoundError,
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

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signal_number, stop_event.set)

    tasks = [
        asyncio.create_task(outbox.run_forever(stop_event)),
        asyncio.create_task(watchdog.run_forever(stop_event)),
        asyncio.create_task(consumer.run(stop_event)),
        asyncio.create_task(verdict_consumer.run(stop_event)),
    ]
    await stop_event.wait()
    await asyncio.gather(*tasks, return_exceptions=True)
    await connection.close()
    await shard_router.dispose()
    for engine in sync_engines.values():
        engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
