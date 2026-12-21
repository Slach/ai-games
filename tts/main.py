"""Qwen3-TTS speech service: characters, narrator and their lines over HTTP.

Three models stay loaded for the lifetime of the process:

- ``Qwen3-TTS-12Hz-1.7B-CustomVoice`` speaks the characters with its nine
  preset speakers; the ``instruct`` of a line sets its emotion.
- ``Qwen3-TTS-12Hz-1.7B-VoiceDesign`` creates a voice from a text description
  and speaks one sample line with it (``POST /tts/design``). The narrator's
  voice is made this way and stored under the voices volume as its reference
  clip.
- ``Qwen3-TTS-12Hz-1.7B-Base`` clones such a stored voice for every later
  line.

``POST /tts/lines`` takes both kinds of lines together: ``speaker`` items go
to CustomVoice, ``voice`` items to the clone model.

The GPU is used by one request at a time; model calls run in a worker thread
because qwen-tts is synchronous.
"""

import asyncio
import base64
import io
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator

from qwen_tts import Qwen3TTSModel, VoiceClonePromptItem

logger = logging.getLogger("tts")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

DESIGN_MODEL = os.getenv("TTS_DESIGN_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign")
CLONE_MODEL = os.getenv("TTS_CLONE_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-Base")
CUSTOM_MODEL = os.getenv("TTS_CUSTOM_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice")
VOICES_DIR = Path(os.getenv("TTS_VOICES_DIR", "/voices"))

# Lines synthesized in one model.generate() call. 2048 is max_new_tokens the
# model allocates per sample of a batch, so the batch is kept small.
BATCH_SIZE = 4

# Every line is brought into this window of speech level (RMS dBFS of its
# audible frames): the emotion of a line may make it a whisper or a shout,
# and next to its neighbours a whisper is simply lost. Inside the window the
# model's dynamics are kept — a shout stays louder than a calm line.
LINE_LEVEL_DB = (-24.0, -16.0)

# "voice id" = "<group>/<name>" (game / character), also the file name under
# the voices volume. No dots or separators: one "/" and word characters only,
# so an id can never name a path outside the volume.
_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)+$")


class DesignRequest(BaseModel):
    text: str = Field(min_length=1)
    language: str = Field(min_length=1)
    instruct: str = Field(min_length=1)
    save_as: str = Field(min_length=1)


class LineItem(BaseModel):
    id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    # exactly one of the two: a stored voice the line is cloned from, or a
    # preset speaker of the CustomVoice model
    voice: str | None = None
    speaker: str | None = None
    instruct: str | None = None  # the emotion of a preset speaker's line

    @model_validator(mode="after")
    def _one_kind_of_voice(self) -> "LineItem":
        if bool(self.voice) == bool(self.speaker):
            raise ValueError("exactly one of voice, speaker is required")
        if self.instruct and self.voice:
            raise ValueError("instruct goes with a preset speaker: a cloned voice has no emotion control")
        return self


class LinesRequest(BaseModel):
    language: str = Field(min_length=1)
    items: list[LineItem] = Field(min_length=1)

    @field_validator("items")
    @classmethod
    def _unique_ids(cls, items: list[LineItem]) -> list[LineItem]:
        ids = [item.id for item in items]
        if len(set(ids)) != len(ids):
            raise ValueError("item ids must be unique")
        return items


def _check_voice_id(voice_id: str) -> tuple[Path, Path]:
    """Paths of the reference clip and its transcript for a voice id."""
    if not _VOICE_ID_RE.match(voice_id):
        raise HTTPException(status_code=422, detail=f"Invalid voice id: {voice_id!r}")
    base = VOICES_DIR / voice_id
    # "+ suffix" rather than with_suffix(): a name may itself contain a dot
    return base.parent / (base.name + ".wav"), base.parent / (base.name + ".txt")


def _leveled(wav: np.ndarray, sample_rate: int) -> np.ndarray:
    """A line scaled into ``LINE_LEVEL_DB``, measured on its audible frames."""
    wav = np.asarray(wav, dtype=np.float32)
    frame = int(sample_rate * 0.05)
    usable = len(wav) // frame * frame
    if not usable:
        return wav
    frames = wav[:usable].reshape(-1, frame)
    frame_db = 20 * np.log10(np.sqrt((frames ** 2).mean(axis=1)) + 1e-9)
    audible = frame_db > frame_db.max() - 30
    level = 10 * np.log10((10 ** (frame_db[audible] / 10)).mean())
    low, high = LINE_LEVEL_DB
    gain_db = min(max(level, low), high) - level
    leveled = wav * 10 ** (gain_db / 20)
    peak = float(np.abs(leveled).max())
    if peak > 0.98:
        leveled *= 0.98 / peak
    return leveled


def _wav(wav, sample_rate: int) -> tuple[float, bytes]:
    """(seconds, 16-bit WAV bytes) of one generated, leveled line."""
    leveled = _leveled(wav, sample_rate)
    buffer = io.BytesIO()
    sf.write(buffer, leveled, sample_rate, format="WAV", subtype="PCM_16")
    return len(leveled) / sample_rate, buffer.getvalue()


