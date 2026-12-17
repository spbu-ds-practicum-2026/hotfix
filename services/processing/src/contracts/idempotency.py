from dataclasses import dataclass
from enum import Enum
from uuid import UUID

from storage.idempotency import compute_payload_hash

__all__ = ["compute_payload_hash"]


class IdempotencyDecision(str, Enum):
    NEW = "NEW"
    REPLAY = "REPLAY"
    CONFLICT = "CONFLICT"


@dataclass(frozen=True)
class IdempotencyRecord:
    payload_hash: str
    submission_id: UUID


def decide_idempotency(
    record: IdempotencyRecord | None, payload_hash: str
) -> IdempotencyDecision:
    if record is None:
        return IdempotencyDecision.NEW
    if record.payload_hash == payload_hash:
        return IdempotencyDecision.REPLAY
    return IdempotencyDecision.CONFLICT
