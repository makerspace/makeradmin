import unittest

from serde.json import from_json
from slack.types import SlackInteraction

from tasks.skills import (
    AVAILABLE_SKILL_OPTIONS,
    MAX_OPTION_TEXT_LENGTH,
    SKILL_SELECT_ACTION,
    SKILLS,
    SKILLS_SUBMIT_ACTION,
    describe_skills,
    format_skills,
    parse_skills,
    skills_from_slack_state,
    skills_question_blocks,
)


def _interaction(state_values: str) -> SlackInteraction:
    return from_json(
        SlackInteraction,
        '{"actions": [{"action_id": "skills_submit", "value": "submit"}], "user": {"id": "U1"},'
        ' "message": {"ts": "1.0"}, "trigger_id": "t", "channel": {"id": "C1"},'
        f' "state": {{"values": {state_values}}}}}',
    )


class SkillsStorageTest(unittest.TestCase):
    def test_format_and_parse_round_trip(self) -> None:
        skills = {"woodworking": "experienced", "textiles": "beginner"}

        self.assertEqual(format_skills(skills), "woodworking:experienced,textiles:beginner")
        self.assertEqual(parse_skills(format_skills(skills)), skills)

    def test_answer_without_skills_parses_to_empty(self) -> None:
        self.assertEqual(parse_skills(""), {})

    def test_removed_skills_and_levels_are_dropped(self) -> None:
        self.assertEqual(
            parse_skills("basket_weaving:experienced,woodworking:guru,textiles:beginner"), {"textiles": "beginner"}
        )

    def test_every_available_option_parses(self) -> None:
        self.assertEqual(len(parse_skills(",".join(AVAILABLE_SKILL_OPTIONS))), len(SKILLS))

    def test_describe_skills(self) -> None:
        self.assertEqual(describe_skills({"woodworking": "experienced"}), "Woodworking (experienced)")
        self.assertEqual(describe_skills({}), "no particular skills")


class SkillsSlackTest(unittest.TestCase):
    def test_question_has_one_multi_select_per_level_and_a_submit_button(self) -> None:
        blocks = [block.to_dict() for block in skills_question_blocks("Which skills do you have?")]

        selects = [b for b in blocks if b.get("accessory", {}).get("action_id") == SKILL_SELECT_ACTION]
        self.assertEqual([b["block_id"] for b in selects], ["skills_experienced", "skills_beginner"])
        for select in selects:
            options = select["accessory"]["options"]
            self.assertEqual([o["value"] for o in options], [skill.key for skill in SKILLS])
            for option in options:
                self.assertLessEqual(len(option["text"]["text"]), MAX_OPTION_TEXT_LENGTH)
        self.assertEqual(blocks[-1]["elements"][0]["action_id"], SKILLS_SUBMIT_ACTION)

    def test_reads_chosen_skills_per_level(self) -> None:
        payload = _interaction(
            '{"skills_experienced": {"skill_select": {"type": "multi_static_select",'
            ' "selected_options": [{"value": "woodworking"}]}},'
            ' "skills_beginner": {"skill_select": {"type": "multi_static_select",'
            ' "selected_options": [{"value": "electronics"}]}}}'
        )
        assert payload.state is not None

        self.assertEqual(
            skills_from_slack_state(payload.state.values), {"woodworking": "experienced", "electronics": "beginner"}
        )

    def test_skill_chosen_at_both_levels_is_stored_as_experienced(self) -> None:
        payload = _interaction(
            '{"skills_experienced": {"skill_select": {"type": "multi_static_select",'
            ' "selected_options": [{"value": "textiles"}]}},'
            ' "skills_beginner": {"skill_select": {"type": "multi_static_select",'
            ' "selected_options": [{"value": "textiles"}]}}}'
        )
        assert payload.state is not None

        self.assertEqual(skills_from_slack_state(payload.state.values), {"textiles": "experienced"})

    def test_untouched_question_means_no_skills(self) -> None:
        payload = _interaction(
            '{"skills_experienced": {"skill_select": {"type": "multi_static_select", "selected_options": []}}}'
        )
        assert payload.state is not None

        self.assertEqual(skills_from_slack_state(payload.state.values), {})

    def test_unknown_skill_is_rejected(self) -> None:
        payload = _interaction(
            '{"skills_beginner": {"skill_select": {"type": "multi_static_select",'
            ' "selected_options": [{"value": "basket_weaving"}]}}}'
        )
        assert payload.state is not None

        with self.assertRaises(ValueError):
            skills_from_slack_state(payload.state.values)
