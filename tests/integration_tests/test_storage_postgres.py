import asyncio
import hashlib
import os
import subprocess
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from domain.repository import SqlDomainRepository
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from storage.enums import SubmissionStatus, Verdict
from storage.outbox.events import build_submission_queued_event
from storage.repositories import (
    ContestMigratingError,
    ContestNotOpenError,
    DuplicateRecordError,
    NewSubmission,
    WriteResultOutcome,
)
from storage.seed.seed import ALL_CONTESTS, DEMO_CONTEST, seed
from storage.shard_router.router import ShardRouter

pytestmark = pytest.mark.integration
SUBMISSIONS = "/api/v1/submissions"
CONTESTS = "/api/v1/contests"
PAYLOAD_HASH = hashlib.sha256(b"test body").hexdigest()


def _body(contest, **overrides):
    return {
        "contestId": str(contest.contest_id),
        "teamId": str(contest.teams[0][0]),
        "problemId": str(contest.problems[0][0]),
        "language": "cpp",
        "sourceCode": "int main() {}",
        **overrides,
    }


def _post(client, body, key=None):
    key = uuid4() if key is None else key
    return client.post(SUBMISSIONS, json=body, headers={"Idempotency-Key": str(key)})


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


def _new_submission(contest, created_at=None):
    return NewSubmission(
        submission_id=uuid4(),
        contest_id=contest.contest_id,
        team_id=contest.teams[0][0],
        problem_id=contest.problems[0][0],
        trace_id=uuid4(),
        source_code="int main() {}",
        created_at=created_at or datetime.now(UTC),
    )


def _event(submission, **overrides):
    return build_submission_queued_event(
        submission_id=submission.submission_id,
        trace_id=submission.trace_id,
        occurred_at=submission.created_at,
        **overrides,
    )


def test_http_validation_order_window_and_cross_shard_reads(
    postgres_cluster, open_contests, api_app
):
    with TestClient(api_app) as client:
        contest = open_contests[0]
        body = _body(contest)
        key = uuid4()
        created = _post(client, body, key)
        assert created.status_code == 202, created.text
        submission_id = created.json()["submissionId"]
        second = _post(client, _body(open_contests[1]))
        assert second.status_code == 202, second.text
        for expected in [submission_id, second.json()["submissionId"]]:
            response = client.get(f"{SUBMISSIONS}/{expected}")
            assert (
                response.status_code == 200
                and response.json()["submissionId"] == expected
            )

        postgres_cluster.execute(
            0,
            "UPDATE contests SET ends_at = now() WHERE contest_id = %s",
            (contest.contest_id,),
        )
        replay = _post(client, body, key)
        assert (
            replay.status_code == 202 and replay.json()["submissionId"] == submission_id
        )
        _assert_error(
            _post(client, {**body, "problemId": str(uuid4())}, key),
            409,
            "IDEMPOTENCY_KEY_REUSED",
        )
        for invalid, status, code in [
            (
                _body(contest, contestId=str(uuid4()), teamId=str(uuid4())),
                404,
                "CONTEST_NOT_FOUND",
            ),
            (
                _body(
                    contest,
                    teamId=str(open_contests[1].teams[0][0]),
                    problemId=str(uuid4()),
                ),
                404,
                "TEAM_NOT_FOUND",
            ),
            (
                _body(contest, problemId=str(open_contests[1].problems[0][0])),
                404,
                "PROBLEM_NOT_FOUND",
            ),
            (body, 409, "CONTEST_NOT_OPEN"),
        ]:
            unused_key = uuid4()
            _assert_error(_post(client, invalid, unused_key), status, code)
            for shard in (0, 1):
                assert postgres_cluster.execute(
                    shard,
                    "SELECT count(*) FROM idempotency_keys WHERE idempotency_key = %s",
                    (unused_key,),
                ) == [(0,)]


