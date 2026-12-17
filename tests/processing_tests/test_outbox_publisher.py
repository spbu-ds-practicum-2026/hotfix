from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from config import ProcessingSettings
from outbox.publisher import OutboxPublisher


class SimulatedCrash(Exception):
    pass


@dataclass(frozen=True)
class PendingEvent:
    event_id: UUID
    submission_id: UUID
    routing_key: str
    payload: dict[str, object]


class PendingOutbox:
    def __init__(self, event: PendingEvent):
        self.event = event
        self.published = False
        self.mark_attempts = 0

    async def get_pending_outbox_events(self, limit: int) -> list[PendingEvent]:
        return [] if self.published else [self.event]

    async def mark_outbox_event_published(self, event_id: UUID) -> bool:
        assert event_id == self.event.event_id
        self.mark_attempts += 1
        if self.mark_attempts == 1:
            raise SimulatedCrash
        self.published = True
        return True

    async def record_outbox_publish_failure(
        self, event_id: UUID, error_message: str
    ) -> None:
        raise AssertionError(
            "a confirmed publish must not be recorded as a broker failure"
        )


class ConfirmingBroker:
    def __init__(self):
        self.messages: list[tuple[str, UUID, str, float]] = []

    async def publish_with_confirm(
        self, routing_key: str, message_id: UUID, body: str, timeout_seconds: float
    ) -> bool:
        self.messages.append((routing_key, message_id, body, timeout_seconds))
        return True


def _settings() -> ProcessingSettings:
    return ProcessingSettings.from_env(
        {
            "RABBITMQ_HOST": "rabbitmq",
            "RABBITMQ_PORT": "5672",
            "RABBITMQ_USER": "verdict",
            "RABBITMQ_PASSWORD": "test",
            "JUDGE0_URL": "http://judge0:2358",
            "LEASE_SECONDS": "30",
            "MAX_RETRY_ATTEMPTS": "3",
            "RETRY_BASE_DELAY_SECONDS": "2",
        }
    )


@pytest.mark.asyncio
async def test_confirmed_event_is_republished_if_marking_it_published_crashes():
    event_id = uuid4()
    submission_id = uuid4()
    event = PendingEvent(
        event_id=event_id,
        submission_id=submission_id,
        routing_key="submission.queued.v1",
        payload={"eventId": str(event_id), "submissionId": str(submission_id)},
    )
    source = PendingOutbox(event)
    broker = ConfirmingBroker()
    publisher = OutboxPublisher([source], broker, _settings(), ())

    with pytest.raises(SimulatedCrash):
        await publisher.publish_pending()

    assert len(broker.messages) == 1
    assert source.published is False

    assert await publisher.publish_pending() == 1

    assert len(broker.messages) == 2
    assert broker.messages[0] == broker.messages[1]
    assert broker.messages[0][1] == event.event_id
    assert source.published is True
    assert source.mark_attempts == 2
