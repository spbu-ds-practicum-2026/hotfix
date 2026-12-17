import asyncio
import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from config import ProcessingSettings
from fastapi.testclient import TestClient
from judge0.fake_judge0 import FakeJudge0
from storage.rebalancer import Rebalancer
from storage.rebalancer.rebalancer import TABLES, RebalanceError
from storage.seed.seed import OPEN_CONTESTS
from storage.shard_router.ring import ShardRing
from storage.shard_router.router import ShardRouter
from worker.handler import SubmissionHandler
from worker.ports import AckDecision, Delivery
from worker.shared_store import ShardedWorkerStore

pytestmark = pytest.mark.integration
PAUSED_REBALANCER = """
import asyncio
import sys

from storage import cli
from storage.rebalancer import Rebalancer

async def pause():
    print("READY TO KILL", flush=True)
    await asyncio.Event().wait()

class PausedRebalancer(Rebalancer):
    async def _set_state(self, connection, contest_id, state):
        if sys.argv[1] == "remove-shard" and state == "ACTIVE":
            await pause()
        await super()._set_state(connection, contest_id, state)

cli.Rebalancer = PausedRebalancer
raise SystemExit(cli.main(["rebalance", sys.argv[1], "2"]))
"""


def _placement(cluster):
    return {
        shard: set(cluster.execute(shard, "SELECT contest_id FROM contests"))
        for shard in cluster.settings.shards
    }


def _snapshot(cluster, shard, contest_id):
    with cluster.connect(shard) as connection:
        connection.execute("SET LOCAL TIME ZONE 'UTC'")
        return {
            table.name: connection.execute(
                f"""
                SELECT count(*), md5(coalesce(string_agg(digest, '' ORDER BY digest), ''))
                FROM (
                    SELECT md5((to_jsonb(source_row) - 'migration_state')::text) AS digest
                    FROM {table.name} AS source_row WHERE {table.where.replace(":contest_id", "%s")}
                ) AS digests
                """,
                (contest_id,),
            ).fetchone()
            for table in TABLES
        }


def _body(contest):
    return {
        "contestId": str(contest.contest_id),
        "teamId": str(contest.teams[0][0]),
        "problemId": str(contest.problems[0][0]),
        "language": "cpp",
        "sourceCode": "int main() {}",
    }


async def _move(settings, action, *, dry_run=False):
    rebalancer = Rebalancer(settings)
    try:
        command = (
            rebalancer.add_shard if action == "add-shard" else rebalancer.remove_shard
        )
        return await command(2, dry_run=dry_run)
    finally:
        await rebalancer.router.dispose()


def _rebalance_process(action, log):
    env = dict(os.environ)
    python_paths = [
        str(Path("services/storage/src").resolve()),
        env.get("PYTHONPATH", ""),
    ]
    env["PYTHONPATH"] = os.pathsep.join(filter(None, python_paths))
    env["PYTHONUTF8"] = "1"
    command = (
        ["-m", "storage.cli", "rebalance", action, "2"]
        if action == "add-shard"
        else ["-c", PAUSED_REBALANCER, action]
    )
    with log.open("wb") as stream:
        return subprocess.Popen(
            [sys.executable, *command],
            stdout=stream,
            stderr=subprocess.STDOUT,
            env=env,
        )


