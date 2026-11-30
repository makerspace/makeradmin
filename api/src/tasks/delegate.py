import json
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum, IntEnum
from io import BytesIO
from logging import getLogger
from random import random
from typing import Callable, Literal, Optional, Sequence

import requests
from membership.models import Group, Member, member_group
from messages.message import send_message
from messages.models import Message, MessageTemplate
from multiaccessy.models import PhysicalAccessEntry
from PIL import Image
from quiz.models import QuizAnswer, QuizQuestion
from quiz.views import member_quiz_statistics
from redis_cache import redis_connection
from serde import field, serde, to_dict
from serde.json import from_json, to_json
from service.config import config, get_api_url, get_mysql_config
from service.db import create_mysql_engine, db_session
from settings.models import GlobalSettings
from shop.models import Product, Transaction, TransactionContent
from slack.types import SlackChannel, SlackInteraction, SlackInteractionAction, SlackMessage, SlackUser
from slack.util import (
    convert_trello_markdown_to_slack_markdown,
    format_member_mention_list,
    get_slack_email_for_member,
    lookup_slack_user_by_email,
    lookup_slack_users,
    upload_image_to_slack,
)
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.models.blocks import (
    ActionsBlock,
    Block,
    ButtonElement,
    CheckboxesElement,
    DividerBlock,
    ImageBlock,
    MarkdownTextObject,
    Option,
    PlainTextObject,
    SectionBlock,
    StaticSelectElement,
)
from sqlalchemy import distinct, func, select
from trello import trello

from tasks.models import (
    MemberPreference,
    MemberPreferenceQuestionType,
    TaskDelegationLog,
    TaskDelegationLogLabel,
    TaskSize,
)
from tasks.skills import parse_skills, skills_question_blocks

logger = getLogger("task-delegator")

REDIS_LAST_ID_KEY = "task_delegator_last_id"

# Delay assigning tasks until a short while after the member opens the first door of the makerspace.
# This is to allow time to open other doors, which can provide hints of what areas of the space they are visiting,
# and as such, what tasks would be most relevant to assign.
ASSIGNMENT_DELAY_AFTER_START_OF_VISIT = timedelta(minutes=5)

# Increment this when the structure or semantics of MemberTaskInfo changes, to avoid using stale cached data.
CACHE_VERSION = 10

TASK_LOG_CHANNEL = config.get("SLACK_TASK_LOG_CHANNEL_ID")
if TASK_LOG_CHANNEL == "":
    TASK_LOG_CHANNEL = None

# Duration for which a member is considered "at the space" after having opened a door.
# If they open a door again, the timer resets.
DURATION_AT_SPACE_HEURISTIC = timedelta(minutes=90)

# A member who ignored this many tasks in a row gets a new task at most once per [UNRESPONSIVE_ASSIGNMENT_DELAY].
UNRESPONSIVE_IGNORE_STREAK = 5
UNRESPONSIVE_ASSIGNMENT_DELAY = timedelta(days=90)

TASK_RESPONSIBLE = "@Aron Granberg"

GREY_ANSI = "\033[90m"
YELLOW_ANSI = "\033[93m"
RED_ANSI = "\033[91m"
BLUE_ANSI = "\033[94m"
RESET_ANSI = "\033[0m"

MAIN_ENTRANCE = "12de92e7-9763-4ebb-9642-2969b6713406"
SIDE_ENTRANCE = "8b3e4c05-9b52-4b2b-b699-cca3ba907762"
BACK_ENTRANCE = "fd735422-07e7-47b9-b55c-9ff1254f40ec"
STORAGE_ROOM = "9dc5c8c5-6254-4b68-9290-acdd13e17e0b"
METAL_WORKSHOP_AND_CORRIDOR = "243dcac3-107f-4b92-b91d-412e0653755e"
CORRIDOR_NEAR_ELEVATOR = "ffda9ff6-89b4-4a72-8052-25a46316ebbf"

# List of door-related requirement names that can be ignored when scoring tasks for a specific member
# (e.g. when previewing what tasks would be assigned to a member from the admin UI)
DOOR_REQUIREMENT_NAMES = [
    "Hasn't entered lower floor",
    "Hasn't entered upper floor",
    "Hasn't entered lower floor/metal workshop",
]


TASK_SIZE_TO_TIME = {
    TaskSize.TRIVIAL: timedelta(hours=0),
    TaskSize.SMALL: timedelta(hours=2),
    TaskSize.MEDIUM: timedelta(hours=6),
    TaskSize.LARGE: timedelta(hours=15),
}


@serde
class TaskDelegationLogSimple:
    # ID of the log entry in the database
    log_id: int
    # ID of the trello card
    card_id: str
    status: TaskDelegationLog.ACTION_TYPE
    # Name of the trello card
    card_name: str
    # When the log entry was created
    created_at: datetime
    # Size of the task
    size: TaskSize

    @staticmethod
    def from_log(log: Optional[TaskDelegationLog]) -> Optional["TaskDelegationLogSimple"]:
        if log is None:
            return None
        return TaskDelegationLogSimple(
            log_id=log.id,
            card_id=log.card_id,
            # template_card_id=log.template_card_id,
            card_name=log.card_name,
            created_at=log.created_at,
            size=log.task_size,
            status=log.action,
        )

    def matches(self, other: "CardCompletionInfo") -> bool:
        return (
            self.card_id == other.card_id
            # or (self.template_card_id is not None and self.template_card_id == other.template_card_id)
            or self.card_name == other.card_name
        )


