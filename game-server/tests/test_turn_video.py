"""Tests for the turn video orchestration in main.py.

The database and the tts/ffmpeg pipeline are replaced with fakes; what is
under test is the order things run in: shots from stored data, one video at a
time per game, and a failing video never taking the next one down.
"""

import asyncio
import json
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tts_client  # noqa: E402
import video_builder  # noqa: E402
from tts_client import DANGER_LEVELS  # noqa: E402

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
            main._schedule_turn_video(game_id="g1", turn=1, part="scene", language="ru", recipients=[1], threat_level=45)
            await asyncio.wait_for(self._drain(), timeout=5)
        self.assertEqual(calls, [{
            "game_id": "g1", "turn": 1, "part": "scene", "language": "ru",
            "recipients": [1], "threat_level": 45, "include_finale": False,
        }])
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
            main._schedule_turn_video(game_id="g1", turn=1, part="outcome", language="ru", recipients=[1], threat_level=45)
            main._schedule_turn_video(game_id="g1", turn=2, part="scene", language="ru", recipients=[1], threat_level=45)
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
            main._schedule_turn_video(game_id="g1", turn=1, part="scene", language="ru", recipients=[1], threat_level=45)
            main._schedule_turn_video(game_id="g2", turn=1, part="scene", language="ru", recipients=[1], threat_level=45)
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
            main._schedule_turn_video(game_id="g1", turn=1, part="outcome", language="ru", recipients=[1], threat_level=45)
            main._schedule_turn_video(game_id="g1", turn=2, part="scene", language="ru", recipients=[1], threat_level=45)
            await asyncio.wait_for(self._drain(), timeout=5)
            self.assertEqual(order, ["outcome", "scene"])
            # take the expected failure out of the finished task, so asyncio
            # does not report it as never retrieved
            leftovers = asyncio.all_tasks() - {asyncio.current_task()}
            await asyncio.wait_for(asyncio.gather(*leftovers, return_exceptions=True), timeout=5)
        self.assertEqual(order, ["outcome", "scene"])


class EnsureVoicesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        main._narrator_voices.clear()
        self.addCleanup(main._narrator_voices.clear)

    async def _ensure(self, shots: list[dict], cast: list[dict], language: str = "ru") -> dict:
        """Run _ensure_voices over ``shots`` of a game whose cast is ``cast``."""
        fakes = {
            "design_narrator": AsyncMock(return_value=True),
            "store_player": MagicMock(return_value=True),
            "store_npc": MagicMock(return_value=True),
        }
        with patch.object(main, "_video_cast", return_value=cast), \
                patch.object(main, "update_player_voice_ref", fakes["store_player"]), \
                patch.object(main, "update_npc_voice_ref", fakes["store_npc"]), \
                patch.object(main, "TTSClient") as tts_class:
            tts_class.return_value.design_narrator = fakes["design_narrator"]
            self.assertTrue(await main._ensure_voices(shots, game_id="g1", turn=3, language=language))
        return fakes

    async def test_a_new_speaker_gets_a_voice_nobody_in_the_game_uses_and_keeps_it(self):
        captain = _member("p1", "Аня", "Капитан", player_id=1)  # has not spoken yet
        pilot = _member("p2", "Соло", "Пилот", player_id=2, voice_ref="ryan")
        cast = [pilot, _member("nnpc1", "Спектр", "Научный офицер", npc_key="npc1", voice_ref="vivian")]
        shots = _shots_with_lines(captain, pilot, captain)
        fakes = await self._ensure(shots, cast)
        self.assertEqual([cue["voice"] for cue in shots[0]["cues"]], [captain["voice_ref"], "ryan", captain["voice_ref"]])
        self.assertIn(captain["voice_ref"], {"aiden", "dylan", "eric", "uncle_fu"})
        fakes["store_player"].assert_called_once_with(1, captain["voice_ref"])
        fakes["store_npc"].assert_not_called()
        # characters have nothing to design: their speaker is a preset voice
        fakes["design_narrator"].assert_not_awaited()

    async def test_a_new_npc_speaker_is_stored_on_the_npc(self):
        science = _member("nnpc1", "Спектр", "Научный офицер", npc_key="npc1")
        fakes = await self._ensure(_shots_with_lines(science), cast=[])
        self.assertIn(science["voice_ref"], tts_client.MALE_SPEAKERS + tts_client.FEMALE_SPEAKERS)
        fakes["store_npc"].assert_called_once_with("npc1", science["voice_ref"])
        fakes["store_player"].assert_not_called()

    async def test_narration_is_voiced_by_the_narrator_designed_once_per_language(self):
        shots = [video_builder.make_shot("http://x/scene.png", "wide", video_builder.narration_cues("Тишина."))]
        fakes = await self._ensure(shots, cast=[])
        fakes["design_narrator"].assert_awaited_once_with(language="ru", game_id="g1", turn=3)
        self.assertEqual(shots[0]["cues"][0]["voice"], "narrator/ru")
        # the same language is not designed again, another one is
        fakes = await self._ensure(shots, cast=[], language="en")
        fakes["design_narrator"].assert_awaited_once_with(language="en", game_id="g1", turn=3)
        self.assertEqual(shots[0]["cues"][0]["voice"], "narrator/en")
        again = await self._ensure(shots, cast=[])
        again["design_narrator"].assert_not_awaited()

    async def test_a_narrator_that_cannot_be_designed_stops_the_video(self):
        shots = [video_builder.make_shot("http://x/scene.png", "wide", video_builder.narration_cues("Тишина."))]
        with patch.object(main, "_video_cast", return_value=[]), \
                patch.object(main, "TTSClient") as tts_class:
            tts_class.return_value.design_narrator = AsyncMock(return_value=False)
            self.assertFalse(await main._ensure_voices(shots, game_id="g1", turn=3, language="ru"))
        self.assertIsNone(shots[0]["cues"][0].get("voice"))

    async def test_unresolved_speakers_are_left_unvoiced(self):
        shots = [video_builder.make_shot("http://x/scene.png", "medium", [
            {**video_builder.line_cue("Голос", "Без голоса."), "entity": None},
        ])]
        fakes = await self._ensure(shots, cast=[])
        self.assertIsNone(shots[0]["cues"][0]["voice"])
        fakes["design_narrator"].assert_not_awaited()
        fakes["store_player"].assert_not_called()


