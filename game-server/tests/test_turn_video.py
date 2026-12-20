"""Tests for the turn video orchestration in main.py.

The database and the tts/ffmpeg pipeline are replaced with fakes; what is
under test is the order things run in: shots from stored data, one video at a
time per game, and a failing video never taking the next one down.
"""

import asyncio
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import video_builder  # noqa: E402

# main.py hardcodes a daily /app/logs file handler at import time — that
# directory only exists inside the container. Redirect file logging to a
# temp file for the duration of the import so the module loads on the host.
_orig_file_handler = logging.FileHandler


class _TempFileHandler(logging.FileHandler):
    def __init__(self, filename, *args, **kwargs):
        if str(filename).startswith("/app/logs/"):
            filename = os.path.join(tempfile.mkdtemp(), os.path.basename(filename))
        super().__init__(filename, *args, **kwargs)


logging.FileHandler = _TempFileHandler
import main  # noqa: E402

logging.FileHandler = _orig_file_handler


def _member(entity_id: str, name: str, role: str, *, player_id=None, npc_key=None, voice_ref=None) -> dict:
    return {
        "entity_id": entity_id, "log_id": str(player_id or npc_key), "player_id": player_id,
        "npc_key": npc_key, "name": name, "role": role, "gender": "Мужской",
        "personality_traits": ["calm"], "voice_ref": voice_ref,
    }


def _shots_with_lines(*speakers: dict) -> list[dict]:
    cues = [{**video_builder.line_cue(m["name"], f"Реплика {m['name']}."), "entity": m} for m in speakers]
    return [video_builder.make_shot("http://x/scene.png", "wide", cues)]


class ScheduleTurnVideoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        main._video_chain.clear()
        self.addCleanup(main._video_chain.clear)

    async def asyncTearDown(self):
        # a video still waiting when the test ends must not outlive its loop
        leftovers = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        for task in leftovers:
            task.cancel()
        await asyncio.gather(*leftovers, return_exceptions=True)

    async def _drain(self) -> None:
        for _ in range(50):
            await asyncio.sleep(0)

    async def test_the_first_video_of_a_game_runs_right_away(self):
        # regression: the task once looked itself up as its own predecessor
        # and waited on it forever
        calls = []
        with patch.object(main, "_generate_turn_video", AsyncMock(side_effect=lambda **kw: calls.append(kw))):
            main._schedule_turn_video(game_id="g1", turn=1, part="scene", language="ru", recipients=[1])
            await asyncio.wait_for(self._drain(), timeout=5)
        self.assertEqual([c["part"] for c in calls], ["scene"])
        self.assertEqual(main._video_chain, {})

    async def test_videos_of_one_game_run_one_after_another(self):
        order: list[str] = []
        gate = asyncio.Event()

        async def fake(**kw):
            part = kw["part"]
            order.append(f"start {part}")
            if part == "outcome":
                await gate.wait()
            order.append(f"end {part}")

        with patch.object(main, "_generate_turn_video", fake):
            main._schedule_turn_video(game_id="g1", turn=1, part="outcome", language="ru", recipients=[1])
            main._schedule_turn_video(game_id="g1", turn=2, part="scene", language="ru", recipients=[1])
            await self._drain()
            # the scene waits for the outcome of the previous turn
            self.assertEqual(order, ["start outcome"])
            gate.set()
            await asyncio.wait_for(self._drain(), timeout=5)
        self.assertEqual(order, ["start outcome", "end outcome", "start scene", "end scene"])

    async def test_another_game_does_not_wait(self):
        order: list[str] = []
        gate = asyncio.Event()

        async def fake(**kw):
            order.append(f"start {kw['game_id']}")
            if kw["game_id"] == "g1":
                await gate.wait()
            order.append(f"end {kw['game_id']}")

        with patch.object(main, "_generate_turn_video", fake):
            main._schedule_turn_video(game_id="g1", turn=1, part="scene", language="ru", recipients=[1])
            main._schedule_turn_video(game_id="g2", turn=1, part="scene", language="ru", recipients=[1])
            await self._drain()
            gate.set()
            await asyncio.wait_for(self._drain(), timeout=5)
        self.assertEqual(order, ["start g1", "start g2", "end g2", "end g1"])

    async def test_a_failed_video_does_not_block_the_next_one(self):
        order: list[str] = []

        async def fake(**kw):
            order.append(kw["part"])
            if kw["part"] == "outcome":
                raise RuntimeError("tts is down")

        with patch.object(main, "_generate_turn_video", fake):
            main._schedule_turn_video(game_id="g1", turn=1, part="outcome", language="ru", recipients=[1])
            main._schedule_turn_video(game_id="g1", turn=2, part="scene", language="ru", recipients=[1])
            await asyncio.wait_for(self._drain(), timeout=5)
            self.assertEqual(order, ["outcome", "scene"])
            # take the expected failure out of the finished task, so asyncio
            # does not report it as never retrieved
            leftovers = asyncio.all_tasks() - {asyncio.current_task()}
            await asyncio.wait_for(asyncio.gather(*leftovers, return_exceptions=True), timeout=5)
        self.assertEqual(order, ["outcome", "scene"])


