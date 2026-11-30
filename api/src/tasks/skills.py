"""The practical skills members can report having, and the Slack question that collects them.

The skill list comes from the kinds of work on the task delegation board and the community day board.
"""

from dataclasses import dataclass

from slack.types import SlackViewStateValue
from slack_sdk.models.blocks import (
    ActionsBlock,
    Block,
    ButtonElement,
    DividerBlock,
    MarkdownTextObject,
    Option,
    PlainTextObject,
    SectionBlock,
    StaticMultiSelectElement,
)

# Ordered from lowest to highest: a skill chosen at several levels is stored at the highest one.
SKILL_LEVELS = ("beginner", "experienced")

SKILL_BLOCK_PREFIX = "skills_"
SKILL_SELECT_ACTION = "skill_select"
SKILLS_SUBMIT_ACTION = "skills_submit"

# Slack rejects option texts longer than this.
MAX_OPTION_TEXT_LENGTH = 75


@dataclass(frozen=True)
class Skill:
    # Contract: keys are stored in member_preferences, so a key is never renamed or reused.
    key: str
    name: str
    # Shown after the name in the question. Empty when the name says enough.
    examples: str = ""

    @property
    def label(self) -> str:
        return f"{self.name} ({self.examples})" if self.examples else self.name


SKILLS = (
    Skill("woodworking", "Woodworking"),
    Skill("metalworking", "Metalworking", "lathe, mill, cutting"),
    Skill("welding", "Welding"),
    Skill("powder_coating", "Powder coating"),
    Skill("electronics", "Electronics", "soldering, circuits"),
    Skill("electricity", "Electricity", "outlets, lights, wiring"),
    Skill("construction", "Building and mounting", "shelves, doors, walls"),
    Skill("painting", "Painting", "walls and floors"),
    Skill("pipes", "Compressed air and ventilation"),
    Skill("it", "IT and networking"),
    Skill("programming", "Programming"),
    Skill("3d_printing", "3D printing"),
    Skill("cad", "CAD"),
    Skill("laser_cutting", "Laser cutting"),
    Skill("design", "Graphic design", "signs, labels"),
    Skill("textiles", "Textiles", "sewing, embroidery"),
    Skill("writing", "Writing and documentation", "wiki, instructions"),
)

SKILLS_BY_KEY = {skill.key: skill for skill in SKILLS}

# Every answer a member can give, in the "skill:level" form stored in member_preferences.
AVAILABLE_SKILL_OPTIONS = [f"{skill.key}:{level}" for skill in SKILLS for level in SKILL_LEVELS]


def format_skills(skills: dict[str, str]) -> str:
    """Serialize skill levels by skill key to the comma-separated form stored in member_preferences."""
    return ",".join(f"{key}:{level}" for key, level in skills.items())


def parse_skills(selected_options: str) -> dict[str, str]:
    """Parse stored skills into levels by skill key.

    Skills or levels that no longer exist are dropped, so old answers survive changes to the skill list.
    """
    skills: dict[str, str] = {}
    for option in selected_options.split(","):
        key, _, level = option.strip().partition(":")
        if key in SKILLS_BY_KEY and level in SKILL_LEVELS:
            skills[key] = level
    return skills


def describe_skills(skills: dict[str, str]) -> str:
    """Human readable summary of a member's skills, for example "Woodworking (experienced), Textiles (beginner)"."""
    if not skills:
        return "no particular skills"
    return ", ".join(f"{SKILLS_BY_KEY[key].name} ({level})" for key, level in skills.items())


def skills_from_slack_state(state_values: dict[str, dict[str, SlackViewStateValue]]) -> dict[str, str]:
    """Read the level chosen for each skill from the state of a submitted skills question.

    Skills chosen at no level are omitted. Raises ValueError for a skill that does not exist.
    """
    levels: dict[str, str] = {}
    for level in SKILL_LEVELS:
        selected = state_values.get(f"{SKILL_BLOCK_PREFIX}{level}", {}).get(SKILL_SELECT_ACTION)
        for option in (selected.selected_options if selected else None) or []:
            if option.value not in SKILLS_BY_KEY:
                raise ValueError(f"Invalid skill selected: {option.value}")
            levels[option.value] = level
    return {skill.key: levels[skill.key] for skill in SKILLS if skill.key in levels}


LEVEL_QUESTIONS = {
    "experienced": "*Experienced*\nI can do this on my own, and I know quite a bit",
    "beginner": "*Beginner*\nI have tried it and can help out",
}


def skills_question_blocks(intro: str) -> list[Block]:
    """Slack blocks asking which skills a member has: one multi-select per level and a submit button.

    A skill chosen at no level means the member has no experience with it.
    """
    skill_options = [Option(text=PlainTextObject(text=skill.label, emoji=True), value=skill.key) for skill in SKILLS]
    blocks: list[Block] = [DividerBlock(), SectionBlock(text=MarkdownTextObject(text=intro))]
    for level in reversed(SKILL_LEVELS):
        blocks.append(
            SectionBlock(
                block_id=f"{SKILL_BLOCK_PREFIX}{level}",
                text=MarkdownTextObject(text=LEVEL_QUESTIONS[level]),
                accessory=StaticMultiSelectElement(
                    action_id=SKILL_SELECT_ACTION,
                    placeholder=PlainTextObject(text="Choose skills", emoji=True),
                    options=skill_options,
                ),
            )
        )
    blocks.append(
        ActionsBlock(
            elements=[
                ButtonElement(
                    text=PlainTextObject(text="Submit", emoji=True),
                    action_id=SKILLS_SUBMIT_ACTION,
                    value="submit",
                    style="primary",
                )
            ]
        )
    )
    return blocks