async def _voice_every_cue(shots: list[dict], **_kwargs) -> bool:
    """What _ensure_voices leaves behind, without the database: every cue voiced."""
    for shot in shots:
        for cue in shot["cues"]:
            if cue["kind"] == "narration" or (cue["kind"] == "line" and cue.get("entity")):
                cue["voice"] = "narrator/ru" if cue["kind"] == "narration" else "ryan"
    return True


class GenerateTurnVideoTests(unittest.IsolatedAsyncioTestCase):
    """The video pipeline with the steps behind the push replaced by fakes."""

    def _shots(self) -> list[dict]:
        return _shots_with_lines(_member("p7", "Соло", "Пилот", player_id=7, voice_ref="g1/p7"))

    async def _generate(self, shots: list[dict], pushed: bool = True) -> dict:
        """Run one scene video over ``shots``; returns the fakes it talked to."""
        # the title reads the turn's location; the database stays out of the test
        turn_data = {"global_circumstances": '{"location": {"name": "Мостик"}}', "combined_outcome": "{}", "crew_dialogues": []}
        fakes = {
            "ensure_voices": AsyncMock(side_effect=_voice_every_cue),
            "build": AsyncMock(return_value=Path("/tmp/x.mp4")),
            "push": AsyncMock(return_value=pushed),
            "lines": AsyncMock(return_value={"L000": (b"RIFF", 3.0)}),
            "info": MagicMock(),
            "warning": MagicMock(),
        }
        with patch.object(main, "get_game_turn", return_value=turn_data), \
                patch.object(main, "_build_scene_shots", return_value=shots), \
                patch.object(main, "_ensure_voices", fakes["ensure_voices"]), \
                patch.object(main, "TTSClient") as tts_class, \
                patch.object(video_builder, "build_turn_video", fakes["build"]), \
                patch.object(main, "push_turn_video", fakes["push"]), \
                patch.object(main.logger, "info", fakes["info"]), \
                patch.object(main.logger, "warning", fakes["warning"]):
            tts_class.return_value.lines = fakes["lines"]
            await main._generate_turn_video(
                game_id="g1", turn=3, part="scene", language="ru", recipients=[7], threat_level=76,
            )
        fakes["info_lines"] = [call.args[0] % call.args[1:] for call in fakes["info"].call_args_list]
        fakes["warning_lines"] = [call.args[0] % call.args[1:] for call in fakes["warning"].call_args_list]
        return fakes

    async def test_a_pushed_video_is_reported_as_delivered(self):
        fakes = await self._generate(self._shots(), pushed=True)
        fakes["build"].assert_awaited_once()
        self.assertEqual(fakes["build"].call_args.kwargs["title"], "Ход 3 — Мостик")
        fakes["push"].assert_awaited_once_with(game_id="g1", turn=3, part="scene", recipients=[7], language="ru")
        self.assertTrue(any(line.startswith("[TURN_VIDEO] Delivered game=g1 turn=3 part=scene to 1 players") for line in fakes["info_lines"]))
        self.assertEqual(fakes["warning_lines"], [])

    async def test_the_doom_clock_of_the_video_decides_how_afraid_the_characters_sound(self):
        fakes = await self._generate(self._shots())
        fakes["lines"].assert_awaited_once()
        self.assertEqual(fakes["lines"].call_args.args[0], [
            {"id": "L000", "kind": "line", "text": "Реплика Соло.", "voice": "ryan"},
        ])
        self.assertEqual(fakes["lines"].call_args.kwargs["emotion"], DANGER_LEVELS[3][1])
        self.assertEqual(fakes["lines"].call_args.kwargs["kind"], "voice_scene")

    async def test_a_video_the_bot_did_not_take_is_not_reported_as_delivered(self):
        # regression: the failure used to end in a "Delivered" line
        fakes = await self._generate(self._shots(), pushed=False)
        self.assertFalse(any("Delivered" in line for line in fakes["info_lines"]))
        self.assertEqual(fakes["warning_lines"], ["[TURN_VIDEO] Rendered but not pushed game=g1 turn=3 part=scene (0s)"])

    async def test_a_setting_without_crew_lines_is_still_a_scene_video(self):
        shots = [video_builder.make_shot("http://x/scene.png", "wide", video_builder.narration_cues("Тишина. Корабль дрейфует."))]
        fakes = await self._generate(shots)
        fakes["build"].assert_awaited_once()

    async def test_nothing_spoken_skips_the_video(self):
        shots = [video_builder.make_shot("http://x/scene.png", "wide", video_builder.caption_cues("Аня проверяет приборы."))]
        fakes = await self._generate(shots)
        fakes["build"].assert_not_awaited()
        fakes["push"].assert_not_awaited()
        self.assertIn("[TURN_VIDEO] No spoken lines for game=g1 turn=3 part=scene, skipped", fakes["info_lines"])

    async def test_without_recipients_nothing_is_built(self):
        build = AsyncMock()
        with patch.object(video_builder, "build_turn_video", build), \
                patch.object(main, "push_turn_video", AsyncMock()) as push:
            await main._generate_turn_video(game_id="g1", turn=3, part="scene", language="ru", recipients=[], threat_level=0)
        build.assert_not_awaited()
        push.assert_not_awaited()

    async def test_a_failure_is_logged_with_its_stack_and_does_not_escape(self):
        with patch.object(main, "_build_scene_shots", side_effect=RuntimeError("db is locked")), \
                patch.object(main.logger, "error") as error:
            await main._generate_turn_video(game_id="g1", turn=3, part="scene", language="ru", recipients=[7], threat_level=0)
        error.assert_called_once()
        self.assertTrue(error.call_args.kwargs.get("exc_info"))