def _use_tts_client(test: unittest.TestCase, design_voice: AsyncMock) -> None:
    """Make ``TTSClient()`` in main return a client with its one call replaced."""
    # __new__: the constructor would only read the environment of the container
    client = main.TTSClient.__new__(main.TTSClient)
    client.design_voice = design_voice
    test.enterContext(patch.object(main, "TTSClient", return_value=client))


class EnsureVoicesTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_voices_are_designed_once_and_stored_on_the_profile(self):
        fresh = _member("p7", "Соло", "Пилот", player_id=7)
        known = _member("nnpc1", "Спектр", "Научный офицер", npc_key="npc1", voice_ref="g1/nnpc1")
        shots = _shots_with_lines(fresh, known, fresh)
        design = AsyncMock(return_value=True)
        _use_tts_client(self, design)
        with patch.object(main, "update_player_voice_ref", return_value=True) as store_player, \
                patch.object(main, "update_npc_voice_ref", return_value=True) as store_npc:
            self.assertTrue(await main._ensure_voices(shots, game_id="g1", turn=3, language="ru"))
        design.assert_awaited_once_with(
            voice_id="g1/p7", gender="Мужской", language="ru",
            game_id="g1", entity_id="7", turn=3,
        )
        store_player.assert_called_once_with(7, "g1/p7")
        store_npc.assert_not_called()
        voices = [cue["voice"] for cue in shots[0]["cues"]]
        self.assertEqual(voices, ["g1/p7", "g1/nnpc1", "g1/p7"])

    async def test_a_voice_that_cannot_be_designed_stops_the_video(self):
        fresh = _member("p7", "Соло", "Пилот", player_id=7)
        shots = _shots_with_lines(fresh)
        _use_tts_client(self, AsyncMock(return_value=False))
        with patch.object(main, "update_player_voice_ref") as store_player:
            self.assertFalse(await main._ensure_voices(shots, game_id="g1", turn=3, language="ru"))
        store_player.assert_not_called()
        self.assertIsNone(shots[0]["cues"][0]["voice"])

    async def test_unresolved_speakers_are_left_unvoiced(self):
        shots = [video_builder.make_shot("http://x/scene.png", "medium", [
            {**video_builder.line_cue("Голос", "Без голоса."), "entity": None},
        ])]
        design = AsyncMock(return_value=True)
        _use_tts_client(self, design)
        self.assertTrue(await main._ensure_voices(shots, game_id="g1", turn=3, language="ru"))
        design.assert_not_awaited()
        self.assertIsNone(shots[0]["cues"][0]["voice"])


