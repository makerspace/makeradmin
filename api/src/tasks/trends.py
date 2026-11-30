"""Long-term trends in the task delegation log.

Everything here is a pure function of plain data, so it can be tested without a database or Trello.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Optional

COMPLETED_ACTIONS = ("completed", "already_completed_by_someone_else")

# A member who ignored this many assignments in a row is counted as unresponsive.
UNRESPONSIVE_IGNORE_STREAK = 3

NO_LEVEL = "none"


@dataclass
class AssignmentRow:
    """One row of the task delegation log, reduced to what the trends need."""

    member_id: Optional[int]
    action: str
    created_at: datetime
    size: str
    # Value of the card's "Level: X" label when the task was assigned, or [NO_LEVEL].
    level: str


@dataclass
class CardSchedule:
    """When a task card existed, how often it repeats, and when it was completed."""

    created_at: datetime
    # None for one-off tasks.
    repeat_interval: Optional[timedelta]
    # Infinitely repeatable tasks are never pending: they can always be done again.
    infinitely_repeatable: bool
    completions: list[datetime]
    # None while the card still exists.
    removed_at: Optional[datetime] = None


@dataclass
class OutcomeCounts:
    resolved: int = 0
    completed: int = 0
    ignored: int = 0

    def add(self, action: str) -> None:
        self.resolved += 1
        if action == "completed":
            self.completed += 1
        elif action == "ignored":
            self.ignored += 1

    def to_dict(self) -> dict:
        return {"resolved": self.resolved, "completed": self.completed, "ignored": self.ignored}


@dataclass
class MonthTrend:
    overall: OutcomeCounts = field(default_factory=OutcomeCounts)
    by_level: dict[str, OutcomeCounts] = field(default_factory=lambda: defaultdict(OutcomeCounts))
    by_size: dict[str, OutcomeCounts] = field(default_factory=lambda: defaultdict(OutcomeCounts))
    members_assigned: set[int] = field(default_factory=set)
    members_completed: set[int] = field(default_factory=set)
    first_time_completers: int = 0
    assigned_to_unresponsive: int = 0


def monthly_trends(rows: list[AssignmentRow]) -> list[dict]:
    """Aggregate assignment outcomes per calendar month, oldest month first.

    Only resolved assignments to a member are counted. Rows still in the "assigned" state have no
    outcome yet, and rows without a member are completions registered by an admin, not assignments.
    """
    months: dict[str, MonthTrend] = defaultdict(MonthTrend)
    ignore_streak: dict[int, int] = defaultdict(int)
    has_completed: set[int] = set()

    for row in sorted(rows, key=lambda r: r.created_at):
        if row.member_id is None or row.action == "assigned":
            continue

        month = months[row.created_at.strftime("%Y-%m")]
        month.overall.add(row.action)
        month.by_level[row.level].add(row.action)
        month.by_size[row.size].add(row.action)
        month.members_assigned.add(row.member_id)

        if ignore_streak[row.member_id] >= UNRESPONSIVE_IGNORE_STREAK:
            month.assigned_to_unresponsive += 1
        ignore_streak[row.member_id] = ignore_streak[row.member_id] + 1 if row.action == "ignored" else 0

        if row.action == "completed":
            month.members_completed.add(row.member_id)
            if row.member_id not in has_completed:
                has_completed.add(row.member_id)
                month.first_time_completers += 1

    return [
        {
            "month": name,
            "overall": month.overall.to_dict(),
            "by_level": {k: v.to_dict() for k, v in sorted(month.by_level.items())},
            "by_size": {k: v.to_dict() for k, v in sorted(month.by_size.items())},
            "members_assigned": len(month.members_assigned),
            "members_completed": len(month.members_completed),
            "first_time_completers": month.first_time_completers,
            "assigned_to_unresponsive": month.assigned_to_unresponsive,
        }
        for name, month in sorted(months.items())
    ]


def _is_pending(card: CardSchedule, at: datetime) -> bool:
    last_completed = max((c for c in card.completions if c <= at), default=None)
    if card.repeat_interval is None:
        return last_completed is None
    return at - (last_completed or card.created_at) > card.repeat_interval


def pending_by_date(cards: list[CardSchedule], start: date, now: datetime) -> list[dict]:
    """Count the tasks waiting to be done at the end of each day from start until now.

    A recurring task is pending once more than its repeat interval has passed since it was last
    completed (or created). A one-off task is pending until it is completed. Today is sampled at
    `now` instead of at the end of the day.
    """
    cards = [c for c in cards if not c.infinitely_repeatable]
    result = []
    day = start
    while day <= now.date():
        at = min(datetime.combine(day, time.max), now)
        existing = [c for c in cards if c.created_at <= at and (c.removed_at is None or at <= c.removed_at)]
        pending = [c for c in existing if _is_pending(c, at)]
        result.append(
            {
                "date": day.isoformat(),
                "overdue_recurring": sum(1 for c in pending if c.repeat_interval is not None),
                "open_one_off": sum(1 for c in pending if c.repeat_interval is None),
                "total": len(existing),
            }
        )
        day += timedelta(days=1)
    return result
