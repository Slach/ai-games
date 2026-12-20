"""Tests for the outcome video storyboard: prompt, schema, validation and the LLM call."""

import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from game_server import TURN_STORYBOARD_SCHEMA, GameServer  # noqa: E402
import video_builder  # noqa: E402
from prompts import build_turn_storyboard_prompts  # noqa: E402

OUTCOME = {
    "outcome_narrative": "Кристаллы задрожали в унисон.",
    "personal_outcomes": [{"character_name": "Slach", "role": "Ксенобиолог", "outcome_text": "Обжёг ладони."}],
    "dead_crew_members": [{"entity_id": "n_pilot", "name": "Марк Ланской", "cause": "сгорел в шахте"}],
    "crew_injured": [{"entity_id": "p7", "name": "Slach", "severity": "minor"}],
    "next_turn_hook": "Рой сжимает пространство.",
}

CATALOG = [
    {"key": "outcome", "subject": "", "desc": "результат хода"},
    {"key": "portrait:Slach", "subject": "Slach", "desc": "портрет: Slach"},
]

CAST = [{"name": "Slach", "role": "Ксенобиолог", "personality": "упрямый, любопытный"}]

STORYBOARD = {
    "shots": [
        {
            "image": "outcome",
            "framing": "wide",
            "caption": "Кристаллы резонируют.",
            "lines": [{"speaker": "Slach", "text": "Отходим! Оно реагирует на тепло."}],
        },
        {"image": "portrait:Slach", "framing": "close_up", "caption": "", "lines": []},
    ]
}


class BuildTurnStoryboardPromptsTests(unittest.TestCase):
    def test_ru_prompt_carries_outcome_pictures_cast_and_rules(self):
        system, user = build_turn_storyboard_prompts("ru", OUTCOME, CATALOG, CAST)
        self.assertIn("синтезатор речи", system)
        self.assertIn("Исход: Кристаллы задрожали в унисон.", user)
        self.assertIn("- Slach (Ксенобиолог): Обжёг ладони.", user)
        self.assertIn("- Марк Ланской: сгорел в шахте", user)
        self.assertIn("- outcome — результат хода", user)
        self.assertIn("- portrait:Slach — портрет: Slach", user)
        self.assertIn("- Slach — Ксенобиолог (упрямый, любопытный)", user)
        self.assertIn("НЕ озвучивается", user)
        self.assertIn("Всё на русском языке.", user)
        self.assertNotIn("не прошёл проверку", user)

    def test_en_prompt(self):
        system, user = build_turn_storyboard_prompts("en", OUTCOME, CATALOG, CAST)
        self.assertIn("speech synthesizer", system)
        self.assertIn("Outcome: Кристаллы задрожали в унисон.", user)
        self.assertIn("NOT voiced", user)
        self.assertIn("Respond in English.", user)

    def test_errors_are_replayed_for_the_retry(self):
        _system, user = build_turn_storyboard_prompts(
            "ru", OUTCOME, CATALOG, CAST, errors=["shot 1: unknown image 'finale'"],
        )
        self.assertTrue(user.endswith("\nИсправь ровно эти ошибки, остальное не меняй."))
        self.assertIn("- shot 1: unknown image 'finale'", user)
        _system, user = build_turn_storyboard_prompts(
            "en", OUTCOME, CATALOG, CAST, errors=["shot 2: unknown speaker 'Nobody'"],
        )
        self.assertIn("The previous answer failed validation:", user)
        self.assertIn("- shot 2: unknown speaker 'Nobody'", user)


class TurnStoryboardSchemaTests(unittest.TestCase):
    def test_schema_is_strict_with_the_shared_framing_vocabulary(self):
        schema = TURN_STORYBOARD_SCHEMA["json_schema"]["schema"]
        shot = schema["properties"]["shots"]["items"]
        self.assertTrue(TURN_STORYBOARD_SCHEMA["json_schema"]["strict"])
        self.assertEqual(
            sorted(shot["required"]), ["caption", "framing", "image", "lines"],
        )
        self.assertEqual(shot["properties"]["framing"]["enum"], list(video_builder.FRAMING_ZOOM))
        line = shot["properties"]["lines"]["items"]
        self.assertEqual(line["required"], ["speaker", "text"])
        self.assertFalse(line["additionalProperties"])


class GenerateTurnStoryboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_calls_llm_with_the_storyboard_use_case_and_returns_the_answer(self):
        gm = GameServer(language="ru")
        call = AsyncMock(return_value=STORYBOARD)
        with patch.object(GameServer, "_call_llm", new=call):
            answer = await gm.generate_turn_storyboard(
                OUTCOME, CATALOG, CAST, game_id="g1", player_id=None, turn=3, kind="turn_storyboard",
            )
        self.assertEqual(answer, STORYBOARD)
        self.assertEqual(call.await_count, 1)
        kwargs = call.await_args.kwargs
        self.assertEqual(kwargs["use_case"], "turn_storyboard")
        self.assertIs(kwargs["response_schema"], TURN_STORYBOARD_SCHEMA)
        self.assertEqual((kwargs["game_id"], kwargs["player_id"], kwargs["turn"], kwargs["kind"]),
                         ("g1", None, 3, "turn_storyboard"))
        self.assertIn("- outcome — результат хода", kwargs["user_prompt"])


class ValidateStoryboardTests(unittest.TestCase):
    def setUp(self):
        self.keys = {"outcome", "portrait:Slach"}
        self.speakers = {"Slach"}

    def test_valid_storyboard_has_no_errors(self):
        self.assertEqual(video_builder.validate_storyboard(STORYBOARD, self.keys, self.speakers), [])

    def test_reports_unknown_picture_and_speaker_with_their_position(self):
        broken = {
            "shots": [
                {"image": "finale", "framing": "wide", "caption": "", "lines": [
                    {"speaker": "Nobody", "text": "Кто здесь?"},
                    {"speaker": "Slach", "text": "   "},
                ]},
                {"image": "outcome", "framing": "intimate", "caption": "", "lines": []},
            ]
        }
        errors = video_builder.validate_storyboard(broken, self.keys, self.speakers)
        self.assertEqual(errors, [
            "shot 1: unknown image 'finale'",
            "shot 1 line 1: unknown speaker 'Nobody'",
            "shot 1 line 2: empty text",
            "shot 2: framing must be one of ['close_up', 'medium', 'wide']",
        ])

    def test_empty_or_malformed_answer(self):
        self.assertEqual(video_builder.validate_storyboard({"shots": []}, self.keys, self.speakers),
                         ["shots is missing or empty"])
        self.assertEqual(video_builder.validate_storyboard({}, self.keys, self.speakers),
                         ["shots is missing or empty"])
        self.assertEqual(video_builder.validate_storyboard(["x"], self.keys, self.speakers),
                         ["shots is missing or empty"])


if __name__ == "__main__":
    unittest.main()
