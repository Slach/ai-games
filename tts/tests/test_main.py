import base64
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient

import main


class _FakeInfo:
    def __init__(self, frames: int, samplerate: int) -> None:
        self.frames = frames
        self.samplerate = samplerate


class _FakeSoundFile:
    """Records (samplerate, sample count) in a 8-byte header, 2 bytes per sample."""

    def write(self, target, wav, sample_rate, **kwargs) -> None:
        payload = struct.pack("<ii", sample_rate, len(wav)) + b"\0\0" * len(wav)
        if hasattr(target, "write"):
            target.write(payload)
        else:
            Path(target).write_bytes(payload)

    def info(self, path) -> _FakeInfo:
        samplerate, frames = struct.unpack("<ii", Path(path).read_bytes()[:8])
        return _FakeInfo(frames, samplerate)


class _FakeDesignModel:
    def __init__(self) -> None:
        self.calls = []

    def generate_voice_design(self, *, text, instruct, language):
        self.calls.append({"text": text, "instruct": instruct, "language": language})
        return ([[0.1] * 24000], 24000)


class _FakeCloneModel:
    def __init__(self) -> None:
        self.batches = []
        self.prompts = []
        self.prompt_calls = []

    def generate_voice_clone(self, *, text, language, voice_clone_prompt):
        self.batches.append(list(text))
        # one prompt item per line, as the real model demands
        for prompt in voice_clone_prompt:
            assert isinstance(prompt, main.VoiceClonePromptItem), type(prompt)
            self.prompts.append(prompt.ref_text)
        return [[0.0] * (24000 * (i + 1)) for i in range(len(text))], 24000

    def create_voice_clone_prompt(self, *, ref_audio, ref_text):
        self.prompt_calls.append(ref_audio)
        return [main.VoiceClonePromptItem(ref_text)]


class _FakeCustomModel:
    """Preset speakers as the real CustomVoice model treats them: names are
    case-insensitive and checked before anything is generated."""

    SPEAKERS = ("aiden", "ryan", "vivian")

    def __init__(self) -> None:
        self.calls = []

    def generate_custom_voice(self, *, text, speaker, language, instruct):
        unknown = [name for name in speaker if str(name).lower() not in self.SPEAKERS]
        if unknown:
            raise ValueError(f"Unsupported speakers: {unknown}. Supported: {sorted(self.SPEAKERS)}")
        self.calls.append({
            "text": list(text), "speaker": list(speaker), "language": list(language), "instruct": list(instruct),
        })
        # the line k of a batch is (k mod 3 + 1) seconds long
        return [[0.0] * (24000 * (k % 3 + 1)) for k in range(len(text))], 24000


class TtsApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.voices = Path(self.tmp.name)
        self.design = _FakeDesignModel()
        self.clone = _FakeCloneModel()
        self.custom = _FakeCustomModel()
        patches = [
            patch.object(main, "VOICES_DIR", self.voices),
            patch.object(main, "sf", _FakeSoundFile()),
            patch.object(main.speech, "design_model", self.design),
            patch.object(main.speech, "clone_model", self.clone),
            patch.object(main.speech, "custom_model", self.custom),
            patch.object(main.speech, "prompt_cache", {}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.client = TestClient(main.app)

    def _design(self, save_as="g1/p7", **overrides) -> None:
        body = {
            "text": "Связь работает. Слышу вас ясно.",
            "language": "Russian",
            "instruct": "Female adult, moderate pitch, clear timbre",
            "save_as": save_as,
        }
        body.update(overrides)
        response = self.client.post("/tts/design", json=body)
        self.assertEqual(response.status_code, 200, response.text)

    def _lines(self, items, language="Russian"):
        return self.client.post("/tts/lines", json={"language": language, "items": items})

    # ---- health and the designed voice ----

    def test_health(self) -> None:
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    def test_design_writes_reference_clip_and_is_idempotent(self) -> None:
        self._design()
        self.assertEqual(
            self.design.calls,
            [{
                "text": "Связь работает. Слышу вас ясно.",
                "instruct": "Female adult, moderate pitch, clear timbre",
                "language": "Russian",
            }],
        )
        self.assertEqual((self.voices / "g1" / "p7.txt").read_text(encoding="utf-8"), "Связь работает. Слышу вас ясно.")
        self.assertEqual(self.client.post("/tts/design", json={
            "text": "x", "language": "Russian", "instruct": "y", "save_as": "g1/p7",
        }).json(), {"duration": 1.0})
        self.assertEqual(len(self.design.calls), 1)

    def test_design_rejects_voice_ids_that_escape_the_voices_dir(self) -> None:
        for bad in ("../p7", "p7", "/p7", "g1/../p7", "g1/p 7", "g1//p7"):
            with self.subTest(save_as=bad):
                response = self.client.post("/tts/design", json={
                    "text": "x", "language": "Russian", "instruct": "y", "save_as": bad,
                })
                self.assertEqual(response.status_code, 422)
        self.assertEqual(self.design.calls, [])

    def test_design_maps_model_value_error_to_400(self) -> None:
        self.design.generate_voice_design = lambda **kwargs: (_ for _ in ()).throw(ValueError("Unsupported languages"))
        response = self.client.post("/tts/design", json={
            "text": "x", "language": "Klingon", "instruct": "y", "save_as": "g1/p7",
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("Unsupported languages", response.json()["detail"])

    # ---- lines ----

    def test_lines_speaks_preset_speakers_and_clones_stored_voices_in_order(self) -> None:
        self._design("narrator/ru", text="Тишина на мостике.")
        response = self._lines([
            {"id": "1", "text": "Раз", "speaker": "ryan", "instruct": "alarmed and urgent"},
            {"id": "2", "text": "Два", "speaker": "Vivian"},
            {"id": "3", "text": "Тишина.", "voice": "narrator/ru"},
        ])
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["sample_rate"], 24000)
        self.assertEqual([item["id"] for item in body["items"]], ["1", "2", "3"])
        self.assertEqual([item["duration"] for item in body["items"]], [1.0, 2.0, 1.0])
        wav = base64.b64decode(body["items"][0]["wav_base64"])
        self.assertEqual(struct.unpack("<ii", wav[:8]), (24000, 24000))
        # the speakers share one call; no instruct means a neutral line
        self.assertEqual(self.custom.calls, [{
            "text": ["Раз", "Два"], "speaker": ["ryan", "Vivian"],
            "language": ["Russian", "Russian"], "instruct": ["alarmed and urgent", ""],
        }])
        # the stored voice is cloned from its own reference clip
        self.assertEqual(self.clone.batches, [["Тишина."]])
        self.assertEqual(self.clone.prompts, ["Тишина на мостике."])
        self.assertEqual(Path(self.clone.prompt_calls[0]).name, "ru.wav")

    def test_lines_go_out_in_batches_per_model(self) -> None:
        self._design("g1/narrator")
        speaker = {"speaker": "aiden"}
        voice = {"voice": "g1/narrator"}
        with patch.object(main, "BATCH_SIZE", 2):
            response = self._lines([
                {"id": "1", "text": "Раз", **speaker}, {"id": "2", "text": "Два", **voice},
                {"id": "3", "text": "Три", **speaker}, {"id": "4", "text": "Четыре", **voice},
                {"id": "5", "text": "Пять", **speaker},
            ])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([call["text"] for call in self.custom.calls], [["Раз", "Три"], ["Пять"]])
        self.assertEqual(self.clone.batches, [["Два", "Четыре"]])
        self.assertEqual([item["id"] for item in response.json()["items"]], ["1", "2", "3", "4", "5"])
        # one clone prompt per voice, reused across lines
        self.assertEqual(len(self.clone.prompt_calls), 1)

    def test_lines_rejects_an_item_without_exactly_one_kind_of_voice(self) -> None:
        for item in ({"id": "1", "text": "Раз"},
                     {"id": "1", "text": "Раз", "speaker": "ryan", "voice": "g1/narrator"},
                     {"id": "1", "text": "Раз", "voice": "g1/narrator", "instruct": "afraid"}):
            with self.subTest(item=item):
                self.assertEqual(self._lines([item]).status_code, 422)
        self.assertEqual(self.custom.calls, [])

    def test_lines_rejects_duplicate_ids_and_empty_items(self) -> None:
        item = {"id": "1", "text": "Раз", "speaker": "ryan"}
        self.assertEqual(self._lines([item, item]).status_code, 422)
        self.assertEqual(self._lines([]).status_code, 422)

    def test_lines_unknown_voice_is_404(self) -> None:
        response = self._lines([{"id": "1", "text": "Раз", "voice": "g1/missing"}])
        self.assertEqual(response.status_code, 404)

    def test_lines_unknown_speaker_is_400(self) -> None:
        response = self._lines([{"id": "1", "text": "Раз", "speaker": "hal9000"}])
        self.assertEqual(response.status_code, 400)
        self.assertIn("Unsupported speakers", response.json()["detail"])

    def test_lines_maps_model_value_error_to_400(self) -> None:
        self.custom.generate_custom_voice = lambda **kwargs: (_ for _ in ()).throw(ValueError("boom"))
        response = self._lines([{"id": "1", "text": "Раз", "speaker": "ryan"}])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "boom")


class LeveledTest(unittest.TestCase):
    """Lines come leveled into LINE_LEVEL_DB, judged on their audible frames."""

    SR = 24000

    def _sine(self, amplitude: float, seconds: float = 2.0) -> np.ndarray:
        t = np.arange(int(self.SR * seconds)) / self.SR
        return (amplitude * np.sin(2 * np.pi * 220 * t)).astype(np.float32)

    def _level_db(self, wav: np.ndarray) -> float:
        return 20 * np.log10(np.sqrt((wav.astype(np.float64) ** 2).mean()))

    def test_a_whisper_and_a_shout_are_brought_to_the_edges_of_the_window(self):
        low, high = main.LINE_LEVEL_DB
        for amplitude, expected in ((0.004, low), (0.9, high)):
            with self.subTest(amplitude=amplitude):
                leveled = main._leveled(self._sine(amplitude), self.SR)
                self.assertAlmostEqual(self._level_db(leveled), expected, delta=0.6)
                self.assertLessEqual(float(np.abs(leveled).max()), 0.98 + 1e-6)

    def test_a_line_inside_the_window_keeps_its_own_level(self):
        # RMS of a sine is amplitude / sqrt(2): these three span the window
        for amplitude in (0.1, 0.15, 0.2):
            with self.subTest(amplitude=amplitude):
                wav = self._sine(amplitude)
                np.testing.assert_array_equal(main._leveled(wav, self.SR), wav)

    def test_silence_around_a_line_does_not_count_as_speech(self):
        loud = np.concatenate([np.zeros(24000, dtype=np.float32), self._sine(0.9), np.zeros(24000, dtype=np.float32)])
        leveled = main._leveled(loud, self.SR)
        speech = leveled[36000:-36000]
        self.assertAlmostEqual(self._level_db(speech), main.LINE_LEVEL_DB[1], delta=0.6)
        # the pauses are left where they were
        self.assertEqual(float(np.abs(leveled[:20000]).max()), 0.0)

    def test_nothing_to_measure_is_left_alone(self):
        for wav in (np.zeros(0, dtype=np.float32), np.zeros(100, dtype=np.float32)):
            np.testing.assert_array_equal(main._leveled(wav, self.SR), wav)


class FakeSoundFileTest(unittest.TestCase):
    def test_write_then_info_round_trip(self) -> None:
        fake = _FakeSoundFile()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.wav"
            fake.write(str(path), [0.0] * 4800, 24000)
            info = fake.info(path)
        self.assertEqual((info.frames, info.samplerate), (4800, 24000))


if __name__ == "__main__":
    unittest.main()
