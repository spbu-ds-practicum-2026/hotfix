"""Общие функции сценариев на живом стенде (docker compose). Сами сценарии: redelivery.py, stale_worker.py."""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

API_BASE_URL = os.environ.get("API_BASE_URL", "http://api:8000")


def _get(path: str):
    with urllib.request.urlopen(API_BASE_URL + path, timeout=10) as response:
        return json.load(response)


def _pick(item: dict, *names: str):
    for name in names:
        if name in item:
            return item[name]
    raise SystemExit(f"нет поля {names} в {item}")


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


def find_open_target() -> tuple[str, str, str]:
    """Первый открытый контест с командой и задачей: (contestId, teamId, problemId)."""
    now = datetime.now(UTC)
    target_id = os.environ.get("DEMO_CONTEST_ID")
    for contest in _get("/api/v1/contests"):
        contest_id = _pick(contest, "contestId", "contest_id")
        if target_id and contest_id != target_id:
            continue
        starts = _parse(_pick(contest, "startsAt", "starts_at"))
        ends = _parse(_pick(contest, "endsAt", "ends_at"))
        if not starts <= now < ends:
            continue
        teams = _get(f"/api/v1/contests/{contest_id}/teams")
        problems = _get(f"/api/v1/contests/{contest_id}/problems")
        if teams and problems:
            return (
                contest_id,
                _pick(teams[0], "teamId", "team_id"),
                _pick(problems[0], "problemId", "problem_id"),
            )
    raise SystemExit(
        "нет открытого контеста с командами и задачами (запущен ли migrate/seed?)"
    )


def create_submission(marker: str = "@judge: accepted") -> uuid.UUID:
    contest_id, team_id, problem_id = find_open_target()
    body = json.dumps(
        {
            "contestId": contest_id,
            "teamId": team_id,
            "problemId": problem_id,
            "language": "cpp",
            "sourceCode": f"// {marker}\nint main() {{ return 0; }}\n",
        }
    ).encode()
    request = urllib.request.Request(
        API_BASE_URL + "/api/v1/submissions",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return uuid.UUID(json.load(response)["submissionId"])


def wait_for_status(
    submission_id: uuid.UUID, wanted: set[str], timeout: float = 60.0
) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = _get(f"/api/v1/submissions/{submission_id}")
        if state["status"] in wanted:
            return state
        time.sleep(0.5)
    raise SystemExit(f"посылка {submission_id} не достигла {wanted} за {timeout} с")
