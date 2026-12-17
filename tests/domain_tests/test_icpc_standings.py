from __future__ import annotations

import json
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from domain.models import (
    Contest,
    Problem,
    SubmissionAttempt,
    SubmissionStatus,
    Team,
    Verdict,
)
from domain.repository import ContestMigratingError, InMemoryDomainRepository
from domain.scoring import (
    compute_problem_result,
    compute_standings,
)
from domain.standings_service import StandingsService, recalculate_contest

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "standings"


def parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


class TestIcpcScoring(unittest.TestCase):
    def test_first_accepted_calculates_penalty_and_ignores_subsequent_attempts(
        self,
    ) -> None:
        starts_at = parse_iso("2026-10-15T10:00:00Z")
        prob_id = UUID("aaaa0000-0000-0000-0000-000000000000")
        team_id = UUID("aaaa1111-1111-1111-1111-111111111111")
        contest_id = UUID("11111111-1111-1111-1111-111111111111")

        attempts = [
            SubmissionAttempt(
                submission_id=UUID("00000000-0000-0000-0000-000000000001"),
                contest_id=contest_id,
                team_id=team_id,
                problem_id=prob_id,
                status=SubmissionStatus.COMPLETED,
                verdict=Verdict.WRONG_ANSWER,
                submitted_at=parse_iso("2026-10-15T10:10:00Z"),
            ),
            SubmissionAttempt(
                submission_id=UUID("00000000-0000-0000-0000-000000000002"),
                contest_id=contest_id,
                team_id=team_id,
                problem_id=prob_id,
                status=SubmissionStatus.COMPLETED,
                verdict=Verdict.TIME_LIMIT_EXCEEDED,
                submitted_at=parse_iso("2026-10-15T10:20:00Z"),
            ),
            SubmissionAttempt(
                submission_id=UUID("00000000-0000-0000-0000-000000000003"),
                contest_id=contest_id,
                team_id=team_id,
                problem_id=prob_id,
                status=SubmissionStatus.COMPLETED,
                verdict=Verdict.COMPILATION_ERROR,
                submitted_at=parse_iso("2026-10-15T10:30:00Z"),
            ),
            SubmissionAttempt(
                submission_id=UUID("00000000-0000-0000-0000-000000000004"),
                contest_id=contest_id,
                team_id=team_id,
                problem_id=prob_id,
                status=SubmissionStatus.COMPLETED,
                verdict=Verdict.SYSTEM_ERROR,
                submitted_at=parse_iso("2026-10-15T10:40:00Z"),
            ),
            SubmissionAttempt(
                submission_id=UUID("00000000-0000-0000-0000-000000000005"),
                contest_id=contest_id,
                team_id=team_id,
                problem_id=prob_id,
                status=SubmissionStatus.COMPLETED,
                verdict=Verdict.ACCEPTED,
                submitted_at=parse_iso("2026-10-15T10:50:00Z"),
            ),
            SubmissionAttempt(
                submission_id=UUID("00000000-0000-0000-0000-000000000006"),
                contest_id=contest_id,
                team_id=team_id,
                problem_id=prob_id,
                status=SubmissionStatus.COMPLETED,
                verdict=Verdict.WRONG_ANSWER,
                submitted_at=parse_iso("2026-10-15T10:55:00Z"),
            ),
        ]

        res = compute_problem_result(prob_id, attempts, starts_at)

        self.assertTrue(res.accepted)
        self.assertEqual(res.accepted_at, parse_iso("2026-10-15T10:50:00Z"))
        self.assertEqual(res.attempts, 3)
        self.assertEqual(res.penalty, 90)

    def test_unaccepted_problem_has_zero_penalty(self) -> None:
        starts_at = parse_iso("2026-10-15T10:00:00Z")
        prob_id = UUID("aaaa0000-0000-0000-0000-000000000000")
        team_id = UUID("cccc3333-3333-3333-3333-333333333333")
        contest_id = UUID("11111111-1111-1111-1111-111111111111")

        attempts = [
            SubmissionAttempt(
                submission_id=UUID(f"00000000-0000-0000-0000-00000000000{i}"),
                contest_id=contest_id,
                team_id=team_id,
                problem_id=prob_id,
                status=SubmissionStatus.COMPLETED,
                verdict=Verdict.WRONG_ANSWER,
                submitted_at=parse_iso(f"2026-10-15T10:0{i}:00Z"),
            )
            for i in range(1, 6)
        ]

        res = compute_problem_result(prob_id, attempts, starts_at)

        self.assertFalse(res.accepted)
        self.assertIsNone(res.accepted_at)
        self.assertEqual(res.attempts, 5)
        self.assertEqual(res.penalty, 0)


