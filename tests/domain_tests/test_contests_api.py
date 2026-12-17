from __future__ import annotations

import importlib
import unittest
from datetime import UTC, datetime, timedelta
from uuid import UUID

import api.contests as contests_module
from api.contests import (
    freeze_contest_standings,
    get_contest_details,
    get_contest_standings,
    list_contest_problems,
    list_contest_teams,
    list_contests,
    set_domain_repository,
    unfreeze_contest_standings,
)
from contracts.errors import ApiError, ErrorCode
from domain.models import (
    Contest,
    Problem,
    SubmissionAttempt,
    SubmissionStatus,
    Team,
    Verdict,
)
from domain.repository import (
    InMemoryDomainRepository,
    ShardedDomainRepository,
    StorageUnavailableError,
)
from domain.standings_service import recalculate_contest


def make_utc(dt_str: str) -> datetime:
    return datetime.fromisoformat(dt_str)


class TestContestsApi(unittest.TestCase):
    def setUp(self) -> None:
        self.contest_id = UUID("11111111-1111-1111-1111-111111111111")
        self.contest = Contest(
            contest_id=self.contest_id,
            name="SPbU Practice 2026",
            starts_at=make_utc("2026-10-15T10:00:00Z"),
            ends_at=make_utc("2026-10-15T15:00:00Z"),
            is_frozen=False,
        )
        self.team1 = Team(
            team_id=UUID("aaaa1111-1111-1111-1111-111111111111"),
            contest_id=self.contest_id,
            name="Team Alpha",
        )
        self.team2 = Team(
            team_id=UUID("bbbb2222-2222-2222-2222-222222222222"),
            contest_id=self.contest_id,
            name="Team Beta",
        )
        self.prob1 = Problem(
            problem_id=UUID("aaaa0000-0000-0000-0000-000000000000"),
            contest_id=self.contest_id,
            code="A",
            title="Problem A",
            time_limit_ms=1000,
            memory_limit_kb=65536,
        )
        self.prob2 = Problem(
            problem_id=UUID("bbbb0000-0000-0000-0000-000000000000"),
            contest_id=self.contest_id,
            code="B",
            title="Problem B",
            time_limit_ms=2000,
            memory_limit_kb=262144,
        )

        self.repo = InMemoryDomainRepository(
            contests=[self.contest],
            teams=[self.team1, self.team2],
            problems=[self.prob1, self.prob2],
        )
        set_domain_repository(self.repo)

    def test_list_contests(self) -> None:
        res = list_contests(self.repo)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["contestId"], str(self.contest_id))
        self.assertEqual(res[0]["name"], "SPbU Practice 2026")

    def test_get_contest_details_success(self) -> None:
        res = get_contest_details(self.contest_id, self.repo)
        self.assertEqual(res["contestId"], str(self.contest_id))
        self.assertFalse(res["isFrozen"])

    def test_get_contest_details_not_found(self) -> None:
        unknown_id = UUID("00000000-0000-0000-0000-999999999999")
        with self.assertRaises(ApiError) as ctx:
            get_contest_details(unknown_id, self.repo)
        self.assertEqual(ctx.exception.http_status, 404)
        self.assertEqual(ctx.exception.code, ErrorCode.CONTEST_NOT_FOUND)

    def test_list_contest_teams(self) -> None:
        teams = list_contest_teams(self.contest_id, self.repo)
        self.assertEqual(len(teams), 2)
        names = {t["name"] for t in teams}
        self.assertEqual(names, {"Team Alpha", "Team Beta"})

    def test_list_contest_problems(self) -> None:
        problems = list_contest_problems(self.contest_id, self.repo)
        self.assertEqual(len(problems), 2)
        codes = [p["code"] for p in problems]
        self.assertEqual(codes, ["A", "B"])

    def test_standings_lifecycle_freeze_and_unfreeze(self) -> None:
        st = get_contest_standings(self.contest_id, self.repo)
        self.assertFalse(st["frozen"])
        self.assertEqual(len(st["rows"]), 2)

        frozen_st = freeze_contest_standings(self.contest_id, self.repo)
        self.assertTrue(frozen_st["frozen"])

        contest_details = get_contest_details(self.contest_id, self.repo)
        self.assertTrue(contest_details["isFrozen"])

        current_st = get_contest_standings(self.contest_id, self.repo)
        self.assertTrue(current_st["frozen"])

        unfrozen_st = unfreeze_contest_standings(self.contest_id, self.repo)
        self.assertFalse(unfrozen_st["frozen"])

        contest_details_unfrozen = get_contest_details(self.contest_id, self.repo)
        self.assertFalse(contest_details_unfrozen["isFrozen"])

    def test_standings_connected_to_contest_submissions(self) -> None:
        sub1 = SubmissionAttempt(
            submission_id=UUID("00000000-0000-0000-0000-000000000101"),
            contest_id=self.contest_id,
            team_id=self.team1.team_id,
            problem_id=self.prob1.problem_id,
            status=SubmissionStatus.COMPLETED,
            verdict=Verdict.WRONG_ANSWER,
            submitted_at=make_utc("2026-10-15T10:10:00Z"),
        )
        sub2 = SubmissionAttempt(
            submission_id=UUID("00000000-0000-0000-0000-000000000102"),
            contest_id=self.contest_id,
            team_id=self.team1.team_id,
            problem_id=self.prob1.problem_id,
            status=SubmissionStatus.COMPLETED,
            verdict=Verdict.ACCEPTED,
            submitted_at=make_utc("2026-10-15T10:25:00Z"),
        )
        self.repo.add_submission(sub1)
        self.repo.add_submission(sub2)
        set_domain_repository(self.repo)

        st = get_contest_standings(self.contest_id, self.repo)
        self.assertEqual(st["rows"][0]["teamId"], str(self.team1.team_id))
        self.assertEqual(st["rows"][0]["solved"], 1)
        self.assertEqual(st["rows"][0]["penalty"], 45)

    def test_standings_after_contest_rebalanced_between_shards(self) -> None:
        shard_0 = InMemoryDomainRepository(
            contests=[self.contest],
            teams=[self.team1, self.team2],
            problems=[self.prob1, self.prob2],
            submissions=[
                SubmissionAttempt(
                    submission_id=UUID("00000000-0000-0000-0000-000000000201"),
                    contest_id=self.contest_id,
                    team_id=self.team2.team_id,
                    problem_id=self.prob2.problem_id,
                    status=SubmissionStatus.COMPLETED,
                    verdict=Verdict.ACCEPTED,
                    submitted_at=make_utc("2026-10-15T10:15:00Z"),
                )
            ],
        )
        shard_1 = InMemoryDomainRepository()
        sharded_repo = ShardedDomainRepository(
            shards={0: shard_0, 1: shard_1},
            shard_selector=lambda _cid: 0,
        )
        set_domain_repository(sharded_repo)

        before_migration = get_contest_standings(self.contest_id, sharded_repo)
        self.assertEqual(before_migration["rows"][0]["teamId"], str(self.team2.team_id))
        self.assertEqual(before_migration["rows"][0]["solved"], 1)
        self.assertEqual(before_migration["rows"][0]["penalty"], 15)

        contest_on_shard_0 = shard_0.get_contest(self.contest_id)
        if contest_on_shard_0 is not None:
            shard_1.add_contest(contest_on_shard_0)
        for team in shard_0.list_teams(self.contest_id):
            shard_1.add_team(team)
        for prob in shard_0.list_problems(self.contest_id):
            shard_1.add_problem(prob)
        for sub in shard_0.list_submissions(self.contest_id):
            shard_1.add_submission(sub)
        saved_st = shard_0.get_standings(self.contest_id)
        if saved_st is not None:
            shard_1.save_standings(saved_st)

        shard_0._contests.pop(self.contest_id, None)
        shard_0._teams.pop(self.contest_id, None)
        shard_0._problems.pop(self.contest_id, None)
        shard_0._submissions.pop(self.contest_id, None)
        shard_0._standings.pop(self.contest_id, None)
        sharded_repo.set_shard_selector(lambda _cid: 1)

        after_migration = get_contest_standings(self.contest_id, sharded_repo)
        self.assertEqual(after_migration, before_migration)
        self.assertEqual(len(list_contest_teams(self.contest_id, sharded_repo)), 2)
        self.assertEqual(len(list_contest_problems(self.contest_id, sharded_repo)), 2)

    def test_two_api_instances_and_restart_return_identical_standings(self) -> None:
        self.assertFalse(hasattr(contests_module, "_active_standings_services"))

        sub = SubmissionAttempt(
            submission_id=UUID("00000000-0000-0000-0000-000000000301"),
            contest_id=self.contest_id,
            team_id=self.team1.team_id,
            problem_id=self.prob1.problem_id,
            status=SubmissionStatus.COMPLETED,
            verdict=Verdict.ACCEPTED,
            submitted_at=make_utc("2026-10-15T10:12:00Z"),
        )
        self.repo.add_submission(sub)
        recalculate_contest(self.contest_id, self.repo)

        first_instance_view = get_contest_standings(self.contest_id, self.repo)
        reloaded_module = importlib.reload(contests_module)
        second_instance_view = reloaded_module.get_contest_standings(
            self.contest_id, self.repo
        )

        self.assertEqual(first_instance_view, second_instance_view)
        self.assertEqual(second_instance_view["rows"][0]["solved"], 1)
        self.assertEqual(second_instance_view["rows"][0]["penalty"], 12)

    def test_freeze_blocks_public_updates_and_unfreeze_reveals_all_verdicts(
        self,
    ) -> None:
        unknown_id = UUID("00000000-0000-0000-0000-999999999999")
        with self.assertRaises(ApiError) as freeze_404:
            freeze_contest_standings(unknown_id, self.repo)
        self.assertEqual(freeze_404.exception.http_status, 404)
        self.assertEqual(freeze_404.exception.code, ErrorCode.CONTEST_NOT_FOUND)

        with self.assertRaises(ApiError) as unfreeze_404:
            unfreeze_contest_standings(unknown_id, self.repo)
        self.assertEqual(unfreeze_404.exception.http_status, 404)
        self.assertEqual(unfreeze_404.exception.code, ErrorCode.CONTEST_NOT_FOUND)

        sub_before_freeze = SubmissionAttempt(
            submission_id=UUID("00000000-0000-0000-0000-000000000401"),
            contest_id=self.contest_id,
            team_id=self.team1.team_id,
            problem_id=self.prob1.problem_id,
            status=SubmissionStatus.COMPLETED,
            verdict=Verdict.ACCEPTED,
            submitted_at=make_utc("2026-10-15T10:10:00Z"),
        )
        self.repo.add_submission(sub_before_freeze)
        recalculate_contest(self.contest_id, self.repo)

        frozen_snapshot = freeze_contest_standings(self.contest_id, self.repo)
        self.assertTrue(frozen_snapshot["frozen"])

        sub_during_freeze = SubmissionAttempt(
            submission_id=UUID("00000000-0000-0000-0000-000000000402"),
            contest_id=self.contest_id,
            team_id=self.team2.team_id,
            problem_id=self.prob2.problem_id,
            status=SubmissionStatus.COMPLETED,
            verdict=Verdict.ACCEPTED,
            submitted_at=make_utc("2026-10-15T10:30:00Z"),
        )
        self.repo.add_submission(sub_during_freeze)
        recalculate_contest(self.contest_id, self.repo)

        public_during_freeze = get_contest_standings(self.contest_id, self.repo)
        self.assertEqual(public_during_freeze, frozen_snapshot)
        repeated_freeze = freeze_contest_standings(self.contest_id, self.repo)
        self.assertEqual(repeated_freeze, frozen_snapshot)

        stored_subs = self.repo.list_submissions(self.contest_id)
        self.assertEqual(len(stored_subs), 2)
        self.assertEqual(stored_subs[1].verdict, Verdict.ACCEPTED)

        unfrozen = unfreeze_contest_standings(self.contest_id, self.repo)
        self.assertFalse(unfrozen["frozen"])
        by_team = {row["teamId"]: row for row in unfrozen["rows"]}
        self.assertEqual(by_team[str(self.team1.team_id)]["solved"], 1)
        self.assertEqual(by_team[str(self.team2.team_id)]["solved"], 1)
        self.assertEqual(by_team[str(self.team2.team_id)]["penalty"], 30)

    def test_migrating_contest_and_unavailable_storage_return_503(self) -> None:
        migrating_id = UUID("44444444-4444-4444-4444-444444444444")
        migrating_contest = Contest(
            contest_id=migrating_id,
            name="Migrating Contest",
            starts_at=make_utc("2026-10-15T10:00:00Z"),
            ends_at=make_utc("2026-10-15T15:00:00Z"),
            migration_state="MIGRATING",
        )
        self.repo.add_contest(migrating_contest)
        self.repo.add_team(
            Team(UUID("dddd4444-4444-4444-4444-444444444444"), migrating_id, "Delta")
        )

        for action in (
            lambda: get_contest_standings(migrating_id, self.repo),
            lambda: freeze_contest_standings(migrating_id, self.repo),
            lambda: unfreeze_contest_standings(migrating_id, self.repo),
        ):
            with self.assertRaises(ApiError) as ctx:
                action()
            self.assertEqual(ctx.exception.http_status, 503)
            self.assertEqual(ctx.exception.code, ErrorCode.TEMPORARILY_UNAVAILABLE)

        class UnavailableRepository(InMemoryDomainRepository):
            def list_contests(self) -> list[Contest]:
                raise StorageUnavailableError("shard offline")

        with self.assertRaises(ApiError) as unavailable_ctx:
            list_contests(UnavailableRepository())
        self.assertEqual(unavailable_ctx.exception.http_status, 503)
        self.assertEqual(
            unavailable_ctx.exception.code, ErrorCode.TEMPORARILY_UNAVAILABLE
        )

    def test_contest_state_and_404_for_unknown_contest(self) -> None:
        now = datetime.now(UTC)
        upcoming = Contest(
            contest_id=UUID("66666666-6666-6666-6666-666666666661"),
            name="Upcoming",
            starts_at=now + timedelta(hours=1),
            ends_at=now + timedelta(hours=6),
        )
        opened = Contest(
            contest_id=UUID("66666666-6666-6666-6666-666666666662"),
            name="Open",
            starts_at=now - timedelta(hours=1),
            ends_at=now + timedelta(hours=4),
        )
        finished = Contest(
            contest_id=UUID("66666666-6666-6666-6666-666666666663"),
            name="Finished",
            starts_at=now - timedelta(hours=6),
            ends_at=now - timedelta(hours=1),
        )
        repo = InMemoryDomainRepository(contests=[upcoming, opened, finished])

        listed = {c["contestId"]: c["state"] for c in list_contests(repo)}
        self.assertEqual(listed[str(upcoming.contest_id)], "upcoming")
        self.assertEqual(listed[str(opened.contest_id)], "open")
        self.assertEqual(listed[str(finished.contest_id)], "finished")
        self.assertEqual(get_contest_details(opened.contest_id, repo)["state"], "open")

        unknown_id = UUID("00000000-0000-0000-0000-999999999999")
        for call in (
            lambda: get_contest_details(unknown_id, repo),
            lambda: list_contest_teams(unknown_id, repo),
            lambda: list_contest_problems(unknown_id, repo),
            lambda: get_contest_standings(unknown_id, repo),
            lambda: freeze_contest_standings(unknown_id, repo),
            lambda: unfreeze_contest_standings(unknown_id, repo),
        ):
            with self.assertRaises(ApiError) as ctx:
                call()
            self.assertEqual(ctx.exception.http_status, 404)
            self.assertEqual(ctx.exception.code, ErrorCode.CONTEST_NOT_FOUND)

    def test_list_contests_survives_single_shard_outage_and_returns_503_if_all_down(
        self,
    ) -> None:
        class DownShardRepository(InMemoryDomainRepository):
            def get_contest(self, contest_id: UUID) -> Contest | None:
                raise StorageUnavailableError("shard 1 down")

            def list_contests(self) -> list[Contest]:
                raise StorageUnavailableError("shard 1 down")

        shard_0 = InMemoryDomainRepository(contests=[self.contest])
        shard_1_down = DownShardRepository()

        partial_outage_repo = ShardedDomainRepository(
            shards={0: shard_0, 1: shard_1_down},
            shard_selector=lambda _cid: 0,
        )
        contests_list = list_contests(partial_outage_repo)
        self.assertEqual(len(contests_list), 1)
        self.assertEqual(contests_list[0]["contestId"], str(self.contest_id))

        down_contest_id = UUID("77777777-7777-7777-7777-777777777777")
        partial_for_down_contest = ShardedDomainRepository(
            shards={0: shard_0, 1: shard_1_down},
            shard_selector=lambda _cid: 1,
        )
        with self.assertRaises(ApiError) as down_contest_ctx:
            get_contest_details(down_contest_id, partial_for_down_contest)
        self.assertEqual(down_contest_ctx.exception.http_status, 503)
        self.assertEqual(
            down_contest_ctx.exception.code, ErrorCode.TEMPORARILY_UNAVAILABLE
        )

        all_down_repo = ShardedDomainRepository(
            shards={0: DownShardRepository(), 1: DownShardRepository()},
            shard_selector=lambda _cid: 0,
        )
        with self.assertRaises(ApiError) as all_down_ctx:
            list_contests(all_down_repo)
        self.assertEqual(all_down_ctx.exception.http_status, 503)
        self.assertEqual(all_down_ctx.exception.code, ErrorCode.TEMPORARILY_UNAVAILABLE)
