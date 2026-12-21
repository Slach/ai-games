"""Tests for the tts service client: speakers, danger emotions, requests and logging."""

import base64
import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from language import LANGUAGE_EN, LANGUAGE_RU  # noqa: E402
import tts_client  # noqa: E402
from tts_client import (  # noqa: E402
    DANGER_LEVELS, FEMALE_SPEAKERS, MALE_SPEAKERS, NARRATOR_INSTRUCT, NARRATOR_SAMPLE_TEXT,
    TTSClient, danger_level_for, narrator_voice_for, pick_speaker,
)

LINES = [
    {"id": "L000", "kind": "narration", "text": "Тишина на мостике.", "voice": "narrator/ru"},
    {"id": "L001", "kind": "line", "text": "Три секунды назад меня не существует.", "voice": "ryan"},
    {"id": "L002", "kind": "line", "text": "Это не сбой приборов.", "voice": "vivian"},
]
EMOTION = DANGER_LEVELS[2][1]
INSTRUCT = f"speaks Russian like a native, {EMOTION}"


class DangerLevelTests(unittest.TestCase):
    def test_the_doom_clock_maps_to_ascending_emotion_levels(self):
        cases = {0: 0, 16: 0, 17: 1, 33: 1, 34: 2, 69: 2, 70: 3, 84: 3, 85: 4, 100: 4, 150: 4}
        for threat, level in cases.items():
            with self.subTest(threat=threat):
                self.assertEqual(danger_level_for(threat), level)
        levels = [danger_level_for(threat) for threat in range(0, 101)]
        self.assertEqual(levels, sorted(levels))

    def test_every_level_has_its_own_emotion(self):
        emotions = [emotion for _upper, emotion in DANGER_LEVELS]
        self.assertEqual(len(set(emotions)), len(emotions))
        # the inner bounds are the threat bands the narrative is written against
        self.assertEqual([upper for upper, _emotion in DANGER_LEVELS][1:3], [34, 70])


class PickSpeakerTests(unittest.TestCase):
    def test_a_cast_never_shares_a_voice_while_one_is_free(self):
        cast_genders = ("Мужской", "Женский", "Нейтральный", "Male", "Female", "", "male")
        taken: set[str] = set()
        for gender in cast_genders:
            speaker = pick_speaker(gender, taken, "g1")
            self.assertIn(speaker, MALE_SPEAKERS + FEMALE_SPEAKERS)
            taken.add(speaker)
        self.assertEqual(len(taken), len(cast_genders))

    def test_the_gender_decides_the_group_of_voices(self):
        self.assertIn(pick_speaker("Мужской", set()), MALE_SPEAKERS)
        self.assertIn(pick_speaker("Male", set()), MALE_SPEAKERS)
        self.assertIn(pick_speaker("Женский", set()), FEMALE_SPEAKERS)
        self.assertIn(pick_speaker("Female", set()), FEMALE_SPEAKERS)
        # the game's own genders take any voice
        self.assertIn(pick_speaker("Резонансный / энергетический пол", set(), "g1"), MALE_SPEAKERS + FEMALE_SPEAKERS)

    def test_a_taken_group_lends_from_the_other_one_and_then_repeats(self):
        self.assertIn(pick_speaker("Мужской", set(MALE_SPEAKERS)), FEMALE_SPEAKERS)
        self.assertIn(pick_speaker("Женский", set(FEMALE_SPEAKERS)), MALE_SPEAKERS)
        everything = set(MALE_SPEAKERS + FEMALE_SPEAKERS)
        self.assertEqual(pick_speaker("Мужской", everything), MALE_SPEAKERS[0])
        self.assertEqual(pick_speaker("Женский", everything), FEMALE_SPEAKERS[0])

    def test_the_game_rotates_the_choice_but_always_picks_alike(self):
        self.assertEqual(pick_speaker("Мужской", set(), "g1"), pick_speaker("Мужской", set(), "g1"))
        picks = {pick_speaker("Мужской", set(), f"g{n}") for n in range(40)}
        self.assertGreater(len(picks), 1)
        self.assertLessEqual(picks, set(MALE_SPEAKERS))

    def test_narrator_voice_per_language(self):
        self.assertEqual(narrator_voice_for(LANGUAGE_RU), "narrator/ru")
        self.assertEqual(narrator_voice_for(LANGUAGE_EN), "narrator/en")
        self.assertEqual(set(NARRATOR_SAMPLE_TEXT), set(tts_client.TTS_LANGUAGES))


class TtsLanguagesTests(unittest.TestCase):
    def test_game_languages_map_to_qwen_language_names(self):
        self.assertEqual(tts_client.TTS_LANGUAGES[LANGUAGE_RU], "Russian")
        self.assertEqual(tts_client.TTS_LANGUAGES[LANGUAGE_EN], "English")


class TTSClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = TTSClient("http://tts:8095/")
        self.assertEqual(self.client.base_url, "http://tts:8095")

    async def test_lines_go_out_with_their_speaker_and_emotion_in_one_call(self):
        wav = b"RIFF...."
        post = AsyncMock(return_value={
            "sample_rate": 24000,
            "items": [
                {"id": "L002", "duration": 1.0, "wav_base64": base64.b64encode(wav).decode()},
                {"id": "L001", "duration": 2.5, "wav_base64": base64.b64encode(wav).decode()},
                {"id": "L000", "duration": 4.0, "wav_base64": base64.b64encode(wav).decode()},
            ],
        })
        logs = []
        with patch.object(TTSClient, "_post", new=post), patch.object(
            tts_client, "write_tts_log", side_effect=lambda **kw: logs.append(kw),
        ):
            audio = await self.client.lines(
                LINES, language=LANGUAGE_RU, game_id="g1", turn=3, kind="voice_scene", emotion=EMOTION,
            )
        self.assertEqual(audio, {"L000": (wav, 4.0), "L001": (wav, 2.5), "L002": (wav, 1.0)})

        url, payload = post.await_args.args
        self.assertEqual(url, "/tts/lines")
        self.assertEqual(payload, {"language": "Russian", "items": [
            {"id": "L000", "text": "Тишина на мостике.", "voice": "narrator/ru"},
            {"id": "L001", "text": "Три секунды назад меня не существует.", "speaker": "ryan", "instruct": INSTRUCT},
            {"id": "L002", "text": "Это не сбой приборов.", "speaker": "vivian", "instruct": INSTRUCT},
        ]})

        request, response = logs
        self.assertEqual((request["kind"], request["player_id"]), ("voice_scene", ""))
        self.assertIn("Lines: 3\n", request["content"])
        # the log says how afraid the characters were asked to sound
        # the preset speakers are asked for native pronunciation first
        self.assertIn(f"L001 [ryan | {INSTRUCT}] Три секунды назад меня не существует.", request["content"])
        self.assertIn("L000 [narrator/ru] Тишина на мостике.", request["content"])
        self.assertIn("Status: ok\nLines: 3\nDuration: 7.5s", response["content"])

    async def test_lines_returns_none_when_the_service_fails(self):
        with patch.object(TTSClient, "_post", new=AsyncMock(return_value=None)), \
                patch.object(tts_client, "write_tts_log"):
            audio = await self.client.lines(
                LINES, language=LANGUAGE_RU, game_id="g1", turn=3, kind="voice_outcome", emotion=EMOTION,
            )
        self.assertIsNone(audio)

    async def test_design_narrator_posts_the_narrator_sample(self):
        post = AsyncMock(return_value={"duration": 3.2})
        logs = []
        with patch.object(TTSClient, "_post", new=post), patch.object(
            tts_client, "write_tts_log", side_effect=lambda **kw: logs.append(kw),
        ):
            self.assertTrue(await self.client.design_narrator(language=LANGUAGE_EN, game_id="g1", turn=3))
        url, payload = post.await_args.args
        self.assertEqual(url, "/tts/design")
        self.assertEqual(
            (payload["text"], payload["language"], payload["instruct"], payload["save_as"]),
            (NARRATOR_SAMPLE_TEXT[LANGUAGE_EN], "English", NARRATOR_INSTRUCT, "narrator/en"),
        )
        self.assertEqual((logs[0]["kind"], logs[0]["player_id"]), ("voice_design", "narrator"))
        self.assertIn("Status: ok", logs[1]["content"])

    async def test_design_narrator_reports_failure(self):
        with patch.object(TTSClient, "_post", new=AsyncMock(return_value=None)), \
                patch.object(tts_client, "write_tts_log"):
            self.assertFalse(await self.client.design_narrator(language=LANGUAGE_RU, game_id="g1", turn=3))


class TTSClientPostTests(unittest.IsolatedAsyncioTestCase):
    """The HTTP layer: status codes and transport errors become None."""

    class _FakeResponse:
        def __init__(self, status: int, body: str) -> None:
            self.status = status
            self._body = body

        async def text(self):
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

    class _FakeSession:
        def __init__(self, response_factory) -> None:
            self._response_factory = response_factory
        def post(self, url, **kwargs):
            return self._response_factory(url, kwargs)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc_info):
            return False

    async def test_non_200_answer_is_none(self):
        seen = {}

        def respond(url, kwargs):
            seen.update(url=url, kwargs=kwargs)
            return self._FakeResponse(400, '{"detail":"Unsupported speakers: [\'hal9000\']"}')

        with patch.object(tts_client.aiohttp, "ClientSession", lambda: self._FakeSession(respond)):
            answer = await TTSClient()._post("/tts/lines", {"language": "Russian", "items": LINES})
        self.assertIsNone(answer)
        self.assertEqual(seen["url"], "http://tts:8095/tts/lines")
        self.assertEqual(seen["kwargs"]["json"]["items"], LINES)

    async def test_transport_error_is_none(self):
        def respond(url, kwargs):
            raise tts_client.aiohttp.ClientConnectionError("tts is down")

        with patch.object(tts_client.aiohttp, "ClientSession", lambda: self._FakeSession(respond)):
            self.assertIsNone(await TTSClient()._post("/tts/lines", {}))

    async def test_malformed_answer_is_none(self):
        with patch.object(
            tts_client.aiohttp, "ClientSession",
            lambda: self._FakeSession(lambda url, kwargs: self._FakeResponse(200, "not json")),
        ):
            self.assertIsNone(await TTSClient()._post("/tts/design", {}))


if __name__ == "__main__":
    unittest.main()