@pytest.mark.asyncio
async def test_atomicity_concurrent_replay_and_window_boundaries(
    postgres_cluster, open_contests
):
    contest = open_contests[0]
    router = ShardRouter(postgres_cluster.settings)
    repository = router.submission_repository(0)
    try:
        first = _new_submission(contest, contest.starts_at)
        replay = replace(first, submission_id=uuid4(), trace_id=uuid4())
        first_key = uuid4()
        results = await asyncio.gather(
            *(
                repository.create_submission_with_outbox(
                    item, _event(item), first_key, PAYLOAD_HASH
                )
                for item in (first, replay)
            )
        )
        assert sum(result.is_new for result in results) == 1
        assert results[0].submission == results[1].submission
        assert results[0].submission.submitted_at == contest.starts_at
        assert results[0].submission.status == SubmissionStatus.QUEUED
        assert postgres_cluster.execute(0, "SELECT count(*) FROM outbox_events") == [
            (1,)
        ]
        assert postgres_cluster.execute(0, "SELECT count(*) FROM idempotency_keys") == [
            (1,)
        ]

        event_id = (await repository.get_pending_outbox_events(10))[0].event_id
        rejected = _new_submission(contest)
        rejected_key = uuid4()
        with pytest.raises(DuplicateRecordError):
            await repository.create_submission_with_outbox(
                rejected,
                _event(rejected, event_id=event_id),
                rejected_key,
                PAYLOAD_HASH,
            )
        assert await repository.get_submission_by_id(rejected.submission_id) is None
        assert postgres_cluster.execute(0, "SELECT count(*) FROM idempotency_keys") == [
            (1,)
        ]
        assert postgres_cluster.execute(0, "SELECT count(*) FROM outbox_events") == [
            (1,)
        ]
        assert (
            await repository.create_submission_with_outbox(
                rejected, _event(rejected), rejected_key, PAYLOAD_HASH
            )
        ).is_new

        for timestamp in (
            contest.starts_at - timedelta(microseconds=1),
            contest.ends_at,
        ):
            outside = _new_submission(contest, timestamp)
            with pytest.raises(ContestNotOpenError):
                await repository.create_submission_with_outbox(
                    outside, _event(outside), uuid4(), PAYLOAD_HASH
                )
        assert postgres_cluster.execute(0, "SELECT count(*) FROM idempotency_keys") == [
            (2,)
        ]
    finally:
        await router.dispose()


@pytest.mark.asyncio
async def test_migrating_fencing_watchdog_and_standings_lock(
    postgres_cluster, open_contests
):
    contest = open_contests[0]
    router = ShardRouter(postgres_cluster.settings)
    repository = router.submission_repository(0)
    engine = create_engine(
        postgres_cluster.settings.shards[0].url.set(drivername="postgresql+psycopg")
    )
    submission = _new_submission(contest)
    event = _event(submission)
    sid = submission.submission_id
    try:
        await repository.create_submission_with_outbox(
            submission, event, uuid4(), PAYLOAD_HASH
        )
        domain = SqlDomainRepository(engine)
        with domain.lock_contest_standings(contest.contest_id) as tx:
            assert tx.get_standings() is not None
            with engine.connect() as competitor:
                # NOWAIT подтверждает, что заблокирована именно строка standings.
                with pytest.raises(OperationalError) as locked:
                    competitor.execute(
                        text(
                            "SELECT 1 FROM standings WHERE contest_id = :cid FOR UPDATE NOWAIT"
                        ),
                        {"cid": contest.contest_id},
                    )
                assert locked.value.orig.sqlstate == "55P03"

        postgres_cluster.execute(0, "UPDATE contests SET migration_state = 'MIGRATING'")
        new = _new_submission(contest)
        with pytest.raises(ContestMigratingError):
            await repository.create_submission_with_outbox(
                new, _event(new), uuid4(), PAYLOAD_HASH
            )
        with pytest.raises(ContestMigratingError):
            await repository.claim_submission(sid, uuid4(), 30)
        with (
            pytest.raises(ContestMigratingError),
            domain.lock_contest_standings(contest.contest_id),
        ):
            pytest.fail("A migrating contest must not grant a standings lock")
        assert (
            await repository.get_submission_by_id(sid)
        ).status == SubmissionStatus.QUEUED
        assert await repository.get_pending_outbox_events(10) == []
        assert not await repository.mark_outbox_event_published(event.event_id)
        await repository.record_outbox_publish_failure(
            event.event_id, "stale publisher"
        )
        assert postgres_cluster.execute(
            0, "SELECT attempt_count FROM outbox_events"
        ) == [(0,)]
        postgres_cluster.execute(0, "UPDATE contests SET migration_state = 'ACTIVE'")

        claim = await repository.claim_submission(sid, uuid4(), 30)
        assert claim.fencing_token == 1
        before = await repository.get_submission_by_id(sid)
        assert not await repository.mark_retrying(
            sid, 0, "old token", datetime.now(UTC)
        )
        assert not await repository.mark_system_error(sid, 0, "old token")
        assert await repository.get_submission_by_id(sid) == before

        assert await repository.mark_retrying(
            sid, 1, "retry", datetime.now(UTC) + timedelta(hours=1)
        )
        assert await repository.claim_submission(sid, uuid4(), 30) is None
        assert await repository.enqueue_due_retries(10) == 0
        postgres_cluster.execute(
            0,
            "UPDATE submissions SET next_attempt_at = now() WHERE submission_id = %s",
            (sid,),
        )
        assert await repository.enqueue_due_retries(10) == 1
        assert await repository.enqueue_due_retries(10) == 0
        assert (await repository.claim_submission(sid, uuid4(), 30)).fencing_token == 2
        assert (
            await repository.write_result(sid, 1, Verdict.ACCEPTED)
            == WriteResultOutcome.STALE_TOKEN
        )
        assert (
            await repository.write_result(sid, 2, Verdict.ACCEPTED)
            == WriteResultOutcome.SUCCESS
        )
        assert postgres_cluster.execute(
            0,
            "SELECT count(*) FROM outbox_events WHERE routing_key = 'submission.verdict.v1'",
        ) == [(1,)]
    finally:
        engine.dispose()
        await router.dispose()


