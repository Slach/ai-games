import base64
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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


class TtsApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.voices = Path(self.tmp.name)
        self.design = _FakeDesignModel()
        self.clone = _FakeCloneModel()
        patches = [
            patch.object(main, "VOICES_DIR", self.voices),
            patch.object(main, "sf", _FakeSoundFile()),
            patch.object(main.speech, "design_model", self.design),
            patch.object(main.speech, "clone_model", self.clone),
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

    def test_clone_returns_lines_in_order_with_batches(self) -> None:
        self._design("g1/p7")
        self._design("g1/n_pilot", text="Comms are live.")
        self.clone.batches = []
        with patch.object(main, "CLONE_BATCH_SIZE", 2):
            response = self.client.post("/tts/clone", json={
                "language": "Russian",
                "items": [
                    {"id": "1", "text": "Раз", "voice": "g1/p7"},
                    {"id": "2", "text": "Два", "voice": "g1/n_pilot"},
                    {"id": "3", "text": "Три", "voice": "g1/p7"},
                ],
            })
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["sample_rate"], 24000)
        self.assertEqual([item["id"] for item in body["items"]], ["1", "2", "3"])
        # the fake model makes line k 24000 * (k mod batch) samples long
        self.assertEqual([item["duration"] for item in body["items"]], [1.0, 2.0, 1.0])
        wav = base64.b64decode(body["items"][0]["wav_base64"])
        self.assertEqual(struct.unpack("<ii", wav[:8]), (24000, 24000))
        self.assertEqual(self.clone.batches, [["Раз", "Два"], ["Три"]])
        # each line is spoken with the clone prompt of its own voice
        self.assertEqual(self.clone.prompts, ["Связь работает. Слышу вас ясно.", "Comms are live.", "Связь работает. Слышу вас ясно."])
        # one clone prompt per voice, reused across lines
        self.assertEqual(sorted(Path(p).name for p in self.clone.prompt_calls), ["n_pilot.wav", "p7.wav"])

    def test_clone_unknown_voice_is_404(self) -> None:
        response = self.client.post("/tts/clone", json={
            "language": "Russian", "items": [{"id": "1", "text": "Раз", "voice": "g1/missing"}],
        })
        self.assertEqual(response.status_code, 404)

    def test_clone_rejects_duplicate_ids_and_empty_items(self) -> None:
        item = {"id": "1", "text": "Раз", "voice": "g1/p7"}
        duplicate = self.client.post("/tts/clone", json={"language": "Russian", "items": [item, item]})
        empty = self.client.post("/tts/clone", json={"language": "Russian", "items": []})
        self.assertEqual(duplicate.status_code, 422)
        self.assertEqual(empty.status_code, 422)

    def test_clone_maps_model_value_error_to_400(self) -> None:
        self._design()
        self.clone.generate_voice_clone = lambda **kwargs: (_ for _ in ()).throw(ValueError("boom"))
        response = self.client.post("/tts/clone", json={
            "language": "Russian", "items": [{"id": "1", "text": "Раз", "voice": "g1/p7"}],
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "boom")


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