@serde
class MemberTaskInfo:
    member_id: int

    # Number of tasks that this member has completed
    total_completed_tasks: int

    # Number of tasks with a given label that this member has completed
    completed_tasks_by_label: dict[str, int]

    # Accessy UUIDs of doors that have been opened during this visit.
    # Refers to accessy asset publication ids.
    doors_opened_this_visit: set[str]

    # Number of distinct months the member has visited the space
    unique_months_visited: int

    # Number of distinct days the member has visited the space
    unique_days_visited: int

    # Names of makeradmin groups that the member is part of
    groups: set[str]

    # Last tasks assigned to the member, regardless of completion status
    # This will include all tasks that have been assigned to the member, since (and including) the last completed task.
    # So if the member clicks "Something else please" multiple times, all those assignments will be here.
    # If the member ignored a task assignment, it will also be here.
    # Ordered by created_at descending (more recent first)
    last_assigned_tasks: list[TaskDelegationLogSimple]

    # Last task that was definitely completed
    last_completed_task: Optional[TaskDelegationLogSimple]

    # Total count of products purchased recently, by product name
    purchased_product_count_by_name: dict[str, int]

    # Number of times this member has completed tasks, by trello card id.
    # Includes both card instance ids and template card ids.
    completed_card_ids: dict[str, int]

    # Number of times this member has completed tasks, by trello card name.
    completed_card_names: dict[str, int]

    # IDs of courses that this member has completed
    completed_courses: set[int]

    # Time spent at the space since the member last did something for the space, plus a buffer based on the task size.
    # Both a completed task and "I did something else for the space" count.
    # If the member has never done either, this will be a very large value.
    time_at_space_since_last_task_completed: timedelta = field(
        serializer=lambda td: td.total_seconds(), deserializer=lambda seconds: timedelta(seconds=seconds)
    )

    # Time the member must spend at the space after their last task before they are delegated a new one.
    rest_after_last_task: timedelta = field(
        serializer=lambda td: td.total_seconds(), deserializer=lambda seconds: timedelta(seconds=seconds)
    )

    # Member's room preferences (if they've answered the question)
    preferred_rooms: Optional[set[str]] = None

    # Member's skill level (if they've answered the question)
    self_reported_skill_level: Optional[str] = None

    # Member's level in each practical skill, by skill key. See [tasks.skills.SKILLS].
    # None if they haven't answered the question. Empty if they answered that they have none.
    skills: Optional[dict[str, str]] = None

    def has_self_reported_skill_level_at_least(
        self, level: Literal["beginner", "intermediate", "advanced", "expert"]
    ) -> bool:
        levels = ["auto_beginner", "beginner", "intermediate", "advanced", "expert"]
        if self.self_reported_skill_level is None:
            return False
        return levels.index(self.self_reported_skill_level) >= levels.index(level)

    def is_in_group(self, group_name: str) -> bool:
        return group_name in self.groups

    def has_opened_door(self, door_uuid: str) -> bool:
        return door_uuid in self.doors_opened_this_visit

    def completed_tasks_with_label(self, label: str) -> int:
        return self.completed_tasks_by_label.get(label, 0)

    def purchased_product_count(self, product_name: str) -> int:
        return self.purchased_product_count_by_name.get(product_name, 0)

    def has_completed_course(self, course_id: int) -> bool:
        return course_id in self.completed_courses

    @staticmethod
    def from_member(member_id: int, now: datetime) -> "MemberTaskInfo":
        member = db_session.get(Member, member_id)
        if not member:
            raise ValueError(f"Member {member_id} not found")

        total_completed_tasks = (
            db_session.execute(
                select(func.count())
                .select_from(TaskDelegationLog)
                .where(
                    TaskDelegationLog.member_id == member_id,
                    TaskDelegationLog.action == "completed",
                    TaskDelegationLog.created_at <= now,
                )
            ).scalar_one()
            or 0
        )

        completed_tasks_by_label = {}
        completed_tasks_by_label_rows = (
            db_session.execute(
                select(TaskDelegationLogLabel.label, func.count())
                .select_from(TaskDelegationLog)
                .where(
                    TaskDelegationLog.member_id == member_id,
                    TaskDelegationLog.action == "completed",
                    TaskDelegationLog.created_at <= now,
                )
                .join(TaskDelegationLogLabel, TaskDelegationLog.id == TaskDelegationLogLabel.log_id)
                .group_by(TaskDelegationLogLabel.label)
            )
            .tuples()
            .all()
        )
        for label, count in completed_tasks_by_label_rows:
            completed_tasks_by_label[label] = count

        groups = set(
            db_session.execute(
                select(Group.name).join(Member.groups).where(Member.member_id == member_id, Group.deleted_at == None)
            ).scalars()
        )

        doors_opened_this_visit = set(
            db_session.execute(
                select(distinct(PhysicalAccessEntry.accessy_asset_publication_id)).where(
                    PhysicalAccessEntry.member_id == member_id,
                    PhysicalAccessEntry.created_at >= now - timedelta(hours=2),
                    PhysicalAccessEntry.created_at <= now,
                )
            ).scalars()
        )

        unique_months_visited = (
            db_session.execute(
                select(func.count(distinct(func.date_format(PhysicalAccessEntry.created_at, "%Y-%m")))).where(
                    PhysicalAccessEntry.member_id == member_id,
                    PhysicalAccessEntry.created_at <= now,
                )
            ).scalar_one()
            or 0
        )

        unique_days_visited = (
            db_session.execute(
                select(func.count(distinct(func.date_format(PhysicalAccessEntry.created_at, "%Y-%m-%d")))).where(
                    PhysicalAccessEntry.member_id == member_id,
                    PhysicalAccessEntry.created_at <= now,
                )
            ).scalar_one()
            or 0
        )

        last_completed_task = db_session.execute(
            select(TaskDelegationLog)
            .where(
                TaskDelegationLog.member_id == member_id,
                TaskDelegationLog.action == "completed",
                TaskDelegationLog.created_at <= now,
            )
            .order_by(TaskDelegationLog.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        last_assigned_tasks = (
            db_session.execute(
                select(TaskDelegationLog)
                .where(
                    TaskDelegationLog.member_id == member_id,
                    TaskDelegationLog.created_at <= now,
                    TaskDelegationLog.created_at
                    >= (last_completed_task.created_at if last_completed_task is not None else datetime.min),
                )
                .order_by(TaskDelegationLog.created_at.desc())
                .limit(
                    10
                )  # Arbitrary limit to avoid fetching too many records, and to avoid completely running out of tasks to delegate to a member.
            )
            .scalars()
            .all()
        )

        if last_completed_task is not None:
            assert len(last_assigned_tasks) > 0

        last_contribution = db_session.execute(
            select(TaskDelegationLog)
            .where(
                TaskDelegationLog.member_id == member_id,
                TaskDelegationLog.action.in_(("completed", "not_done_did_something_else")),
                TaskDelegationLog.created_at <= now,
            )
            .order_by(TaskDelegationLog.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        rest_after_last_task = timedelta()
        if last_contribution:
            rest_after_last_task = TASK_SIZE_TO_TIME.get(last_contribution.task_size, timedelta())
            if last_contribution.action == "not_done_did_something_else":
                # The size of what the member did instead is unknown, and the declined task may have been trivial.
                # Without a minimum, a member who declined a trivial task gets a new task on their next visit.
                rest_after_last_task = max(rest_after_last_task, TASK_SIZE_TO_TIME[TaskSize.SMALL])

            after_last_task = last_contribution.created_at
            # Start counting time spent at the space from when the last task was completed, plus some buffer time based on the task size.
            # 1. A member should never be automatically be delegated a task twice in a day
            # 2. If a member spends a lot of time at the space after completing a task, they should get a new task on their next visit
            # 3. If they don't spend much time at the space after completing a task, the may not get a new task on their next visit
            # 4. Larger tasks should have more buffer time, since they likely took more time and effort to complete.
            # 5. Trivial tasks should make the member get a new task immediately.
            after_last_task += rest_after_last_task
            # day_after_last_task += timedelta(days=1)
            # day_after_last_task.replace(hour=0, minute=0, second=0, microsecond=0)

            # and before the current time minus some margin to avoid counting ongoing visits.
            # This prevents us from assigning a task in the middle of a visit, instead of at the start.
            visits = visit_events_by_member_id(after_last_task, now - timedelta(hours=18), member_id=member_id).get(
                member_id, []
            )
            time_at_space_since_last_task_completed = timedelta()
            for _, duration in visits:
                time_at_space_since_last_task_completed += duration
        else:
            time_at_space_since_last_task_completed = timedelta(days=365 * 10)  # A large value representing "infinity"

        purchased_product_time_cutoff = now - timedelta(days=365)
        purchased_product_count_by_name = {}

        purchased_rows = (
            db_session.execute(
                select(Product.name, func.sum(TransactionContent.count))
                .select_from(Transaction)
                .join(TransactionContent, Transaction.id == TransactionContent.transaction_id)
                .join(TransactionContent.product)
                .where(
                    Transaction.member_id == member_id,
                    Transaction.status == Transaction.Status.completed,
                    Transaction.created_at <= now,
                    Transaction.created_at >= purchased_product_time_cutoff,
                )
                .group_by(Product.id)
            )
            .tuples()
            .all()
        )

        for product_name, count in purchased_rows:
            purchased_product_count_by_name[product_name] = int(count)

        completed_logs = (
            db_session.execute(
                select(TaskDelegationLog).where(
                    TaskDelegationLog.member_id == member_id,
                    TaskDelegationLog.action == "completed",
                    TaskDelegationLog.created_at <= now,
                )
            )
            .scalars()
            .all()
        )

        completed_card_ids: dict[str, int] = {}
        completed_card_names: dict[str, int] = {}
        for log in completed_logs:
            completed_card_ids[log.card_id] = completed_card_ids.get(log.card_id, 0) + 1
            # if log.template_card_id is not None:
            #     completed_card_ids[log.template_card_id] = completed_card_ids.get(log.template_card_id, 0) + 1
            completed_card_names[log.card_name] = completed_card_names.get(log.card_name, 0) + 1

        # Fetch room preferences (only valid for 1 year)
        room_pref = get_member_preference(member_id, MemberPreferenceQuestionType.ROOM_PREFERENCE, now)
        preferred_rooms = None
        if room_pref and room_pref.created_at > now - timedelta(days=365):
            preferred_rooms = set(room_pref.selected_options.split(",")) if room_pref.selected_options else set()

        # Fetch skill level
        skill_level_pref = get_member_preference(member_id, MemberPreferenceQuestionType.SKILL_LEVEL, now)
        self_reported_skill_level = None
        if skill_level_pref:
            self_reported_skill_level = skill_level_pref.selected_options if skill_level_pref.selected_options else None

        skills_pref = get_member_preference(member_id, MemberPreferenceQuestionType.SKILLS, now)
        skills = parse_skills(skills_pref.selected_options) if skills_pref else None

        quizzes = member_quiz_statistics(member_id)
        completed_courses = set()
        for quiz in quizzes:
            if quiz.ever_completed:
                completed_courses.add(quiz.quiz["id"])

        return MemberTaskInfo(
            member_id=member.member_id,
            total_completed_tasks=total_completed_tasks,
            completed_tasks_by_label=completed_tasks_by_label,
            doors_opened_this_visit=doors_opened_this_visit,
            unique_months_visited=unique_months_visited,
            unique_days_visited=unique_days_visited,
            groups=groups,
            last_completed_task=TaskDelegationLogSimple.from_log(last_completed_task),
            last_assigned_tasks=[
                x for x in [TaskDelegationLogSimple.from_log(t) for t in last_assigned_tasks] if x is not None
            ],
            purchased_product_count_by_name=purchased_product_count_by_name,
            completed_card_ids=completed_card_ids,
            completed_card_names=completed_card_names,
            time_at_space_since_last_task_completed=time_at_space_since_last_task_completed,
            rest_after_last_task=rest_after_last_task,
            preferred_rooms=preferred_rooms,
            self_reported_skill_level=self_reported_skill_level,
            skills=skills,
            completed_courses=completed_courses,
        )


@dataclass
class TaskContext:
    member: MemberTaskInfo
    time: datetime

    @staticmethod
    def from_cache(member_id: int, now: datetime) -> "TaskContext":
        cache_key = f"member_task_info:{CACHE_VERSION}:{member_id}:{now.date().strftime('%Y-%m-%dT%H')}"
        cached = redis_connection.get(cache_key)
        if cached:
            info = from_json(MemberTaskInfo, cached)
        else:
            info = MemberTaskInfo.from_member(member_id, now)

            # This data should be immutable, as it represents a state at a given time in the past.
            # But we let it expire after some time anyway, to avoid potential issues and to get rid of unused data after a while.
            redis_connection.setex(cache_key, timedelta(days=60), to_json(info))
        return TaskContext(member=info, time=now)

    @staticmethod
    def from_member(member_id: int, now: datetime) -> "TaskContext":
        info = MemberTaskInfo.from_member(member_id, now)
        return TaskContext(member=info, time=now)


@serde
class HMTime:
    h: int
    m: int


@serde
class DateDict:
    m: int
    d: int


@serde
class RecurrancePluginDataInner:
    id: str
    idCard: str
    idTargetList: str
    idTargetBoard: str
    idMember: str
    interval: int
    position: str
    time: HMTime
    period: str
    tz: str
    nextRecurrence: int  # epoch ms
    days: Optional[list[int]] = None
    dates: Optional[list[DateDict]] = None
    weekdays: Optional[list[int]] = None


# '{"recurrence":{"idCard":"6909f5bbc09c21879a0647a6","idTargetList":"6909e8297317fbe98296a733","idTargetBoard":"6909e825b9fd3246beb1b1fc","idMember":"4e9736610a46d400000116e2","interval":1,"position":"bottom","time":{"h":17,"m":33},"period":"yearly","tz":"Europe/Stockholm","nextRecurrence":1793810027000,"dates":[{"m":10,"d":4}],"id":"690a2b27f9fde452c7279d3d"}}'
@serde
class RecurrancePluginData:
    recurrence: "RecurrancePluginDataInner"


@dataclass
class CardCompletionInfo:
    # Trello card ID
    card_id: str

    # If this card was created from a template card, the ID of that template card.
    # Template cards are used for repeat tasks, and a new card instance will be created
    # each repeat cycle.
    # template_card_id: Optional[str]

    # Trello card name
    card_name: str

    # The first time this task was available to be assigned.
    # This is when the card was created in Trello.
    first_available_at: datetime

    # Members who have completed this task before.
    # Ordered by the number of times they have completed it (most first)
    present_members_with_experience: list[Member]

    # How many members are assigned to this task right now.
    # Will typically only be 0 or 1, unless the task is infinitely repeatable
    assigned_count: int

    # How many times this task has been completed.
    completed_count: int

    # The last time this task was completed by any member.
    last_completed: datetime | None

    # The member who last completed this task.
    last_completer: Member | None

    @staticmethod
    def from_card(card: trello.TrelloCard) -> "CardCompletionInfo":
        # Find the first time this card was assigned to the member
        first_available_at = trello.trello_id_to_timestamp(card.id)

        # Find the template card that this card was copied from.
        # TODO: Validate that no two template cards have the same name
        # template_card = next((c for c in template_cards if c.name == card.name), None)

        # if template_card is not None and template_card.id == card.id:
        #     logger.error(
        #         f"Card {card.id} has itself as template card. Some list names in the trello config must be incorrect."
        #     )
        #     template_card = None

        assigned_count = (
            db_session.execute(
                select(func.count())
                .select_from(TaskDelegationLog)
                .where(TaskDelegationLog.card_id == card.id, TaskDelegationLog.action == "assigned")
            ).scalar_one_or_none()
            or 0
        )

        completed_count = (
            db_session.execute(
                select(func.count())
                .select_from(TaskDelegationLog)
                .where(
                    TaskDelegationLog.card_id == card.id,
                    (TaskDelegationLog.action == "completed")
                    | (TaskDelegationLog.action == "already_completed_by_someone_else"),
                )
            ).scalar_one_or_none()
            or 0
        )

        last_completion_log = db_session.execute(
            select(TaskDelegationLog)
            .where(
                TaskDelegationLog.card_id == card.id,
                (TaskDelegationLog.action == "completed")
                | (TaskDelegationLog.action == "already_completed_by_someone_else"),
            )
            .order_by(TaskDelegationLog.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        last_completed = last_completion_log.created_at if last_completion_log else None
        last_completer = (
            db_session.get(Member, last_completion_log.member_id)
            if last_completion_log and last_completion_log.member_id
            else None
        )

        present_members_with_experience = list(
            db_session.execute(
                select(Member, func.count())
                .join(TaskDelegationLog, TaskDelegationLog.member_id == Member.member_id)
                .where(
                    (
                        TaskDelegationLog.card_id == card.id
                        # | (TaskDelegationLog.template_card_id == (template_card or card).id)
                    ),
                    TaskDelegationLog.action == "completed",
                )
                .join(PhysicalAccessEntry, PhysicalAccessEntry.member_id == Member.member_id)
                .where(PhysicalAccessEntry.created_at >= datetime.now() - DURATION_AT_SPACE_HEURISTIC)
                .group_by(Member.member_id)
            )
            .tuples()
            .all()
        )
        present_members_with_experience.sort(key=lambda pair: pair[1], reverse=True)

        return CardCompletionInfo(
            card_name=card.name,
            card_id=card.id,
            # template_card_id=template_card.id if template_card else None,
            first_available_at=first_available_at,
            assigned_count=assigned_count,
            completed_count=completed_count,
            present_members_with_experience=[pair[0] for pair in present_members_with_experience],
            last_completed=last_completed,
            last_completer=last_completer,
        )


@dataclass
class CardRequirements:
    # List of (requirement name, requirement function) tuples.
    required: Sequence[tuple[str, Callable[[TaskContext], bool]]]

    # Size of the task
    size: TaskSize

    # In which room the task is located
    location: str | None

    # Which machine the task is associated with
    machine: str | None

    # Messages to show when assigning the task to a member
    introduction_message: list[Callable[[TaskContext], str | None]]

    # Messages to show when completing the task
    completion_message: list[Callable[[TaskContext], str | None]]

    # Task description
    description: str

    # If set, the average interval at which this task repeats.
    # If not set, the task is likely a one-off task.
    repeat_interval: timedelta | None

    # True if the task can be repeated many times by the same or different members.
    # It will not be moved to the Done list once completed.
    infinitely_repeatable: bool

    # How many times an individual member can complete this task.
    limit_per_member: Optional[int]

    # Task score multiplier
    priority: float

    def can_satisfy(self, context: TaskContext) -> bool:
        for _, req in self.required:
            if not req(context):
                return False
        return True

    def cannot_satisfy_reasons(self, context: TaskContext) -> list[str]:
        reasons = []
        for name, req in self.required:
            if not req(context):
                reasons.append(name)
        return reasons

    def introduction_messages_for_context(self, context: TaskContext) -> list[str]:
        messages = []
        for msg_fn in self.introduction_message:
            msg = msg_fn(context)
            if msg is not None:
                messages.append(msg)
        return messages

    def completion_messages_for_context(self, context: TaskContext) -> list[str]:
        messages = []
        for msg_fn in self.completion_message:
            msg = msg_fn(context)
            if msg is not None:
                messages.append(msg)
        return messages

    @staticmethod
    def from_card(
        card: trello.TrelloCard,
        card_id_by_short_link: Optional[dict[str, str]] = None,
    ) -> "CardRequirements":
        labels = {label.name for label in card.labels}
        required: list[tuple[str, Callable[[TaskContext], bool]]] = []
        size = TaskSize.SMALL
        completion_message: list[Callable[[TaskContext], str | None]] = []
        introduction_message: list[Callable[[TaskContext], str | None]] = []
        location = None
        machine = None
        checked_labels: set[str] = set()
        priority = 1.0

        def has_label(label_name: str) -> bool:
            if label_name in labels:
                checked_labels.add(label_name)
                return True
            return False

        for label in labels:
            if label.startswith("Room: "):
                checked_labels.add(label)
                if location is not None:
                    logger.warning(f"Multiple location labels on card {card.id}: {location} and {label}")
                location = label.split("Room: ")[1]

            if label.startswith("Machine: "):
                checked_labels.add(label)
                if machine is not None:
                    logger.warning(f"Multiple machine labels on card {card.id}: {machine} and {label}")
                machine = label.split("Machine: ")[1]

            if label.startswith("Priority: "):
                checked_labels.add(label)
                try:
                    priority = float(label.split("Priority: ")[1])
                except ValueError:
                    logger.warning(f"Invalid priority label on card {card.id}: {label}")

        if has_label("Room: Big room") or has_label("Room: 3D-printers") or has_label("Room: Painting room"):
            required.append(
                (
                    "Hasn't entered lower floor",
                    lambda context: (
                        context.member.has_opened_door(METAL_WORKSHOP_AND_CORRIDOR)
                        or context.member.has_opened_door(CORRIDOR_NEAR_ELEVATOR)
                        or context.member.has_opened_door(BACK_ENTRANCE)  # Always leads to lower floor
                        or context.member.has_opened_door(MAIN_ENTRANCE)
                    ),  # Always leads to lower floor
                )
            )

        if has_label("Room: Textile workshop") or has_label("Room: Electronics room"):
            required.append(
                (
                    "Hasn't entered upper floor",
                    lambda context: context.member.has_opened_door("1de7a08c-b169-4967-ae02-8082e018d538"),
                )
            )

        if has_label("Room: Wood workshop"):
            required.append(
                (
                    "Hasn't entered lower floor",
                    lambda context: (
                        context.member.has_opened_door(METAL_WORKSHOP_AND_CORRIDOR)
                        or context.member.has_opened_door(CORRIDOR_NEAR_ELEVATOR)
                        or context.member.has_opened_door(BACK_ENTRANCE)  # Always leads to lower floor
                        or context.member.has_opened_door(MAIN_ENTRANCE)
                    ),  # Always leads to lower floor
                )
            )

            required.append(
                (
                    "Hasn't completed wood room introduction",
                    lambda context: context.member.has_completed_course(11),
                )
            )

        if has_label("Machine: Tormek T8"):
            required.append(
                (
                    "Hasn't completed Tormek T8 course",
                    lambda context: context.member.has_completed_course(10),
                )
            )

        if has_label("Machine: Bandsaw for wood"):
            required.append(
                (
                    "Hasn't completed Bandsaw for wood course",
                    lambda context: context.member.has_completed_course(5),
                )
            )

        if has_label("Room: Metal workshop") or has_label("Room: Welding"):
            required.append(
                (
                    "Hasn't entered lower floor/metal workshop",
                    lambda context: context.member.has_opened_door(METAL_WORKSHOP_AND_CORRIDOR),
                )
            )

        if has_label("Room: Storage room"):
            required.append(
                (
                    "Hasn't entered lower floor",
                    lambda context: (
                        context.member.has_opened_door(STORAGE_ROOM)
                        or context.member.has_opened_door(CORRIDOR_NEAR_ELEVATOR)
                        or context.member.has_opened_door(METAL_WORKSHOP_AND_CORRIDOR)
                        or context.member.has_opened_door(BACK_ENTRANCE)  # Always leads to lower floor
                        or context.member.has_opened_door(MAIN_ENTRANCE)
                    ),  # Always leads to lower floor
                )
            )

        if has_label("Machine: Laser"):
            required.append(
                (
                    "Hasn't purchased Laser cutter usage recently",
                    lambda context: context.member.purchased_product_count("Laser cutter usage") > 50,
                )
            )

            required.append(
                (
                    "Hasn't completed Laser course",
                    lambda context: context.member.has_completed_course(2),
                )
            )

        if has_label("Machine: Metal cutting saw"):
            required.append(
                (
                    "Hasn't completed Metal Cutting Saw course",
                    lambda context: context.member.has_completed_course(14),
                )
            )

        if has_label("Board member"):
            required.append(
                (
                    "Is not a board member",
                    lambda context: context.member.is_in_group("board"),
                )
            )

        if has_label("Room Developer: Wood"):
            required.append(
                (
                    "Is not a wood room developer or board member",
                    lambda context: (
                        context.member.is_in_group("room_developers_wood") or context.member.is_in_group("board")
                    ),
                )
            )

        if has_label("Time: Christmas"):
            required.append(
                (
                    "It's not December",
                    lambda context: context.time.month == 12,
                )
            )

        if has_label("Cleaning"):
            # No specific requirements for cleaning tasks yet
            pass

        if has_label("Wiki"):
            # No specific requirements for wiki tasks yet
            pass

        if has_label("Level: 4"):
            required.append(
                (
                    "Has not completed Level: 3 tasks at least twice",
                    lambda context: (
                        (context.member.completed_tasks_with_label("Level: 3") >= 2)
                        or context.member.has_self_reported_skill_level_at_least("expert")
                    ),
                )
            )
            required.append(
                (
                    "Has visited the space fewer than 6 unique months",
                    lambda context: context.member.unique_months_visited >= 6,
                )
            )

            completion_message.append(
                lambda context: (
                    "Congratulations on completing your *first Level 4 task*! You're becoming a true makerspace hero! :star_struck:"
                    if context.member.completed_tasks_with_label("Level: 4") == 1
                    and context.member.total_completed_tasks > 5
                    else None
                )
            )

        if has_label("Level: 3"):
            required.append(
                (
                    "Has not completed Level: 2 tasks at least twice",
                    lambda context: (
                        (context.member.completed_tasks_with_label("Level: 2") >= 2)
                        or context.member.has_self_reported_skill_level_at_least("advanced")
                    ),
                )
            )
            required.append(
                (
                    "Has visited the space fewer than 3 unique months",
                    lambda context: context.member.unique_months_visited >= 3,
                )
            )

            if has_label("Room: Wood workshop"):
                required.append(
                    (
                        "Has not completed wood workshop tasks at least twice",
                        lambda context: (
                            (context.member.completed_tasks_with_label("Room: Wood workshop") >= 2)
                            or context.member.has_self_reported_skill_level_at_least("advanced")
                        ),
                    )
                )

            completion_message.append(
                lambda context: (
                    "Congratulations on completing your *first Level 3 task*! Thanks for contributing to keeping the makerspace running! :sunglasses:"
                    if context.member.completed_tasks_with_label("Level: 3") == 1
                    else None
                )
            )

        if has_label("Level: 2"):
            required.append(
                (
                    "Has not completed Level: 1 tasks at least twice",
                    lambda context: (
                        (context.member.completed_tasks_with_label("Level: 1") >= 2)
                        or context.member.has_self_reported_skill_level_at_least("intermediate")
                    ),
                )
            )

            if has_label("Room: Wood workshop"):
                required.append(
                    (
                        "Has not completed wood workshop tasks at least once",
                        lambda context: (
                            (context.member.completed_tasks_with_label("Room: Wood workshop") >= 1)
                            or context.member.has_self_reported_skill_level_at_least("intermediate")
                        ),
                    )
                )

            completion_message.append(
                lambda context: (
                    "Congratulations on completing your *first Level 2 task*! Thanks for contributing to keeping the makerspace running! :tada:"
                    if context.member.completed_tasks_with_label("Level: 2") == 1
                    else None
                )
            )

        if has_label("Level: 1"):
            required.append(
                (
                    "Has not completed Level: Intro1 tasks",
                    lambda context: (
                        (context.member.completed_tasks_with_label("Level: Intro1") >= 1)
                        or context.member.has_self_reported_skill_level_at_least("intermediate")
                    ),
                )
            )

            completion_message.append(
                lambda context: (
                    "Congratulations on completing your *first Level 1 task*! Thanks a lot for helping out! :star2:"
                    if context.member.completed_tasks_with_label("Level: 1") == 1
                    else None
                )
            )

        if has_label("Level: Intro1"):
            # No specific requirements for Intro1 tasks yet
            pass

        if has_label("Size: Trivial"):
            size = TaskSize.TRIVIAL

        if has_label("Size: Medium"):
            required.append(
                (
                    "Has completed fewer than 4 tasks",
                    lambda context: (
                        (context.member.total_completed_tasks >= 4)
                        or context.member.has_self_reported_skill_level_at_least("intermediate")
                    ),
                )
            )
            size = TaskSize.MEDIUM

            introduction_message.append(
                lambda context: (
                    "This is a medium-sized task, which may require some additional effort compared to smaller tasks. Thank you for taking the time to help out! If you complete this, it will take longer until you are given another task."
                )
            )

        if has_label("Size: Large"):
            required.append(
                (
                    "Has completed fewer than 6 tasks",
                    lambda context: (
                        (context.member.total_completed_tasks >= 6)
                        or context.member.has_self_reported_skill_level_at_least("advanced")
                    ),
                )
            )
            size = TaskSize.LARGE

            introduction_message.append(
                lambda context: (
                    "This is a large task, which may require additional effort and time to complete. Completing this task will mean that you won't be assigned another task for a longer period."
                )
            )
            completion_message.append(
                lambda context: (
                    "Congratulations on completing a large task! Your effort is greatly appreciated and helps keep the makerspace running smoothly! :tada:"
                )
            )

        if has_label("Needs documentation"):
            introduction_message.append(
                lambda context: (
                    f":construction: This task is not yet documented. If you know how to do it, your task is to do it and document it well for future members. This includes writing a step-by-step guide for how to do it, and taking good photos of the process. Send the results to {TASK_RESPONSIBLE} so that the task can be updated. The goal is that a reasonable member should be able to do the task without prior instructions or help from others."
                )
            )
            if size == TaskSize.SMALL:
                size = TaskSize.MEDIUM  # Documentation tasks are at least medium size

        if has_label("Needs better image"):
            introduction_message.append(
                lambda context: (
                    f":camera_flash: This task needs better images. If you complete this task, please take clear and well-lit photos that illustrate the steps involved. Send the photos to {TASK_RESPONSIBLE} so that the task can be updated."
                )
            )

        # Extract "Requires" instructions from the card description
        # For example "Requires: [https://trello.com/c/hKtltoHX/58-get-a-wiki-account](https://trello.com/c/hKtltoHX/58-get-a-wiki-account "smartCard-inline")"
        requires_pattern = re.compile(r"Requires:\s*\[(https?://\S+)\]\(https?://\S+(?:\s+\".*?\")?\)")

        desc = card.desc or ""
        requires_matches = requires_pattern.findall(desc)

        for match in requires_matches:
            if not match.startswith("https://trello.com/c/"):
                logger.error(f"Invalid URL in 'Requires' instruction (not a Trello URL): {match}")
                continue

            # A trello.com/c/<slug>/ URL carries the card's shortLink, not the 24-char object
            # id that completions are logged under ([TaskDelegationLog.card_id], keyed into
            # [MemberTaskInfo.completed_card_ids]). Resolve the shortLink to the object id via
            # the board map; without it the lookup below never matches and the dependent task
            # is undeliverable to every member.
            short_link = match.split("/")[-2]
            if not re.match(r"^[a-zA-Z0-9]+$", short_link):
                logger.error(
                    f"Invalid Trello card URL in 'Requires' instruction: {match}. Found card id='{short_link}', but that doesn't look like a valid card id."
                )
                continue

            required_card_id = (card_id_by_short_link or {}).get(short_link, short_link)
            required.append(
                (
                    f"Has not completed required card {required_card_id}",
                    lambda context, rid=required_card_id: context.member.completed_card_ids.get(rid, 0) > 0,
                )
            )

        repeat_interval = None

        limit_per_member = None
        for label in labels:
            if label.startswith("Limit per member:"):
                try:
                    checked_labels.add(label)
                    limit_per_member = int(label.split("Limit per member:")[1])
                except ValueError:
                    logger.warning(f"Invalid limit per member label on card {card.id}: {label}")

        repeat_regex = r"^Every (\d+)? ?(day|week|month|year)s?$"
        repeat_labels = [label for label in labels if re.match(repeat_regex, label)]
        if len(repeat_labels) > 1:
            logger.warning(f"Multiple repeat labels on card {card.id}: {repeat_labels}")
        elif len(repeat_labels) == 1:
            repeat_label = repeat_labels[0]
            checked_labels.add(repeat_label)
            match = re.match(repeat_regex, repeat_label)
            if match:
                count = int(match.group(1) or 1)  # Default to 1 if no count is specified
                if count <= 0:
                    logger.warning(f"Invalid repeat count on card {card.id}: {repeat_label}")
                    count = 1

                period = match.group(2)
                days_map = {"day": 1, "week": 7, "month": 30, "year": 365}
                assert period in days_map
                repeat_interval = timedelta(days=days_map[period] * count)

        infinitely_repeatable = has_label("Infinitely Repeatable")

        unknown_labels = set(labels) - checked_labels
        if unknown_labels:
            logger.warning(f"Unknown labels on card {card.name}: {unknown_labels}")

        # Remove "Requires" instructions from the description
        desc = requires_pattern.sub("", desc).strip()

        return CardRequirements(
            required=required,
            size=size,
            introduction_message=introduction_message,
            completion_message=completion_message,
            description=desc,
            location=location,
            machine=machine,
            infinitely_repeatable=infinitely_repeatable,
            repeat_interval=repeat_interval,
            limit_per_member=limit_per_member,
            priority=priority,
        )


def get_member_preference(
    member_id: int, question_type: MemberPreferenceQuestionType, now: datetime | None = None
) -> MemberPreference | None:
    """
    Get the most recent preference for a member.

    Args:
        member_id: The member ID
        question_type: The type of preference to fetch
        now: Optional time constraint (only fetch preferences created before this time)

    Returns:
        The most recent preference, or None if not found
    """
    query = (
        select(MemberPreference)
        .where(
            MemberPreference.member_id == member_id,
            MemberPreference.question_type == question_type,
        )
        .order_by(MemberPreference.created_at.desc())
        .limit(1)
    )

    if now is not None:
        query = query.where(MemberPreference.created_at <= now)

    return db_session.execute(query).scalar_one_or_none()


def is_task_delegation_enabled(member_id: int) -> bool:
    """
    Check if task delegation is enabled for a member.

    Returns:
        True if enabled (default), False if the member has explicitly disabled it
    """
    pref = get_member_preference(member_id, MemberPreferenceQuestionType.TASK_DELEGATION_ENABLED)

    if pref is None:
        # No preference set, default to enabled
        return True

    return pref.selected_options == "true"


def consecutive_ignored_tasks(last_assigned_tasks: list[TaskDelegationLogSimple]) -> list[TaskDelegationLogSimple]:
    """Return the leading run of ignored tasks (newest first), skipping still-pending and re-rolled tasks."""
    result = []
    for task in last_assigned_tasks:
        if task.status in ("assigned", "not_done_rerolled"):
            continue
        if task.status == "ignored":
            result.append(task)
        else:
            break
    return result


def member_recently_received_task(ctx: TaskContext) -> bool:
    # If a member has completed a task recently, or did something else for the space instead,
    # don't assign them another one too soon. The wait depends on the size of the task.
    if ctx.member.time_at_space_since_last_task_completed < ctx.member.rest_after_last_task:
        return True

    last_assigned_task = ctx.member.last_assigned_tasks[0] if ctx.member.last_assigned_tasks else None
    if last_assigned_task is not None:
        # If a member has an assigned task that they haven't completed yet, don't assign them another one.
        # Tasks that are ignored will be marked as such after some time, so this only applies to recently assigned tasks.
        if last_assigned_task.status == "assigned":
            return True

        # If a member has been assigned (but not necessarily completed) a task recently, don't assign them another one too soon.
        # This can be relevant if a member quickly says that they cannot complete a task for some reason.
        # It's then no longer assigned or completed, but we still don't want to assign them another task too soon.
        #
        # If the member explicitly wanted a new task, we allow assigning a new task sooner.
        # Members who keep ignoring tasks are asked less often: they complete under 5% of tasks after 5 ignores in a row.
        base_delay = timedelta(hours=14)
        ignored_in_a_row = len(consecutive_ignored_tasks(ctx.member.last_assigned_tasks))
        if ignored_in_a_row >= UNRESPONSIVE_IGNORE_STREAK:
            base_delay = UNRESPONSIVE_ASSIGNMENT_DELAY
        elif ignored_in_a_row >= 3:
            base_delay *= 3
        if ctx.time - last_assigned_task.created_at < base_delay and last_assigned_task.status != "not_done_rerolled":
            return True

    return False


def visit_events_by_member_id(
    start: datetime, end: datetime, member_id: int | None = None
) -> dict[int, list[tuple[datetime, timedelta]]]:
    q = (
        select(PhysicalAccessEntry)
        .where(PhysicalAccessEntry.invoked_at >= start)
        .where(PhysicalAccessEntry.invoked_at < end)
        .order_by(PhysicalAccessEntry.invoked_at)
    )
    if member_id is not None:
        q = q.where(PhysicalAccessEntry.member_id == member_id)

    events = db_session.execute(q).scalars().all()

    events_by_member: dict[int, list[PhysicalAccessEntry]] = {}
    for event in events:
        if event.member_id is not None:
            events_by_member.setdefault(event.member_id, []).append(event)

    visits_by_member: dict[int, list[tuple[datetime, timedelta]]] = {}
    for member_id, events in events_by_member.items():
        last_event: PhysicalAccessEntry | None = None
        visits = []
        start_of_current_visit = None

        def add_visit(visit_start: datetime, visit_end: datetime) -> None:
            duration = visit_end - visit_start
            duration += DURATION_AT_SPACE_HEURISTIC  # Assume some extra time after last door open
            # Clamp duration to not go beyond (global) 'end'
            duration = min(visit_start + duration, end) - visit_start
            visits.append((visit_start, duration))

        for event in events:
            if last_event is None or (event.invoked_at - last_event.invoked_at) > timedelta(hours=4):
                # New visit
                if start_of_current_visit is not None and last_event is not None:
                    add_visit(start_of_current_visit, last_event.created_at)
                start_of_current_visit = event.invoked_at

            last_event = event

        if start_of_current_visit is not None and last_event is not None:
            add_visit(start_of_current_visit, last_event.created_at)

        visits_by_member[member_id] = visits

    return visits_by_member


@dataclass
class CannotAssignReason:
    reason: str


class ScoreOpType(Enum):
    ADD = "add"
    MULTIPLY = "multiply"
    SET = "set"


@dataclass
class ScoreOperation:
    operation: ScoreOpType
    value: float
    description: str


@dataclass
class TaskScore:
    can_be_assigned: bool
    cannot_be_assigned_reason: Optional[CannotAssignReason]
    score: float
    score_calculation: list[ScoreOperation] = field(default_factory=list)

    @staticmethod
    def from_reason(reason: CannotAssignReason) -> "TaskScore":
        return TaskScore(
            can_be_assigned=False,
            cannot_be_assigned_reason=reason,
            score=0,
        )

    def add_score(self, value: float, description: str) -> None:
        self.score += value
        self.score_calculation.append(ScoreOperation(ScoreOpType.ADD, value, description))

    def multiply_score(self, factor: float, description: str) -> None:
        self.score *= factor
        self.score_calculation.append(ScoreOperation(ScoreOpType.MULTIPLY, factor, description))

    def score_calculation_summary(self, line_prefix: str = "", column_width: int = 0) -> str:
        lines = []
        current_score = 0.0
        for op in self.score_calculation:
            v_str = f"{op.value:.2f}: {op.description}".ljust(column_width - len("+  =>"))
            if op.operation == ScoreOpType.ADD:
                current_score += op.value
                lines.append(f"{line_prefix}+ {v_str} => {current_score:.2f}")
            elif op.operation == ScoreOpType.MULTIPLY:
                current_score *= op.value
                lines.append(f"{line_prefix}* {v_str} => {current_score:.2f}")
            elif op.operation == ScoreOpType.SET:
                current_score = op.value
                lines.append(f"{line_prefix}= {v_str} => {current_score:.2f}")

        assert abs(current_score - self.score) < 0.0001, (
            f"Score calculation mismatch: calculated {current_score}, expected {self.score}"
        )
        return "\n".join(lines)


def calculate_elapsed_periods(
    requirements: CardRequirements, completion_info: CardCompletionInfo, time: datetime
) -> tuple[float, timedelta]:
    if requirements.repeat_interval is not None:
        assert requirements.repeat_interval.total_seconds() > 0
        elapsed_periods = (
            time - (completion_info.last_completed or completion_info.first_available_at)
        ).total_seconds() / requirements.repeat_interval.total_seconds()
        if elapsed_periods < 0:
            logger.warning(
                f"Negative elapsed periods for task {completion_info.card_id}. Now={time}, last_completed={completion_info.last_completed}, first_available_at={completion_info.first_available_at}, repeat_interval={requirements.repeat_interval}"
            )
            elapsed_periods = 0

        equivalent_repeat_interval = requirements.repeat_interval
    else:
        if requirements.infinitely_repeatable:
            # Assign a default repeat interval for infinitely repeatable one-off tasks
            equivalent_repeat_interval = timedelta(days=30)
        else:
            # Assign a default repeat interval for one-off tasks
            equivalent_repeat_interval = timedelta(days=180)
        elapsed_periods = 0

    return (elapsed_periods, equivalent_repeat_interval)


def task_score_base(
    requirements: CardRequirements,
    completion_info: CardCompletionInfo,
    time: datetime,
    ignore_reasons: list[str],
) -> TaskScore:
    # If someone completes a task, we don't want to try to assign the same task again.
    if (
        completion_info.last_completed is not None
        and not requirements.infinitely_repeatable
        and (
            requirements.repeat_interval is None or completion_info.last_completed + requirements.repeat_interval > time
        )
        and not "Task has already been completed" in ignore_reasons
    ):
        return TaskScore.from_reason(CannotAssignReason("Task has already been completed"))

    elapsed_periods, equivalent_repeat_interval = calculate_elapsed_periods(requirements, completion_info, time)

    frequency_days_per_year = float(
        round(timedelta(days=365).total_seconds() / equivalent_repeat_interval.total_seconds())
    )

    score = TaskScore(True, None, 0.0)

    # A task that is done once per month should be selected more often than a task that is done once per year.
    score.add_score(
        math.sqrt(frequency_days_per_year),
        f"Base score from task frequency ({frequency_days_per_year:.1f} times per year)",
    )

    # A task that is not getting done in time should have its score increased
    score.multiply_score(1 + elapsed_periods, f"Overdue multiplier from {elapsed_periods:.1f} elapsed periods")

    if requirements.priority != 1.0:
        score.multiply_score(requirements.priority, f"Priority multiplier {requirements.priority}")

    return score


def task_score(
    requirements: CardRequirements,
    completion_info: CardCompletionInfo,
    ctx: TaskContext,
    reference_task_assignment_contexts: list[TaskContext],
    ignore_reasons: list[str],
    all_cards: list[trello.TrelloCard],
) -> TaskScore:
    if (
        completion_info.assigned_count > 0
        and not requirements.infinitely_repeatable
        and not "Task has already been assigned" in ignore_reasons
    ):
        return TaskScore.from_reason(CannotAssignReason("Task has already been assigned"))

    limit_per_member = requirements.limit_per_member
    if (
        limit_per_member is not None
        and (
            ctx.member.completed_card_ids.get(completion_info.card_id, 0) >= limit_per_member
            or ctx.member.completed_card_names.get(completion_info.card_name, 0) >= limit_per_member
        )
        and not "Task has already been completed the maximum number of times by this member" in ignore_reasons
    ):
        return TaskScore.from_reason(
            CannotAssignReason("Task has already been completed the maximum number of times by this member")
        )

    # Check if requirements are satisfied
    reasons = requirements.cannot_satisfy_reasons(ctx)
    reasons = [r for r in reasons if r not in ignore_reasons]
    if reasons:
        return TaskScore.from_reason(CannotAssignReason(", ".join(reasons)))

    # Avoid assigning the same task twice in a row (regardless of completion status)
    # and avoid assigning the same task as the last completed task
    same_as_last_assigned_task = any(t.matches(completion_info) for t in ctx.member.last_assigned_tasks)
    same_as_last_completed_task = ctx.member.last_completed_task is not None and ctx.member.last_completed_task.matches(
        completion_info
    )

    if ctx.time < completion_info.first_available_at + timedelta(minutes=10):
        # Don't assign tasks that just became available, as they may be manually created and might still be manually edited
        return TaskScore.from_reason(CannotAssignReason("Task just became available"))

    score = task_score_base(requirements, completion_info, ctx.time, ignore_reasons=ignore_reasons)

    if same_as_last_assigned_task or same_as_last_completed_task:
        score.multiply_score(0.1, "Avoid assigning the same task multiple times in a row")

    last_completed_card_requirements: Optional[CardRequirements] = None
    if ctx.member.last_completed_task is not None:
        last_completed_card = next(
            (card for card in all_cards if card.id == ctx.member.last_completed_task.card_id), None
        )
        if last_completed_card is not None:
            last_completed_card_requirements = CardRequirements.from_card(last_completed_card)

        if (
            last_completed_card_requirements is not None
            and ctx.time - ctx.member.last_completed_task.created_at < timedelta(minutes=20)
            and last_completed_card_requirements.location == requirements.location
            and requirements.location is not None
        ):
            # Boost the score if the last completed task was in the same location and was completed recently.
            # Avoids having the member move around too much.
            score.multiply_score(1.5, "Boost from same location as recently completed task")

        if (
            last_completed_card_requirements is not None
            and ctx.time - ctx.member.last_completed_task.created_at < timedelta(minutes=20)
            and last_completed_card_requirements.machine == requirements.machine
            and requirements.machine is not None
        ):
            # Boost the score if the last completed task was on the same machine and was completed recently.
            # Avoids having the member move around too much.
            score.multiply_score(1.5, "Boost from same machine as recently completed task")

    present_other_members_with_experience = [
        m for m in completion_info.present_members_with_experience if m.member_id != ctx.member.member_id
    ]

    # If there are members present who have experience with this task, this is a good time to assign it,
    # because the member can ask them for help if needed.
    score_multiplier_by_members_present = [1, 3, 4, 4.5]
    if len(present_other_members_with_experience) > 0:
        score.multiply_score(
            score_multiplier_by_members_present[
                min(len(present_other_members_with_experience), len(score_multiplier_by_members_present) - 1)
            ],
            f"Boost from {len(present_other_members_with_experience)} members present with experience",
        )

    # How many members in the recent past have been assignable to this task
    # If many members can do it, the score should be lower. If only a few can do it, the score should be higher.
    total_assignable_visits = sum(
        requirements.can_satisfy(other_ctx) for other_ctx in reference_task_assignment_contexts
    )

    score.multiply_score(
        max(len(reference_task_assignment_contexts), 1) / max(total_assignable_visits, 1),
        f"{total_assignable_visits} of {len(reference_task_assignment_contexts)} recent visits could've been allocated the task",
    )

    # Check room preferences
    if requirements.location is not None and ctx.member.preferred_rooms is not None:
        if requirements.location in ctx.member.preferred_rooms:
            score.multiply_score(1.5, f"'{requirements.location}' is a preferred room for the member")
        else:
            return TaskScore.from_reason(
                CannotAssignReason(f"'{requirements.location}' isn't a preferred room for the member")
            )

    # Score: (weight * frequency * (1 + overdue_frequency_intervals)) / (how many members in the past 30 days have been assignable to this task)
    # Can be assigned task: (last completed task size) - (hours spent at space since last completed task)

    # P(using room today OR using machine today) => score multiplier. If chosen, ask for more info if probability < 0.5
    # P(using machine today) = 0.5 * P(using machine)
    # P(using room today) = 0.5 * P(using room)
    # P(using room today|using machine in that room today) = 1.0
    # P(using room|not opened door leading to room) = 0.05
    #
    # Question: Are you using any of these machines today?    => P(using machine|t=today)
    # Question: Are you using any of these rooms today?       => P(using room|t=today)
    # Question: Which of these rooms are you using the most?  => P(using machine)
    # Question: Which of these machines are you using the most? (include "None of these")
    # Question: Are you using machine X today? => P(using machine|t=today)
    # Question: Are you using room Y today? => P(using room|t=today)
    #
    # Priors
    # P(A) = ...
    # P(B) = ...
    # P(C) = ...
    # P(A,B|A or B) = 0.5 (alternatively use correlation coefficient)
    # P(A,C|A or C) = 0.0
    # P(B,C|B or C) = 0.0
    #
    # Given
    # P((A or B or C) and !D and !E|m) = 1
    # Find: P(A|m)
    #
    #
    # P(A) = P(A)
    #
    #
    # P1(A) = 1/2
    # P1(B) = 1/2
    # P1(C) = 1/2
    #
    # P(m|A) = 0.0 = m answered "A" / (total "A" answers)
    # P(m) = m answers / total answers
    # P(A) = total "A" answers / total answers

    # Bayes rule
    # P(A|m) = P(m|A) * P1(A) / P(m)
    # = (m answered "A" / (total "A" answers)) * (total "A" answers / total answers) / (m answers / total answers)
    # = m answered "A" / (m answers)

    # P(A) = P(A|B) * P1(B) + P(A|C) * P1(C) + P(A|A) * P1(A)

    return score


@dataclass
class DownloadedAttachment:
    url: str
    data: bytes
    mime_type: str


# def download_attachment(attachment: trello.TrelloAttachment) -> DownloadedAttachment:
#     cache_key = f"trello_attachment_cache:{CACHE_VERSION}:{attachment.url}"
#     cached_data = redis_connection.get(cache_key)
#     if cached_data:
#         return cached_data

#     response = requests.get(attachment.url)
#     response.raise_for_status()
#     data = response.content
#     redis_connection.setex(cache_key, timedelta(days=20), data)
#     return DownloadedAttachment(url=attachment.url, data=data, mime_type=attachment.mime_type)


def send_slack_message_to_member(
    member: Member,
    ctx: TaskContext,
    trello_card: trello.TrelloCard,
    completion: CardCompletionInfo,
    slack_interaction: SlackInteraction | None = None,
) -> Optional[tuple[str, str]]:
    token = config.get("SLACK_BOT_TOKEN")
    if not token:
        logger.warning("No SLACK_BOT_TOKEN configured; skipping Slack send")
        return None

    slack_client = WebClient(token=token)
    email = get_slack_email_for_member(member)
    slack_user = lookup_slack_user_by_email(slack_client, email)
    if not slack_user:
        logger.info(f"Member {member.email} does not have a Slack account linked.")
        return None

    requirements = CardRequirements.from_card(trello_card)

    if slack_interaction is None:
        size_str = " small" if (requirements.size == TaskSize.SMALL or requirements.size == TaskSize.TRIVIAL) else ""
        text = f"Hi {member.firstname}! While you're at the makerspace you've been assigned a{size_str} task:\n\n*{trello_card.name}*\n{trello_card.desc}\n\nPlease try to do it while you're here."
    else:
        text = f"Ok, here's a new task:\n\n*{trello_card.name}*\n{trello_card.desc}"

    text = convert_trello_markdown_to_slack_markdown(text)

    # Upload Trello attachments to Slack and prepare image blocks
    image_blocks = []
    for attachment in trello_card.attachments or []:
        if attachment.mimeType.startswith("image/"):
            slack_file = upload_image_to_slack(slack_client, attachment)
            if slack_file:
                image_blocks.append(
                    ImageBlock(
                        slack_file={"url": slack_file},
                        alt_text="Illustrative image",
                    )
                )

    help_block = None
    experienced_members = [m for m in completion.present_members_with_experience if m.member_id != member.member_id][
        :10
    ]
    experienced_members_slack = lookup_slack_users(slack_client, experienced_members)[:3]
    if experienced_members_slack:
        help_text = f"If you need help with this task, you can ask {format_member_mention_list(experienced_members_slack)} who have done it before. They should be at the space right now."
        help_block = SectionBlock(text=MarkdownTextObject(text=help_text))

    blocks: list[Block] = [
        DividerBlock(),
        SectionBlock(text=MarkdownTextObject(text=text)),
        *[
            SectionBlock(text=MarkdownTextObject(text=text))
            for text in requirements.introduction_messages_for_context(ctx)
        ],
        *([help_block] if help_block is not None else []),
        ActionsBlock(
            elements=[
                ButtonElement(
                    text=PlainTextObject(text="I did it", emoji=True),
                    action_id="task_feedback_done",
                    value=f"done",
                    style="primary",  # Makes the button green
                ),
                StaticSelectElement(
                    placeholder=PlainTextObject(text="I couldn't do it", emoji=True),
                    action_id="task_feedback_not_done",
                    options=[
                        Option(
                            text=PlainTextObject(text="I did something else for the space instead", emoji=True),
                            value=f"not_done_did_something_else",
                        ),
                        Option(
                            text=PlainTextObject(text="I couldn't figure out how", emoji=True),
                            value=f"not_done_confused",
                        ),
                        Option(
                            text=PlainTextObject(text="I forgot", emoji=True),
                            value=f"not_done_forgot",
                        ),
                        Option(
                            text=PlainTextObject(text="I didn't have time", emoji=True),
                            value=f"not_done_no_time",
                        ),
                        Option(
                            text=PlainTextObject(text="Already done by someone else", emoji=True),
                            value=f"already_completed_by_someone_else",
                        ),
                        Option(
                            text=PlainTextObject(text="Other", emoji=True),
                            value=f"not_done_other",
                        ),
                    ],
                ),
                ButtonElement(
                    text=PlainTextObject(text="↻ Give me something else", emoji=True),
                    action_id="task_feedback_new_task",
                    value=f"new_task",
                ),
            ]
        ),
        *image_blocks,  # Add image blocks to the message
    ]

    host = config.get("HOST_BACKEND")

    try:
        if slack_interaction is not None:
            # Respond to an existing message
            slack_response = slack_client.chat_update(
                channel=slack_interaction.channel.id,
                ts=slack_interaction.message.ts,
                text=text,
                blocks=blocks,
            )
        else:
            slack_response = slack_client.chat_postMessage(channel=slack_user, text=text, blocks=blocks)
    except SlackApiError as e:
        logger.error(f"Failed to send Slack message to #{member.member_number}: {e.response['error']}")
        raise

    channel = slack_response.get("channel", "")
    ts = slack_response.get("ts", "")
    assert channel is not None
    assert ts is not None

    if not host.startswith("https://"):
        # Likely not a public URL, we are likely in dev mode
        # Post curl commands to emulate the slack button options
        actions = [
            ("task_feedback_done", "done"),
            ("task_feedback_not_done", "not_done_did_something_else"),
            ("task_feedback_not_done", "not_done_confused"),
            ("task_feedback_not_done", "not_done_forgot"),
            ("task_feedback_not_done", "not_done_no_time"),
            ("task_feedback_not_done", "not_done_other"),
            ("task_feedback_not_done", "already_completed_by_someone_else"),
            ("task_feedback_new_task", "new_task"),
        ]

        logger.info(f"Dev mode: Use the following curl commands to simulate Slack button actions:")
        for action_type, value in actions:
            new_interaction = SlackInteraction(
                actions=[SlackInteractionAction(action_id=action_type, value=f"{value}")],
                user=SlackUser(id=slack_user),
                message=SlackMessage(ts=ts),
                trigger_id="",
                channel=SlackChannel(id=channel),
            )
            new_interaction_json = to_json(new_interaction)
            new_interaction_json = new_interaction_json.replace("'", "\\'")  # Poor-man's escaping for curl
            print(
                f"curl -X POST {get_api_url('/tasks/slack/interaction')} -H 'Content-Type: application/x-www-form-urlencoded' --data-urlencode 'payload={new_interaction_json}'"
            )

    return (channel, ts)


def select_card_for_member(ctx: TaskContext, ignore_reasons: list[str]) -> Optional[trello.TrelloCard]:
    visits = visit_events_by_member_id(datetime.now() - timedelta(days=30), datetime.now())

    ASSIGN_DELAY = timedelta(minutes=3)
    reference_task_assignment_contexts = [
        TaskContext.from_cache(m, visit_time + ASSIGN_DELAY)
        for m, visit_times in visits.items()
        for (visit_time, _) in visit_times
    ]

    cards = trello.cached_cards(trello.SOURCE_LIST_NAME)
    card_id_by_short_link = {card.shortLink: card.id for card in cards if card.shortLink}

    total_weight = 0.0
    picked_card: Optional[trello.TrelloCard] = None

    scores = [
        (
            card,
            task_score(
                CardRequirements.from_card(card, card_id_by_short_link),
                CardCompletionInfo.from_card(card),
                ctx,
                reference_task_assignment_contexts,
                ignore_reasons,
                cards,
            ),
        )
        for card in cards
    ]

    scores.sort(
        key=lambda s: (
            s[1].score,
            s[1].cannot_be_assigned_reason.reason if s[1].cannot_be_assigned_reason is not None else "",
        ),
        reverse=True,
    )

    # Filter out scores that are lower than 5% of the maximum to avoid long-tail picks
    if scores:
        max_score = scores[0][1].score
        threshold = max_score * 0.05
        for s in scores:
            if s[1].score < threshold and s[1].cannot_be_assigned_reason is None:
                s[1].multiply_score(0.0, f"Long tail filter (below {threshold:.1f})")

    for card, score in scores:
        # Use reservoir sampling to pick a card randomly with weights
        assert score.score >= 0
        if score.score > 0:
            total_weight += score.score
            rnd = random()
            if picked_card is None or rnd < (score.score / total_weight):
                picked_card = card

    for card, score in scores:
        if score.cannot_be_assigned_reason is not None:
            print(f"    N/A: {card.name.ljust(70)} {RED_ANSI}{score.cannot_be_assigned_reason.reason}{RESET_ANSI}")
        else:
            color = BLUE_ANSI if card == picked_card else ""
            print(f"{score.score:7.2f}: {color}{card.name}{RESET_ANSI}")
            print(f"{GREY_ANSI}{score.score_calculation_summary('    ', 70 + 5)}{RESET_ANSI}")

    return picked_card


def delegate_task_for_member(
    member_id: int,
    slack_interaction: SlackInteraction | None = None,
    force: bool = False,
    ignore_reasons: list[str] = [],
    picked_card: trello.TrelloCard | None = None,
) -> Optional[int]:
    ctx = TaskContext.from_member(member_id, datetime.now())

    # Check if member has disabled task delegation
    if not force and slack_interaction is None:
        if not is_task_delegation_enabled(member_id):
            logger.info(f"Member {member_id} has disabled task delegation; skipping delegation")
            return None

    # skip if recently got a task
    if member_recently_received_task(ctx) and not force and slack_interaction is None:
        logger.info(f"Member {member_id} received a task recently; skipping delegation")
        return None

    # If 3 tasks have been ignored in a row since the last preference question, ask again.
    if not force and slack_interaction is None:
        if should_ask_delegation_preference(member_id, ctx.member.last_assigned_tasks):
            member = db_session.get(Member, member_id)
            if member:
                ask_delegation_preference_question(member)
                db_session.commit()
                logger.info(f"Queued delegation preference question for member {member_id}")
                return None

    if picked_card is None:
        picked_card = select_card_for_member(ctx, ignore_reasons)

    print()
    if picked_card:
        member = db_session.get(Member, member_id)

        if member:
            print(
                f"Selected card for member #{member.member_number} ({member.firstname} {member.lastname}): {picked_card.name}"
            )

            token = config.get("SLACK_BOT_TOKEN")
            if token:
                # Check if this task requires a room preference and member hasn't answered yet
                requirements = CardRequirements.from_card(picked_card)
                if requirements.size != TaskSize.TRIVIAL and ctx.member.self_reported_skill_level is None:
                    slack_client = WebClient(token=token)
                    ask_skill_level_question(member, slack_client, slack_interaction, force=force)
                    logger.info(f"Asked member {member_id} for skill level before assigning task")
                    return None

                if requirements.location is not None and ctx.member.preferred_rooms is None:
                    # Ask for room preferences instead of assigning the task
                    slack_client = WebClient(token=token)
                    cards = trello.cached_cards(trello.SOURCE_LIST_NAME)
                    available_rooms = get_all_room_labels(cards)
                    ask_room_preference_question(member, slack_client, available_rooms, slack_interaction)
                    logger.info(f"Asked member {member_id} for room preferences before assigning task")
                    return None

                # The skills question waits until the member has completed a task, so that a first visit
                # does not start with three questions in a row.
                if (
                    requirements.size != TaskSize.TRIVIAL
                    and ctx.member.skills is None
                    and ctx.member.total_completed_tasks >= 1
                ):
                    slack_client = WebClient(token=token)
                    ask_skills_question(member, slack_client, slack_interaction)
                    logger.info(f"Asked member {member_id} for skills before assigning task")
                    return None

        completion = CardCompletionInfo.from_card(picked_card)
        log_id = assign_task_to_member(ctx, picked_card, completion, slack_interaction)
        return log_id
    else:
        print(f"No card selected for member {member_id}")
        return None


def assign_task_to_member(
    ctx: TaskContext,
    card: trello.TrelloCard,
    card_completion: CardCompletionInfo,
    slack_interaction: SlackInteraction | None,
) -> Optional[int]:
    member_id = ctx.member.member_id
    member = db_session.get(Member, member_id)
    if not member:
        raise ValueError(f"Member {member_id} not found in db")

    with db_session.begin_nested() as nested:  # Start a transaction
        # create log entry
        log = TaskDelegationLog(
            member_id=member_id,
            card_id=card.id,
            card_name=card.name,
            # template_card_id=card_completion.template_card_id,
            task_size=CardRequirements.from_card(card).size,
            action="assigned",
            details=f"",
            slack_channel_id=None,
            slack_message_ts=None,
        )

        db_session.add(log)

        labels = [TaskDelegationLogLabel(log=log, label=label.name) for label in card.labels]
        for label in labels:
            db_session.add(label)

        db_session.flush()  # get id

        # send Slack message
        try:
            data = send_slack_message_to_member(member, ctx, card, card_completion, slack_interaction)
            if data is None:
                nested.rollback()
                return None

            channel, message_ts = data
            log.slack_channel_id = channel
            log.slack_message_ts = message_ts
        except Exception as e:
            logger.exception("Failed to send Slack message")
            nested.rollback()
            return None

        id: int = log.id

    db_session.commit()
    return id


def mark_ignored_tasks() -> None:
    """
    Mark tasks in the task delegation log as ignored if they are older than a certain threshold.
    This allows them to be assigned to other members.
    """
    threshold = datetime.now() - timedelta(days=1)
    logs = (
        db_session.execute(
            select(TaskDelegationLog)
            .where(TaskDelegationLog.action == "assigned")
            .where(TaskDelegationLog.created_at < threshold)
        )
        .scalars()
        .all()
    )

    token = config.get("SLACK_BOT_TOKEN")
    slack_client = WebClient(token) if token is not None else None

    for log in logs:
        log.action = "ignored"
        db_session.add(log)

        member = db_session.get(Member, log.member_id)
        assert member is not None

        try:
            trello.add_comment_to_card(
                log.card_id,
                f"Member #{member.member_number} {member.firstname} {member.lastname} ignored this task.",
            )
        except Exception as e:
            logger.error(f"Failed to add comment to Trello card {log.card_id}: {e}")

        if slack_client is not None and log.slack_channel_id is not None and log.slack_message_ts is not None:
            try:
                slack_client.chat_update(
                    channel=log.slack_channel_id,
                    ts=log.slack_message_ts,
                    text=f":pleading_face: Marking the task *{log.card_name}* as ignored since we didn't hear from you. We'll try to assign you a different task next time you're at the makerspace.",
                    blocks=[],
                )
            except SlackApiError as e:
                logger.error(f"Failed to update Slack message for ignored task: {e.response['error']}")

        if slack_client is not None and TASK_LOG_CHANNEL is not None:
            try:
                slack_client.chat_postMessage(
                    channel=TASK_LOG_CHANNEL,
                    text=f"Member #{member.member_number} {member.firstname} {member.lastname} ignored the task *{log.card_name}*.",
                )
            except SlackApiError as e:
                logger.error(f"Failed to post to task log channel: {e.response['error']}")

    db_session.commit()


def process_new_visits() -> None:
    """
    Look for new physical_access_log entries and delegate tasks for members who visited.
    Uses a Redis-stored last processed ID to avoid reprocessing.
    """
    settings = GlobalSettings()
    if not settings.task_delegator_enabled.read():
        return

    last_id = int(redis_connection.get(REDIS_LAST_ID_KEY) or b"0")

    mark_ignored_tasks()

    # Note: we only consider recent visits, since the redis data is ephemeral and may be lost on rebuilds of the container
    q = (
        select(PhysicalAccessEntry)
        .where(
            PhysicalAccessEntry.id > last_id, PhysicalAccessEntry.created_at > datetime.now() - timedelta(minutes=20)
        )
        .order_by(PhysicalAccessEntry.id.asc())
    )
    rows = db_session.execute(q).scalars().all()
    max_seen = last_id
    for entry in rows:
        max_seen = max(max_seen, entry.id)
        if entry.member_id is not None:
            delegate_task_for_member(entry.member_id)

    redis_connection.set(REDIS_LAST_ID_KEY, str(max_seen))
    db_session.commit()


def get_all_room_labels(cards: list[trello.TrelloCard]) -> list[str]:
    """Extract all unique room labels from cards."""
    rooms = set()
    for card in cards:
        for label in card.labels:
            if label.name.startswith("Room: "):
                rooms.add(label.name.split("Room: ")[1])
    return sorted(list(rooms))


def has_pending_question(member_id: int) -> bool:
    """Check if member has a pending unanswered question that was asked recently."""
    cache_key = f"question_pending:{member_id}"
    return redis_connection.exists(cache_key) > 0


def set_pending_question(member_id: int) -> None:
    """Mark that a member has been asked a question."""
    cache_key = f"question_pending:{member_id}"
    redis_connection.setex(cache_key, timedelta(hours=2), "1")


def clear_pending_question(member_id: int) -> None:
    """Clear the pending question flag when member answers."""
    cache_key = f"question_pending:{member_id}"
    redis_connection.delete(cache_key)


def should_ask_delegation_preference(member_id: int, last_assigned_tasks: list[TaskDelegationLogSimple]) -> bool:
    """Return True if 3 tasks have been ignored in a row since the last delegation preference message was sent."""
    streak = consecutive_ignored_tasks(last_assigned_tasks)
    if len(streak) < 3:
        return False
    last_message_date = db_session.execute(
        select(Message.created_at)
        .where(
            Message.member_id == member_id,
            Message.template == MessageTemplate.TASK_DELEGATION_PREFERENCE.value,
            Message.status != Message.FAILED,
        )
        .order_by(Message.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    return last_message_date is None or streak[2].created_at > last_message_date


def ask_room_preference_question(
    member: Member,
    slack_client: WebClient,
    available_rooms: list[str],
    slack_interaction: SlackInteraction | None = None,
) -> Optional[tuple[str, str]]:
    """Ask the member about their room preferences via Slack."""
    # Check if member already has a pending question
    if has_pending_question(member.member_id):
        logger.info(f"Member {member.member_id} already has a pending question, not asking again")
        return None

    email = get_slack_email_for_member(member)
    slack_user = lookup_slack_user_by_email(slack_client, email)
    if not slack_user:
        logger.info(f"Member {member.email} does not have a Slack account linked.")
        return None

    text = f"Hi {member.firstname}! You'll be assigned a small task at the makerspace today. But before we do that, we'd like to know: *Which rooms at the makerspace do you care about the most?*\n\nSelect all that apply. This helps us assign you tasks that are most relevant to you."

    # Create checkboxes for each room
    options = [Option(text=PlainTextObject(text=room, emoji=True), value=room) for room in available_rooms]

    blocks: list[Block] = [
        DividerBlock(),
        SectionBlock(text=MarkdownTextObject(text=text)),
        ActionsBlock(
            block_id="room_preferences",
            elements=[
                CheckboxesElement(
                    action_id="room_preference_checkboxes",
                    options=options,
                )
            ],
        ),
        ActionsBlock(
            elements=[
                ButtonElement(
                    text=PlainTextObject(text="Submit", emoji=True),
                    action_id="room_preference_submit",
                    value="submit",
                    style="primary",
                )
            ]
        ),
    ]

    try:
        if slack_interaction is not None:
            slack_response = slack_client.chat_update(
                channel=slack_interaction.channel.id,
                ts=slack_interaction.message.ts,
                text=text,
                blocks=blocks,
            )
        else:
            slack_response = slack_client.chat_postMessage(
                channel=slack_user,
                text=text,
                blocks=blocks,
            )
    except SlackApiError as e:
        logger.error(f"Failed to send room preference question to #{member.member_number}: {e.response['error']}")
        raise

    # Mark that we've asked this member a question
    set_pending_question(member.member_id)

    channel = slack_response.get("channel", "")
    ts = slack_response.get("ts", "")
    return (channel, ts)


def ask_skill_level_question(
    member: Member,
    slack_client: WebClient,
    slack_interaction: SlackInteraction | None = None,
    force: bool = False,
) -> Optional[tuple[str, str]]:
    """Ask the member about skill level via Slack."""
    # Check if member joined within the past 2 months - if so, automatically mark as beginner
    if member.created_at and datetime.now() - member.created_at < timedelta(days=60):
        logger.info(f"Member {member.member_id} joined recently ({member.created_at}), auto-marking as beginner")
        valid_skill_levels = ["beginner", "intermediate", "advanced", "expert"]
        new_pref = MemberPreference(
            member_id=member.member_id,
            question_type=MemberPreferenceQuestionType.SKILL_LEVEL,
            available_options=",".join(valid_skill_levels),
            selected_options="auto_beginner",
        )
        db_session.add(new_pref)
        db_session.commit()
        return None

    # Check if member already has a pending question
    if has_pending_question(member.member_id) and not force:
        logger.info(f"Member {member.member_id} already has a pending question, not asking again")
        return None

    email = get_slack_email_for_member(member)
    slack_user = lookup_slack_user_by_email(slack_client, email)
    if not slack_user:
        logger.info(f"Member {member.email} does not have a Slack account linked.")
        return None

    text = f"Hi {member.firstname}! You'll be assigned a small task at the makerspace today. But before we do that, we'd like to know: *How much experience do you have with the makerspace?*\n\nThis will help us assign you tasks that are most relevant to your skill level."

    blocks: list[Block] = [
        DividerBlock(),
        SectionBlock(text=MarkdownTextObject(text=text)),
        SectionBlock(
            text=MarkdownTextObject(
                text="• *Beginner* - New member, still learning the basics\n"
                "• *Intermediate* - Comfortable with some machines and areas\n"
                "• *Advanced* - Familiar with many machines and how things work\n"
                "• *Expert* - Deep knowledge of machines and the association"
            )
        ),
        ActionsBlock(
            block_id="skill_level",
            elements=[
                ButtonElement(
                    text=PlainTextObject(text="Beginner", emoji=True),
                    action_id="skill_level_submit_beginner",
                    value="beginner",
                ),
                ButtonElement(
                    text=PlainTextObject(text="Intermediate", emoji=True),
                    action_id="skill_level_submit_intermediate",
                    value="intermediate",
                ),
                ButtonElement(
                    text=PlainTextObject(text="Advanced", emoji=True),
                    action_id="skill_level_submit_advanced",
                    value="advanced",
                ),
                ButtonElement(
                    text=PlainTextObject(text="Expert", emoji=True),
                    action_id="skill_level_submit_expert",
                    value="expert",
                ),
            ],
        ),
    ]

    try:
        if slack_interaction is not None:
            slack_response = slack_client.chat_update(
                channel=slack_interaction.channel.id,
                ts=slack_interaction.message.ts,
                text="How much experience do you have with the makerspace?",
                blocks=blocks,
            )
        else:
            slack_response = slack_client.chat_postMessage(
                channel=slack_user,
                text="How much experience do you have with the makerspace?",
                blocks=blocks,
            )
    except SlackApiError as e:
        logger.error(f"Failed to send skill level question to #{member.member_number}: {e.response['error']}")
        raise

    # Mark that we've asked this member a question
    set_pending_question(member.member_id)

    channel = slack_response.get("channel", "")
    ts = slack_response.get("ts", "")
    return (channel, ts)


def ask_skills_question(
    member: Member,
    slack_client: WebClient,
    slack_interaction: SlackInteraction | None = None,
) -> Optional[tuple[str, str]]:
    """Ask the member which practical skills they have via Slack.

    Returns the channel and timestamp of the question, or None if it was not asked because the member
    has another unanswered question or no Slack account.
    """
    if has_pending_question(member.member_id):
        logger.info(f"Member {member.member_id} already has a pending question, not asking again")
        return None

    email = get_slack_email_for_member(member)
    slack_user = lookup_slack_user_by_email(slack_client, email)
    if not slack_user:
        logger.info(f"Member {member.email} does not have a Slack account linked.")
        return None

    summary = "Which skills do you have?"
    text = (
        f"Hi {member.firstname}! You'll be assigned a small task at the makerspace today. "
        f"But before we do that, we'd like to know: *{summary}*\n\n"
        "Pick the things you know in each list. "
        "This helps us find tasks that suit you, both here and on community days."
    )
    blocks = skills_question_blocks(text)

    try:
        if slack_interaction is not None:
            slack_response = slack_client.chat_update(
                channel=slack_interaction.channel.id,
                ts=slack_interaction.message.ts,
                text=summary,
                blocks=blocks,
            )
        else:
            slack_response = slack_client.chat_postMessage(channel=slack_user, text=summary, blocks=blocks)
    except SlackApiError as e:
        logger.error(f"Failed to send skills question to #{member.member_number}: {e.response['error']}")
        raise

    set_pending_question(member.member_id)

    return (slack_response.get("channel", ""), slack_response.get("ts", ""))


def ask_delegation_preference_question(member: Member) -> None:
    """Queue a Slack message asking the member whether they want to continue receiving task suggestions."""
    text = (
        f"Hi {member.firstname}! We've noticed you haven't responded to the last few task suggestions. "
        f"Would you like to continue receiving task suggestions?"
    )

    blocks: list[Block] = [
        DividerBlock(),
        SectionBlock(text=MarkdownTextObject(text=text)),
        ActionsBlock(
            block_id="task_delegation_preference",
            elements=[
                ButtonElement(
                    text=PlainTextObject(text="Yes, keep sending tasks", emoji=True),
                    action_id="task_delegation_preference_yes",
                    value="yes",
                    style="primary",
                ),
                ButtonElement(
                    text=PlainTextObject(text="No, stop sending tasks", emoji=True),
                    action_id="task_delegation_preference_no",
                    value="no",
                    style="danger",
                ),
            ],
        ),
    ]

    send_message(
        template=MessageTemplate.TASK_DELEGATION_PREFERENCE,
        member=member,
        db_session=db_session,
        recipient=member.email,
        recipient_type="slack",
        subject="Continue receiving task suggestions?",
        body=json.dumps([block.to_dict() for block in blocks]),
    )
    logger.info(f"Queued delegation preference question for member #{member.member_number}")