def test_seed_standings_and_idempotency(postgres_cluster, api_app):
    placement = asyncio.run(seed())
    with TestClient(api_app) as client:
        response = client.get(f"{CONTESTS}/{DEMO_CONTEST.contest_id}/standings")
        assert response.status_code == 200, response.text
        assert [
            (row["teamName"], row["solved"], row["penalty"])
            for row in response.json()["rows"]
        ] == [("Alpha", 1, 12), ("Beta", 1, 65)]
    assert asyncio.run(seed()) == placement
    for contest in ALL_CONTESTS:
        times = postgres_cluster.execute(
            placement[contest.contest_id],
            "SELECT submitted_at FROM submissions WHERE contest_id = %s ORDER BY submitted_at",
            (contest.contest_id,),
        )
        if contest == DEMO_CONTEST:
            assert [time[0] for time in times] == [
                contest.starts_at + timedelta(minutes=minute)
                for minute in [12, 20, 45, 65, 80, 90, 100]
            ]
        else:
            assert times == []
    assert postgres_cluster.execute(
        placement[DEMO_CONTEST.contest_id], "SELECT count(*) FROM idempotency_keys"
    ) == [(7,)]
    assert postgres_cluster.execute(
        placement[DEMO_CONTEST.contest_id], "SELECT count(*) FROM outbox_events"
    ) == [(11,)]


def _outage_commands(cluster):
    if data := os.getenv("POSTGRES_TEST_SHARD_1_DATA"):
        config = cluster.settings.shards[1]
        pg_ctl = os.getenv("POSTGRES_TEST_PG_CTL", "pg_ctl")
        return (
            [pg_ctl, "-D", data, "-w", "-m", "fast", "stop"],
            [
                pg_ctl,
                "-D",
                data,
                "-w",
                "-l",
                f"{data}.log",
                "-o",
                f"-p {config.port} -h {config.host}",
                "start",
            ],
        )
    if container := os.getenv("POSTGRES_TEST_SHARD_1_CONTAINER"):
        return ["docker", "stop", container], ["docker", "start", container]
    if os.getenv("POSTGRES_TEST_COMPOSE") == "1":
        return (
            ["docker", "compose", "stop", "postgres_shard_1"],
            ["docker", "compose", "start", "postgres_shard_1"],
        )
    pytest.skip(
        "Configure a disposable PostgreSQL process, CI container or Compose for the outage test"
    )


def test_postgres_shard_outage_and_recovery(postgres_cluster, open_contests, api_app):
    import psycopg

    stop, start = _outage_commands(postgres_cluster)
    down, healthy = _body(open_contests[1]), _body(open_contests[0])
    key = uuid4()
    with TestClient(api_app) as client:
        # Прогреваем оба пула, чтобы проверить работу с оборванными соединениями.
        assert len(client.get(CONTESTS).json()) == 2
        assert _post(client, down).status_code == 202
        subprocess.run(stop, check=True, timeout=30)
        try:
            _assert_error(_post(client, down, key), 503, "TEMPORARILY_UNAVAILABLE")
            live = _post(client, healthy)
            assert live.status_code == 202, live.text
            assert (
                client.get(f"{SUBMISSIONS}/{live.json()['submissionId']}").status_code
                == 200
            )
            listing = client.get(CONTESTS)
            assert listing.status_code == 200
            assert {row["contestId"] for row in listing.json()} == {
                healthy["contestId"]
            }
            print(
                "shard 1 stopped: POST=503 TEMPORARILY_UNAVAILABLE, shard 0 POST=202, GET list=200 partial"
            )
        finally:
            subprocess.run(start, check=True, timeout=30)
            deadline = time.monotonic() + 20
            while True:
                try:
                    postgres_cluster.execute(1, "SELECT 1")
                    break
                except psycopg.OperationalError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.25)
        recovered = _post(client, down, key)
        assert recovered.status_code == 202, recovered.text
        assert (
            _post(client, down, key).json()["submissionId"]
            == recovered.json()["submissionId"]
        )
        assert len(client.get(CONTESTS).json()) == 2
        assert postgres_cluster.execute(
            1,
            "SELECT count(*) FROM idempotency_keys WHERE submission_id = %s",
            (UUID(recovered.json()["submissionId"]),),
        ) == [(1,)]
        print(
            "shard 1 started: POST same key=202, replay returns same ID, GET list=200 full"
        )
