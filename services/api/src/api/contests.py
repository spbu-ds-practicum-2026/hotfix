from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from typing import Annotated, Any
from uuid import UUID

from contracts.errors import contest_not_found, temporarily_unavailable
from domain.models import Contest, Standings
from domain.repository import (
    ContestMigratingError,
    DomainContestNotFoundError,
    DomainRepository,
    InMemoryDomainRepository,
    StorageUnavailableError,
)
from domain.standings_service import (
    freeze_contest,
    recalculate_contest,
    standings_are_final,
    unfreeze_contest,
)

try:
    from fastapi import APIRouter, Depends
except ImportError:

    class APIRouter:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def get(self, *args: Any, **kwargs: Any) -> Any:
            return lambda fn: fn

        def post(self, *args: Any, **kwargs: Any) -> Any:
            return lambda fn: fn

    def Depends(fn: Any) -> Any:
        return fn


router = APIRouter(prefix="/api/v1")

_default_repository: DomainRepository = InMemoryDomainRepository()


def get_domain_repository() -> DomainRepository:
    return _default_repository


def set_domain_repository(repo: DomainRepository) -> None:
    global _default_repository
    _default_repository = repo


@contextmanager
def _handle_domain_errors() -> Generator[None, None, None]:
    try:
        yield
    except DomainContestNotFoundError:
        raise contest_not_found() from None
    except StorageUnavailableError:
        raise temporarily_unavailable() from None


def _standings_payload(
    contest: Contest, standings: Standings, repo: DomainRepository
) -> dict[str, Any]:
    payload = standings.to_dict()
    if contest.state() == "finished":
        payload["resultState"] = (
            "final" if standings_are_final(contest, standings, repo) else "preliminary"
        )
    return payload


@router.get("/contests")
def list_contests(
    repo: Annotated[DomainRepository, Depends(get_domain_repository)],
) -> list[dict[str, Any]]:
    with _handle_domain_errors():
        contests = repo.list_contests()
        return [c.to_dict() for c in contests]


@router.get("/contests/{contest_id}")
def get_contest_details(
    contest_id: UUID,
    repo: Annotated[DomainRepository, Depends(get_domain_repository)],
) -> dict[str, Any]:
    with _handle_domain_errors():
        contest = repo.get_contest(contest_id)
        if contest is None:
            raise contest_not_found()
        return contest.to_dict()


@router.get("/contests/{contest_id}/teams")
def list_contest_teams(
    contest_id: UUID,
    repo: Annotated[DomainRepository, Depends(get_domain_repository)],
) -> list[dict[str, Any]]:
    with _handle_domain_errors():
        contest = repo.get_contest(contest_id)
        if contest is None:
            raise contest_not_found()
        teams = repo.list_teams(contest_id)
        return [t.to_dict() for t in teams]


@router.get("/contests/{contest_id}/problems")
def list_contest_problems(
    contest_id: UUID,
    repo: Annotated[DomainRepository, Depends(get_domain_repository)],
) -> list[dict[str, Any]]:
    with _handle_domain_errors():
        contest = repo.get_contest(contest_id)
        if contest is None:
            raise contest_not_found()
        problems = repo.list_problems(contest_id)
        return [p.to_dict() for p in problems]


@router.get("/contests/{contest_id}/standings")
def get_contest_standings(
    contest_id: UUID,
    repo: Annotated[DomainRepository, Depends(get_domain_repository)],
) -> dict[str, Any]:
    with _handle_domain_errors():
        contest = repo.get_contest(contest_id)
        if contest is None:
            raise contest_not_found()

        saved_standings = repo.get_standings(contest_id)
        if saved_standings is None or (
            not saved_standings.rows and repo.list_teams(contest_id)
        ):
            try:
                saved_standings = recalculate_contest(contest_id, repo)
            except ContestMigratingError:
                if saved_standings is None:
                    raise

        return _standings_payload(contest, saved_standings, repo)


@router.post("/contests/{contest_id}/freeze")
def freeze_contest_standings(
    contest_id: UUID,
    repo: Annotated[DomainRepository, Depends(get_domain_repository)],
) -> dict[str, Any]:
    with _handle_domain_errors():
        frozen_standings = freeze_contest(contest_id, repo)
        contest = repo.get_contest(contest_id)
        if contest is None:
            raise contest_not_found()
        return _standings_payload(contest, frozen_standings, repo)


@router.post("/contests/{contest_id}/unfreeze")
def unfreeze_contest_standings(
    contest_id: UUID,
    repo: Annotated[DomainRepository, Depends(get_domain_repository)],
) -> dict[str, Any]:
    with _handle_domain_errors():
        unfrozen_standings = unfreeze_contest(contest_id, repo)
        contest = repo.get_contest(contest_id)
        if contest is None:
            raise contest_not_found()
        return _standings_payload(contest, unfrozen_standings, repo)
