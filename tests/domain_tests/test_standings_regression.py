from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from uuid import UUID

from domain.models import (
    Contest,
    Problem,
    SubmissionAttempt,
    SubmissionStatus,
    Team,
    Verdict,
)
from domain.repository import InMemoryDomainRepository
from domain.standings_service import StandingsService, recalculate_contest

STARTS_AT = datetime(2026, 10, 16, 9, 0, tzinfo=UTC)
ENDS_AT = datetime(2026, 10, 16, 14, 0, tzinfo=UTC)


class TestStandingsRegressionAndRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self.contest_id = UUID("55555555-5555-5555-5555-555555555555")
        self.contest = Contest(
            contest_id=self.contest_id,
            name="Regression Round",
            starts_at=STARTS_AT,
            ends_at=ENDS_AT,
        )
        self.alpha = Team(
            UUID("aaaa1111-1111-1111-1111-111111111111"), self.contest_id, "Alpha"
        )
        self.beta = Team(
            UUID("bbbb2222-2222-2222-2222-222222222222"), self.contest_id, "Beta"
        )
        self.prob_a = Problem(
            UUID("aaaa0000-0000-0000-0000-000000000000"),
            self.contest_id,
            "A",
            "Problem A",
        )
        self.prob_b = Problem(
            UUID("bbbb0000-0000-0000-0000-000000000000"),
            self.contest_id,
            "B",
            "Problem B",
        )

    def _make_repo(
        self, submissions: list[SubmissionAttempt] | None = None
    ) -> InMemoryDomainRepository:
        return InMemoryDomainRepository(
            contests=[self.contest],
            teams=[self.alpha, self.beta],
            problems=[self.prob_a, self.prob_b],
            submissions=submissions,
        )

    def test_duplicate_verdict_delivery_does_not_change_standings(self) -> None:
        sub_wa = SubmissionAttempt(
            submission_id=UUID("00000000-0000-0000-0000-000000000501"),
            contest_id=self.contest_id,
            team_id=self.alpha.team_id,
            problem_id=self.prob_a.problem_id,
            status=SubmissionStatus.COMPLETED,
            verdict=Verdict.WRONG_ANSWER,
            submitted_at=STARTS_AT + timedelta(minutes=10),
        )
        sub_ac = SubmissionAttempt(
            submission_id=UUID("00000000-0000-0000-0000-000000000502"),
            contest_id=self.contest_id,
            team_id=self.alpha.team_id,
            problem_id=self.prob_a.problem_id,
            status=SubmissionStatus.COMPLETED,
            verdict=Verdict.ACCEPTED,
            submitted_at=STARTS_AT + timedelta(minutes=25),
        )
        repo = self._make_repo([sub_wa, sub_ac])

        first = recalculate_contest(self.contest_id, repo)
        second = recalculate_contest(self.contest_id, repo)
        third = recalculate_contest(self.contest_id, repo)

        self.assertEqual(first.to_dict(), second.to_dict())
        self.assertEqual(second.to_dict(), third.to_dict())
        self.assertEqual(third.rows[0].solved, 1)
        self.assertEqual(third.rows[0].penalty, 45)

        service = StandingsService(
            contest=self.contest,
            teams=[self.alpha, self.beta],
            problems=[self.prob_a, self.prob_b],
        )
        event_id = UUID("eeeeeeee-0000-0000-0000-000000000001")
        applied_once = service.apply_verdict_event(
            event_id=event_id,
            submission_id=sub_wa.submission_id,
            team_id=self.alpha.team_id,
            problem_id=self.prob_a.problem_id,
            verdict=Verdict.WRONG_ANSWER,
            submitted_at=sub_wa.submitted_at,
        )
        applied_same_event = service.apply_verdict_event(
            event_id=event_id,
            submission_id=sub_wa.submission_id,
            team_id=self.alpha.team_id,
            problem_id=self.prob_a.problem_id,
            verdict=Verdict.WRONG_ANSWER,
            submitted_at=sub_wa.submitted_at,
        )
        applied_same_submission = service.apply_verdict_event(
            event_id=UUID("eeeeeeee-0000-0000-0000-000000000002"),
            submission_id=sub_wa.submission_id,
            team_id=self.alpha.team_id,
            problem_id=self.prob_a.problem_id,
            verdict=Verdict.WRONG_ANSWER,
            submitted_at=sub_wa.submitted_at,
        )
        self.assertTrue(applied_once)
        self.assertFalse(applied_same_event)
        self.assertFalse(applied_same_submission)
        self.assertEqual(len(service.attempts), 1)

    def test_out_of_order_events_produce_same_standings_as_in_order(self) -> None:
        early_wa = SubmissionAttempt(
            submission_id=UUID("00000000-0000-0000-0000-000000000601"),
            contest_id=self.contest_id,
            team_id=self.alpha.team_id,
            problem_id=self.prob_a.problem_id,
            status=SubmissionStatus.COMPLETED,
            verdict=Verdict.WRONG_ANSWER,
            submitted_at=STARTS_AT + timedelta(minutes=15),
        )
        later_ac = SubmissionAttempt(
            submission_id=UUID("00000000-0000-0000-0000-000000000602"),
            contest_id=self.contest_id,
            team_id=self.alpha.team_id,
            problem_id=self.prob_a.problem_id,
            status=SubmissionStatus.COMPLETED,
            verdict=Verdict.ACCEPTED,
            submitted_at=STARTS_AT + timedelta(minutes=35),
        )

        in_order_repo = self._make_repo()
        in_order_repo.add_submission(early_wa)
        recalculate_contest(self.contest_id, in_order_repo)
        in_order_repo.add_submission(later_ac)
        in_order_result = recalculate_contest(self.contest_id, in_order_repo)

        out_of_order_repo = self._make_repo()
        out_of_order_repo.add_submission(later_ac)
        recalculate_contest(self.contest_id, out_of_order_repo)
        out_of_order_repo.add_submission(early_wa)
        out_of_order_result = recalculate_contest(self.contest_id, out_of_order_repo)

        self.assertEqual(out_of_order_result.to_dict(), in_order_result.to_dict())
        self.assertEqual(out_of_order_result.rows[0].solved, 1)
        self.assertEqual(out_of_order_result.rows[0].penalty, 55)

        service = StandingsService(
            contest=self.contest,
            teams=[self.alpha, self.beta],
            problems=[self.prob_a, self.prob_b],
        )
        service.apply_verdict_event(
            UUID("eeeeeeee-0000-0000-0000-000000000011"),
            later_ac.submission_id,
            self.alpha.team_id,
            self.prob_a.problem_id,
            Verdict.ACCEPTED,
            later_ac.submitted_at,
            sequence=2,
        )
        service.apply_verdict_event(
            UUID("eeeeeeee-0000-0000-0000-000000000012"),
            early_wa.submission_id,
            self.alpha.team_id,
            self.prob_a.problem_id,
            Verdict.WRONG_ANSWER,
            early_wa.submitted_at,
            sequence=1,
        )
        self.assertEqual(service.get_standings().to_dict(), in_order_result.to_dict())

    def test_rebuild_from_persisted_submissions_matches_saved_standings(self) -> None:
        submissions = [
            SubmissionAttempt(
                UUID("00000000-0000-0000-0000-000000000701"),
                self.contest_id,
                self.alpha.team_id,
                self.prob_a.problem_id,
                SubmissionStatus.COMPLETED,
                Verdict.ACCEPTED,
                STARTS_AT + timedelta(minutes=18),
            ),
            SubmissionAttempt(
                UUID("00000000-0000-0000-0000-000000000702"),
                self.contest_id,
                self.beta.team_id,
                self.prob_b.problem_id,
                SubmissionStatus.COMPLETED,
                Verdict.RUNTIME_ERROR,
                STARTS_AT + timedelta(minutes=12),
            ),
            SubmissionAttempt(
                UUID("00000000-0000-0000-0000-000000000703"),
                self.contest_id,
                self.beta.team_id,
                self.prob_b.problem_id,
                SubmissionStatus.COMPLETED,
                Verdict.ACCEPTED,
                STARTS_AT + timedelta(minutes=40),
            ),
        ]
        repo = self._make_repo(submissions)
        original = recalculate_contest(self.contest_id, repo)

        repo._standings.clear()
        self.assertIsNone(repo.get_standings(self.contest_id))

        rebuilt = recalculate_contest(self.contest_id, repo)
        self.assertEqual(rebuilt.to_dict(), original.to_dict())

    def test_system_error_submissions_do_not_affect_standings(self) -> None:
        base_submissions = [
            SubmissionAttempt(
                UUID("00000000-0000-0000-0000-000000000801"),
                self.contest_id,
                self.alpha.team_id,
                self.prob_a.problem_id,
                SubmissionStatus.COMPLETED,
                Verdict.ACCEPTED,
                STARTS_AT + timedelta(minutes=22),
            )
        ]
        repo_without_errors = self._make_repo(list(base_submissions))
        baseline = recalculate_contest(self.contest_id, repo_without_errors)

        with_system_errors = list(base_submissions) + [
            SubmissionAttempt(
                UUID("00000000-0000-0000-0000-000000000802"),
                self.contest_id,
                self.alpha.team_id,
                self.prob_a.problem_id,
                SubmissionStatus.SYSTEM_ERROR,
                None,
                STARTS_AT + timedelta(minutes=5),
            ),
            SubmissionAttempt(
                UUID("00000000-0000-0000-0000-000000000803"),
                self.contest_id,
                self.beta.team_id,
                self.prob_b.problem_id,
                SubmissionStatus.SYSTEM_ERROR,
                None,
                STARTS_AT + timedelta(minutes=15),
            ),
        ]
        repo_with_errors = self._make_repo(with_system_errors)
        after_system_errors = recalculate_contest(self.contest_id, repo_with_errors)

        self.assertEqual(after_system_errors.to_dict(), baseline.to_dict())
        self.assertEqual(after_system_errors.rows[0].penalty, 22)
        self.assertEqual(after_system_errors.rows[1].penalty, 0)
