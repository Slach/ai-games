"""Tests for the turn video builder: timing, subtitles and the ffmpeg graph."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import video_builder as vb  # noqa: E402

SCENE = "http://comfyui:8188/view?filename=scene_comic_g1_t3.png&type=input"


def _shots() -> list[dict]:
    shots = [
        vb.make_shot(SCENE, "wide", vb.caption_cues("Кристаллы задрожали в унисон, когда он вдавил их в образец роя.")),
        vb.make_shot("http://x/p1.png", "close_up", [vb.line_cue("Марк", "Три секунды назад меня не существует.", "ryan")], portrait=True),
        vb.make_shot("http://x/p2.png", "medium", [vb.line_cue("Slach", "Это не сбой приборов.", "g1/p2")]),
    ]
    items = vb.collect_lines(shots)
    return shots, items


def _planned(audio: dict | None = None) -> tuple[list[dict], float]:
    shots, _items = _shots()
    planned = [vb.make_shot(SCENE, "wide", [{"kind": "title", "text": "Ход 3"}]), *shots]
    for position, shot in enumerate(planned):
        shot["input"] = 0 if position == 0 else position - 1
    planned = vb.plan_timeline(planned, audio or {})
    return planned, vb.total_duration(planned)


class TextHelpersTests(unittest.TestCase):
    def test_long_captions_are_split_into_pages_at_sentences_then_words(self):
        pages = vb._split_pages("Первое предложение. Второе, более длинное предложение тут. Третье.", max_chars=30)
        self.assertEqual(pages, ["Первое предложение.", "Второе, более длинное", "предложение тут. Третье."])
        self.assertEqual(vb._split_pages("   ", 30), [])

    def test_short_caption_is_one_page_and_never_voiced(self):
        cues = vb.caption_cues("  Степан   спустился в шахту. ")
        self.assertEqual(cues, [{"kind": "caption", "text": "Степан спустился в шахту."}])

    def test_collect_lines_numbers_only_the_lines_with_a_voice(self):
        shots, items = _shots()
        shots[2]["cues"].append(vb.line_cue("Голос", "Без голоса."))
        self.assertEqual(items, [
            {"id": "L000", "kind": "line", "text": "Три секунды назад меня не существует.", "voice": "ryan"},
            {"id": "L001", "kind": "line", "text": "Это не сбой приборов.", "voice": "g1/p2"},
        ])
        self.assertEqual(shots[1]["cues"][0]["key"], "L000")
        self.assertNotIn("key", shots[2]["cues"][1])

    def test_narration_is_split_into_sentence_groups_within_one_subtitle(self):
        text = (
            "Первое предложение. Второе, более длинное предложение тут. Третье. Четвёртое предложение. "
            "Пятое. Шестое, короткое. Седьмое предложение, тоже короткое."
        )
        cues = vb.narration_cues(text)
        # sentences are grouped while they fit one subtitle page
        self.assertEqual([cue["text"] for cue in cues], [
            "Первое предложение. Второе, более длинное предложение тут. Третье. Четвёртое предложение. Пятое. Шестое, короткое.",
            "Седьмое предложение, тоже короткое.",
        ])
        self.assertTrue(all(cue["kind"] == "narration" for cue in cues))
        self.assertEqual(" ".join(cue["text"] for cue in cues), " ".join(text.split()))
        self.assertTrue(all(len(cue["text"]) <= vb.NARRATION_MAX_CHARS for cue in cues))
        self.assertEqual(vb.narration_cues("  "), [])

    def test_a_long_sentence_is_cut_where_a_reader_pauses_never_mid_clause(self):
        sentence = (
            "Корабль ползёт по пепельному каналу между башнями, и каждый поворот обшивки гудит, "
            "потому что кормовой отсек прожжён насквозь."
        )
        self.assertGreater(len(sentence), vb.NARRATION_MAX_CHARS)
        # at the last clause end that fits, not at the last word that fits
        self.assertEqual([cue["text"] for cue in vb.narration_cues(sentence)], [
            "Корабль ползёт по пепельному каналу между башнями, и каждый поворот обшивки гудит,",
            "потому что кормовой отсек прожжён насквозь.",
        ])
        # a sentence without a pause mark inside the limit stays whole
        unbroken = " ".join(f"слово{n}" for n in range(40)) + "."
        self.assertGreater(len(unbroken), vb.NARRATION_MAX_CHARS)
        self.assertEqual([cue["text"] for cue in vb.narration_cues("Тишина. " + unbroken + " Конец.")], [
            "Тишина.", unbroken, "Конец.",
        ])

    def test_narration_is_voiced_like_a_line_and_shown_like_a_caption(self):
        shot = vb.make_shot(SCENE, "wide", [{**cue, "voice": "narrator/ru"} for cue in vb.narration_cues("Тишина. Корабль дрейфует.")])
        items = vb.collect_lines([shot])
        self.assertEqual([item["id"] for item in items], ["L000"])
        self.assertEqual(items[0]["voice"], "narrator/ru")
        planned = vb.plan_timeline([shot], {"L000": (b"", 3.0)})
        cue = planned[0]["cues"][0]
        # the page stays as long as its own clip, plus the gap after a spoken cue
        self.assertAlmostEqual(cue["duration"], 3.0 + vb.LINE_GAP)
        ass = vb.build_ass(planned)
        self.assertIn(f"Dialogue: 0,{vb._ass_time(cue['start'])},{vb._ass_time(cue['end'])},Caption,,0,0,0,,{{\\fad(120,120)}}Тишина. Корабль дрейфует.", ass)
        self.assertNotIn(",Line,,", ass)


class PlanTimelineTests(unittest.TestCase):
    def test_voiced_lines_follow_their_audio_and_captions_the_reading_time(self):
        planned, total = _planned({"L000": (b"", 3.0)})
        title, setting, mark, slach = planned
        self.assertEqual((title["start"], title["duration"]), (0.0, vb.LEAD_IN + vb.TITLE_SECONDS + vb.TAIL_OUT))
        # the next picture starts one crossfade before the previous one ends
        self.assertAlmostEqual(setting["start"], title["duration"] - vb.CROSSFADE)
        # the caption is read at CAPTION_CHARS_PER_SECOND, longer than the minimum
        caption_chars = len(setting["cues"][0]["text"])
        self.assertGreater(caption_chars / vb.CAPTION_CHARS_PER_SECOND, vb.CAPTION_SECONDS)
        self.assertAlmostEqual(setting["duration"], vb.LEAD_IN + caption_chars / vb.CAPTION_CHARS_PER_SECOND + vb.TAIL_OUT)
        # voiced: audio + gap; the subtitle lingers a little past the audio
        line = mark["cues"][0]
        self.assertAlmostEqual(mark["duration"], vb.LEAD_IN + 3.0 + vb.LINE_GAP + vb.TAIL_OUT)
        self.assertAlmostEqual(line["end"] - line["start"], 3.0 + vb.SUBTITLE_TAIL)
        # unvoiced line: read, at least the caption minimum
        self.assertAlmostEqual(slach["cues"][0]["duration"], vb.CAPTION_SECONDS)
        self.assertAlmostEqual(total, slach["start"] + slach["duration"])

    def test_a_shot_without_cues_still_gets_a_moment_on_screen(self):
        planned = vb.plan_timeline([vb.make_shot(SCENE, "wide", [])], {})
        self.assertAlmostEqual(planned[0]["duration"], vb.LEAD_IN + vb.TAIL_OUT)


class AssTests(unittest.TestCase):
    def test_time_format_and_text_escaping(self):
        self.assertEqual(vb._ass_time(0.4), "0:00:00.40")
        self.assertEqual(vb._ass_time(125.456), "0:02:05.46")
        self.assertEqual(vb._ass_text("a{b}\\c\nd"), "a｛b｝＼c\\Nd")

    def test_speaker_color_is_bgr_and_stable(self):
        color = vb._speaker_color("Марк")
        self.assertEqual(color, vb._speaker_color("Марк"))
        self.assertRegex(color, r"^&H00[0-9A-F]{6}&$")
        digest = int.from_bytes(__import__("hashlib").sha1("Марк".encode("utf-8")).digest()[:4], "big")
        rgb = vb.SPEAKER_COLORS[digest % len(vb.SPEAKER_COLORS)]
        # RGB "RRGGBB" of the palette comes out as ASS "&H00BBGGRR&"
        self.assertEqual(color, f"&H00{rgb[4:6]}{rgb[2:4]}{rgb[0:2]}&")

    def build(self) -> str:
        planned, _total = _planned({"L000": (b"", 3.0)})
        return vb.build_ass(planned)

    def test_events_carry_title_lines_and_captions_in_their_styles(self):
        ass = self.build()
        self.assertIn("PlayResX: 1080", ass)
        self.assertIn("Style: Line,DejaVu Sans,", ass)
        self.assertIn("Dialogue: 0,0:00:00.40,0:00:03.00,Title,,0,0,0,,{\\fad(300,300)}Ход 3", ass)
        title_end = vb.LEAD_IN + vb.TITLE_SECONDS
        setting_start = vb.LEAD_IN + vb.TITLE_SECONDS + vb.TAIL_OUT - vb.CROSSFADE + vb.LEAD_IN
        self.assertIn(
            f"Dialogue: 0,{vb._ass_time(setting_start)},",
            ass,
        )
        self.assertIn(",Caption,,0,0,0,,{\\fad(120,120)}Кристаллы задрожали в унисон, когда он вдавил их в образец роя.", ass)
        self.assertRegex(
            ass,
            r"Line,,0,0,0,,\{\\fad\(120,120\)\}\{\\c&H00[0-9A-F]{6}&\\b1\}Марк:\{\\c&HFFFFFF&\\b0\} Три секунды назад меня не существует\.",
        )


class FilterScriptTests(unittest.TestCase):
    def test_first_picture_feeds_both_the_title_and_the_first_shot(self):
        planned, total = _planned({"L000": (b"", 3.0)})
        script = vb.build_filter_script(planned, [("3", planned[2]["cues"][0]["start"])], total)
        self.assertTrue(script.startswith("[0:v]split=2[pic0][pic1];[1:v]split=1[pic2];[2:v]split=1[pic3];"))
        # a portrait comes in close on the upper third…
        self.assertIn("zoompan=z='2.2000+(2.4200-2.2000)*on/", script)
        self.assertIn("y='max(0\\,min(iw-iw/zoom\\,0.34*iw-iw/zoom/2))'", script)
        # …other pictures less far and around the center
        self.assertIn("zoompan=z='1.2500+(1.3750-1.2500)*on/", script)
        self.assertIn("x='max(0\\,min(iw-iw/zoom\\,0.5*iw-iw/zoom/2))':y='max(0\\,min(iw-iw/zoom\\,0.5*iw-iw/zoom/2))'", script)

    def test_crossfades_start_where_the_next_picture_begins(self):
        planned, total = _planned()
        script = vb.build_filter_script(planned, [], total)
        for position in range(1, len(planned)):
            self.assertIn(
                f"xfade=transition=fade:duration={vb.CROSSFADE}:offset={planned[position]['start']:.3f}[x{position}];",
                script,
            )
        self.assertIn("[x3]ass=filename=subtitles.ass[vout];", script)

    def test_lines_are_delayed_to_their_cue_and_mixed_once(self):
        planned, total = _planned({"L000": (b"", 3.0), "L001": (b"", 2.0)})
        starts = [(str(3 + n), planned[n + 2]["cues"][0]["start"]) for n in range(2)]
        script = vb.build_filter_script(planned, starts, total)
        delay = int(round(planned[2]["cues"][0]["start"] * 1000))
        self.assertIn(f"[3:a]aformat=sample_fmts=fltp:sample_rates=24000:channel_layouts=stereo,adelay={delay}|{delay}[a0];", script)
        self.assertIn("[a0][a1]amix=inputs=2:normalize=0:dropout_transition=0,apad=whole_dur=", script)

    def test_without_lines_the_audio_is_silence(self):
        planned, total = _planned()
        script = vb.build_filter_script(planned, [], total)
        self.assertIn(f"anullsrc=r=24000:cl=stereo,atrim=0:{total:.3f}[aout]", script)
        self.assertNotIn("amix", script)

    def test_ffmpeg_args_pass_pictures_then_wavs_then_the_graph(self):
        args = vb.ffmpeg_args(
            [Path("/tmp/a.png"), Path("/tmp/b.png")], ["line_L000.wav"], Path("/tmp/out/filter.txt"),
            12.5, Path("/tmp/out/video.mp4"),
        )
        self.assertEqual(args[:9], ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", "/tmp/a.png", "-i", "/tmp/b.png"])
        self.assertEqual(args[9:11], ["-i", "line_L000.wav"])
        self.assertEqual(args[11:13], ["-filter_complex_script", "/tmp/out/filter.txt"])
        self.assertEqual(args[13:17], ["-map", "[vout]", "-map", "[aout]"])
        self.assertIn("libx264", args)
        self.assertIn("-movflags", args)
        self.assertEqual(args[-1], "/tmp/out/video.mp4")


class BuildTurnVideoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.media = Path(self.tmp.name)
        self.ffmpeg_calls = []

    async def _fake_download(self, session, url, dest):
        dest.write_bytes(b"\x89PNG" + url.encode())

    async def _fake_ffmpeg(self, args, cwd):
        self.ffmpeg_calls.append((args, cwd))
        (Path(cwd) / "video.mp4").write_bytes(b"mp4")

    async def test_writes_subtitles_wavs_and_the_video_next_to_each_other(self):
        shots, _items = _shots()
        with patch.object(vb, "media_dir", return_value=self.media), \
                patch.object(vb, "_download", self._fake_download), \
                patch.object(vb, "_run_ffmpeg", self._fake_ffmpeg):
            path = await vb.build_turn_video(
                game_id="g1", turn=3, part="scene", title="Ход 3 — Мостик",
                shots=shots, audio={"L000": (b"RIFF0", 3.0), "L001": (b"RIFF1", 2.0)},
            )
        self.assertEqual(path, self.media / "g1" / "turn_3_scene.mp4")
        self.assertEqual(path.read_bytes(), b"mp4")

        work = self.media / "g1" / "turn_3_scene"
        self.assertEqual((work / "line_L000.wav").read_bytes(), b"RIFF0")
        self.assertEqual((work / "line_L001.wav").read_bytes(), b"RIFF1")
        self.assertIn("Ход 3 — Мостик", (work / "subtitles.ass").read_text(encoding="utf-8"))
        self.assertTrue((work / "filter.txt").is_file())

        (args, cwd), = self.ffmpeg_calls
        self.assertEqual(cwd, work)
        self.assertEqual(args.count("-i"), 3 + 2)  # three pictures, two lines
        self.assertTrue(all(arg.endswith(".png") for arg in args[6:11:2]), args[6:11:2])
        self.assertEqual(args[12:15:2], ["line_L000.wav", "line_L001.wav"])
        self.assertIn(str(work / "filter.txt"), args)

    async def test_refuses_to_render_without_shots(self):
        with self.assertRaises(ValueError):
            await vb.build_turn_video(
                game_id="g1", turn=3, part="scene", title="t", shots=[], audio={},
            )


if __name__ == "__main__":
    unittest.main()
