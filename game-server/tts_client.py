"""Client of the ``tts`` service (Qwen3-TTS): character voices and spoken lines.

A character's voice is designed once from its profile and stored under the
voice id ``<game_id>/<entity_id>``; every line of that character is then
cloned from the stored reference clip. Both calls are mirrored into the
detailed logs and ``generation_events`` with the ``tts`` backend.
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
from typing import Any

import aiohttp

from language import LANGUAGE_EN, LANGUAGE_RU
from logging_utils import write_tts_log

logger = logging.getLogger(__name__)

TTS_URL = os.getenv("TTS_URL", "http://tts:8095")
# One clone call speaks every line of a video, so it needs the longest budget.
TTS_REQUEST_TIMEOUT = 900

DESIGN_MODEL = "Qwen3-TTS-12Hz-1.7B-VoiceDesign"
CLONE_MODEL = "Qwen3-TTS-12Hz-1.7B-Base"

TTS_LANGUAGES = {LANGUAGE_RU: "Russian", LANGUAGE_EN: "English"}

# Spoken once per character to create its reference clip. It is also the
# ref_text of every later clone, so it is a full neutral sentence.
VOICE_SAMPLE_TEXT = {
    LANGUAGE_RU: "Связь работает. Слышу вас ясно, канал чист.",
    LANGUAGE_EN: "Comms are live. I hear you loud and clear.",
}

# The game stores free-form gender names ("Мужской", "Синтетический /
# сконструированный пол", ...). The first matching prefix names the kind of
# voice the design model is asked for.
VOICE_KINDS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("муж", "male"), "male voice"),
    (("жен", "female"), "female voice"),
    (("синтет", "synthet"), "synthetic-sounding androgynous voice with a faint metallic ring"),
    (("резонанс", "энергет", "resonan", "energy"), "androgynous voice with a resonant, ringing overtone"),
    (("множеств", "multiple"), "layered androgynous voice, as if several voices speak as one"),
)
NEUTRAL_VOICE_KIND = "androgynous voice"

# Variants that spread characters of the same kind over distinct voices.
VOICE_PITCH = ("low", "moderate", "high")
VOICE_TIMBRE = ("clear", "warm", "raspy")


def voice_id_for(game_id: str, entity_id: str) -> str:
    """Voice id of a roster entity (``p<player_id>`` or ``n<npc_key>``)."""
    return f"{game_id}/{entity_id}"


def build_voice_instruct(voice_id: str, gender: str) -> str:
    """Description of a character's voice for the design model.

    English, the language of the design model's own examples. Pitch and timbre
    derive from the voice id, so they are stable across restarts and differ
    between characters of the same gender.
    """
    gender_lower = (gender or "").strip().lower()
    kind = NEUTRAL_VOICE_KIND
    for prefixes, voice_kind in VOICE_KINDS:
        if gender_lower.startswith(tuple(prefixes)):
            kind = voice_kind
            break
    digest = int.from_bytes(hashlib.sha1(voice_id.encode("utf-8")).digest()[:4], "big")
    pitch = VOICE_PITCH[digest % len(VOICE_PITCH)]
    timbre = VOICE_TIMBRE[digest // len(VOICE_PITCH) % len(VOICE_TIMBRE)]
    return f"{kind}, adult, {pitch} pitch, {timbre} timbre, calm narrator style"


class TTSClient:
    """HTTP client of the tts service.

    Every method returns ``None`` / ``False`` on failure after logging the
    error — the caller decides whether the video can still be built.
    """

    def __init__(self, base_url: str = TTS_URL) -> None:
        self.base_url = base_url.rstrip("/")

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        try:
            async with (
                aiohttp.ClientSession() as session,
                session.post(
                    f"{self.base_url}{path}",
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=TTS_REQUEST_TIMEOUT),
                ) as resp,
            ):
                body = await resp.text()
                if resp.status != 200:
                    logger.error("TTS %s failed: HTTP %s %s", path, resp.status, body[:500], stack_info=True)
                    return None
                return json.loads(body)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
            logger.error("TTS %s request failed: %s", path, e, exc_info=True)
            return None

    async def design_voice(
        self,
        *,
        voice_id: str,
        gender: str,
        language: str,
        game_id: str,
        entity_id: str,
        turn: int,
    ) -> bool:
        """Create the reference clip of a character's voice.

        Returns False when the voice is not usable; an existing clip is kept
        by the service, so the call is safe to repeat.
        """
        tts_language = TTS_LANGUAGES[language]
        sample = VOICE_SAMPLE_TEXT[language]
        instruct = build_voice_instruct(voice_id, gender)
        log_ctx = {
            "game_id": game_id, "player_id": entity_id, "turn": str(turn), "kind": "voice_design",
        }
        write_tts_log(
            log_type="request",
            content=(
                f"Model: {DESIGN_MODEL}\n"
                f"Language: {tts_language}\n\n"
                f"--- TEXT ---\n{sample}\n\n"
                f"--- INSTRUCT ---\n{instruct}\n"
            ),
            **log_ctx,
        )
        answer = await self._post("/tts/design", {
            "text": sample, "language": tts_language, "instruct": instruct, "save_as": voice_id,
        })
        if answer is None:
            return False
        write_tts_log(
            log_type="response",
            content=f"Model: {DESIGN_MODEL}\nStatus: ok\nVoice: {voice_id}\nDuration: {answer['duration']:.2f}s\n",
            **log_ctx,
        )
        return True

    async def synthesize(
        self,
        lines: list[dict[str, str]],
        *,
        language: str,
        game_id: str,
        turn: int,
        kind: str,
    ) -> dict[str, tuple[bytes, float]] | None:
        """Speak ``[{"id", "text", "voice"}]`` lines in one call.

        Returns ``{id: (wav bytes, seconds)}``, or None when the call failed.
        """
        tts_language = TTS_LANGUAGES[language]
        items = [{"id": line["id"], "text": line["text"], "voice": line["voice"]} for line in lines]
        log_ctx = {"game_id": game_id, "player_id": "", "turn": str(turn), "kind": kind}
        write_tts_log(
            log_type="request",
            content=(
                f"Model: {CLONE_MODEL}\n"
                f"Lines: {len(items)}\n"
                f"Language: {tts_language}\n\n"
                "--- LINES ---\n"
                + "\n".join(f"{item['id']} [{item['voice']}] {item['text']}" for item in items)
                + "\n"
            ),
            **log_ctx,
        )
        answer = await self._post("/tts/clone", {"language": tts_language, "items": items})
        if answer is None:
            return None
        result = {
            item["id"]: (base64.b64decode(item["wav_base64"]), float(item["duration"]))
            for item in answer["items"]
        }
        write_tts_log(
            log_type="response",
            content=(
                f"Model: {CLONE_MODEL}\n"
                "Status: ok\n"
                f"Lines: {len(result)}\n"
                f"Duration: {sum(duration for _, duration in result.values()):.1f}s\n"
            ),
            **log_ctx,
        )
        return result