@pytest.mark.parametrize("action", ["add-shard", "remove-shard"])
def test_rebalance_checksums_and_killed_process(
    postgres_cluster, api_app, monkeypatch, tmp_path, action
):
    old_shards, new_shards = (
        ((0, 1), (0, 1, 2)) if action == "add-shard" else ((0, 1, 2), (0, 1))
    )
    settings = replace(postgres_cluster.settings, active_shards=old_shards)
    old_ring, new_ring = (
        ShardRing(ids, settings.virtual_nodes) for ids in (old_shards, new_shards)
    )
    monkeypatch.setenv("ACTIVE_SHARDS", ",".join(map(str, old_shards)))
    now = datetime.now(UTC)
    contests = {
        contest.contest_id: replace(
            contest,
            starts_at=now - timedelta(hours=1),
            ends_at=now + timedelta(hours=1),
        )
        for contest in OPEN_CONTESTS
    }
    asyncio.run(
        postgres_cluster.place(
            (contest, old_ring.owner(cid)) for cid, contest in contests.items()
        )
    )
    with TestClient(api_app) as client:
        submitted = {}
        for cid, contest in contests.items():
            headers = {"Idempotency-Key": str(uuid4())}
            response = client.post(
                "/api/v1/submissions", json=_body(contest), headers=headers
            )
            assert response.status_code == 202, response.text
            submitted[cid] = (headers, response.json()["submissionId"])
            assert client.get(f"/api/v1/contests/{cid}/standings").status_code == 200

        initial_placement = _placement(postgres_cluster)
        snapshots = {
            cid: _snapshot(postgres_cluster, old_ring.owner(cid), cid)
            for cid in contests
        }
        assert all(
            snapshot[table][0] > 0
            for snapshot in snapshots.values()
            for table in (
                "submissions",
                "idempotency_keys",
                "outbox_events",
                "standings",
            )
        )
        planned = asyncio.run(_move(settings, action, dry_run=True))
        expected = {
            (cid, old_ring.owner(cid), new_ring.owner(cid))
            for cid in contests
            if old_ring.owner(cid) != new_ring.owner(cid)
        }
        assert expected and _placement(postgres_cluster) == initial_placement
        assert {
            (move.contest_id, move.source, move.target) for move in planned.moves
        } == expected
        assert planned.unchanged == len(contests) - len(expected)
        assert all(move.status == "planned" for move in planned.moves)
        assert {
            cid: _snapshot(postgres_cluster, old_ring.owner(cid), cid)
            for cid in contests
        } == snapshots

        interrupted = planned.moves[0]
        cid = interrupted.contest_id
        log = tmp_path / "rebalancer.log"
        target_lock = None
        if action == "add-shard":
            target_lock = postgres_cluster.connect(interrupted.target)
            target_lock.execute("LOCK TABLE contests IN SHARE MODE")
        process = _rebalance_process(action, log)
        try:

            def paused():
                if target_lock is not None:
                    return postgres_cluster.execute(
                        interrupted.source,
                        "SELECT migration_state FROM contests WHERE contest_id = %s",
                        (cid,),
                    ) == [("MIGRATING",)]
                return "READY TO KILL" in log.read_text(encoding="utf-8")

            deadline = time.monotonic() + 20
            while not paused():
                assert process.poll() is None and time.monotonic() < deadline, (
                    log.read_text(encoding="utf-8")
                )
                time.sleep(0.1)
            assert postgres_cluster.execute(
                interrupted.source,
                "SELECT migration_state FROM contests WHERE contest_id = %s",
                (cid,),
            ) == [("MIGRATING",)]
            assert (
                _snapshot(postgres_cluster, interrupted.source, cid) == snapshots[cid]
            )
            if action == "add-shard":
                assert (cid,) not in _placement(postgres_cluster)[interrupted.target]
            else:
                assert (
                    _snapshot(postgres_cluster, interrupted.target, cid)
                    == snapshots[cid]
                )
            with pytest.raises(RebalanceError, match="уже выполняется"):
                asyncio.run(_move(settings, action))

            headers, submission_id = submitted[cid]
            for send_headers in (headers, {"Idempotency-Key": str(uuid4())}):
                refused = client.post(
                    "/api/v1/submissions",
                    json=_body(contests[cid]),
                    headers=send_headers,
                )
                assert refused.status_code == 503
                assert refused.json()["error"]["code"] == "TEMPORARILY_UNAVAILABLE"
            for path in (
                f"contests/{cid}",
                f"contests/{cid}/standings",
                f"submissions/{submission_id}",
            ):
                assert client.get(f"/api/v1/{path}").status_code == 200
            unchanged_id = next(
                item
                for item in contests
                if old_ring.owner(item) == new_ring.owner(item)
            )
            stable_headers, stable_sid = submitted[unchanged_id]
            assert (
                client.post(
                    "/api/v1/submissions",
                    json=_body(contests[unchanged_id]),
                    headers=stable_headers,
                ).json()["submissionId"]
                == stable_sid
            )
            if action == "add-shard":
                accepted = client.post(
                    "/api/v1/submissions",
                    json=_body(contests[unchanged_id]),
                    headers={"Idempotency-Key": str(uuid4())},
                )
                assert accepted.status_code == 202, accepted.text
        finally:
            process.kill()
            process.wait(timeout=15)
            if target_lock is not None:
                target_lock.rollback()
                target_lock.close()
        assert process.returncode != 0
        snapshots = {
            cid: _snapshot(postgres_cluster, old_ring.owner(cid), cid)
            for cid in contests
        }

        result = asyncio.run(_move(settings, action))
        assert {
            (move.contest_id, move.source, move.target) for move in result.moves
        } == expected
        assert result.unchanged == len(contests) - len(expected)
        resumed = next(move for move in result.moves if move.contest_id == cid)
        assert resumed.status == (
            "copied_and_deleted" if action == "add-shard" else "already_copied_deleted"
        )
        # Старое кольцо продолжает обслуживать переехавший контест до перезапуска сервисов.
        replay = client.post(
            "/api/v1/submissions", json=_body(contests[cid]), headers=headers
        )
        assert (
            replay.status_code == 202 and replay.json()["submissionId"] == submission_id
        )

    assert _placement(postgres_cluster) == {
        shard: {(cid,) for cid in contests if new_ring.owner(cid) == shard}
        for shard in settings.shards
    }
    for contest_id in contests:
        for shard in settings.shards:
            current = _snapshot(postgres_cluster, shard, contest_id)
            if shard == new_ring.owner(contest_id):
                assert current == snapshots[contest_id]
                assert postgres_cluster.execute(
                    shard,
                    "SELECT migration_state FROM contests WHERE contest_id = %s",
                    (contest_id,),
                ) == [("ACTIVE",)]
            else:
                assert all(count == 0 for count, _ in current.values())

    monkeypatch.setenv("ACTIVE_SHARDS", result.new_active_shards)
    with TestClient(api_app) as client:
        for contest_id, (headers, submission_id) in submitted.items():
            response = client.post(
                "/api/v1/submissions", json=_body(contests[contest_id]), headers=headers
            )
            assert (
                response.status_code == 202
                and response.json()["submissionId"] == submission_id
            )
    assert not asyncio.run(_move(settings, action)).moves
    print(
        f"{action}: moved={len(result.moves)}, unchanged={result.unchanged}, "
        f"resume={resumed.status}, all counts and checksums match"
    )


