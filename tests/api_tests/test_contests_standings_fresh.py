"""Standings всегда считается по свежим данным БД, freeze отдаёт снимок (services/api/src/api/contests.py)."""

import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from api import contests
from domain.models import (
    Contest,
    Problem,
    SubmissionAttempt,
    SubmissionStatus,
    Team,
    Verdict,
)
from domain.repository import InMemoryDomainRepository
from domain.standings_service import recalculate_contest

START = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)


class FreshStandingsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.contest = Contest(uuid4(), "Demo", START, START + timedelta(days=30))
        self.alpha = Team(uuid4(), self.contest.contest_id, "Alpha")
        self.beta = Team(uuid4(), self.contest.contest_id, "Beta")
        self.problem = Problem(uuid4(), self.contest.contest_id, "A", "A+B")
        self.repo = InMemoryDomainRepository(
            contests=[self.contest],
            teams=[self.alpha, self.beta],
            problems=[self.problem],
        )

    def _attempt(
        self, team, minutes, status, verdict, submission_id=None
    ) -> SubmissionAttempt:
        attempt = SubmissionAttempt(
            submission_id or uuid4(),
            self.contest.contest_id,
            team.team_id,
            self.problem.problem_id,
            status,
            verdict,
            START + timedelta(minutes=minutes),
        )
        self.repo.add_submission(attempt)
        if status == SubmissionStatus.COMPLETED and verdict is not None:
            recalculate_contest(self.contest.contest_id, self.repo)
        return attempt

    def _rows(self):
        table = contests.get_contest_standings(self.contest.contest_id, self.repo)
        return {
            row["teamName"] if "teamName" in row else row["team_name"]: row
            for row in table["rows"]
        }, table

    def test_verdict_that_arrives_after_first_view_is_counted(self) -> None:
        submission_id = uuid4()
        self._attempt(self.alpha, 12, SubmissionStatus.QUEUED, None, submission_id)
        first, _ = self._rows()
        self.assertEqual(first["Alpha"]["solved"], 0)

        self._attempt(
            self.alpha, 12, SubmissionStatus.COMPLETED, Verdict.ACCEPTED, submission_id
        )

        second, _ = self._rows()
        self.assertEqual(
            (second["Alpha"]["solved"], second["Alpha"]["penalty"]), (1, 12)
        )

    def test_saved_table_does_not_hide_new_verdicts_after_restart(self) -> None:
        self._attempt(self.alpha, 12, SubmissionStatus.COMPLETED, Verdict.ACCEPTED)
        self._rows()
        self._attempt(self.beta, 20, SubmissionStatus.COMPLETED, Verdict.ACCEPTED)

        rows, _ = self._rows()

        self.assertEqual(rows["Beta"]["solved"], 1)

    def test_freeze_returns_snapshot_and_unfreeze_applies_everything(self) -> None:
        self._attempt(self.alpha, 12, SubmissionStatus.COMPLETED, Verdict.ACCEPTED)
        contests.freeze_contest_standings(self.contest.contest_id, self.repo)

        self._attempt(self.beta, 20, SubmissionStatus.COMPLETED, Verdict.ACCEPTED)
        rows, table = self._rows()
        self.assertTrue(table["frozen"])
        self.assertEqual(rows["Beta"]["solved"], 0)  # снимок не изменился

        contests.unfreeze_contest_standings(self.contest.contest_id, self.repo)
        rows, table = self._rows()
        self.assertFalse(table["frozen"])
        self.assertEqual(rows["Beta"]["solved"], 1)

    def test_repeated_freeze_keeps_the_same_snapshot(self) -> None:
        self._attempt(self.alpha, 12, SubmissionStatus.COMPLETED, Verdict.ACCEPTED)
        contests.freeze_contest_standings(self.contest.contest_id, self.repo)
        self._attempt(self.beta, 20, SubmissionStatus.COMPLETED, Verdict.ACCEPTED)

        again = contests.freeze_contest_standings(self.contest.contest_id, self.repo)

        solved = {
            row.get("teamName", row.get("team_name")): row["solved"]
            for row in again["rows"]
        }
        self.assertEqual(solved["Beta"], 0)

    def test_finished_contest_is_preliminary_until_standings_apply_verdict(
        self,
    ) -> None:
        self.repo.add_contest(
            replace(self.contest, ends_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        self.assertEqual(self._rows()[1]["resultState"], "final")
        self.repo.add_submission(
            SubmissionAttempt(
                uuid4(),
                self.contest.contest_id,
                self.alpha.team_id,
                self.problem.problem_id,
                SubmissionStatus.COMPLETED,
                Verdict.ACCEPTED,
                START + timedelta(minutes=12),
            )
        )

        rows, table = self._rows()
        self.assertEqual(
            (table["resultState"], rows["Alpha"]["solved"]), ("preliminary", 0)
        )
        recalculate_contest(self.contest.contest_id, self.repo)
        rows, table = self._rows()
        self.assertEqual((table["resultState"], rows["Alpha"]["solved"]), ("final", 1))


if __name__ == "__main__":
    unittest.main()
