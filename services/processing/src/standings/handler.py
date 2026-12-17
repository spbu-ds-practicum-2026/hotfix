"""Потребитель ``submission.verdict.v1``: по событию вердикта пересчитывает standings контеста."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from contracts.statuses import Verdict
from worker.ports import AckDecision, DeadLetter, DeadLetterSink, Delivery

logger = logging.getLogger("standings")

SUPPORTED_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class VerdictEvent:
    event_id: UUID
    submission_id: UUID
    contest_id: UUID
    verdict: Verdict
    fencing_token: int


def parse_verdict_event(body: str) -> VerdictEvent:
    data: Any = json.loads(body)
    if not isinstance(data, dict):
        raise TypeError("message body must be a JSON object")
    if data.get("schemaVersion") != SUPPORTED_SCHEMA_VERSION:
        raise ValueError(f"unsupported schemaVersion: {data.get('schemaVersion')}")
    if data.get("status") != "COMPLETED":
        raise ValueError(f"unexpected status: {data.get('status')}")
    try:
        return VerdictEvent(
            event_id=UUID(str(data["eventId"])),
            submission_id=UUID(str(data["submissionId"])),
            contest_id=UUID(str(data["contestId"])),
            verdict=Verdict(data["verdict"]),
            fencing_token=int(data["fencingToken"]),
        )
    except KeyError as error:
        raise ValueError(f"{error.args[0]} is missing") from error
    except (TypeError, AttributeError) as error:
        raise ValueError(str(error)) from error


class VerdictEventHandler:
    """Исходы:

    - успех (в том числе дубликат: пересчёт идемпотентен) -> ACK;
    - тело не разбирается или неподдерживаемая ``schemaVersion`` -> ``submission.dlq`` и ACK;
    - контест переносится между шардами или БД недоступна -> REQUEUE_WITH_DELAY;
    - любая другая ошибка пересчёта -> исключение уходит в consumer (он вернёт сообщение в очередь).
    """

    def __init__(
        self,
        recalculate: Callable[[UUID], object],
        dead_letters: DeadLetterSink,
        retryable_errors: tuple[type[Exception], ...],
    ) -> None:
        self._recalculate = recalculate
        self._dead_letters = dead_letters
        self._retryable_errors = retryable_errors

    async def handle(self, delivery: Delivery) -> AckDecision:
        try:
            event = parse_verdict_event(delivery.body)
        except ValueError as error:
            logger.warning(
                "invalid verdict event eventId=%s: %s", delivery.message_id, error
            )
            await self._dead_letters.send(
                DeadLetter(
                    message_id=delivery.message_id,
                    body=delivery.body,
                    reason=f"invalid verdict event: {error}",
                    submission_id=None,
                    attempts=0,
                )
            )
            return AckDecision.ACK
        try:
            await asyncio.to_thread(self._recalculate, event.contest_id)
        except self._retryable_errors as error:
            logger.warning(
                "recalculation postponed eventId=%s submissionId=%s contestId=%s: %s",
                event.event_id,
                event.submission_id,
                event.contest_id,
                error,
            )
            return AckDecision.REQUEUE_WITH_DELAY
        logger.info(
            "verdict applied eventId=%s submissionId=%s fencingToken=%s contestId=%s verdict=%s",
            event.event_id,
            event.submission_id,
            event.fencing_token,
            event.contest_id,
            event.verdict.value,
        )
        return AckDecision.ACK