class TestFixturesValidation(unittest.TestCase):
    def test_standings_normal_matches_fixture(self) -> None:
        fixture_path = FIXTURES_DIR / "standings-normal.json"
        with open(fixture_path, "r", encoding="utf-8") as f:
            expected_json = json.load(f)

        contest = Contest(
            contest_id=UUID(expected_json["contestId"]),
            name="ICPC Practice",
            starts_at=parse_iso("2026-10-15T10:00:00Z"),
            ends_at=parse_iso("2026-10-15T15:00:00Z"),
            is_frozen=False,
        )

        prob_a = Problem(
            problem_id=UUID("aaaa0000-0000-0000-0000-000000000000"),
            contest_id=contest.contest_id,
            code="A",
            title="Problem A",
        )
        prob_b = Problem(
            problem_id=UUID("bbbb0000-0000-0000-0000-000000000000"),
            contest_id=contest.contest_id,
            code="B",
            title="Problem B",
        )
        problems = [prob_a, prob_b]

        team_a = Team(
            UUID("aaaa1111-1111-1111-1111-111111111111"), contest.contest_id, "Team A"
        )
        team_b = Team(
            UUID("bbbb2222-2222-2222-2222-222222222222"), contest.contest_id, "Team B"
        )
        team_c = Team(
            UUID("cccc3333-3333-3333-3333-333333333333"), contest.contest_id, "Team C"
        )
        teams = [team_a, team_b, team_c]

        attempts_by_team: dict[UUID, list[SubmissionAttempt]] = {
            team_a.team_id: [
                SubmissionAttempt(
                    UUID("00000000-0000-0000-0000-0000000000a1"),
                    contest.contest_id,
                    team_a.team_id,
                    prob_a.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.ACCEPTED,
                    parse_iso("2026-10-15T10:10:00Z"),
                ),
                SubmissionAttempt(
                    UUID("00000000-0000-0000-0000-0000000000b1"),
                    contest.contest_id,
                    team_a.team_id,
                    prob_b.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.WRONG_ANSWER,
                    parse_iso("2026-10-15T10:20:00Z"),
                ),
                SubmissionAttempt(
                    UUID("00000000-0000-0000-0000-0000000000b2"),
                    contest.contest_id,
                    team_a.team_id,
                    prob_b.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.WRONG_ANSWER,
                    parse_iso("2026-10-15T10:30:00Z"),
                ),
                SubmissionAttempt(
                    UUID("00000000-0000-0000-0000-0000000000b3"),
                    contest.contest_id,
                    team_a.team_id,
                    prob_b.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.ACCEPTED,
                    parse_iso("2026-10-15T10:50:00Z"),
                ),
            ],
            team_b.team_id: [
                SubmissionAttempt(
                    UUID("00000000-0000-0000-0000-000000000ba1"),
                    contest.contest_id,
                    team_b.team_id,
                    prob_a.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.WRONG_ANSWER,
                    parse_iso("2026-10-15T10:05:00Z"),
                ),
                SubmissionAttempt(
                    UUID("00000000-0000-0000-0000-000000000ba2"),
                    contest.contest_id,
                    team_b.team_id,
                    prob_a.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.ACCEPTED,
                    parse_iso("2026-10-15T10:10:00Z"),
                ),
                SubmissionAttempt(
                    UUID("00000000-0000-0000-0000-000000000bb1"),
                    contest.contest_id,
                    team_b.team_id,
                    prob_b.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.WRONG_ANSWER,
                    parse_iso("2026-10-15T10:15:00Z"),
                ),
            ],
            team_c.team_id: [
                SubmissionAttempt(
                    UUID(f"00000000-0000-0000-0000-0000000000c{i}"),
                    contest.contest_id,
                    team_c.team_id,
                    prob_a.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.WRONG_ANSWER,
                    parse_iso(f"2026-10-15T10:0{i}:00Z"),
                )
                for i in range(1, 6)
            ],
        }

        standings = compute_standings(
            contest=contest,
            teams=teams,
            problems=problems,
            attempts_by_team=attempts_by_team,
            frozen=False,
            include_team_names=False,
            filter_problems_with_no_attempts=True,
        )

        self.assertEqual(standings.to_dict(), expected_json)

    def test_standings_tie_break_matches_fixture(self) -> None:
        fixture_path = FIXTURES_DIR / "standings-tie-break.json"
        with open(fixture_path, "r", encoding="utf-8") as f:
            expected_json = json.load(f)

        contest = Contest(
            contest_id=UUID(expected_json["contestId"]),
            name="ICPC Tie Break",
            starts_at=parse_iso("2026-10-15T10:00:00Z"),
            ends_at=parse_iso("2026-10-15T15:00:00Z"),
            is_frozen=False,
        )

        prob_a = Problem(
            problem_id=UUID("aaaa0000-0000-0000-0000-000000000000"),
            contest_id=contest.contest_id,
            code="A",
            title="Problem A",
        )
        prob_b = Problem(
            problem_id=UUID("bbbb0000-0000-0000-0000-000000000000"),
            contest_id=contest.contest_id,
            code="B",
            title="Problem B",
        )
        problems = [prob_a, prob_b]

        team_b = Team(
            UUID("bbbb2222-2222-2222-2222-222222222222"), contest.contest_id, "Team B"
        )
        team_a = Team(
            UUID("aaaa1111-1111-1111-1111-111111111111"), contest.contest_id, "Team A"
        )
        teams = [team_a, team_b]

        attempts_by_team: dict[UUID, list[SubmissionAttempt]] = {
            team_b.team_id: [
                SubmissionAttempt(
                    UUID("00000000-0000-0000-0000-0000000000b1"),
                    contest.contest_id,
                    team_b.team_id,
                    prob_a.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.ACCEPTED,
                    parse_iso("2026-10-15T10:20:00Z"),
                ),
                SubmissionAttempt(
                    UUID("00000000-0000-0000-0000-0000000000b2"),
                    contest.contest_id,
                    team_b.team_id,
                    prob_b.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.ACCEPTED,
                    parse_iso("2026-10-15T10:50:00Z"),
                ),
            ],
            team_a.team_id: [
                SubmissionAttempt(
                    UUID("00000000-0000-0000-0000-0000000000a1"),
                    contest.contest_id,
                    team_a.team_id,
                    prob_a.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.WRONG_ANSWER,
                    parse_iso("2026-10-15T10:05:00Z"),
                ),
                SubmissionAttempt(
                    UUID("00000000-0000-0000-0000-0000000000a2"),
                    contest.contest_id,
                    team_a.team_id,
                    prob_a.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.ACCEPTED,
                    parse_iso("2026-10-15T10:10:00Z"),
                ),
                SubmissionAttempt(
                    UUID("00000000-0000-0000-0000-0000000000a3"),
                    contest.contest_id,
                    team_a.team_id,
                    prob_b.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.ACCEPTED,
                    parse_iso("2026-10-15T11:00:00Z"),
                ),
            ],
        }

        standings = compute_standings(
            contest=contest,
            teams=teams,
            problems=problems,
            attempts_by_team=attempts_by_team,
            frozen=False,
            include_team_names=False,
        )

        self.assertEqual(standings.to_dict(), expected_json)
        self.assertEqual(standings.rows[0].team_id, team_b.team_id)
        self.assertEqual(standings.rows[0].rank, 1)
        self.assertEqual(standings.rows[1].team_id, team_a.team_id)
        self.assertEqual(standings.rows[1].rank, 2)

    def test_standings_frozen_matches_fixture_and_service_lifecycle(self) -> None:
        fixture_path = FIXTURES_DIR / "standings-frozen.json"
        with open(fixture_path, "r", encoding="utf-8") as f:
            frozen_fixture_json = json.load(f)

        contest = Contest(
            contest_id=UUID(frozen_fixture_json["contestId"]),
            name="ICPC Freeze Test",
            starts_at=parse_iso("2026-10-15T10:00:00Z"),
            ends_at=parse_iso("2026-10-15T15:00:00Z"),
            is_frozen=False,
        )
        prob_b = Problem(
            problem_id=UUID("bbbb0000-0000-0000-0000-000000000000"),
            contest_id=contest.contest_id,
            code="B",
            title="Problem B",
        )
        problems = [prob_b]

        team_c = Team(
            UUID("cccc3333-3333-3333-3333-333333333333"), contest.contest_id, "Team C"
        )
        team_a = Team(
            UUID("aaaa1111-1111-1111-1111-111111111111"), contest.contest_id, "Team A"
        )
        teams = [team_c, team_a]

        initial_attempts = [
            SubmissionAttempt(
                UUID("00000000-0000-0000-0000-0000000000c1"),
                contest.contest_id,
                team_c.team_id,
                prob_b.problem_id,
                SubmissionStatus.COMPLETED,
                Verdict.ACCEPTED,
                parse_iso("2026-10-15T10:50:00Z"),
            ),
            SubmissionAttempt(
                UUID("00000000-0000-0000-0000-0000000000a1"),
                contest.contest_id,
                team_a.team_id,
                prob_b.problem_id,
                SubmissionStatus.COMPLETED,
                Verdict.WRONG_ANSWER,
                parse_iso("2026-10-15T10:45:00Z"),
            ),
        ]

        service = StandingsService(
            contest=contest,
            teams=teams,
            problems=problems,
            initial_attempts=initial_attempts,
            is_frozen=False,
            include_team_names=False,
        )

        service.freeze()
        frozen_public = service.get_standings()
        self.assertEqual(frozen_public.to_dict(), frozen_fixture_json)

        new_event_id = UUID("eeee0000-0000-0000-0000-000000000001")
        new_sub_id = UUID("00000000-0000-0000-0000-0000000000a2")
        applied = service.apply_verdict_event(
            event_id=new_event_id,
            submission_id=new_sub_id,
            team_id=team_a.team_id,
            problem_id=prob_b.problem_id,
            verdict=Verdict.ACCEPTED,
            submitted_at=parse_iso("2026-10-15T11:20:00Z"),
        )
        self.assertTrue(applied)
        self.assertEqual(service.get_standings().to_dict(), frozen_fixture_json)

        duplicate_applied = service.apply_verdict_event(
            event_id=new_event_id,
            submission_id=new_sub_id,
            team_id=team_a.team_id,
            problem_id=prob_b.problem_id,
            verdict=Verdict.ACCEPTED,
            submitted_at=parse_iso("2026-10-15T11:20:00Z"),
        )
        self.assertFalse(duplicate_applied)
        self.assertEqual(len(service.attempts), 3)

        unfrozen_standings = service.unfreeze()
        self.assertFalse(unfrozen_standings.frozen)
        team_a_row = next(
            r for r in unfrozen_standings.rows if r.team_id == team_a.team_id
        )
        self.assertEqual(team_a_row.solved, 1)
        self.assertEqual(team_a_row.penalty, 100)
        self.assertEqual(team_a_row.rank, 2)