class BuildSceneShotsTests(unittest.TestCase):
    """The scene video: the setting for the narrator, then the crew lines."""

    NARRATIVE = "Корабль дрейфует в теневой зоне. Тишина на мостике."

    def _build(self, crew_lines: list[dict], narrative: str = NARRATIVE) -> list[dict]:
        captain = _member("p1", "Аня", "Капитан", player_id=1, voice_ref="g1/p1")
        turn_data = {
            "global_circumstances": json.dumps({"narrative": narrative}),
            "crew_dialogues": crew_lines,
        }
        with patch.object(main, "_scene_image_for_turn", return_value="http://x/scene.png"), \
                patch.object(main, "get_game_turn", return_value=turn_data), \
                patch.object(main, "get_all_briefings_for_turn", return_value=[]), \
                patch.object(main, "get_live_players", return_value=[1]), \
                patch.object(main, "get_player_profile", return_value={"player_name": "Аня", "role": "Капитан", "gender": "Женский"}), \
                patch.object(main, "get_all_active_npcs", return_value=[]):
            return main._build_scene_shots("g1", 3)

    def test_the_setting_is_read_by_the_narrator_over_the_scene(self):
        shots = self._build([{"npc": "Аня (Капитан)", "dialogue": "Тишина."}])
        self.assertEqual(shots[0], video_builder.make_shot(
            "http://x/scene.png", "wide", video_builder.narration_cues(self.NARRATIVE),
        ))
        self.assertEqual(len(shots), 2)
        self.assertEqual(shots[1]["cues"][0]["entity"]["entity_id"], "p1")
        self.assertEqual(shots[1]["framing"], "medium")

    def test_without_a_setting_the_video_starts_with_the_crew(self):
        shots = self._build([{"npc": "Аня (Капитан)", "dialogue": "Тишина."}], narrative="")
        self.assertEqual(len(shots), 1)
        self.assertEqual(shots[0]["cues"][0]["kind"], "line")

    def test_without_a_scene_picture_there_is_no_video(self):
        with patch.object(main, "_scene_image_for_turn", return_value=None):
            self.assertEqual(main._build_scene_shots("g1", 3), [])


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