class GenerateTurnVideoTests(unittest.IsolatedAsyncioTestCase):
    """The video pipeline with the steps behind the push replaced by fakes."""

    async def _generate(self, pushed: bool) -> tuple[list[str], list[str]]:
        shots = _shots_with_lines(_member("p7", "Соло", "Пилот", player_id=7, voice_ref="g1/p7"))
        # the title reads the turn's location; the database stays out of the test
        turn_data = {"global_circumstances": '{"location": {"name": "Мостик"}}', "combined_outcome": "{}", "crew_dialogues": []}
        with patch.object(main, "get_game_turn", return_value=turn_data), \
                patch.object(main, "_build_scene_shots", return_value=shots), \
                patch.object(main, "_ensure_voices", AsyncMock(return_value=True)), \
                patch.object(main, "TTSClient") as tts_class, \
                patch.object(video_builder, "build_turn_video", AsyncMock(return_value=Path("/tmp/x.mp4"))) as build, \
                patch.object(main, "push_turn_video", AsyncMock(return_value=pushed)) as push, \
                patch.object(main.logger, "info") as info, \
                patch.object(main.logger, "warning") as warning:
            tts_class.return_value.synthesize = AsyncMock(return_value={"L000": (b"RIFF", 3.0)})
            await main._generate_turn_video(game_id="g1", turn=3, part="scene", language="ru", recipients=[7])
        build.assert_awaited_once()
        self.assertEqual(build.call_args.kwargs["title"], "Ход 3 — Мостик")
        push.assert_awaited_once_with(game_id="g1", turn=3, part="scene", recipients=[7], language="ru")
        return (
            [call.args[0] % call.args[1:] for call in info.call_args_list],
            [call.args[0] % call.args[1:] for call in warning.call_args_list],
        )

    async def test_a_pushed_video_is_reported_as_delivered(self):
        info, warning = await self._generate(pushed=True)
        self.assertTrue(any(line.startswith("[TURN_VIDEO] Delivered game=g1 turn=3 part=scene to 1 players") for line in info))
        self.assertEqual(warning, [])

    async def test_a_video_the_bot_did_not_take_is_not_reported_as_delivered(self):
        # regression: the failure used to end in a "Delivered" line
        info, warning = await self._generate(pushed=False)
        self.assertFalse(any("Delivered" in line for line in info))
        self.assertEqual(warning, ["[TURN_VIDEO] Rendered but not pushed game=g1 turn=3 part=scene (0s)"])

    async def test_without_recipients_nothing_is_built(self):
        build = AsyncMock()
        with patch.object(video_builder, "build_turn_video", build), \
                patch.object(main, "push_turn_video", AsyncMock()) as push:
            await main._generate_turn_video(game_id="g1", turn=3, part="scene", language="ru", recipients=[])
        build.assert_not_awaited()
        push.assert_not_awaited()

    async def test_a_failure_is_logged_with_its_stack_and_does_not_escape(self):
        with patch.object(main, "_build_scene_shots", side_effect=RuntimeError("db is locked")), \
                patch.object(main.logger, "error") as error:
            await main._generate_turn_video(game_id="g1", turn=3, part="scene", language="ru", recipients=[7])
        error.assert_called_once()
        self.assertTrue(error.call_args.kwargs.get("exc_info"))


class CrewLineMemberTests(unittest.TestCase):
    def test_matches_both_stored_speaker_forms_exactly(self):
        cast = [_member("p1", "Аня", "Капитан", player_id=1)]
        self.assertIs(main._crew_line_member("Аня (Капитан)", cast), cast[0])
        self.assertIs(main._crew_line_member("Аня", cast), cast[0])
        self.assertIsNone(main._crew_line_member("Аня (Пилот)", cast))
        self.assertIsNone(main._crew_line_member("Аня Петрова (Капитан)", cast))


class TurnRecordTests(unittest.TestCase):
    def test_parses_the_string_columns_and_keeps_the_parsed_one(self):
        turn_data = {
            "global_circumstances": '{"location": {"name": "Мостик"}}',
            "combined_outcome": '{"outcome_narrative": "Тишина."}',
            "crew_dialogues": [{"npc": "Аня (Капитан)", "dialogue": "Тишина."}],
        }
        with patch.object(main, "get_game_turn", return_value=turn_data):
            record = main._turn_record("g1", 3)
        self.assertEqual(record["global_circumstances"], {"location": {"name": "Мостик"}})
        self.assertEqual(record["combined_outcome"], {"outcome_narrative": "Тишина."})
        self.assertEqual(record["crew_dialogues"], turn_data["crew_dialogues"])

    def test_malformed_json_becomes_an_empty_dict(self):
        turn_data = {"global_circumstances": "{not json", "combined_outcome": "", "crew_dialogues": []}
        with patch.object(main, "get_game_turn", return_value=turn_data), \
                patch.object(main.logger, "warning") as warning:
            record = main._turn_record("g1", 3)
        self.assertEqual(record["global_circumstances"], {})
        self.assertEqual(record["combined_outcome"], {})
        warning.assert_called_once()
        self.assertEqual(
            warning.call_args.args,
            ("Malformed %s for game=%s turn=%s", "global_circumstances", "g1", 3),
        )

    def test_a_missing_turn_is_an_empty_record(self):
        with patch.object(main, "get_game_turn", return_value=None):
            record = main._turn_record("g1", 99)
        self.assertEqual((record["global_circumstances"], record["combined_outcome"]), ({}, {}))
        self.assertEqual(record.get("crew_dialogues"), None)


if __name__ == "__main__":
    unittest.main()