@pytest.mark.asyncio
async def test_worker_in_flight_drops_result_after_rebalance(postgres_cluster, api_app):
    settings = postgres_cluster.settings
    old_ring, new_ring = (
        ShardRing(ids, settings.virtual_nodes) for ids in ((0, 1), (0, 1, 2))
    )
    contest = next(
        item for item in OPEN_CONTESTS if new_ring.owner(item.contest_id) == 2
    )
    source = old_ring.owner(contest.contest_id)
    now = datetime.now(UTC)
    contest = replace(
        contest, starts_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=1)
    )
    await postgres_cluster.place([(contest, source)])
    with TestClient(api_app) as client:
        response = client.post(
            "/api/v1/submissions",
            json=_body(contest),
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 202, response.text
    sid = response.json()["submissionId"]
    delivery = Delivery(uuid4(), json.dumps({"schemaVersion": 1, "submissionId": sid}))

    judging, release = asyncio.Event(), asyncio.Event()

    class PausedJudge(FakeJudge0):
        async def get_result(self, judge_submission_id):
            judging.set()
            await release.wait()
            return await super().get_result(judge_submission_id)

    class NoDeadLetters:
        async def send(self, dead_letter):
            pytest.fail(f"Unexpected dead letter: {dead_letter}")

    processing_settings = ProcessingSettings.from_env(
        {
            "RABBITMQ_HOST": "unused",
            "RABBITMQ_PORT": "5672",
            "RABBITMQ_USER": "verdict",
            "RABBITMQ_PASSWORD": "unused",
            "JUDGE0_URL": "http://unused",
            "LEASE_SECONDS": "120",
            "MAX_RETRY_ATTEMPTS": "3",
            "RETRY_BASE_DELAY_SECONDS": "1",
        }
    )
    router = ShardRouter(settings)
    store = ShardedWorkerStore(router)
    handler = SubmissionHandler(
        store, PausedJudge(), NoDeadLetters(), processing_settings, uuid4(), ()
    )
    task = asyncio.create_task(handler.handle(delivery))
    try:
        await asyncio.wait_for(judging.wait(), timeout=10)
        assert len((await _move(settings, "add-shard")).moves) == 1
        release.set()
        assert await asyncio.wait_for(task, timeout=10) == AckDecision.ACK
        read_status = "SELECT status, fencing_token, verdict FROM submissions WHERE submission_id = %s::uuid"
        assert postgres_cluster.execute(source, read_status, (sid,)) == []
        assert postgres_cluster.execute(2, read_status, (sid,)) == [
            ("PROCESSING", 1, None)
        ]
        postgres_cluster.execute(
            2, "UPDATE submissions SET lease_until = now() - interval '1 second'"
        )
        assert len(await store.recover_expired(10, 3)) == 1
        postgres_cluster.execute(2, "UPDATE submissions SET next_attempt_at = now()")
        assert await store.enqueue_due_retries(10) == 1
        assert await handler.handle(delivery) == AckDecision.ACK
        assert postgres_cluster.execute(2, read_status, (sid,)) == [
            ("COMPLETED", 2, "ACCEPTED")
        ]
        assert postgres_cluster.execute(
            2,
            "SELECT count(*) FROM outbox_events WHERE routing_key = 'submission.verdict.v1'",
        ) == [(1,)]
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await router.dispose()
