import asyncio
import os
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

if TYPE_CHECKING:
    from storage.config import StorageSettings


@dataclass
class PostgresCluster:
    settings: "StorageSettings"

    def connect(self, shard):
        import psycopg

        config = self.settings.shards[shard]
        return psycopg.connect(
            host=config.host,
            port=config.port,
            user=config.user,
            password=config.password,
            dbname=config.database,
            connect_timeout=3,
        )

    def execute(self, shard, query, params=()):
        with self.connect(shard) as connection:
            cursor = connection.execute(query, params)
            return cursor.fetchall() if cursor.description else []

    async def place(self, placements):
        from storage.seed.seed import _seed_contest
        from storage.shard_router.router import ShardRouter

        router = ShardRouter(self.settings)
        try:
            for contest, shard in placements:
                async with router.engine(shard).begin() as connection:
                    await _seed_contest(connection, contest)
        finally:
            await router.dispose()


@pytest.fixture(scope="session")
def api_app():
    # У API и worker есть собственные main.py. Загружаем тот, что запускает Dockerfile API.
    path = Path(__file__).resolve().parents[1] / "services/api/src/main.py"
    spec = spec_from_file_location("verdict_api_main", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.app


@pytest.fixture
def postgres_cluster(monkeypatch):
    if os.getenv("POSTGRES_TEST_SHARDS") != "1":
        pytest.skip(
            "Set POSTGRES_TEST_SHARDS=1 to run against three PostgreSQL servers"
        )

    import psycopg
    from alembic import command
    from psycopg import sql
    from storage.cli import _alembic_config
    from storage.config import load_settings

    monkeypatch.setenv("ACTIVE_SHARDS", "0,1")
    monkeypatch.setenv("SHARD_VIRTUAL_NODES", "128")
    database = f"verdict_test_{uuid4().hex}"
    servers = []
    try:
        for shard in range(3):
            prefix = f"POSTGRES_SHARD_{shard}"
            server = {
                "host": os.getenv(f"{prefix}_HOST") or "127.0.0.1",
                "port": os.getenv(f"{prefix}_PORT") or str(5433 + shard),
                "user": os.getenv(f"{prefix}_USER") or "verdict",
                "password": os.getenv(f"{prefix}_PASSWORD") or "change_me",
            }
            with psycopg.connect(
                **server, dbname="postgres", autocommit=True, connect_timeout=3
            ) as conn:
                conn.execute(
                    sql.SQL(
                        "CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'"
                    ).format(sql.Identifier(database))
                )
            servers.append(server)
            for key, value in server.items():
                monkeypatch.setenv(f"{prefix}_{key.upper()}", value)
            monkeypatch.setenv(f"{prefix}_DB", database)
        for shard in range(3):
            command.upgrade(_alembic_config(shard), "head")
        yield PostgresCluster(load_settings())
    finally:
        for server in servers:
            with psycopg.connect(
                **server, dbname="postgres", autocommit=True, connect_timeout=3
            ) as conn:
                conn.execute(
                    sql.SQL("DROP DATABASE {} WITH (FORCE)").format(
                        sql.Identifier(database)
                    )
                )


@pytest.fixture
def open_contests(postgres_cluster):
    from storage.seed.seed import OPEN_CONTESTS
    from storage.shard_router.ring import ShardRing

    settings = postgres_cluster.settings
    ring = ShardRing(settings.active_shards, settings.virtual_nodes)
    now = datetime.now(UTC)
    contests = {}
    for contest in OPEN_CONTESTS:
        owner = ring.owner(contest.contest_id)
        contests[owner] = replace(
            contest,
            starts_at=now - timedelta(hours=1),
            ends_at=now + timedelta(hours=1),
        )
    assert set(contests) == {0, 1}
    asyncio.run(
        postgres_cluster.place((contest, shard) for shard, contest in contests.items())
    )
    return contests