class Speech:
    def __init__(self) -> None:
        self.design_model: Qwen3TTSModel | None = None
        self.clone_model: Qwen3TTSModel | None = None
        self.custom_model: Qwen3TTSModel | None = None
        self.lock = asyncio.Lock()
        # voice id -> clone prompt of its reference clip; dropped when the
        # voice is designed again
        self.prompt_cache: dict[str, VoiceClonePromptItem] = {}

    def load(self) -> None:
        for repo, attribute in (
            (DESIGN_MODEL, "design_model"), (CLONE_MODEL, "clone_model"), (CUSTOM_MODEL, "custom_model"),
        ):
            started = time.monotonic()
            model = Qwen3TTSModel.from_pretrained(
                repo, device_map="cuda:0", dtype=torch.bfloat16, attn_implementation="sdpa",
            )
            setattr(self, attribute, model)
            logger.info("[TTS] Loaded %s in %.1fs", repo, time.monotonic() - started)

    def design(self, text: str, language: str, instruct: str, save_as: str) -> float:
        wav_path, text_path = _check_voice_id(save_as)
        if wav_path.is_file() and text_path.is_file():
            return self._duration(wav_path)
        wavs, sample_rate = self.design_model.generate_voice_design(
            text=text, instruct=instruct, language=language,
        )
        wav_path.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(wav_path), wavs[0], sample_rate, subtype="PCM_16")
        text_path.write_text(text, encoding="utf-8")
        self.prompt_cache.pop(save_as, None)
        return self._duration(wav_path)

    @staticmethod
    def _duration(wav_path: Path) -> float:
        info = sf.info(str(wav_path))
        return info.frames / info.samplerate

    def lines(self, items: list[LineItem], language: str) -> tuple[list[tuple[str, float, bytes]], int]:
        """Speak every item with its model, answered in the order they came in."""
        spoken: dict[str, tuple[float, bytes]] = {}
        sample_rate = 0
        presets = [item for item in items if item.speaker]
        for start in range(0, len(presets), BATCH_SIZE):
            chunk = presets[start:start + BATCH_SIZE]
            wavs, sample_rate = self.custom_model.generate_custom_voice(
                text=[item.text for item in chunk],
                speaker=[item.speaker for item in chunk],
                language=[language] * len(chunk),
                instruct=[item.instruct or "" for item in chunk],
            )
            for item, wav in zip(chunk, wavs, strict=True):
                spoken[item.id] = _wav(wav, sample_rate)
        clones = [item for item in items if item.voice]
        for start in range(0, len(clones), BATCH_SIZE):
            chunk = clones[start:start + BATCH_SIZE]
            # one prompt item per spoken line (the prompt may repeat a voice)
            wavs, sample_rate = self.clone_model.generate_voice_clone(
                text=[item.text for item in chunk],
                language=[language] * len(chunk),
                voice_clone_prompt=[self._clone_prompt(item.voice) for item in chunk],
            )
            for item, wav in zip(chunk, wavs, strict=True):
                spoken[item.id] = _wav(wav, sample_rate)
        return [(item.id, *spoken[item.id]) for item in items], sample_rate

    def _clone_prompt(self, voice_id: str) -> VoiceClonePromptItem:
        cached = self.prompt_cache.get(voice_id)
        if cached is not None:
            return cached
        wav_path, text_path = _check_voice_id(voice_id)
        if not wav_path.is_file() or not text_path.is_file():
            raise HTTPException(status_code=404, detail=f"Voice not found: {voice_id}")
        # one reference clip -> a list with exactly one prompt item
        prompt = self.clone_model.create_voice_clone_prompt(
            ref_audio=str(wav_path), ref_text=text_path.read_text(encoding="utf-8"),
        )[0]
        self.prompt_cache[voice_id] = prompt
        return prompt


speech = Speech()


async def run_model(call, *args, **kwargs):
    """Run a synchronous model call on the GPU under the service-wide lock."""
    async with speech.lock:
        return await asyncio.to_thread(call, *args, **kwargs)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await asyncio.to_thread(speech.load)
    yield


app = FastAPI(title="ai-games tts", lifespan=lifespan)


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok", "design_model": DESIGN_MODEL, "clone_model": CLONE_MODEL, "custom_model": CUSTOM_MODEL,
    }


@app.post("/tts/design")
async def design(request: DesignRequest) -> dict:
    _check_voice_id(request.save_as)
    started = time.monotonic()
    try:
        duration = await run_model(
            speech.design, request.text, request.language, request.instruct, request.save_as,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error("[TTS] design failed voice=%s: %s", request.save_as, e, exc_info=True)
        raise HTTPException(status_code=500, detail=str(e)) from e
    logger.info(
        "[TTS] design voice=%s language=%s duration=%.2fs elapsed=%.1fs",
        request.save_as, request.language, duration, time.monotonic() - started,
    )
    return {"duration": duration}


@app.post("/tts/lines")
async def lines(request: LinesRequest) -> dict:
    for item in request.items:
        if item.voice:
            _check_voice_id(item.voice)
    started = time.monotonic()
    try:
        results, sample_rate = await run_model(speech.lines, request.items, request.language)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error("[TTS] lines failed items=%d: %s", len(request.items), e, exc_info=True)
        raise HTTPException(status_code=500, detail=str(e)) from e
    presets = sum(1 for item in request.items if item.speaker)
    logger.info(
        "[TTS] lines items=%d presets=%d cloned=%d language=%s duration=%.1fs elapsed=%.1fs",
        len(request.items), presets, len(request.items) - presets, request.language,
        sum(duration for _, duration, _ in results), time.monotonic() - started,
    )
    return {
        "sample_rate": sample_rate,
        "items": [
            {"id": item_id, "duration": duration, "wav_base64": base64.b64encode(wav).decode("ascii")}
            for item_id, duration, wav in results
        ],
    }
