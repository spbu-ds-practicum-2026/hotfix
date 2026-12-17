"""Acceptance checks on a running, freshly seeded PostgreSQL/RabbitMQ stand."""

import json
import os
import shlex
import subprocess
import time
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from storage.config import load_settings
from storage.seed.seed import DEMO_CONTEST, OPEN_CONTESTS
from storage.shard_router.ring import ShardRing

pytestmark = pytest.mark.skipif(
    os.getenv("VERDICT_DEMO") != "1",
    reason="Set VERDICT_DEMO=1 for the live demo stand",
)

SUBMISSIONS = "/api/v1/submissions"
SOURCE = "// @judge: accepted\nint main() { return 0; }"


@pytest.fixture
def api():
    with httpx.Client(
        base_url=os.getenv("VERDICT_DEMO_API", "http://127.0.0.1:8000")
    ) as client:
        yield client


def _db(contest):
    settings = load_settings()
    owner = ShardRing(settings.active_shards, settings.virtual_nodes).owner(
        contest.contest_id
    )
    shard = settings.shards[owner]
    return psycopg.connect(
        host=shard.host,
        port=shard.port,
        dbname=shard.database,
        user=shard.user,
        password=shard.password,
        connect_timeout=5,
    )


def _eventually(read, condition):
    deadline = time.monotonic() + 60
    while True:
        value = read()
        if condition(value):
            return value
        assert time.monotonic() < deadline, value
        time.sleep(0.25)


def _body(contest, problem=0, source=SOURCE):
    return {
        "contestId": str(contest.contest_id),
        "teamId": str(contest.teams[0][0]),
        "problemId": str(contest.problems[problem][0]),
        "language": "cpp",
        "sourceCode": source,
    }


def _submit(api, body, key, status=202):
    response = api.post(SUBMISSIONS, json=body, headers={"Idempotency-Key": str(key)})
    print(response.status_code, response.text)
    assert response.status_code == status, response.text
    return response.json()


def _accepted(api, submission_id):
    state = _eventually(
        lambda: api.get(f"{SUBMISSIONS}/{submission_id}").raise_for_status().json(),
        lambda state: state["status"] in {"COMPLETED", "SYSTEM_ERROR"},
    )
    assert (state["status"], state["verdict"]) == ("COMPLETED", "ACCEPTED"), state


def _logs(service):
    if directory := os.getenv("VERDICT_DEMO_LOG_DIR"):
        return (Path(directory) / f"{service}.log").read_text(encoding="utf-8")
    return subprocess.check_output(
        ["docker", "compose", "logs", "--no-color", service],
        encoding="utf-8",
        timeout=15,
    )


def _table(api, contest):
    return (
        api.get(f"/api/v1/contests/{contest.contest_id}/standings")
        .raise_for_status()
        .json()
    )


def _broker(action):
    override = os.getenv(f"VERDICT_DEMO_{action.upper()}_BROKER")
    command = (
        shlex.split(override) if override else ["docker", "compose", action, "rabbitmq"]
    )
    subprocess.run(command, check=True, timeout=60)


def _publisher_once(event_id=None, kill=False):
    command = ["docker", "compose", "run", "--rm", "--no-deps"]
    if kill:
        command.extend(
            [
                "-e",
                "VERDICT_TEST_KILL_AFTER_CONFIRM=1",
                "-e",
                f"VERDICT_TEST_EVENT_ID={event_id}",
            ]
        )
    command.extend(
        [
            "processing",
            "python",
            "/app/services/processing/examples/publisher_once.py",
        ]
    )
    return subprocess.run(
        command,
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
    )


def _rabbit_queue_messages(queue):
    response = httpx.post(
        os.getenv("VERDICT_DEMO_RABBIT_HTTP", "http://127.0.0.1:15672")
        + f"/api/queues/%2F/{queue}/get",
        auth=(
            os.getenv("RABBITMQ_USER", "verdict"),
            os.getenv("RABBITMQ_PASSWORD", "change_me"),
        ),
        json={
            "count": 10,
            "ackmode": "ack_requeue_true",
            "encoding": "auto",
            "truncate": 50000,
        },
    )
    response.raise_for_status()
    return response.json()


