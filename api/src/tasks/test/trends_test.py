import unittest
from datetime import date, datetime, timedelta

from tasks.trends import NO_LEVEL, AssignmentRow, CardSchedule, monthly_trends, pending_by_date


def _row(member_id: int | None, action: str, created_at: datetime, level: str = "1") -> AssignmentRow:
    return AssignmentRow(member_id=member_id, action=action, created_at=created_at, size="SMALL", level=level)


class MonthlyTrendsTest(unittest.TestCase):
    def test_counts_outcomes_per_month_and_group(self) -> None:
        months = monthly_trends(
            [
                _row(1, "completed", datetime(2026, 1, 5)),
                _row(2, "ignored", datetime(2026, 1, 6), level="2"),
                _row(2, "not_done_no_time", datetime(2026, 1, 7), level=NO_LEVEL),
                _row(1, "completed", datetime(2026, 2, 1)),
            ]
        )

        self.assertEqual([m["month"] for m in months], ["2026-01", "2026-02"])
        january = months[0]
        self.assertEqual(january["overall"], {"resolved": 3, "completed": 1, "ignored": 1})
        self.assertEqual(january["by_level"]["2"], {"resolved": 1, "completed": 0, "ignored": 1})
        self.assertEqual(january["by_size"]["SMALL"]["resolved"], 3)
        self.assertEqual(january["members_assigned"], 2)
        self.assertEqual(january["members_completed"], 1)

    def test_skips_unresolved_and_memberless_rows(self) -> None:
        months = monthly_trends(
            [
                _row(1, "assigned", datetime(2026, 1, 5)),
                _row(None, "completed", datetime(2026, 1, 6)),
            ]
        )

        self.assertEqual(months, [])

    def test_first_time_completers_are_counted_once(self) -> None:
        months = monthly_trends(
            [
                _row(1, "completed", datetime(2026, 1, 5)),
                _row(1, "completed", datetime(2026, 2, 5)),
                _row(2, "completed", datetime(2026, 2, 6)),
            ]
        )

        self.assertEqual([m["first_time_completers"] for m in months], [1, 1])

    def test_unresponsive_members_are_those_with_three_ignores_in_a_row(self) -> None:
        start = datetime(2026, 1, 1)
        actions = ["ignored", "ignored", "ignored", "ignored", "completed", "ignored"]
        months = monthly_trends([_row(1, action, start + timedelta(days=i)) for i, action in enumerate(actions)])

        # Only the 4th and 5th assignments follow three straight ignores. The completion resets the streak.
        self.assertEqual(months[0]["assigned_to_unresponsive"], 2)


class PendingByDateTest(unittest.TestCase):
    def test_recurring_task_is_pending_only_after_its_interval_has_passed(self) -> None:
        card = CardSchedule(
            created_at=datetime(2026, 1, 1, 12),
            repeat_interval=timedelta(days=2),
            infinitely_repeatable=False,
            completions=[datetime(2026, 1, 4, 12)],
        )

        pending = pending_by_date([card], date(2026, 1, 1), datetime(2026, 1, 7, 12))

        # Overdue from Jan 3 12:00 until the completion on Jan 4, then again from Jan 6 12:00.
        self.assertEqual([p["overdue_recurring"] for p in pending], [0, 0, 1, 0, 0, 1, 1])
        self.assertEqual([p["total"] for p in pending], [1] * 7)

    def test_one_off_task_is_pending_until_completed(self) -> None:
        card = CardSchedule(
            created_at=datetime(2026, 1, 2, 12),
            repeat_interval=None,
            infinitely_repeatable=False,
            completions=[datetime(2026, 1, 4, 12)],
        )

        pending = pending_by_date([card], date(2026, 1, 1), datetime(2026, 1, 5, 12))

        self.assertEqual([p["open_one_off"] for p in pending], [0, 1, 1, 0, 0])
        self.assertEqual([p["total"] for p in pending], [0, 1, 1, 1, 1])

    def test_infinitely_repeatable_and_removed_tasks_are_not_counted(self) -> None:
        infinite = CardSchedule(datetime(2026, 1, 1), None, True, [])
        removed = CardSchedule(datetime(2026, 1, 1), timedelta(days=1), False, [], removed_at=datetime(2026, 1, 3, 12))

        pending = pending_by_date([infinite, removed], date(2026, 1, 1), datetime(2026, 1, 4, 12))

        self.assertEqual([p["overdue_recurring"] for p in pending], [0, 1, 0, 0])
        self.assertEqual([p["total"] for p in pending], [1, 1, 0, 0])
