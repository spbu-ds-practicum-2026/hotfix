import hashlib
from uuid import UUID


def compute_payload_hash(
    contest_id: UUID,
    team_id: UUID,
    problem_id: UUID,
    language: str,
    source_code: str,
) -> str:
    canonical = "\n".join(
        [str(contest_id), str(team_id), str(problem_id), language, source_code]
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
