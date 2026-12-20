"""Tests for the tts service client: voice descriptions, requests and logging."""

import base64
import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from language import LANGUAGE_EN, LANGUAGE_RU  # noqa: E402
import tts_client  # noqa: E402
from tts_client import TTSClient, build_voice_instruct, voice_id_for  # noqa: E402

LINES = [
    {"id": "L000", "text": "Три секунды назад меня не существует.", "voice": "g1/p7"},
    {"id": "L001", "text": "Это не сбой приборов.", "voice": "g1/n1"},
]


class BuildVoiceInstructTests(unittest.TestCase):
    def test_gender_names_pick_the_kind_of_voice(self):
        cases = {
            "Мужской": "male voice",
            "Male": "male voice",
            "Женский": "female voice",
            "Синтетический / сконструированный пол": "synthetic-sounding androgynous voice",
            "Резонансный / энергетический пол": "androgynous voice with a resonant",
            "Нейтральный / Бесполый": "androgynous voice, adult",
            "": "androgynous voice, adult",
        }
        for gender, expected in cases.items():
            with self.subTest(gender=gender):
                self.assertTrue(build_voice_instruct("g1/p7", gender).startswith(expected))

    def test_voice_id_decides_pitch_and_timbre_stably(self):
        self.assertEqual(build_voice_instruct("g1/p7", "Мужской"), build_voice_instruct("g1/p7", "Мужской"))
        variants = {
            build_voice_instruct(f"g1/p{n}", "") for n in range(40)
        }
        # nine pitch × timbre combinations spread the same-gender characters
        self.assertEqual(len(variants), len(tts_client.VOICE_PITCH) * len(tts_client.VOICE_TIMBRE))
        for instruct in variants:
            self.assertTrue(instruct.endswith(" timbre, calm narrator style"))

    def test_voice_id_for(self):
        self.assertEqual(voice_id_for("g1", "p7"), "g1/p7")
        self.assertEqual(voice_id_for("g1", "nnpc_pilot_g1"), "g1/nnpc_pilot_g1")


class TtsLanguagesTests(unittest.TestCase):
    def test_game_languages_map_to_qwen_language_names(self):
        self.assertEqual(tts_client.TTS_LANGUAGES[LANGUAGE_RU], "Russian")
        self.assertEqual(tts_client.TTS_LANGUAGES[LANGUAGE_EN], "English")
        self.assertEqual(set(tts_client.VOICE_SAMPLE_TEXT), set(tts_client.TTS_LANGUAGES))


class TTSClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = TTSClient("http://tts:8095/")
        self.assertEqual(self.client.base_url, "http://tts:8095")

    async def test_design_voice_posts_the_sample_and_logs_both_sides(self):
        post = AsyncMock(return_value={"duration": 3.2})
        logs = []
        with patch.object(TTSClient, "_post", new=post), patch.object(
            tts_client, "write_tts_log", side_effect=lambda **kw: logs.append(kw),
        ):
            designed = await self.client.design_voice(
                voice_id="g1/p7", gender="Мужской", language=LANGUAGE_RU,
                game_id="g1", entity_id="7", turn=3,
            )
        self.assertTrue(designed)
        url, payload = post.await_args.args
        self.assertEqual(url, "/tts/design")
        self.assertEqual(payload["text"], tts_client.VOICE_SAMPLE_TEXT[LANGUAGE_RU])
        self.assertEqual((payload["language"], payload["save_as"]), ("Russian", "g1/p7"))
        self.assertTrue(payload["instruct"].startswith("male voice"))

        request, response = logs
        self.assertEqual((request["kind"], request["log_type"], request["player_id"], request["turn"]),
                         ("voice_design", "request", "7", "3"))
        self.assertIn("Model: Qwen3-TTS-12Hz-1.7B-VoiceDesign", request["content"])
        self.assertIn(payload["instruct"], request["content"])
        self.assertEqual(response["log_type"], "response")
        self.assertIn("Status: ok", response["content"])

    async def test_design_voice_reports_failure(self):
        with patch.object(TTSClient, "_post", new=AsyncMock(return_value=None)), \
                patch.object(tts_client, "write_tts_log"):
            designed = await self.client.design_voice(
                voice_id="g1/p7", gender="", language=LANGUAGE_RU,
                game_id="g1", entity_id="7", turn=3,
            )
        self.assertFalse(designed)

    async def test_synthesize_returns_wav_bytes_and_durations_per_line(self):
        wav = b"RIFF...."
        post = AsyncMock(return_value={
            "sample_rate": 24000,
            "items": [
                {"id": "L001", "duration": 2.5, "wav_base64": base64.b64encode(wav).decode()},
                {"id": "L000", "duration": 4.0, "wav_base64": base64.b64encode(wav).decode()},
            ],
        })
        logs = []
        with patch.object(TTSClient, "_post", new=post), patch.object(
            tts_client, "write_tts_log", side_effect=lambda **kw: logs.append(kw),
        ):
            audio = await self.client.synthesize(
                LINES, language=LANGUAGE_RU, game_id="g1", turn=3, kind="voice_scene",
            )
        self.assertEqual(audio, {"L000": (wav, 4.0), "L001": (wav, 2.5)})

        url, payload = post.await_args.args
        self.assertEqual(url, "/tts/clone")
        self.assertEqual(payload["language"], "Russian")
        self.assertEqual(payload["items"], LINES)
        request, response = logs
        self.assertEqual((request["kind"], request["player_id"]), ("voice_scene", ""))
        self.assertIn("Model: Qwen3-TTS-12Hz-1.7B-Base\nLines: 2\n", request["content"])
        self.assertIn("L000 [g1/p7] Три секунды назад меня не существует.", request["content"])
        self.assertIn("Lines: 2\nDuration: 6.5s", response["content"])

    async def test_synthesize_returns_none_when_the_service_fails(self):
        with patch.object(TTSClient, "_post", new=AsyncMock(return_value=None)), \
                patch.object(tts_client, "write_tts_log"):
            audio = await self.client.synthesize(
                LINES, language=LANGUAGE_RU, game_id="g1", turn=3, kind="voice_outcome",
            )
        self.assertIsNone(audio)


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
            return self._FakeResponse(404, '{"detail":"Voice not found: g1/missing"}')

        with patch.object(tts_client.aiohttp, "ClientSession", lambda: self._FakeSession(respond)):
            answer = await TTSClient()._post("/tts/clone", {"language": "Russian", "items": LINES})
        self.assertIsNone(answer)
        self.assertEqual(seen["url"], "http://tts:8095/tts/clone")
        self.assertEqual(seen["kwargs"]["json"]["items"], LINES)

    async def test_transport_error_is_none(self):
        def respond(url, kwargs):
            raise tts_client.aiohttp.ClientConnectionError("tts is down")

        with patch.object(tts_client.aiohttp, "ClientSession", lambda: self._FakeSession(respond)):
            self.assertIsNone(await TTSClient()._post("/tts/design", {}))

    async def test_malformed_answer_is_none(self):
        with patch.object(
            tts_client.aiohttp, "ClientSession",
            lambda: self._FakeSession(lambda url, kwargs: self._FakeResponse(200, "not json")),
        ):
            self.assertIsNone(await TTSClient()._post("/tts/design", {}))


if __name__ == "__main__":
    unittest.main()