def test_e2e_1_submit_through_ui(api):
    contest = OPEN_CONTESTS[2]
    frontend = os.getenv("VERDICT_DEMO_UI", "http://127.0.0.1:8080")
    with httpx.Client(base_url=frontend) as ui:
        page = ui.get(f"/contests/{contest.contest_id}").raise_for_status().text
        assert "Alpha" in page and "Sum of Two Numbers" in page
        form = {
            "contest_id": str(contest.contest_id),
            "team_id": str(contest.teams[0][0]),
            "problem_id": str(contest.problems[0][0]),
            "language": "cpp",
            "source_code": SOURCE,
        }
        response = ui.post("/submit", data=form)
        assert response.status_code == 303, response.text
        location = response.headers["Location"]
        submission_id = location.rsplit("/", 1)[-1]
        _accepted(api, submission_id)
        assert "ACCEPTED" in ui.get(location).raise_for_status().text

    evidence = {
        "api": ("POST /api/v1/submissions 202",),
        "processing": ("routingKey=submission.queued.v1", "claimed ", "result written"),
    }
    for service, messages in evidence.items():

        def find_messages(service=service):
            return [
                line
                for line in _logs(service).splitlines()
                if f"submissionId={submission_id}" in line
            ]

        for line in _eventually(
            find_messages,
            lambda lines, messages=messages: all(
                any(message in line for line in lines) for message in messages
            ),
        ):
            print(line)


