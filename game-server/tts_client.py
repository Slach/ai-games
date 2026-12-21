"""Client of the ``tts`` service (Qwen3-TTS): character voices, the narrator and the lines.

A character speaks with one of the preset speakers of the CustomVoice model.
The speaker is picked when the character first speaks and stored on the
profile as ``voice_ref``; it stays for the whole game, so the character keeps
its voice whatever it feels. How afraid it sounds follows the doom clock: the
emotion asked of every line is the one of the turn's danger level. The
narrator is not a character — it has one designed voice per language. Every
call is mirrored into the detailed logs and ``generation_events`` with the
``tts`` backend.
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
from typing import Any

import aiohttp

from game_rules import THREAT_MAX
from language import LANGUAGE_EN, LANGUAGE_RU
from logging_utils import write_tts_log

logger = logging.getLogger(__name__)

TTS_URL = os.getenv("TTS_URL", "http://tts:8095")
# One lines call speaks the whole video, so it needs the longest budget.
TTS_REQUEST_TIMEOUT = 900

DESIGN_MODEL = "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"
CLONE_MODEL = "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
CUSTOM_MODEL = "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"

TTS_LANGUAGES = {LANGUAGE_RU: "Russian", LANGUAGE_EN: "English"}
# Prefixed to every emotion: the preset speakers are not all natives of the
# game's language, and asking for native pronunciation makes them clearer.
NATIVE_SPEECH = {LANGUAGE_RU: "speaks Russian like a native", LANGUAGE_EN: "speaks English like a native"}

# The preset speakers of the CustomVoice model by the voice a profile's gender
# asks for, lowest-pitched first. The game stores free-form gender names
# ("Мужской", "Синтетический", ...): the first matching prefix picks a group.
MALE_SPEAKERS = ("ryan", "uncle_fu", "aiden", "dylan", "eric")
FEMALE_SPEAKERS = ("vivian", "serena", "sohee", "ono_anna")

# How afraid a character sounds, by the doom clock (0..THREAT_MAX): the upper
# bound of each band and the emotion asked for every line of the turn. The
# inner bounds 34 and 70 are the threat bands the narrative is written against
# (_THREAT_BANDS in prompts.py).
DANGER_LEVELS: tuple[tuple[int, str], ...] = (
    (17, "focused and alert, speaking with quiet confidence"),
    (34, "tense and strained, voice tight with worry"),
    (70, "alarmed and urgent, speaking fast, fear barely held back"),
    (85, "frightened and desperate, voice shaking under strain"),
    (THREAT_MAX + 1, "on the edge of panic, voice breaking, hoarse and urgent"),
)

# The narrator reads the setting of a turn and the finale. It is not a
# character, so there is one voice per language instead of one per game.
NARRATOR = "narrator"
NARRATOR_SAMPLE_TEXT = {
    LANGUAGE_RU: "Тишина на мостике держалась ровно столько, сколько нужно, чтобы каждый понял: дальше будет иначе.",
    LANGUAGE_EN: "The silence on the bridge lasted just long enough for everyone to understand that nothing would be the same.",
}
# The design model takes the emotion in the voice description; the narrator
# stays unshaken whatever the doom clock says.
NARRATOR_INSTRUCT = "deep, calm adult male voice, moderate pace, warm timbre, audiobook narrator style"


def _hash(text: str) -> int:
    return int.from_bytes(hashlib.sha1(text.encode("utf-8")).digest()[:2], "big")


def danger_level_for(threat_level: int) -> int:
    """The emotion level (0..4) of a doom-clock value."""
    for level, (upper, _emotion) in enumerate(DANGER_LEVELS):
        if threat_level < upper:
            return level
    return len(DANGER_LEVELS) - 1


def pick_speaker(gender: str, taken: set[str], salt: str = "") -> str:
    """A preset speaker for a character that has none yet.

    Speakers of the gender's own group come first, then the others. ``salt``
    (the game id) only rotates the choice inside a group, so different games
    hand out their voices differently. With every speaker taken, the first of
    the own group speaks again.
    """
    gender_lower = (gender or "").strip().lower()
    if gender_lower.startswith(("жен", "female")):
        groups = (FEMALE_SPEAKERS, MALE_SPEAKERS)
    elif gender_lower.startswith(("муж", "male")):
        groups = (MALE_SPEAKERS, FEMALE_SPEAKERS)
    else:
        # the game's own genders (neutral, resonant, synthetic): any voice
        groups = (FEMALE_SPEAKERS, MALE_SPEAKERS) if _hash(salt) % 2 else (MALE_SPEAKERS, FEMALE_SPEAKERS)
    for group in groups:
        free = [speaker for speaker in group if speaker not in taken]
        if free:
            return free[_hash(salt) % len(free)]
    return groups[0][0]


def narrator_voice_for(language: str) -> str:
    """Voice id of the narrator: ``narrator/<language>``."""
    return f"{NARRATOR}/{language}"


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

    async def design_narrator(self, *, language: str, game_id: str, turn: int) -> bool:
        """Create the reference clip of the narrator's voice.

        Returns False when the voice is not usable; an existing clip is kept
        by the service, so the call is safe to repeat.
        """
        voice_id = narrator_voice_for(language)
        sample = NARRATOR_SAMPLE_TEXT[language]
        tts_language = TTS_LANGUAGES[language]
        log_ctx = {
            "game_id": game_id, "player_id": NARRATOR, "turn": str(turn), "kind": "voice_design",
        }
        write_tts_log(
            log_type="request",
            content=(
                f"Model: {DESIGN_MODEL}\n"
                f"Language: {tts_language}\n\n"
                f"--- TEXT ---\n{sample}\n\n"
                f"--- INSTRUCT ---\n{NARRATOR_INSTRUCT}\n"
            ),
            **log_ctx,
        )
        answer = await self._post("/tts/design", {
            "text": sample, "language": tts_language, "instruct": NARRATOR_INSTRUCT, "save_as": voice_id,
        })
        if answer is None:
            return False
        write_tts_log(
            log_type="response",
            content=f"Model: {DESIGN_MODEL}\nStatus: ok\nVoice: {voice_id}\nDuration: {answer['duration']:.2f}s\n",
            **log_ctx,
        )
        return True

    async def lines(
        self,
        lines: list[dict[str, str]],
        *,
        language: str,
        game_id: str,
        turn: int,
        kind: str,
        emotion: str,
    ) -> dict[str, tuple[bytes, float]] | None:
        """Speak ``[{"id", "text", "kind", "voice"}]`` cues in one call.

        A character's line (``kind == "line"``) carries its preset speaker in
        ``voice`` and is spoken with ``emotion``; a narration cue carries the
        narrator's voice id and is cloned from it. Returns
        ``{id: (wav bytes, seconds)}``, or None when the call failed.
        """
        tts_language = TTS_LANGUAGES[language]
        instruct = f"{NATIVE_SPEECH[language]}, {emotion}"
        items = [
            {"id": line["id"], "text": line["text"], "speaker": line["voice"], "instruct": instruct}
            if line["kind"] == "line" else
            {"id": line["id"], "text": line["text"], "voice": line["voice"]}
            for line in lines
        ]
        written = [
            f"{line['id']} [{line['voice']}{f' | {instruct}' if line['kind'] == 'line' else ''}] {line['text']}"
            for line in lines
        ]
        log_ctx = {"game_id": game_id, "player_id": "", "turn": str(turn), "kind": kind}
        write_tts_log(
            log_type="request",
            content=(
                f"Model: {CUSTOM_MODEL} + {CLONE_MODEL}\n"
                f"Lines: {len(items)}\n"
                f"Language: {tts_language}\n\n"
                "--- LINES ---\n" + "\n".join(written) + "\n"
            ),
            **log_ctx,
        )
        answer = await self._post("/tts/lines", {"language": tts_language, "items": items})
        if answer is None:
            return None
        result = {
            item["id"]: (base64.b64decode(item["wav_base64"]), float(item["duration"]))
            for item in answer["items"]
        }
        write_tts_log(
            log_type="response",
            content=(
                f"Model: {CUSTOM_MODEL} + {CLONE_MODEL}\n"
                "Status: ok\n"
                f"Lines: {len(result)}\n"
                f"Duration: {sum(duration for _, duration in result.values()):.1f}s\n"
            ),
            **log_ctx,
        )
        return result