class TestSeedBenchmarkAndConcurrency(unittest.TestCase):
    def test_equal_solved_and_penalty_share_rank_and_sort_by_team_name(self) -> None:
        contest_id = UUID("11111111-1111-1111-1111-111111111111")
        starts_at = parse_iso("2026-10-15T10:00:00Z")
        contest = Contest(
            contest_id=contest_id,
            name="Equal Tie Break",
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=5),
        )
        prob_a = Problem(
            UUID("aaaa0000-0000-0000-0000-000000000000"), contest_id, "A", "Problem A"
        )
        team_zeta = Team(
            UUID("00000000-0000-0000-0000-000000000001"), contest_id, "Zeta"
        )
        team_alpha = Team(
            UUID("00000000-0000-0000-0000-000000000009"), contest_id, "Alpha"
        )
        team_beta = Team(
            UUID("00000000-0000-0000-0000-000000000005"), contest_id, "Beta"
        )

        attempts_by_team = {
            team_zeta.team_id: [
                SubmissionAttempt(
                    UUID("00000000-0000-0000-0000-000000000101"),
                    contest_id,
                    team_zeta.team_id,
                    prob_a.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.ACCEPTED,
                    starts_at + timedelta(minutes=30),
                )
            ],
            team_alpha.team_id: [
                SubmissionAttempt(
                    UUID("00000000-0000-0000-0000-000000000102"),
                    contest_id,
                    team_alpha.team_id,
                    prob_a.problem_id,
                    SubmissionStatus.COMPLETED,
                    Verdict.ACCEPTED,
                    starts_at + timedelta(minutes=30),
                )
            ],
            team_beta.team_id: [],
        }

        standings = compute_standings(
            contest=contest,
            teams=[team_zeta, team_beta, team_alpha],
            problems=[prob_a],
            attempts_by_team=attempts_by_team,
        )

        self.assertEqual(
            [r.team_name for r in standings.rows], ["Alpha", "Zeta", "Beta"]
        )
        self.assertEqual([r.rank for r in standings.rows], [1, 1, 3])

    def test_seed_demo_contest_matches_dod_benchmark(self) -> None:
        from storage.seed import seed_ids

        try:
            from storage.seed import seed

            starts_at = seed.CONTEST_STARTS_AT
            ends_at = seed.CONTEST_ENDS_AT
            submissions = [
                SubmissionAttempt(
                    submission_id=seed_ids.submission_id_for(item.name),
                    contest_id=seed_ids.CONTEST_ID,
                    team_id=item.team_id,
                    problem_id=item.problem_id,
                    status=SubmissionStatus(item.status.value),
                    verdict=Verdict(item.verdict.value)
                    if item.verdict is not None
                    else None,
                    submitted_at=starts_at
                    + timedelta(minutes=item.minutes_after_start),
                )
                for item in seed.SEED_SUBMISSIONS
            ]
        except ImportError:
            starts_at = parse_iso("2026-10-16T09:00:00Z")
            ends_at = parse_iso("2026-10-16T14:00:00Z")
            seed_rows = [
                (
                    "s1",
                    seed_ids.TEAM_ALPHA_ID,
                    seed_ids.PROBLEM_A_ID,
                    12,
                    SubmissionStatus.COMPLETED,
                    Verdict.ACCEPTED,
                ),
                (
                    "s2",
                    seed_ids.TEAM_BETA_ID,
                    seed_ids.PROBLEM_A_ID,
                    20,
                    SubmissionStatus.COMPLETED,
                    Verdict.WRONG_ANSWER,
                ),
                (
                    "s3",
                    seed_ids.TEAM_BETA_ID,
                    seed_ids.PROBLEM_A_ID,
                    45,
                    SubmissionStatus.COMPLETED,
                    Verdict.ACCEPTED,
                ),
                (
                    "s4",
                    seed_ids.TEAM_ALPHA_ID,
                    seed_ids.PROBLEM_B_ID,
                    65,
                    SubmissionStatus.COMPLETED,
                    Verdict.TIME_LIMIT_EXCEEDED,
                ),
                (
                    "s5",
                    seed_ids.TEAM_ALPHA_ID,
                    seed_ids.PROBLEM_B_ID,
                    80,
                    SubmissionStatus.SYSTEM_ERROR,
                    None,
                ),
                (
                    "s6",
                    seed_ids.TEAM_ALPHA_ID,
                    seed_ids.PROBLEM_B_ID,
                    90,
                    SubmissionStatus.PROCESSING,
                    None,
                ),
                (
                    "s7",
                    seed_ids.TEAM_BETA_ID,
                    seed_ids.PROBLEM_B_ID,
                    100,
                    SubmissionStatus.QUEUED,
                    None,
                ),
            ]
            submissions = [
                SubmissionAttempt(
                    submission_id=seed_ids.submission_id_for(name),
                    contest_id=seed_ids.CONTEST_ID,
                    team_id=team_id,
                    problem_id=problem_id,
                    status=status,
                    verdict=verdict,
                    submitted_at=starts_at + timedelta(minutes=minutes),
                )
                for name, team_id, problem_id, minutes, status, verdict in seed_rows
            ]

        contest = Contest(
            contest_id=seed_ids.CONTEST_ID,
            name="VERDICT Demo Contest",
            starts_at=starts_at,
            ends_at=ends_at,
            is_frozen=False,
        )
        teams = [
            Team(seed_ids.TEAM_ALPHA_ID, seed_ids.CONTEST_ID, "Alpha"),
            Team(seed_ids.TEAM_BETA_ID, seed_ids.CONTEST_ID, "Beta"),
        ]
        problems = [
            Problem(
                seed_ids.PROBLEM_A_ID, seed_ids.CONTEST_ID, "A", "Sum of Two Numbers"
            ),
            Problem(seed_ids.PROBLEM_B_ID, seed_ids.CONTEST_ID, "B", "Shortest Path"),
        ]

        repo = InMemoryDomainRepository(
            contests=[contest],
            teams=teams,
            problems=problems,
            submissions=submissions,
        )

        standings = recalculate_contest(seed_ids.CONTEST_ID, repo)
        self.assertEqual(len(standings.rows), 2)
        self.assertEqual(standings.rows[0].team_name, "Alpha")
        self.assertEqual(standings.rows[0].rank, 1)
        self.assertEqual(standings.rows[0].solved, 1)
        self.assertEqual(standings.rows[0].penalty, 12)
        self.assertEqual(standings.rows[1].team_name, "Beta")
        self.assertEqual(standings.rows[1].rank, 2)
        self.assertEqual(standings.rows[1].solved, 1)
        self.assertEqual(standings.rows[1].penalty, 65)

    def test_recalculate_contest_raises_on_migrating_contest(self) -> None:
        contest_id = UUID("22222222-2222-2222-2222-222222222222")
        starts_at = parse_iso("2026-10-15T10:00:00Z")
        contest = Contest(
            contest_id=contest_id,
            name="Migrating Contest",
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=5),
            migration_state="MIGRATING",
        )
        repo = InMemoryDomainRepository(contests=[contest])

        with self.assertRaises(ContestMigratingError):
            recalculate_contest(contest_id, repo)

    def test_recalculate_contest_concurrent_threads_match_fresh_calculation(
        self,
    ) -> None:
        contest_id = UUID("33333333-3333-3333-3333-333333333333")
        starts_at = parse_iso("2026-10-15T10:00:00Z")
        contest = Contest(
            contest_id=contest_id,
            name="Concurrent Contest",
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=5),
        )
        team_a = Team(UUID("aaaa1111-1111-1111-1111-111111111111"), contest_id, "Alpha")
        team_b = Team(UUID("bbbb2222-2222-2222-2222-222222222222"), contest_id, "Beta")
        prob_a = Problem(
            UUID("aaaa0000-0000-0000-0000-000000000000"), contest_id, "A", "Problem A"
        )
        prob_b = Problem(
            UUID("bbbb0000-0000-0000-0000-000000000000"), contest_id, "B", "Problem B"
        )

        submissions = [
            SubmissionAttempt(
                UUID("00000000-0000-0000-0000-000000000301"),
                contest_id,
                team_a.team_id,
                prob_a.problem_id,
                SubmissionStatus.COMPLETED,
                Verdict.WRONG_ANSWER,
                starts_at + timedelta(minutes=10),
            ),
            SubmissionAttempt(
                UUID("00000000-0000-0000-0000-000000000302"),
                contest_id,
                team_a.team_id,
                prob_a.problem_id,
                SubmissionStatus.COMPLETED,
                Verdict.ACCEPTED,
                starts_at + timedelta(minutes=25),
            ),
            SubmissionAttempt(
                UUID("00000000-0000-0000-0000-000000000303"),
                contest_id,
                team_b.team_id,
                prob_a.problem_id,
                SubmissionStatus.COMPLETED,
                Verdict.ACCEPTED,
                starts_at + timedelta(minutes=15),
            ),
            SubmissionAttempt(
                UUID("00000000-0000-0000-0000-000000000304"),
                contest_id,
                team_b.team_id,
                prob_b.problem_id,
                SubmissionStatus.COMPLETED,
                Verdict.ACCEPTED,
                starts_at + timedelta(minutes=40),
            ),
        ]

        repo = InMemoryDomainRepository(
            contests=[contest],
            teams=[team_a, team_b],
            problems=[prob_a, prob_b],
            submissions=submissions,
        )

        barrier = threading.Barrier(2)
        errors: list[Exception] = []

        def worker() -> None:
            try:
                barrier.wait()
                for _ in range(20):
                    recalculate_contest(contest_id, repo)
            except (
                AssertionError,
                LookupError,
                RuntimeError,
                TypeError,
                ValueError,
            ) as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(errors, [])

        saved = repo.get_standings(contest_id)
        self.assertIsNotNone(saved)
        fresh = compute_standings(
            contest=contest,
            teams=[team_a, team_b],
            problems=[prob_a, prob_b],
            attempts_by_team={
                team_a.team_id: [s for s in submissions if s.team_id == team_a.team_id],
                team_b.team_id: [s for s in submissions if s.team_id == team_b.team_id],
            },
        )
        self.assertEqual(saved.to_dict(), fresh.to_dict())