def test_e2e_2_replay_and_contest_end(api):
    contest = OPEN_CONTESTS[1]
    body = _body(contest)
    key = uuid4()
    submission_id = _submit(api, body, key)["submissionId"]
    assert _submit(api, body, key)["submissionId"] == submission_id
    conflict = _submit(api, {**body, "sourceCode": "// changed\n" + SOURCE}, key, 409)
    assert conflict["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    _accepted(api, submission_id)

    with _db(contest) as connection:
        ends_at = connection.execute(
            "SELECT ends_at FROM contests WHERE contest_id = %s", (contest.contest_id,)
        ).fetchone()[0]
        connection.execute(
            "UPDATE contests SET ends_at = now() WHERE contest_id = %s",
            (contest.contest_id,),
        )
        connection.commit()
        try:
            response = api.get(
                f"/api/v1/contests/{contest.contest_id}"
            ).raise_for_status()
            assert response.json()["state"] == "finished"
            assert _submit(api, body, key)["submissionId"] == submission_id
            assert (
                _submit(api, body, uuid4(), 409)["error"]["code"] == "CONTEST_NOT_OPEN"
            )
            _eventually(
                lambda: _table(api, contest),
                lambda table: table["resultState"] == "final",
            )
            assert connection.execute(
                "SELECT count(*) FROM outbox_events WHERE submission_id = %s AND routing_key = 'submission.queued.v1'",
                (UUID(submission_id),),
            ).fetchone() == (1,)
        finally:
            connection.execute(
                "UPDATE contests SET ends_at = %s WHERE contest_id = %s",
                (ends_at, contest.contest_id),
            )


def test_e2e_3_standings_convergence_redelivery_and_freeze(api):
    reference = _table(api, DEMO_CONTEST)
    assert [
        (row["teamName"], row["solved"], row["penalty"]) for row in reference["rows"]
    ] == [("Alpha", 1, 12), ("Beta", 1, 65)]
    contest = OPEN_CONTESTS[0]
    path = f"/api/v1/contests/{contest.contest_id}"
    before = _table(api, contest)
    assert before["rows"] and all(row["solved"] == 0 for row in before["rows"])

    with _db(contest) as connection:
        connection.execute(
            "SELECT contest_id FROM standings WHERE contest_id = %s FOR UPDATE",
            (contest.contest_id,),
        )
        submission = _submit(api, _body(contest), uuid4())["submissionId"]
        _accepted(api, submission)
        assert _table(api, contest) == before

    after = _eventually(
        lambda: _table(api, contest), lambda table: table["rows"][0]["solved"] == 1
    )
    with _db(contest) as connection:
        event_id, payload = connection.execute(
            "SELECT event_id, payload FROM outbox_events "
            "WHERE submission_id = %s AND routing_key = 'submission.verdict.v1'",
            (UUID(submission),),
        ).fetchone()
    assert payload["eventId"] == str(event_id)
    log_marker = f"verdict applied eventId={event_id}"
    _eventually(lambda: _logs("processing"), lambda logs: log_marker in logs)
    copies = _logs("processing").count(log_marker)
    response = httpx.post(
        os.getenv("VERDICT_DEMO_RABBIT_HTTP", "http://127.0.0.1:15672")
        + "/api/exchanges/%2F/verdict.events/publish",
        auth=(
            os.getenv("RABBITMQ_USER", "verdict"),
            os.getenv("RABBITMQ_PASSWORD", "change_me"),
        ),
        json={
            "routing_key": "submission.verdict.v1",
            "properties": {
                "message_id": str(event_id),
                "content_type": "application/json",
                "delivery_mode": 2,
            },
            "payload": json.dumps(payload),
            "payload_encoding": "string",
        },
    )
    assert response.raise_for_status().json()["routed"]
    _eventually(
        lambda: _logs("processing"), lambda logs: logs.count(log_marker) > copies
    )
    assert _table(api, contest) == after

    frozen = api.post(f"{path}/freeze").raise_for_status().json()
    try:
        assert frozen["frozen"] and frozen["rows"] == after["rows"]
        second = _submit(api, _body(contest, problem=1), uuid4())["submissionId"]
        _accepted(api, second)
        assert _table(api, contest) == frozen
    finally:
        final = api.post(f"{path}/unfreeze").raise_for_status().json()
    assert not final["frozen"] and final["rows"][0]["solved"] == 2
    assert _table(api, contest) == final


def test_integration_1_outbox_survives_broker_outage(api):
    contest = OPEN_CONTESTS[3]

    def event_row():
        with _db(contest) as connection:
            return connection.execute(
                "SELECT event_id, published_at FROM outbox_events "
                "WHERE submission_id = %s AND routing_key = 'submission.queued.v1'",
                (UUID(submission),),
            ).fetchone()

    _broker("stop")
    try:
        submission = _submit(api, _body(contest), uuid4())["submissionId"]
        event_id, published = event_row()
        assert published is None
        assert (
            api.get(f"{SUBMISSIONS}/{submission}").raise_for_status().json()["status"]
            == "QUEUED"
        )
        print(f"RabbitMQ stopped: eventId={event_id}, published_at=NULL")
    finally:
        _broker("start")
    _accepted(api, submission)
    updated = _eventually(event_row, lambda row: row[1] is not None)
    assert updated[0] == event_id
    _eventually(
        lambda: _logs("processing"),
        lambda logs: f"published eventId={event_id}" in logs,
    )
    print(f"RabbitMQ recovered: eventId={event_id}, published_at={updated[1]}")


def test_integration_1_publisher_crash_after_confirm(api):
    contest = OPEN_CONTESTS[3]

    def event_row():
        with _db(contest) as connection:
            return connection.execute(
                "SELECT event_id, published_at FROM outbox_events "
                "WHERE submission_id = %s AND routing_key = 'submission.queued.v1'",
                (UUID(submission),),
            ).fetchone()

    subprocess.run(["docker", "compose", "stop", "processing"], check=True)
    try:
        submission = _submit(api, _body(contest), uuid4())["submissionId"]
        event_id, published = event_row()
        assert published is None
        crashed = _publisher_once(event_id, kill=True)
        assert crashed.returncode == 137, crashed.stdout + crashed.stderr
        assert "broker confirm received" in crashed.stdout
        assert event_row() == (event_id, None)

        before = _rabbit_queue_messages("submission.queued")
        assert (
            sum(
                json.loads(message["payload"]).get("eventId") == str(event_id)
                for message in before
            )
            == 1
        )

        republished = _publisher_once()
        assert republished.returncode == 0, republished.stdout + republished.stderr
        assert event_row()[1] is not None

        after = _rabbit_queue_messages("submission.queued")
        assert (
            sum(
                json.loads(message["payload"]).get("eventId") == str(event_id)
                for message in after
            )
            == 2
        )
    finally:
        subprocess.run(["docker", "compose", "start", "processing"], check=True)

    _accepted(api, submission)
