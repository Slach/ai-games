"""HTTP server for receiving push briefings from game-server.

Messages are first persisted to SQLite (push_queue table) then delivered
by a background worker.  Per-player ordering is guaranteed: a failed
message blocks subsequent messages for the same player until it succeeds.
"""

import asyncio
import json
import logging
import os
import re
from collections.abc import Callable
from typing import Any

import aiohttp
from aiogram import Bot
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiohttp import web
from database import (
    DB_PATH,
    get_pending_push_messages,
    insert_push_message,
    mark_push_expired,
    mark_push_failed,
    mark_push_sent,
    reset_failed_for_current_turn,
    reset_failed_terminal_push_messages,
)
from language import (
    LANGUAGE_RU,
    get_actions,
    get_bridge,
    get_current_turn,
    get_gm_text_review,
    get_language_flag,
    get_language_name,
    get_notifications,
    get_onboarding,
    get_profile,
    get_push_outcome,
    get_spectator,
    get_turn_reminder,
    get_turn_video,
)
from retry import call_with_retry

logger = logging.getLogger(__name__)


class _HealthCheckFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return "/health" not in record.getMessage()


logging.getLogger("aiohttp.access").addFilter(_HealthCheckFilter())


# ── Configuration ──────────────────────────────────────────────────

try:
    PUSH_SERVER_PORT = int(os.getenv("PUSH_SERVER_PORT", "9090"))
except (ValueError, TypeError):
    logger.warning("Invalid PUSH_SERVER_PORT env var, using default 9090")
    PUSH_SERVER_PORT = 9090

try:
    GAME_MASTER_ID = int(os.getenv("TELEGRAM_BOT_GAME_MASTER_ID", "0"))
except (ValueError, TypeError):
    logger.warning("Invalid TELEGRAM_BOT_GAME_MASTER_ID env var, using default 0")
    GAME_MASTER_ID = 0


def _parse_feedback_ids() -> set[int]:
    raw = os.getenv("TELEGRAM_BOT_FEEDBACK_IDS", "")
    ids: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


# Players whose image pushes carry 👍/👎/🤔 verdict buttons; every press is
# recorded to logs/gm_feedback-*.jsonl for playtest statistics.
FEEDBACK_IDS = _parse_feedback_ids()


def feedback_markup_if_needed(
    recipient_id: int, game_id: str, turn: int | None, stage: str
) -> InlineKeyboardMarkup | None:
    """Verdict keyboard for an image push, when the recipient is a feedback subscriber."""
    if recipient_id not in FEEDBACK_IDS:
        return None
    turn_label = turn if turn is not None else 0
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="👍", callback_data=f"gmfb:v:{game_id}:{turn_label}:{stage}:up"),
            InlineKeyboardButton(text="👎", callback_data=f"gmfb:v:{game_id}:{turn_label}:{stage}:down"),
            InlineKeyboardButton(text="🤔", callback_data=f"gmfb:v:{game_id}:{turn_label}:{stage}:meh"),
        ]]
    )


GAME_SERVER_URL = os.getenv("GAME_SERVER_URL", "http://game-server:8000")

# Telegram media caption limit (https://core.telegram.org/bots/api#sendphoto).
# Messages have a larger 4096-char limit, so an over-long question caption
# must be split: image keeps the situation text, options go in a follow-up.
TELEGRAM_CAPTION_LIMIT = 1024

# Hook set by bot.py at startup (avoids a circular import): delivers the full
# onboarding completion flow (welcome-aboard message, mission info, invites,
# broadcasts) for force-assigned characters. Receives (bot, player_id, payload).
_onboarding_completion_fn: Callable | None = None


def set_onboarding_completion_fn(fn: Callable) -> None:
    global _onboarding_completion_fn
    _onboarding_completion_fn = fn


# ── Per-player ordering & state ────────────────────────────────────

# {player_id: asyncio.Lock} — ensures serial message delivery per player
_player_locks: dict[int, asyncio.Lock] = {}

# {game_id: current_turn} — updated from batch-fetch at startup and on
# each incoming briefing payload.
_current_turns: dict[str, int] = {}

# Fires when _current_turns is first populated (startup batch fetch completes)
_current_turns_ready = asyncio.Event()

# Background worker task
_sender_task: asyncio.Task[None] | None = None

# Track players already auto-kicked (avoid repeated kick API calls)
_blocked_players: set[int] = set()


async def _auto_kick_blocked_player(player_id: int) -> bool:
    """Call game-server to remove a blocked player from their game. Idempotent."""
    if player_id in _blocked_players:
        return True
    _blocked_players.add(player_id)
    try:
        async with (
            aiohttp.ClientSession() as session,
            session.post(
                f"{GAME_SERVER_URL}/admin/auto-kick-blocked",
                json={"player_id": player_id, "reason": "bot was blocked"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp,
        ):
            if resp.status == 200:
                result = await resp.json()
                logger.warning(
                    "[BLOCKED] Auto-kicked player %d from game %s (status=%s)",
                    player_id,
                    result.get("game_id", "?"),
                    result.get("status", "?"),
                )
                return True
            else:
                logger.error(
                    "[BLOCKED] Auto-kick API returned %d for player %d",
                    resp.status,
                    player_id,
                )
                return False
    except Exception as e:
        logger.error(
            "[BLOCKED] Failed to auto-kick player %d: %s",
            player_id,
            e,
            exc_info=True,
        )
        return False


def _get_player_lock(player_id: int) -> asyncio.Lock:
    """Get or create the per-player asyncio.Lock."""
    if player_id not in _player_locks:
        _player_locks[player_id] = asyncio.Lock()
    return _player_locks[player_id]


async def _fetch_current_turns() -> dict[str, int]:
    """Batch-fetch {game_id: current_turn} from game-server."""
    try:
        async with (
            aiohttp.ClientSession() as session,
            session.get(
                f"{GAME_SERVER_URL}/games/current-turns",
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp,
        ):
            if resp.status == 200:
                data = await resp.json()
                logger.info(
                    "[PUSH] Fetched current turns for %d game(s): %s",
                    len(data),
                    data,
                )
                return {str(k): int(v) for k, v in data.items()}
            else:
                logger.warning("[PUSH] Failed to fetch current turns: HTTP %s", resp.status)
    except Exception as e:
        logger.warning("[PUSH] Failed to fetch current turns: %s", e)
    return {}


# ── Pending action image coordination ──────────────────────────────

# Track pending action image deliveries so /push/outcome can wait for
# action images to be sent to Telegram BEFORE the outcome message.
# Key: (player_id, turn) -> asyncio.Event()
_pending_action_events: dict[tuple[int, int], asyncio.Event] = {}


# ── Helpers ────────────────────────────────────────────────────────


def _escape_md(text: str) -> str:
    """Escape Telegram Markdown special characters."""
    return re.sub(r"([_*`\[])", r"\\\1", text)


def _build_crew_dialogues_text(
    crew_dialogues: list[dict[str, str]],
    language: str,
) -> str:
    """Build a separate message with NPC dialogues."""
    if not crew_dialogues:
        return ""
    sep = "\n---\n"
    lines = [f"*{_escape_md(d.get('npc', 'NPC'))}*: {_escape_md(d.get('dialogue', ''))}" for d in crew_dialogues]
    outcome_msgs = get_push_outcome(language)
    return f"*{outcome_msgs['crew_behavior_header']}*:\n{sep.join(lines)}"


def _build_briefing_text(
    turn_num: int,
    briefing: str,
    choices: list[dict[str, Any]],
    language: str,
    personal_title: str,
) -> str:
    """Build the briefing message text for a player (without NPC dialogues)."""
    current = get_current_turn(language)
    acts = "\n\n".join(f"{i + 1} - {_escape_md(a.get('text', a.get('description', '')))}" for i, a in enumerate(choices))

    if personal_title:
        title_line = f"🎯 *{_escape_md(personal_title)}*"
    else:
        title_line = current.get("title", "Turn {turn}").format(turn=turn_num)

    briefing_header = current.get("briefing_header", "{briefing}").format(briefing=_escape_md(briefing))
    return title_line + "\n\n" + briefing_header + "\n\n" + current.get("actions", "{actions}").format(actions=acts) + "\n\n" + current.get("select_action", "")


async def _download_image(url: str, timeout: int) -> bytes | None:
    """Download an image from URL and return raw bytes."""

    async def _do_download():
        async with (
            aiohttp.ClientSession() as session,
            session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp,
        ):
            if resp.status == 200:
                return await resp.read()
            raise aiohttp.ClientResponseError(
                resp.request_info,
                resp.history,
                status=resp.status,
                message=f"HTTP {resp.status}",
            )

    try:
        return await call_with_retry(_do_download, max_retries=2, base_delay=0.5, max_delay=10.0)
    except Exception as e:
        logger.warning(f"[PUSH] Failed to download image: {e}")
    return None


# ── Message delivery functions (called by background worker) ──────

_EXPIRED_NOTICE_RU = "К сожалению, мы не смогли доставить вам это сообщение вовремя — ход состоялся без вашего участия."
_EXPIRED_NOTICE_EN = "Unfortunately we were unable to deliver this message in time — the turn took place without your participation."

_EXPIRED_NOTICE: dict[str, str] = {
    "ru": _EXPIRED_NOTICE_RU,
    "en": _EXPIRED_NOTICE_EN,
}


def _is_stale(turn: int | None, game_id: str | None) -> bool:
    """Check whether a message for *turn* of *game_id* is stale."""
    if turn is None or game_id is None:
        return False
    current = _current_turns.get(game_id)
    return current is not None and turn < current


async def _deliver_briefing(
    payload: dict[str, Any],
    bot: Bot,
    language: str,
    create_keyboard_fn: Callable,
    mark_sent_fn: Callable,
    last_sent: dict[tuple[int, str], int],
) -> bool:
    """Deliver a /push/briefings message to all players in the payload."""
    turn = payload.get("turn")
    game_id = payload.get("game_id", "")
    players = payload.get("players", [])
    bridge_url = payload.get("bridge_image_url")
    mission = payload.get("mission")
    crew_dialogues = payload.get("crew_dialogues", [])
    is_first_turn = payload.get("is_first_turn", False)
    force_resend = payload.get("force_resend", False)
    global_narrative = payload.get("global_narrative", "")
    was_restarted = payload.get("was_restarted", False)
    deadline_str = payload.get("deadline", "")
    language = payload.get("language", language)
    game_id = payload["game_id"]

    if not turn or not players:
        return True  # nothing to send → success

    stale = _is_stale(turn, game_id)

    for player_data in players:
        player_id = player_data.get("player_id")
        if not player_id:
            continue

        # Dedup: skip if already sent for this turn
        if not force_resend and last_sent.get((player_id, game_id)) == turn:
            continue

        try:
            # Game restarted notification
            if was_restarted:
                notif_msgs = get_notifications(language)
                restart_msg = notif_msgs.get("game_restarted", "")
                if restart_msg:
                    await call_with_retry(
                        lambda: bot.send_message(
                            chat_id=player_id,
                            text=restart_msg,
                            parse_mode="Markdown",
                        )
                    , max_retries=3, base_delay=1.0, max_delay=10.0)

            # Bridge image + mission (first turn only)
            if is_first_turn and bridge_url:
                bridge_msgs = get_bridge(language)
                caption = bridge_msgs.get("title", "")
                mission_name = (mission or {}).get("name", "")
                if mission_name:
                    caption += "\n\n" + bridge_msgs.get("mission_header", "Mission: {name}").format(name=_escape_md(mission_name))
                img_data = await _download_image(bridge_url, 30)
                if img_data:
                    photo = BufferedInputFile(img_data, filename="bridge.png")
                    _fb_kb = feedback_markup_if_needed(player_id, game_id, turn, "bridge")
                    await call_with_retry(
                        lambda: bot.send_photo(
                            chat_id=player_id,
                            photo=photo,
                            caption=caption,
                            parse_mode="Markdown",
                            reply_markup=_fb_kb,
                        )
                    , max_retries=3, base_delay=1.0, max_delay=10.0)
                else:
                    await call_with_retry(
                        lambda: bot.send_message(
                            chat_id=player_id,
                            text=caption,
                            parse_mode="Markdown",
                        )
                    , max_retries=3, base_delay=1.0, max_delay=10.0)

                if mission:
                    desc = mission.get("description", "")
                    if desc:
                        await call_with_retry(
                            lambda: bot.send_message(
                                chat_id=player_id,
                                text=bridge_msgs.get("mission_desc", "{description}").format(description=_escape_md(desc)),
                                parse_mode="Markdown",
                            )
                        , max_retries=3, base_delay=1.0, max_delay=10.0)

            # Scene image
            scene_url = player_data.get("scene_url")
            if scene_url:
                img_data = await _download_image(scene_url, 30)
                if img_data:
                    photo = BufferedInputFile(img_data, filename="scene.png")
                    current_msgs = get_current_turn(language)
                    intro_title = current_msgs.get("global_intro_title", "Turn {turn}").format(turn=turn)
                    caption = f"*{intro_title}*"
                    narrative_too_long = global_narrative and len(global_narrative) > 900
                    if not narrative_too_long and global_narrative:
                        caption += f"\n\n{_escape_md(global_narrative)}"
                    _fb_kb = feedback_markup_if_needed(player_id, game_id, turn, "scene")
                    await call_with_retry(
                        lambda: bot.send_photo(
                            chat_id=player_id,
                            photo=photo,
                            caption=caption,
                            parse_mode="Markdown",
                            reply_markup=_fb_kb,
                        )
                    , max_retries=3, base_delay=1.0, max_delay=10.0)

            # Global narrative as separate text (if too long)
            if global_narrative and len(global_narrative) > 900:
                current_msgs = get_current_turn(language)
                intro_title = current_msgs.get("global_intro_title", "Turn {turn}").format(turn=turn)
                await call_with_retry(
                    lambda: bot.send_message(
                        chat_id=player_id,
                        text=f"*{intro_title}*\n\n{_escape_md(global_narrative)}",
                        parse_mode="Markdown",
                    )
                , max_retries=3, base_delay=1.0, max_delay=10.0)

            # Character image
            character_image_url = player_data.get("character_image_url")
            personal_title = player_data.get("personal_title", "")
            if character_image_url:
                img_data = await _download_image(character_image_url, 30)
                if img_data:
                    photo = BufferedInputFile(img_data, filename="character.png")
                    outcome_msgs = get_push_outcome(language)
                    caption_text = personal_title or outcome_msgs["character_caption"].format(turn=turn, role=_escape_md(player_data.get("role", "")))
                    _fb_kb = feedback_markup_if_needed(player_id, game_id, turn, "char")
                    await call_with_retry(
                        lambda: bot.send_photo(
                            chat_id=player_id,
                            photo=photo,
                            caption=f"*{_escape_md(caption_text)}*",
                            parse_mode="Markdown",
                            reply_markup=_fb_kb,
                        )
                    , max_retries=3, base_delay=1.0, max_delay=10.0)

            # Previous action image
            chosen_action_url = player_data.get("chosen_action_url")
            if chosen_action_url:
                img_data = await _download_image(chosen_action_url, 30)
                if img_data:
                    photo = BufferedInputFile(img_data, filename="action.png")
                    _fb_kb = feedback_markup_if_needed(player_id, game_id, turn, "action")
                    await call_with_retry(lambda: bot.send_photo(chat_id=player_id, photo=photo, reply_markup=_fb_kb), max_retries=3, base_delay=1.0, max_delay=10.0)

            # Crew dialogues as a separate message (before briefing to avoid 4096 limit)
            crew_text = _build_crew_dialogues_text(crew_dialogues, language)
            if crew_text:
                await call_with_retry(
                    lambda: bot.send_message(
                        chat_id=player_id,
                        text=crew_text,
                        parse_mode="Markdown",
                    )
                , max_retries=3, base_delay=1.0, max_delay=10.0)

            # Briefing text + action choices (or expired notice)
            briefing = player_data.get("briefing", "")
            choices = player_data.get("choices", [])
            if briefing and choices:
                if stale:
                    # Send without keyboard, with apology notice
                    text = _build_briefing_text(
                        turn,
                        briefing,
                        choices,
                        language,
                        personal_title=personal_title,
                    )
                    expired_text = _EXPIRED_NOTICE.get(language, _EXPIRED_NOTICE["en"])
                    text += f"\n\n_{_escape_md(expired_text)}_"
                    await call_with_retry(
                        lambda: bot.send_message(
                            chat_id=player_id,
                            text=text,
                            parse_mode="Markdown",
                        )
                    , max_retries=3, base_delay=1.0, max_delay=10.0)
                else:
                    text = _build_briefing_text(
                        turn,
                        briefing,
                        choices,
                        language,
                        personal_title=personal_title,
                    )
                    # Deadline comes pre-formatted from game-server
                    # (UTC strftime "%Y-%m-%d %H:%M %Z").
                    if deadline_str:
                        current_msgs = get_current_turn(language)
                        text += "\n\n" + current_msgs.get("deadline", "⏳ {deadline}").format(deadline=deadline_str)
                    keyboard = create_keyboard_fn(choices, None, turn)
                    await call_with_retry(
                        lambda: bot.send_message(
                            chat_id=player_id,
                            text=text,
                            parse_mode="Markdown",
                            reply_markup=keyboard,
                        )
                    , max_retries=3, base_delay=1.0, max_delay=10.0)

            # Mark as sent (track dedup across bot restarts)
            mark_sent_fn(player_id, game_id, turn)

        except TelegramForbiddenError as _:
            logger.warning(
                "[PUSH_BRIEFING] Player %d blocked the bot (forbidden), auto-kicking",
                player_id,
            )
            asyncio.create_task(_auto_kick_blocked_player(player_id))
            continue
        except TelegramBadRequest as e:
            if "USER_IS_BLOCKED" in str(e):
                logger.warning(
                    "[PUSH_BRIEFING] Player %d blocked the bot, auto-kicking",
                    player_id,
                )
                asyncio.create_task(_auto_kick_blocked_player(player_id))
                continue
            logger.error(
                "[PUSH_BRIEFING] TelegramBadRequest for player %d turn %s: %s",
                player_id,
                turn,
                e,
                exc_info=True,
            )
            return False
        except Exception as _:
            logger.error(
                "[PUSH_BRIEFING] Unexpected error for player %d turn %s",
                player_id,
                turn,
                exc_info=True,
            )
            return False  # One player failed → stop

    return True


async def _deliver_player_action(
    payload: dict[str, Any],
    bot: Bot,
    language: str,
) -> bool:
    """Deliver a /push/player-action message."""
    player_id = payload.get("player_id")
    turn = payload.get("turn")
    game_id = payload.get("game_id", "")
    chosen_action_url = payload.get("chosen_action_url")
    action_text = payload.get("action_text", "")
    language = payload.get("language", language)

    if not player_id or not turn or not chosen_action_url:
        return True

    event_key = (player_id, turn)
    _pending_action_events.setdefault(event_key, asyncio.Event())

    try:
        img_data = await _download_image(chosen_action_url, 30)
        if img_data:
            photo = BufferedInputFile(img_data, filename="action_image.png")
            msgs = get_actions(language)
            caption = action_text or msgs.get("action_caption", "")
            _fb_kb = feedback_markup_if_needed(player_id, game_id, turn, "action")
            await call_with_retry(
                lambda: bot.send_photo(
                    chat_id=player_id,
                    photo=photo,
                    caption=caption,
                    reply_markup=_fb_kb,
                )
            , max_retries=3, base_delay=1.0, max_delay=10.0)
        return True
    except TelegramBadRequest as e:
        if "USER_IS_BLOCKED" in str(e):
            logger.warning(
                "[PUSH_ACTION] Player %d blocked the bot, auto-kicking",
                player_id,
            )
            asyncio.create_task(_auto_kick_blocked_player(player_id))
            return True
        logger.error(
            "[PUSH_ACTION] TelegramBadRequest for player %d turn %s: %s",
            player_id,
            turn,
            e,
            exc_info=True,
        )
        return False
    except Exception as _:
        logger.error(
            "[PUSH_ACTION] Unexpected error for player %d turn %s",
            player_id,
            turn,
            exc_info=True,
        )
        return False
    finally:
        if event_key in _pending_action_events:
            _pending_action_events[event_key].set()


# Bytes of the videos downloaded for one push, keyed by (game, turn, part):
# every player of a turn gets the same file and the queue delivers to the
# players one row at a time.
_turn_video_cache: dict[tuple[str, Any, str], bytes] = {}

# Telegram accepts files of up to 50 MB from a bot; leave room for the request
# overhead.
TURN_VIDEO_MAX_BYTES = 48 * 1024 * 1024


async def _load_turn_video(game_id: str, turn: Any, part: str, url: str) -> bytes | None:
    """The video's bytes, None when it is too large for Telegram."""
    key = (game_id, turn, part)
    if key not in _turn_video_cache:
        data = await _download_image(url, 300)
        if data is None:
            raise RuntimeError(f"Could not download the turn video {url}")
        if len(data) > TURN_VIDEO_MAX_BYTES:
            logger.warning(
                "[PUSH_VIDEO] Turn video %s is %d bytes — over Telegram's 50 MB limit, not sending",
                url,
                len(data),
            )
            return None
        _turn_video_cache[key] = data
    return _turn_video_cache[key]


async def _deliver_turn_video(
    payload: dict[str, Any],
    bot: Bot,
) -> bool:
    """Deliver a /push/turn-video message: the rendered video to one player."""
    player_id = payload.get("player_id")
    turn = payload.get("turn")
    game_id = payload.get("game_id", "")
    part = payload.get("part")
    video_url = payload.get("video_url")
    recipients = payload.get("recipients") or []
    language = payload.get("language", LANGUAGE_RU)

    if not player_id or not turn or not video_url or not game_id:
        return True

    key = (game_id, turn, part)
    try:
        data = await _load_turn_video(game_id, turn, part, video_url)
        if data is None:
            return True
        caption = get_turn_video(language)[f"{part}_caption"].format(turn=turn)
        await call_with_retry(
            lambda: bot.send_video(
                chat_id=player_id,
                video=BufferedInputFile(data, filename=f"turn_{turn}_{part}.mp4"),
                caption=caption,
                parse_mode="Markdown",
                supports_streaming=True,
            )
        , max_retries=3, base_delay=1.0, max_delay=10.0)
        return True
    except TelegramBadRequest as e:
        if "USER_IS_BLOCKED" in str(e):
            logger.warning(
                "[PUSH_VIDEO] Player %d blocked the bot, auto-kicking",
                player_id,
            )
            asyncio.create_task(_auto_kick_blocked_player(player_id))
            return True
        logger.error(
            "[PUSH_VIDEO] TelegramBadRequest for player %d turn %s: %s",
            player_id,
            turn,
            e,
            exc_info=True,
        )
        return False
    except Exception as _:
        logger.error(
            "[PUSH_VIDEO] Unexpected error for player %d turn %s",
            player_id,
            turn,
            exc_info=True,
        )
        return False
    finally:
        # the last recipient of the push releases the cached bytes
        if recipients and player_id == recipients[-1]:
            _turn_video_cache.pop(key, None)


async def _deliver_player_death(
    payload: dict[str, Any],
    bot: Bot,
    language: str,
) -> bool:
    """Deliver a one-time /push/player-death message to the dead player.

    Order of blocks: cause of death (dramatic narrative) → turn scene (shared
    outcome context) → spectator status (how to restart). The header is a
    dynamic per-character title from the LLM, falling back to the canned
    spectator line when absent.
    """
    player_id = payload.get("player_id")
    turn = payload.get("turn")
    game_id = payload.get("game_id", "")
    death_title = payload.get("death_title", "")
    death_narrative = payload.get("death_narrative", "")
    outcome_narrative = payload.get("outcome_narrative", "")
    death_image_url = payload.get("death_image_url")
    character_name = payload.get("character_name", "")
    role = payload.get("role", "")
    language = payload.get("language", language)

    if not player_id or not turn:
        return True

    spec = get_spectator(language)
    current = get_current_turn(language)
    outcome_title = current.get("outcome_title", "Turn {turn} - Outcome").format(turn=turn)

    # Dynamic title falls back to the canned spectator header when the LLM
    # produced nothing.
    header = death_title if death_title else spec["player_dead"]

    # Block order: cause → scene → status.
    parts: list[str] = []
    if death_narrative:
        parts.append(f"*{header}*")
        parts.append("")
        parts.append(death_narrative)
        parts.append("")
    if outcome_narrative:
        parts.append(outcome_title)
        parts.append(outcome_narrative)
        parts.append("")
    parts.append(spec["player_dead"])

    death_message = "\n".join(parts)

    try:
        # Death scene image first (caption = dynamic header), then the full
        # text below — same order as the outcome push (image, then text).
        if death_image_url:
            img_data = await _download_image(death_image_url, 30)
            if img_data:
                photo = BufferedInputFile(img_data, filename="death_image.png")
                _fb_kb = feedback_markup_if_needed(player_id, game_id, turn, "death")
                await call_with_retry(
                    lambda: bot.send_photo(
                        chat_id=player_id,
                        photo=photo,
                        caption=header,
                        reply_markup=_fb_kb,
                    )
                , max_retries=3, base_delay=1.0, max_delay=10.0)
        await _send_long_message(bot, player_id, death_message)
        return True
    except TelegramBadRequest as e:
        if "USER_IS_BLOCKED" in str(e):
            logger.warning(
                "[PUSH_DEATH] Player %d blocked the bot, auto-kicking",
                player_id,
            )
            asyncio.create_task(_auto_kick_blocked_player(player_id))
            return True
        logger.error(
            "[PUSH_DEATH] TelegramBadRequest for player %d turn %s: %s",
            player_id,
            turn,
            e,
            exc_info=True,
        )
        return False
    except Exception:
        logger.error(
            "[PUSH_DEATH] Unexpected error for player %d turn %s",
            player_id,
            turn,
            exc_info=True,
        )
        return False


async def _send_long_message(
    bot: Bot,
    chat_id: int,
    text: str,
    max_len: int = 4096,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """Send a message, splitting at paragraph boundaries if it exceeds max_len.

    Telegram caps a single message at 4096 chars. A long outcome (narrative
    plus per-character sections) would otherwise fail with "message is too long".
    ``reply_markup`` (e.g. a text-feedback verdict keyboard) is attached to the
    LAST chunk — the vote rates the text after it has been read in full.
    """
    if len(text) <= max_len:
        await call_with_retry(
            lambda: bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup),
            max_retries=3, base_delay=1.0, max_delay=10.0,
        )
        return

    parts: list[str] = []
    paragraphs = text.split("\n\n")
    current = ""
    for para in paragraphs:
        if current and len(current) + len(para) + 2 > max_len:
            parts.append(current)
            current = para
        elif current:
            current += "\n\n" + para
        else:
            # Single paragraph longer than max_len — split at line boundaries
            if len(para) > max_len:
                for line in para.split("\n"):
                    if current and len(current) + len(line) + 1 > max_len:
                        parts.append(current)
                        current = line
                    elif current:
                        current += "\n" + line
                    else:
                        for i in range(0, len(line), max_len - 3):
                            chunk = line[i : i + max_len - 3]
                            if i + max_len - 3 < len(line):
                                chunk += "..."
                            parts.append(chunk)
                        current = ""
            else:
                current = para
    if current:
        parts.append(current)

    for i, part in enumerate(parts):
        markup = reply_markup if i == len(parts) - 1 else None
        await call_with_retry(
            lambda p=part, m=markup: bot.send_message(chat_id=chat_id, text=p, reply_markup=m),
            max_retries=3, base_delay=1.0, max_delay=10.0,
        )


async def _deliver_outcome(
    payload: dict[str, Any],
    bot: Bot,
    language: str,
    last_sent_per_player: dict[tuple[int, str], int],
    current_player_id: int,
    mark_outcome_sent_fn: Callable[[int, str, int], None] | None,
) -> bool:
    """Deliver a /push/outcome message to all alive players.

    Returns True if *current_player_id* (the player whose push_queue entry
    triggered this call) received the outcome. Errors for other players are
    logged and skipped — one failing player never blocks the rest.
    """
    turn = payload.get("turn")
    game_id = payload.get("game_id", "")
    outcome_text = payload.get("outcome_text", "")
    alive_players = payload.get("alive_players", [])
    outcome_image_url = payload.get("outcome_image_url")
    ship_status = payload.get("ship_status")
    death_notices = payload.get("death_notices")
    injury_notices = payload.get("injury_notices")
    personal_outcomes = payload.get("personal_outcomes")
    mission_progress = payload.get("mission_progress")
    mission_stages_recap = payload.get("mission_stages_recap")
    ship_hull_integrity = payload.get("ship_hull_integrity")
    ship_shields = payload.get("ship_shields")
    ship_systems_offline = payload.get("ship_systems_offline")
    total_crew_count = payload.get("total_crew_count")
    alive_crew_count = payload.get("alive_crew_count")
    action_images = payload.get("action_images", [])
    language = payload.get("language", language)
    game_id = payload["game_id"]

    if not turn or not alive_players:
        return True
    # Wait for pending action image deliveries — only for events that
    # already exist (meaning an action push was initiated). Events that
    # don't exist yet were never pushed (e.g. after restart or if the
    # game server skipped action delivery), so creating and waiting for
    # them would always time out.
    wait_events = [ev for pid in alive_players if (ev := _pending_action_events.get((pid, turn))) is not None]

    if wait_events:
        logger.info(
            "[PUSH_OUTCOME] Waiting for %d action image delivery(es) before sending outcome for turn %d",
            len(wait_events),
            turn,
        )
        ACTION_WAIT_TIMEOUT = 30.0
        results = await asyncio.gather(
            *[asyncio.wait_for(ev.wait(), timeout=ACTION_WAIT_TIMEOUT) for ev in wait_events],
            return_exceptions=True,
        )
        timed_out = sum(1 for r in results if isinstance(r, asyncio.TimeoutError))
        if timed_out:
            logger.warning(
                "[PUSH_OUTCOME] %d/%d action image delivery(es) timed out",
                timed_out,
                len(wait_events),
            )

    # Pre-download action images (each is sent as its own message)
    _prefetched_action_photos: dict[int | str, BufferedInputFile | None] = {}
    if action_images:
        for img_entry in action_images:
            img_url = img_entry.get("image_url")
            if not img_url:
                continue
            pid = img_entry.get("player_id")
            npc_key = img_entry.get("npc_key")
            key = pid if pid is not None else (npc_key or f"npc_{len(_prefetched_action_photos)}")
            if key in _prefetched_action_photos:
                continue
            img_data = await _download_image(img_url, 30)
            if img_data:
                _prefetched_action_photos[key] = BufferedInputFile(img_data, filename=f"action_{key}.png")
            else:
                _prefetched_action_photos[key] = None

    # Build outcome message text
    current_msgs = get_current_turn(language)
    outcome_title = current_msgs.get("outcome_title", "Turn {turn} - Outcome").format(turn=turn)
    parts = [outcome_title, "", outcome_text]

    outcome_msgs = get_push_outcome(language)

    if ship_status:
        status_text = outcome_msgs["ship_alive"] if ship_status == "alive" else outcome_msgs["ship_destroyed"]
        parts.append("")
        parts.append(status_text)

    if ship_hull_integrity is not None or ship_shields is not None:
        parts.append("")
        hull_str = outcome_msgs["hull"].format(value=ship_hull_integrity)
        shield_str = outcome_msgs["shields"].format(value=ship_shields)
        parts.append(f"{hull_str}  |  {shield_str}")

    threat_level = payload.get("threat_level")
    if threat_level is not None:
        # Doom clock: ▓ per 10 points, ░ filler — 10 segments total.
        level = max(0, min(100, int(threat_level)))
        filled = level // 10
        threat_bar = "▓" * filled + "░" * (10 - filled)
        parts.append(outcome_msgs["threat"].format(bar=threat_bar, value=level))

    if total_crew_count is not None and alive_crew_count is not None:
        parts.append("")
        crew_key = "crew_alive_one" if alive_crew_count == 1 else "crew_alive"
        parts.append(outcome_msgs[crew_key].format(alive=alive_crew_count, total=total_crew_count))

    if death_notices:
        parts.append("")
        parts.append(outcome_msgs["death_notices_header"])
        for notice in death_notices:
            role = notice.get("role", "")
            name = notice.get("name", "")
            parts.append(f"• {role} — {name}")

    if mission_stages_recap or mission_progress:
        parts.append("")
        parts.append(outcome_msgs["mission_progress_header"])
        # Show every stage with its name + progress/threshold, so a stage that
        # only advanced this turn is never shown in isolation. Without this, a
        # turn that only moves stage 3 renders a lone "этап 3" with no mention
        # of the already-completed stages 1 and 2.
        if mission_stages_recap:
            delta_by_stage = {e.get("stage"): e.get("points", 0) for e in (mission_progress or [])}
            for stage_entry in mission_stages_recap:
                stage = stage_entry.get("stage", "?")
                name = stage_entry.get("name", "")
                progress = stage_entry.get("progress", 0)
                threshold = stage_entry.get("threshold", "?")
                done = bool(stage_entry.get("completed"))
                points = delta_by_stage.get(stage)
                if points is not None:
                    if points > 0:
                        direction = "🟢 +"
                    elif points < 0:
                        direction = "🔴 "
                    else:
                        direction = "⚪ "
                    parts.append(outcome_msgs["mission_progress_item"].format(
                        direction=direction, points=points, stage=stage, name=name,
                        progress=progress, threshold=threshold))
                elif done:
                    parts.append(outcome_msgs["mission_stage_recap_done"].format(
                        stage=stage, name=name, progress=progress, threshold=threshold))
                else:
                    parts.append(outcome_msgs["mission_stage_recap_active"].format(
                        stage=stage, name=name, progress=progress, threshold=threshold))
        else:
            # Fallback: no recap available — show deltas only (legacy payload).
            for entry in mission_progress:
                stage = entry.get("stage", "?")
                points = entry.get("points", 0)
                name = entry.get("name", "")
                if points > 0:
                    direction = "🟢 +"
                elif points < 0:
                    direction = "🔴 "
                else:
                    direction = "⚪ "
                parts.append(outcome_msgs["mission_progress_item"].format(
                    direction=direction, points=points, stage=stage, name=name,
                    progress="?", threshold="?"))

    if ship_systems_offline:
        parts.append("")
        offline_list = ", ".join(ship_systems_offline)
        parts.append(outcome_msgs["systems_offline"].format(list=offline_list))

    if injury_notices:
        parts.append("")
        parts.append(outcome_msgs["injured_header"])
        for notice in injury_notices:
            name = notice.get("name", "")
            role = notice.get("role", "")
            severity = notice.get("severity", "")
            severity_map = {
                "critical": outcome_msgs["severity_critical"],
                "moderate": outcome_msgs["severity_moderate"],
                "minor": outcome_msgs["severity_minor"],
            }
            severity_label = severity_map.get(severity, severity)
            parts.append(f"• {role} — {name} ({severity_label})")

    if personal_outcomes:
        parts.append("")
        parts.append(outcome_msgs["personal_outcomes_header"])
        for po in personal_outcomes:
            char_name = po.get("character_name", "")
            char_role = po.get("role", "")
            outcome_txt = po.get("outcome_text", "")
            if char_name and outcome_txt:
                parts.append(f"• {char_name} ({char_role}): {outcome_txt}")
                parts.append("")

    outcome_message = "\n".join(parts)

    # Helper: send other players'/NPCs' actions as individual photo messages
    # with captions. Telegram's desktop client truncates captions inside a
    # media album, so each action image goes out as its own message.
    async def _send_others_actions(target_player_id: int):
        if not action_images:
            return
        for img_entry in action_images:
            pid = img_entry.get("player_id")
            caption = img_entry.get("caption", "")
            img_url = img_entry.get("image_url")
            if not img_url:
                continue
            if pid == target_player_id:
                continue
            key: int | str = pid if pid is not None else (img_entry.get("npc_key") or f"npc_{hash(img_url)}")
            photo = _prefetched_action_photos.get(key)
            if photo is None:
                continue
            if not caption:
                caption = outcome_msgs["turn_prefix"].format(turn=turn)
            try:
                _fb_kb = feedback_markup_if_needed(target_player_id, game_id, turn, "action")
                await call_with_retry(
                    lambda: bot.send_photo(
                        chat_id=target_player_id,
                        photo=photo,
                        caption=caption,
                        reply_markup=_fb_kb,
                    )
                , max_retries=3, base_delay=1.0, max_delay=10.0)
            except TelegramBadRequest as send_err:
                err_str = str(send_err)
                if "USER_IS_BLOCKED" in err_str:
                    asyncio.create_task(_auto_kick_blocked_player(target_player_id))
                logger.warning(
                    "[PUSH_OUTCOME] Failed to send action photo to player %d: %s",
                    target_player_id,
                    send_err,
                )
                return
            except Exception as send_err:
                logger.warning(
                    "[PUSH_OUTCOME] Action photo error for player %d: %s",
                    target_player_id,
                    send_err,
                )
                return
            # Per-chat flood limit is ~1 msg/sec; stay under it when the
            # crew produces many action images in a row.
            await asyncio.sleep(1.1)

    current_player_delivered = False
    for player_id in alive_players:
        if last_sent_per_player.get((player_id, game_id)) == turn:
            if player_id == current_player_id:
                current_player_delivered = True
            continue
        try:
            await _send_others_actions(player_id)

            if outcome_image_url:
                img_data = await _download_image(outcome_image_url, 30)
                if img_data:
                    photo = BufferedInputFile(img_data, filename="outcome_image.png")
                    _fb_kb = feedback_markup_if_needed(player_id, game_id, turn, "outcome")
                    await call_with_retry(
                        lambda: bot.send_photo(
                            chat_id=player_id,
                            photo=photo,
                            reply_markup=_fb_kb,
                        )
                    , max_retries=3, base_delay=1.0, max_delay=10.0)

            # The narrative text is rated SEPARATELY from the outcome image:
            # image votes go to stage "outcome" (the photo above), text votes
            # to stage "otext" (this message's verdict keyboard).
            await _send_long_message(
                bot, player_id, outcome_message,
                reply_markup=feedback_markup_if_needed(player_id, game_id, turn, "otext"),
            )

            last_sent_per_player[(player_id, game_id)] = turn
            if mark_outcome_sent_fn is not None:
                mark_outcome_sent_fn(player_id, game_id, turn)
            if player_id == current_player_id:
                current_player_delivered = True
        except TelegramForbiddenError:
            logger.warning(
                "[PUSH_OUTCOME] Player %d blocked the bot, auto-kicking",
                player_id,
            )
            asyncio.create_task(_auto_kick_blocked_player(player_id))
            continue
        except TelegramBadRequest as e:
            if "USER_IS_BLOCKED" in str(e):
                logger.warning(
                    "[PUSH_OUTCOME] Player %d blocked the bot, auto-kicking",
                    player_id,
                )
                asyncio.create_task(_auto_kick_blocked_player(player_id))
                continue
            logger.error(
                "[PUSH_OUTCOME] TelegramBadRequest for player %d (turn %d): %s",
                player_id,
                turn,
                e,
                exc_info=True,
            )
            continue
        except Exception as e:
            logger.error(
                "[PUSH_OUTCOME] Failed for player %d (turn %d): %s",
                player_id,
                turn,
                e,
                exc_info=True,
            )
            continue

    return current_player_delivered


async def _deliver_gm_notification(
    payload: dict[str, Any],
    bot: Bot,
) -> bool:
    """Deliver a /push/gm-notification message."""
    game_id = payload["game_id"]
    turn = payload.get("turn", 0)
    status = payload.get("status", "")
    error = payload.get("error", "")
    players = payload.get("players", 0)
    npcs = payload.get("npcs", 0)
    language = payload.get("language", "ru")

    safe_error = _escape_md(error)
    if status == "success":
        if language == "ru":
            msg = f"✅ *Ход {turn} игры `{game_id}` сгенерирован!*\n\n🎯 Ход: {turn}\n👤 Игроков: {players}\n🤖 NPC: {npcs}\n\nБрифинги разосланы участникам."
        else:
            msg = f"✅ *Turn {turn} for game `{game_id}` generated!*\n\n🎯 Turn: {turn}\n👤 Players: {players}\n🤖 NPCs: {npcs}\n\nBriefings sent to participants."
        duration_seconds = payload.get("duration_seconds")
        if duration_seconds is not None:
            minutes, seconds = divmod(int(round(duration_seconds)), 60)
            if language == LANGUAGE_RU:
                duration_txt = f"{minutes}м {seconds:02d}с" if minutes else f"{seconds}с"
                msg += f"\n⏱ Время генерации: {duration_txt}"
            else:
                duration_txt = f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"
                msg += f"\n⏱ Generation time: {duration_txt}"
    elif status == "game_ended":
        outcome_type = payload.get("outcome_type", "")
        end_reason = payload.get("end_reason", "")
        if language == LANGUAGE_RU:
            outcome_labels = {
                "triumph": "🏆 Триумф",
                "victory": "🏆 Победа",
                "pyrrhic": "🔥 Пиррова победа",
                "stalemate": "⚖️ Ничья",
                "defeat": "💀 Поражение",
            }
            reason_labels = {
                "mission_complete": "миссия выполнена",
                "ship_destroyed": "корабль уничтожен",
                "crew_wiped": "экипаж погиб",
                "overwhelmed": "угроза достигла предела",
                "mutiny": "мятеж экипажа",
            }
            verdict = " — ".join(
                part for part in (
                    outcome_labels.get(outcome_type, ""),
                    reason_labels.get(end_reason, ""),
                ) if part
            )
            msg = f"🏁 *Игра `{game_id}` завершена во время генерации хода {turn}.*"
            if verdict:
                msg += f"\n\n{verdict}"
            msg += f"\n\nХод {turn} не отправлен игрокам — игра окончена на предыдущем ходу."
        else:
            outcome_labels = {
                "triumph": "🏆 Triumph",
                "victory": "🏆 Victory",
                "pyrrhic": "🔥 Pyrrhic victory",
                "stalemate": "⚖️ Stalemate",
                "defeat": "💀 Defeat",
            }
            reason_labels = {
                "mission_complete": "mission complete",
                "ship_destroyed": "ship destroyed",
                "crew_wiped": "crew lost",
                "overwhelmed": "threat reached its peak",
                "mutiny": "crew mutiny",
            }
            verdict = " — ".join(
                part for part in (
                    outcome_labels.get(outcome_type, ""),
                    reason_labels.get(end_reason, ""),
                ) if part
            )
            msg = f"🏁 *Game `{game_id}` ended during turn {turn} generation.*"
            if verdict:
                msg += f"\n\n{verdict}"
            msg += f"\n\nTurn {turn} was not sent to players — the game ended on the previous turn."
    elif status == "language_changed":
        title = _escape_md(payload.get("title", ""))
        mission_name = _escape_md(payload.get("mission_name", ""))
        if language == "ru":
            msg = f"✅ *Язык игры `{game_id}` изменён на `{language}`*\n\n🌐 Название игры: *{title}*"
            if mission_name:
                msg += f"\n🎯 Миссия: *{mission_name}*"
        else:
            msg = f"✅ *Game `{game_id}` language changed to `{language}`*\n\n🌐 Game title: *{title}*"
            if mission_name:
                msg += f"\n🎯 Mission: *{mission_name}*"
    elif status == "language_changed_error":
        if language == "ru":
            msg = f"❌ *Ошибка смены языка игры `{game_id}`*\n\n{safe_error}"
        else:
            msg = f"❌ *Error changing language for game `{game_id}`*\n\n{safe_error}"
    else:
        if language == "ru":
            msg = f"❌ *Ошибка генерации хода {turn} игры `{game_id}`*\n\n{safe_error}"
        else:
            msg = f"❌ *Error generating turn {turn} for game `{game_id}`*\n\n{safe_error}"

    if bot and GAME_MASTER_ID > 0:
        try:
            await call_with_retry(
                lambda: bot.send_message(
                    chat_id=GAME_MASTER_ID,
                    text=msg,
                    parse_mode="Markdown",
                )
            , max_retries=3, base_delay=1.0, max_delay=10.0)
        except Exception as e:
            logger.error("[PUSH_GM] Failed to send GM notification: %s", e, exc_info=True)
            return False
    return True


# Telegram send_message hard limit; leave headroom for the verdict marker
# that bot.py appends to the message text after a press.
TEXT_REVIEW_MAX_LEN = 3800


def _text_review_verdict_rows(
    game_id: str, turn: int, stage: str, label: str
) -> list[InlineKeyboardButton]:
    """One keyboard row [label|👍|👎|🤔] for a gm_feedback text stage."""
    return [
        InlineKeyboardButton(text=label, callback_data=f"gmfb:n:{game_id}:{turn}:{stage}:0"),
        InlineKeyboardButton(text="👍", callback_data=f"gmfb:v:{game_id}:{turn}:{stage}:up"),
        InlineKeyboardButton(text="👎", callback_data=f"gmfb:v:{game_id}:{turn}:{stage}:down"),
        InlineKeyboardButton(text="🤔", callback_data=f"gmfb:v:{game_id}:{turn}:{stage}:meh"),
    ]


async def _deliver_gm_text_review(payload: dict[str, Any], bot: Bot) -> bool:
    """Deliver a /push/gm-text-review to GM + feedback subscribers.

    One message per crew member (briefing + numbered action choices, one
    verdict row per action plus a 📝 row for the briefing text) and one
    message for the previous turn's outcome narrative. Hidden consequences
    are already stripped game-server side; verdict presses land in
    logs/gm_feedback-*.jsonl via the gm_feedback_callback in bot.py.
    """
    game_id = payload.get("game_id", "")
    turn = payload.get("turn", 0)
    language = payload.get("language", LANGUAGE_RU)
    entries = payload.get("entries", [])
    outcome_narrative = payload.get("outcome_narrative", "")
    msgs = get_gm_text_review(language)

    recipients = list(dict.fromkeys(
        ([GAME_MASTER_ID] if GAME_MASTER_ID > 0 else []) + sorted(FEEDBACK_IDS)
    ))
    if not recipients or (not entries and not outcome_narrative):
        return True

    kind_labels = msgs["kind_labels"]
    ok = True
    for recipient in recipients:
        try:
            if outcome_narrative:
                outcome_stage = "otext"
                text = (
                    msgs["outcome_header"].format(turn=turn - 1, game_id=game_id)
                    + "\n\n"
                    + _escape_md(outcome_narrative)
                )
                keyboard = InlineKeyboardMarkup(inline_keyboard=[
                    _text_review_verdict_rows(game_id, turn, outcome_stage, "📝"),
                ])
                await call_with_retry(
                    lambda: bot.send_message(
                        chat_id=recipient, text=text,
                        reply_markup=keyboard, parse_mode="Markdown",
                    )
                , max_retries=3, base_delay=1.0, max_delay=10.0)
                await asyncio.sleep(1.1)

            for entry in entries:
                slug = entry.get("slug", "")
                npc_mark = msgs["npc_mark"] if entry.get("is_npc") else ""
                header = msgs["crew_header"].format(
                    name=_escape_md(str(entry.get("name", ""))),
                    role=_escape_md(str(entry.get("role", ""))),
                    npc_mark=npc_mark,
                )
                personal_title = entry.get("personal_title", "")
                briefing_part = header
                if personal_title:
                    briefing_part += f"\n\n🎯 *{_escape_md(personal_title)}*"
                briefing_part += f"\n\n{_escape_md(entry.get('briefing', ''))}"

                actions = entry.get("actions", [])
                selected_action_id = entry.get("selected_action_id")
                action_lines = []
                for i, action in enumerate(actions, start=1):
                    kind = action.get("kind", "")
                    kind_label = kind_labels.get(kind, kind)
                    selected = msgs["selected_mark"] if action.get("id") == selected_action_id else ""
                    action_lines.append(
                        f"{i}\ufe0f\u20e3 [{kind_label}] {_escape_md(action.get('text', ''))}{selected}"
                    )
                actions_part = msgs["actions_header"] + "\n" + "\n".join(action_lines)

                # Telegram caps one message at 4096 chars: split into a
                # briefing message and an actions message when over budget.
                if len(briefing_part) + len(actions_part) + 2 <= TEXT_REVIEW_MAX_LEN:
                    texts = [briefing_part + "\n\n" + actions_part]
                else:
                    texts = [briefing_part, actions_part]

                rows = [
                    _text_review_verdict_rows(
                        game_id, turn, f"btx_{slug}_a{i}", f"{i}\ufe0f\u20e3"
                    )
                    for i in range(1, len(actions) + 1)
                ]
                rows.append(_text_review_verdict_rows(
                    game_id, turn, f"btx_{slug}_brf", msgs["briefing_button"]
                ))
                keyboard = InlineKeyboardMarkup(inline_keyboard=rows)

                for j, part in enumerate(texts):
                    await call_with_retry(
                        lambda part=part, last=j == len(texts) - 1: bot.send_message(
                            chat_id=recipient, text=part,
                            reply_markup=keyboard if last else None,
                            parse_mode="Markdown",
                        )
                    , max_retries=3, base_delay=1.0, max_delay=10.0)
                    await asyncio.sleep(1.1)
        except TelegramForbiddenError:
            logger.warning(
                "[PUSH_GM_TEXT] Recipient %d blocked the bot, skipping text review",
                recipient,
            )
            ok = False
        except Exception as e:
            logger.error(
                "[PUSH_GM_TEXT] Failed to deliver text review to %d: %s",
                recipient, e, exc_info=True,
            )
            ok = False
    return ok


async def _deliver_language_changed(
    payload: dict[str, Any],
    bot: Bot,
) -> bool:
    """Deliver a /push/language-changed notification to one player.

    game-server queues one push_queue row per player (handler inlines the
    target player_id into the payload), so this only sends to that player.
    Telegram errors (blocked bot, etc.) are handled centrally by _dispatch_one.
    """
    player_id = payload.get("player_id")
    language = payload.get("language", "ru")
    if not player_id or not bot:
        return True

    notif_msgs = get_notifications(language)
    template = notif_msgs.get("language_changed", "")
    if not template:
        return True
    text = template.format(
        language=get_language_name(language, language),
        flag=get_language_flag(language),
    )
    await call_with_retry(
        lambda: bot.send_message(
            chat_id=player_id,
            text=text,
            parse_mode="Markdown",
        )
    , max_retries=3, base_delay=1.0, max_delay=10.0)
    return True


async def _deliver_turn_reminder(
    payload: dict[str, Any],
    bot: Bot,
) -> bool:
    """Deliver a /push/turn-reminder message to one player.

    game-server queues one push_queue row per player (handler inlines the
    target player_id into the payload), so this only sends to that player.
    Telegram errors (blocked bot, etc.) are handled centrally by _dispatch_one.
    """
    player_id = payload.get("player_id")
    turn = payload.get("turn")
    level = payload.get("level", 2)
    language = payload.get("language", LANGUAGE_RU)
    if not player_id:
        logger.error(
            "[PUSH_TURN_REMINDER] Missing player_id in payload",
            stack_info=True,
        )
        return True

    text = get_turn_reminder(language, level).format(turn=turn)
    await call_with_retry(
        lambda: bot.send_message(
            chat_id=player_id,
            text=text,
            parse_mode="Markdown",
        )
    , max_retries=3, base_delay=1.0, max_delay=10.0)
    return True


async def _deliver_game_over(
    payload: dict[str, Any],
    bot: Bot,
    current_player_id: int,
    last_sent: dict[tuple[int, str], str] | None,
    mark_fn: Callable[[int, str], None] | None,
) -> bool:
    """Deliver a /push/game-over message to all alive players.

    Returns True if *current_player_id* (the player whose push_queue entry
    triggered this call) received the finale. Errors for other players are
    logged and skipped — one failing player never blocks the rest.

    Uses last_sent dict keyed by (player_id, game_id) to avoid sending the
    same game-over to a player multiple times. Persisted via mark_fn so the
    dedup survives bot restarts (previously in-memory-only → duplicate
    finales after a restart).
    """
    game_id = payload["game_id"]
    if last_sent is None:
        last_sent = {}
    language = payload.get("language", "ru")
    finale_narrative = payload.get("finale_narrative", "")
    finale_image_url = payload.get("finale_image_url")
    outcome_type = payload.get("outcome_type", "defeat")
    alive_players = payload.get("alive_players", [])
    available_games = payload.get("available_games", [])
    turn = payload.get("turn")

    if not alive_players:
        return True

    onboarding_msgs = get_onboarding(language)
    # outcome_type is the rules-verdict token (triumph/victory/pyrrhic/
    # stalemate/defeat) computed by the game-server
    title_keys = {
        "triumph": "game_over_triumph_title",
        "victory": "game_over_victory_title",
        "pyrrhic": "game_over_pyrrhic_title",
        "stalemate": "game_over_stalemate_title",
        "defeat": "game_over_defeat_title",
    }
    title = onboarding_msgs.get(title_keys.get(outcome_type, "game_over_defeat_title"), "GAME OVER")

    keyboard_buttons = []
    for game in available_games:
        gid = game.get("game_id", "")
        if not gid:
            continue
        name = game.get("name", gid)
        player_count = game.get("player_count", 0)
        lang_flag = "🇷🇺" if game.get("language") == "ru" else "🇬🇧"
        btn_text = f"{lang_flag} {name} ({player_count})"
        keyboard_buttons.append(
            [
                InlineKeyboardButton(
                    text=btn_text,
                    callback_data=f"select_game:{gid}",
                )
            ]
        )

    keyboard_buttons.append(
        [
            InlineKeyboardButton(
                text=onboarding_msgs.get("new_game", "🆕 New Game"),
                callback_data="select_game:new",
            )
        ]
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)
    continue_text = onboarding_msgs.get("game_over_continue", "")

    current_player_delivered = False
    for player_id in alive_players:
        # Dedup: skip if this game-over was already sent to this player
        # (keyed per-(player, game), persisted to delivery_dedup).
        if (player_id, game_id) in last_sent:
            if player_id == current_player_id:
                current_player_delivered = True
            continue
        try:
            if finale_image_url:
                img_data = await _download_image(finale_image_url, 30)
                if img_data:
                    photo = BufferedInputFile(img_data, filename="finale.png")
                    _fb_kb = feedback_markup_if_needed(player_id, game_id, turn, "finale")
                    await call_with_retry(
                        lambda: bot.send_photo(
                            chat_id=player_id,
                            photo=photo,
                            caption=f"*{title}*",
                            parse_mode="Markdown",
                            reply_markup=_fb_kb,
                        )
                    , max_retries=3, base_delay=1.0, max_delay=10.0)

            full_text = f"*{title}*\n\n{_escape_md(finale_narrative)}"
            await call_with_retry(
                lambda: bot.send_message(
                    chat_id=player_id,
                    text=full_text,
                    parse_mode="Markdown",
                )
            , max_retries=3, base_delay=1.0, max_delay=10.0)

            if continue_text:
                await call_with_retry(
                    lambda: bot.send_message(
                        chat_id=player_id,
                        text=continue_text,
                        reply_markup=keyboard,
                    )
                , max_retries=3, base_delay=1.0, max_delay=10.0)

            if player_id == current_player_id:
                current_player_delivered = True
            last_sent[(player_id, game_id)] = game_id
            if mark_fn is not None:
                mark_fn(player_id, game_id)
        except TelegramForbiddenError:
            logger.warning(
                "[PUSH_GAME_OVER] Player %d blocked the bot, auto-kicking",
                player_id,
            )
            asyncio.create_task(_auto_kick_blocked_player(player_id))
            continue
        except TelegramBadRequest as e:
            if "USER_IS_BLOCKED" in str(e):
                logger.warning(
                    "[PUSH_GAME_OVER] Player %d blocked the bot, auto-kicking",
                    player_id,
                )
                asyncio.create_task(_auto_kick_blocked_player(player_id))
                continue
            logger.error(
                "[PUSH_GAME_OVER] TelegramBadRequest for player %d: %s",
                player_id,
                e,
                exc_info=True,
            )
            continue
        except Exception as e:
            logger.error(
                "[PUSH_GAME_OVER] Failed for player %d: %s",
                player_id,
                e,
                exc_info=True,
            )
            continue

    return current_player_delivered


async def _deliver_game_summary(
    payload: dict[str, Any],
    bot: Bot,
) -> bool:
    """Deliver a /push/game-summary text message to one player.

    game-server queues one push_queue row per player (handler inlines the
    target player_id into the payload), so this only sends to that player.
    The text arrives fully formatted (Telegram Markdown) from game-server.
    Telegram errors (blocked bot, etc.) are handled centrally by _dispatch_one.
    """
    player_id = payload.get("player_id")
    text = payload.get("text", "")
    if not player_id or not text:
        logger.error(
            "[PUSH_GAME_SUMMARY] Missing player_id or text in payload",
            stack_info=True,
        )
        return True
    await call_with_retry(
        lambda: bot.send_message(
            chat_id=player_id,
            text=text,
            parse_mode="Markdown",
        )
    , max_retries=3, base_delay=1.0, max_delay=10.0)
    return True


async def _deliver_onboarding_ready(
    payload: dict[str, Any],
    bot: Bot,
) -> bool:
    """Deliver a /push/onboarding-ready character proposal card."""
    player_id = payload.get("player_id")
    game_id = payload["game_id"]
    session_id = payload.get("session_id", "")
    language = payload.get("language", "ru")
    proposal = payload.get("proposal")
    game_title = payload.get("game_title", "")
    welcome_message = payload.get("welcome_message", "")
    final = payload.get("final", False)

    if not player_id:
        return True

    try:
        welcome_text = welcome_message or ""
        if game_title:
            welcome_text = f"*{_escape_md(game_title)}*\n\n{_escape_md(welcome_text)}" if welcome_text else f"*{_escape_md(game_title)}*"

        # Send splash image (first proposal of a game only). The server sends
        # game_title/welcome_message only for the first proposal; without them
        # the splash would arrive as an unexplained image with no caption.
        splash_sent = False
        if welcome_text:
            try:
                async with (
                    aiohttp.ClientSession() as session,
                    session.get(
                        f"{GAME_SERVER_URL}/content/splash-image",
                        params={"game_id": game_id},
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as resp,
                ):
                    if resp.status == 200:
                        splash_data = await resp.json()
                        splash_url = splash_data.get("image_url")
                        if splash_url:
                            async with session.get(splash_url, timeout=aiohttp.ClientTimeout(total=30)) as img_resp:
                                if img_resp.status == 200:
                                    photo_data = await img_resp.read()
                                    photo = BufferedInputFile(photo_data, filename="splash.png")
                                    await bot.send_photo(
                                        chat_id=player_id,
                                        photo=photo,
                                        caption=welcome_text,
                                        parse_mode="Markdown",
                                    )
                                    splash_sent = True
            except Exception as e:
                logger.warning(
                    "[PUSH_ONBOARDING] Failed to send splash image for player %d: %s",
                    player_id,
                    e,
                )

        if not splash_sent and welcome_text:
            await bot.send_message(
                chat_id=player_id,
                text=welcome_text,
                parse_mode="Markdown",
            )

        # Send the character proposal card: avatar photo + role/species/gender,
        # with yes/no buttons (or without them when force-assigned).
        if proposal:
            from player_store import update_player_state

            update_player_state(
                player_id,
                onboarding_session_id=session_id,
                game_id=game_id,
                language=language,
            )

            onboarding_msgs = get_onboarding(language)
            profile_msgs = get_profile(language)

            species = proposal.get("species") or "—"
            if proposal.get("species_secondary"):
                species = profile_msgs["hybrid_species"].format(
                    primary=species, secondary=_escape_md(proposal["species_secondary"])
                )
            gender = proposal.get("gender") or "—"

            card_key = "character_card_forced" if final else "character_card"
            card_text = onboarding_msgs[card_key].format(
                role=_escape_md(proposal.get("role", "")),
                species=_escape_md(species),
                gender=_escape_md(gender),
                role_description=_escape_md(proposal.get("role_description", "")),
                traits=_escape_md("\n- ".join(proposal.get("personality_traits", []))),
            )

            keyboard = None
            if not final:
                buttons = [
                    InlineKeyboardButton(
                        text=onboarding_msgs["character_accept_button"],
                        callback_data=f"onb_dec:{session_id}:yes",
                    ),
                    InlineKeyboardButton(
                        text=onboarding_msgs["character_reroll_button"],
                        callback_data=f"onb_dec:{session_id}:no",
                    ),
                ]
                keyboard = InlineKeyboardMarkup(inline_keyboard=[buttons])

            avatar_url = proposal.get("avatar_url")
            sent = False
            if avatar_url:
                try:
                    async with aiohttp.ClientSession() as session:
                        async with session.get(avatar_url, timeout=aiohttp.ClientTimeout(total=30)) as img_resp:
                            if img_resp.status == 200:
                                photo_data = await img_resp.read()
                                photo = BufferedInputFile(photo_data, filename=f"character_{session_id}.png")
                                if len(card_text) <= TELEGRAM_CAPTION_LIMIT:
                                    await bot.send_photo(
                                        chat_id=player_id,
                                        photo=photo,
                                        caption=card_text,
                                        parse_mode="Markdown",
                                        reply_markup=keyboard,
                                    )
                                else:
                                    await bot.send_photo(chat_id=player_id, photo=photo)
                                    await bot.send_message(
                                        chat_id=player_id,
                                        text=card_text,
                                        parse_mode="Markdown",
                                        reply_markup=keyboard,
                                    )
                                sent = True
                            else:
                                logger.warning("[PUSH_ONBOARDING] Failed to download character avatar: HTTP %s", img_resp.status)
                except Exception as e:
                    logger.warning("[PUSH_ONBOARDING] Failed to send character avatar for player %d: %s", player_id, e, exc_info=True)

            if not sent:
                await bot.send_message(
                    chat_id=player_id,
                    text=card_text,
                    parse_mode="Markdown",
                    reply_markup=keyboard,
                )

        # Force-assigned character: the push carries the completion payload, so
        # the player gets the welcome-aboard message right after the card.
        completion = payload.get("completion")
        if final and completion:
            if _onboarding_completion_fn is None:
                logger.error("[PUSH_ONBOARDING] No completion fn registered, cannot deliver forced completion for player %d", player_id, stack_info=True)
            else:
                await _onboarding_completion_fn(bot, player_id, completion)

        return True
    except TelegramBadRequest as e:
        if "USER_IS_BLOCKED" in str(e):
            logger.warning(
                "[PUSH_ONBOARDING] Player %d blocked the bot during onboarding, auto-kicking",
                player_id,
            )
            asyncio.create_task(_auto_kick_blocked_player(player_id))
            return True
        logger.error("[PUSH_ONBOARDING] Telegram error for player %d: %s", player_id, e)
        return False
    except Exception as e:
        logger.error(
            "[PUSH_ONBOARDING] Unexpected error for player %d: %s",
            player_id,
            e,
            exc_info=True,
        )
        return False


# ── Unified message dispatcher ─────────────────────────────────────

_DELIVER_FNS = {
    "briefing": _deliver_briefing,
    "action": _deliver_player_action,
    "player_death": _deliver_player_death,
    "outcome": _deliver_outcome,
    "turn_video": _deliver_turn_video,
    "gm_notification": _deliver_gm_notification,
    "gm_text_review": _deliver_gm_text_review,
    "game_over": _deliver_game_over,
    "game_summary": _deliver_game_summary,
    "onboarding": _deliver_onboarding_ready,
    "language_changed": _deliver_language_changed,
    "turn_reminder": _deliver_turn_reminder,
}


async def _dispatch_one(
    row: dict[str, Any],
    bot: Bot,
    language: str,
    create_keyboard_fn: Callable,
    mark_sent_fn: Callable,
    last_sent_briefing: dict[tuple[int, str], int],
    last_sent_outcome: dict[tuple[int, str], int],
    last_sent_game_over: dict[tuple[int, str], str],
    mark_outcome_sent_fn: Callable[[int, str, int], None] | None,
    mark_game_over_sent_fn: Callable[[int, str], None] | None,
) -> bool:
    """Try to deliver a single push_queue row. Returns True on success."""
    push_type = row["push_type"]
    push_id = row["id"]
    player_id = row["player_id"]

    try:
        payload = json.loads(row["payload"])
    except (ValueError, KeyError):
        logger.error("[PUSH] Corrupt payload in push_queue #%d, marking failed", push_id)
        mark_push_failed(push_id, "Corrupt JSON payload", DB_PATH)
        return True  # Don't block — this message will never succeed

    deliver_fn = _DELIVER_FNS.get(push_type)
    if deliver_fn is None:
        logger.error("[PUSH] Unknown push_type '%s' for #%d", push_type, push_id)
        mark_push_failed(push_id, f"Unknown push_type: {push_type}", DB_PATH)
        return True

    try:
        if push_type == "briefing":
            success = await deliver_fn(
                payload,
                bot,
                language,
                create_keyboard_fn,
                mark_sent_fn,
                last_sent_briefing,
            )
        elif push_type == "outcome":
            success = await deliver_fn(payload, bot, language, last_sent_outcome, player_id, mark_outcome_sent_fn)
        elif push_type == "action":
            success = await deliver_fn(payload, bot, language)
        elif push_type == "player_death":
            success = await deliver_fn(payload, bot, language)
        elif push_type == "game_over":
            success = await deliver_fn(payload, bot, player_id, last_sent_game_over, mark_game_over_sent_fn)
        else:
            success = await deliver_fn(payload, bot)

        if success:
            # Staleness check: mark as expired if turn is behind
            turn = row.get("turn")
            game_id = row.get("game_id")
            if _is_stale(turn, game_id) and push_type == "briefing":
                mark_push_expired(push_id, DB_PATH)
            else:
                mark_push_sent(push_id, DB_PATH)
            logger.info(
                "[PUSH] Delivered #%d (type=%s, player=%s, turn=%s)",
                push_id,
                push_type,
                player_id,
                turn,
            )
            return True
        else:
            mark_push_failed(push_id, f"Delivery failed for {push_type} to player {player_id}", DB_PATH)
            logger.warning("[PUSH] Failed to deliver #%d", push_id)
            return False
    except TelegramForbiddenError:
        logger.warning(
            "[PUSH] Player %d blocked the bot (forbidden, caught in _dispatch_one), auto-kicking",
            player_id,
        )
        asyncio.create_task(_auto_kick_blocked_player(player_id))
        mark_push_sent(push_id, DB_PATH)  # Don't retry
        return True
    except TelegramBadRequest as e:
        err_str = str(e)
        if "USER_IS_BLOCKED" in err_str:
            logger.warning(
                "[PUSH] Player %d blocked the bot (caught in _dispatch_one), auto-kicking",
                player_id,
            )
            asyncio.create_task(_auto_kick_blocked_player(player_id))
            mark_push_sent(push_id, DB_PATH)  # Don't retry
            return True
        logger.error("[PUSH] TelegramBadRequest delivering #%d: %s", push_id, e, exc_info=True)
        mark_push_failed(push_id, str(e), DB_PATH)
        return False
    except Exception as e:
        logger.error("[PUSH] Exception delivering #%d: %s", push_id, e, exc_info=True)
        mark_push_failed(push_id, str(e), DB_PATH)
        return False


# ── Background sender loop ─────────────────────────────────────────


async def _sender_loop(
    bot: Bot,
    language: str,
    create_keyboard_fn: Callable,
    mark_sent_fn: Callable,
    last_sent_briefing: dict[tuple[int, str], int],
    last_sent_outcome: dict[tuple[int, str], int],
    last_sent_game_over: dict[tuple[int, str], str],
    mark_outcome_sent_fn: Callable[[int, str, int], None] | None,
    mark_game_over_sent_fn: Callable[[int, str], None] | None,
    poll_interval: float,
) -> None:
    """Background task that drains push_queue in per-player order."""
    logger.info("[PUSH_SENDER] Background sender started")
    while True:
        try:
            pending = get_pending_push_messages(DB_PATH)
            if not pending:
                await asyncio.sleep(poll_interval)
                continue

            # Group by player_id, preserving insertion order
            by_player: dict[int, list[dict]] = {}
            for msg in pending:
                by_player.setdefault(msg["player_id"], []).append(msg)

            for player_id, messages in by_player.items():
                lock = _get_player_lock(player_id)
                async with lock:
                    for msg in messages:
                        # Re-check status — may have been processed
                        # by another concurrent delivery.
                        if msg["status"] != "pending":
                            continue

                        ok = await _dispatch_one(
                            msg,
                            bot,
                            language,
                            create_keyboard_fn,
                            mark_sent_fn,
                            last_sent_briefing,
                            last_sent_outcome,
                            last_sent_game_over,
                            mark_outcome_sent_fn,
                            mark_game_over_sent_fn,
                        )
                        if not ok:
                            # Stop processing this player — order preserved
                            break

        except Exception:
            logger.error(
                "[PUSH_SENDER] Unexpected error in sender loop",
                exc_info=True,
            )

        await asyncio.sleep(poll_interval)


# ── Startup flush (before HTTP server starts) ──────────────────────


async def _startup_flush(
    bot: Bot,
    language: str,
    create_keyboard_fn: Callable,
    mark_sent_fn: Callable,
    last_sent_briefing: dict[tuple[int, str], int],
    last_sent_outcome: dict[tuple[int, str], int],
    last_sent_game_over: dict[tuple[int, str], str],
    mark_outcome_sent_fn: Callable[[int, str, int], None] | None,
    mark_game_over_sent_fn: Callable[[int, str], None] | None,
) -> None:
    """Synchronously drain all pending messages before starting HTTP."""
    logger.info("[PUSH_STARTUP] Fetching current turns from game-server...")
    turns = await _fetch_current_turns()
    _current_turns.update(turns)
    _current_turns_ready.set()

    # Retry failed messages whose turn is still current
    retried_total = 0
    for game_id, turn in turns.items():
        retried = reset_failed_for_current_turn(game_id, turn, DB_PATH)
        if retried:
            retried_total += retried
            logger.info(
                "[PUSH_STARTUP] Reset %d failed message(s) to pending for game %s turn %d",
                retried,
                game_id,
                turn,
            )
    if retried_total:
        logger.info("[PUSH_STARTUP] Total %d failed message(s) reset for retry", retried_total)

    # One-shot content (outcomes, death notice, finale, summary, GM
    # notifications) must reach players even when its turn is long past
    # or the game has ended.
    retried = reset_failed_terminal_push_messages(DB_PATH)
    if retried:
        logger.info("[PUSH_STARTUP] Reset %d failed content message(s) to pending", retried)

    pending = get_pending_push_messages(DB_PATH)
    if not pending:
        logger.info("[PUSH_STARTUP] No pending messages to flush")
        return

    logger.info("[PUSH_STARTUP] Flushing %d pending message(s)...", len(pending))

    by_player: dict[int, list[dict]] = {}
    for msg in pending:
        by_player.setdefault(msg["player_id"], []).append(msg)

    for player_id, messages in by_player.items():
        for msg in messages:
            ok = await _dispatch_one(
                msg,
                bot,
                language,
                create_keyboard_fn,
                mark_sent_fn,
                last_sent_briefing,
                last_sent_outcome,
                last_sent_game_over,
                mark_outcome_sent_fn,
                mark_game_over_sent_fn,
            )
            if not ok:
                logger.warning(
                    "[PUSH_STARTUP] Stopped processing player %d after failed message #%d — %d message(s) remain pending",
                    player_id,
                    msg["id"],
                    len(messages),
                )
                break

    logger.info("[PUSH_STARTUP] Startup flush complete")


# ── HTTP Handlers (save to DB, return immediately) ─────────────────


async def handle_push_briefings(request: web.Request) -> web.Response:
    """Handle POST /push/briefings — save to push_queue, return immediately."""
    try:
        payload = await request.json()
    except Exception as e:
        return web.json_response({"status": "error", "message": f"Invalid JSON: {e}"}, status=400)

    turn = payload.get("turn")
    players = payload.get("players", [])
    game_id = payload.get("game_id")

    if not turn or not players or not game_id:
        return web.json_response({"status": "error", "message": "Missing turn, players or game_id"}, status=400)

    # Update current_turns cache
    _current_turns[game_id] = turn

    inserted = 0
    for player_data in players:
        player_id = player_data.get("player_id")
        if not player_id:
            continue

        # Build a per-player payload so the sender can process
        # individual players without iterating over the full list.
        per_player_payload = {
            **payload,
            "players": [player_data],
        }
        insert_push_message(
            player_id=player_id,
            push_type="briefing",
            payload=json.dumps(per_player_payload, ensure_ascii=False),
            turn=turn,
            game_id=game_id,
            db_path=DB_PATH,
        )
        inserted += 1

    logger.info(
        "[PUSH] Queued %d briefing(s) for turn %d, game %s",
        inserted,
        turn,
        game_id,
    )
    return web.json_response({"status": "ok", "queued": inserted})


async def handle_push_player_chosen_action(request: web.Request) -> web.Response:
    """Handle POST /push/player-action — save to push_queue, return immediately."""
    try:
        payload = await request.json()
    except Exception as e:
        return web.json_response({"status": "error", "message": f"Invalid JSON: {e}"}, status=400)

    player_id = payload.get("player_id")
    turn = payload.get("turn")
    game_id = payload.get("game_id")
    chosen_action_url = payload.get("chosen_action_url")

    if not player_id or not turn or not chosen_action_url or not game_id:
        return web.json_response(
            {"status": "error", "message": "Missing player_id, turn, chosen_action_url or game_id"},
            status=400,
        )

    insert_push_message(
        player_id=player_id,
        push_type="action",
        payload=json.dumps(payload, ensure_ascii=False),
        turn=turn,
        game_id=game_id,
        db_path=DB_PATH,
    )

    logger.info(
        "[PUSH_ACTION] Queued action image for player %d, turn %d",
        player_id,
        turn,
    )
    return web.json_response({"status": "ok", "queued": 1})


async def handle_push_player_death(request: web.Request) -> web.Response:
    """Handle POST /push/player-death — save to push_queue, return immediately."""
    try:
        payload = await request.json()
    except Exception as e:
        return web.json_response({"status": "error", "message": f"Invalid JSON: {e}"}, status=400)

    player_id = payload.get("player_id")
    turn = payload.get("turn")
    game_id = payload.get("game_id")

    if not player_id or not turn or not game_id:
        return web.json_response(
            {"status": "error", "message": "Missing player_id, turn or game_id"},
            status=400,
        )

    insert_push_message(
        player_id=player_id,
        push_type="player_death",
        payload=json.dumps(payload, ensure_ascii=False),
        turn=turn,
        game_id=game_id,
        db_path=DB_PATH,
    )

    logger.info(
        "[PUSH_DEATH] Queued death notice for player %d, turn %d",
        player_id,
        turn,
    )
    return web.json_response({"status": "ok", "queued": 1})


async def handle_push_outcome(request: web.Request) -> web.Response:
    """Handle POST /push/outcome — save to push_queue, return immediately."""
    try:
        payload = await request.json()
    except Exception as e:
        return web.json_response({"status": "error", "message": f"Invalid JSON: {e}"}, status=400)

    turn = payload.get("turn")
    alive_players = payload.get("alive_players", [])
    game_id = payload.get("game_id")

    if not turn or not alive_players or not game_id:
        return web.json_response(
            {"status": "error", "message": "Missing turn, alive_players or game_id"},
            status=400,
        )

    # Build a per-player payload so _deliver_outcome processes only the
    # owning player instead of re-iterating the full alive_players list
    # (which would fan out N×N album sends — once per queue row × per player).
    # Mirrors the per-player payload pattern used in handle_push_briefings.
    inserted = 0
    for player_id in alive_players:
        per_player_payload = {**payload, "alive_players": [player_id]}
        insert_push_message(
            player_id=player_id,
            push_type="outcome",
            payload=json.dumps(per_player_payload, ensure_ascii=False),
            turn=turn,
            game_id=game_id,
            db_path=DB_PATH,
        )
        inserted += 1

    logger.info(
        "[PUSH_OUTCOME] Queued %d outcome(s) for turn %d, game %s",
        inserted,
        turn,
        game_id,
    )
    return web.json_response({"status": "ok", "queued": inserted})


async def handle_push_turn_video(request: web.Request) -> web.Response:
    """Handle POST /push/turn-video — save to push_queue, return immediately."""
    try:
        payload = await request.json()
    except Exception as e:
        return web.json_response({"status": "error", "message": f"Invalid JSON: {e}"}, status=400)

    turn = payload.get("turn")
    game_id = payload.get("game_id")
    recipients = payload.get("recipients", [])
    part = payload.get("part")

    if not turn or not game_id or not recipients or part not in ("scene", "outcome") or not payload.get("video_url"):
        return web.json_response(
            {"status": "error", "message": "Missing turn, game_id, recipients, video_url or a valid part"},
            status=400,
        )

    # One row per player, each with its own player_id — the same per-player
    # payload pattern as the outcome push.
    for player_id in recipients:
        insert_push_message(
            player_id=player_id,
            push_type="turn_video",
            payload=json.dumps({**payload, "player_id": player_id}, ensure_ascii=False),
            turn=turn,
            game_id=game_id,
            db_path=DB_PATH,
        )

    logger.info(
        "[PUSH_VIDEO] Queued %s video for turn %s, game %s for %d players",
        part,
        turn,
        game_id,
        len(recipients),
    )
    return web.json_response({"status": "ok", "queued": len(recipients)})


async def handle_gm_notification(request: web.Request) -> web.Response:
    """Handle POST /push/gm-notification — save to push_queue, return immediately."""
    try:
        payload = await request.json()
    except Exception as e:
        return web.json_response({"status": "error", "message": f"Invalid JSON: {e}"}, status=400)

    game_id = payload.get("game_id")
    turn = payload.get("turn")

    if not game_id or turn is None:
        return web.json_response(
            {"status": "error", "message": "Missing game_id or turn"},
            status=400,
        )

    insert_push_message(
        player_id=GAME_MASTER_ID,
        push_type="gm_notification",
        payload=json.dumps(payload, ensure_ascii=False),
        turn=turn,
        game_id=game_id,
        db_path=DB_PATH,
    )

    logger.info(
        "[PUSH_GM] Queued GM notification for game %s, turn %s",
        game_id,
        turn,
    )
    return web.json_response({"status": "ok", "queued": 1})


async def handle_gm_text_review(request: web.Request) -> web.Response:
    """Handle POST /push/gm-text-review — save to push_queue, return immediately."""
    try:
        payload = await request.json()
    except Exception as e:
        return web.json_response({"status": "error", "message": f"Invalid JSON: {e}"}, status=400)

    game_id = payload.get("game_id")
    turn = payload.get("turn")

    if not game_id or turn is None:
        return web.json_response(
            {"status": "error", "message": "Missing game_id or turn"},
            status=400,
        )

    insert_push_message(
        player_id=GAME_MASTER_ID,
        push_type="gm_text_review",
        payload=json.dumps(payload, ensure_ascii=False),
        turn=turn,
        game_id=game_id,
        db_path=DB_PATH,
    )

    logger.info(
        "[PUSH_GM_TEXT] Queued text review for game %s, turn %s",
        game_id,
        turn,
    )
    return web.json_response({"status": "ok", "queued": 1})


async def handle_push_game_over(request: web.Request) -> web.Response:
    """Handle POST /push/game-over — save to push_queue, return immediately."""
    try:
        payload = await request.json()
    except Exception as e:
        return web.json_response({"status": "error", "message": f"Invalid JSON: {e}"}, status=400)

    alive_players = payload.get("alive_players", [])
    game_id = payload.get("game_id")

    if not alive_players or not game_id:
        return web.json_response({"status": "error", "message": "Missing alive_players or game_id"}, status=400)

    inserted = 0
    for player_id in alive_players:
        insert_push_message(
            player_id=player_id,
            push_type="game_over",
            payload=json.dumps(payload, ensure_ascii=False),
            turn=None,
            game_id=game_id,
            db_path=DB_PATH,
        )
        inserted += 1

    logger.info(
        "[PUSH_GAME_OVER] Queued %d game-over message(s) for game %s",
        inserted,
        game_id,
    )
    return web.json_response({"status": "ok", "queued": inserted})


async def handle_push_game_summary(request: web.Request) -> web.Response:
    """Handle POST /push/game-summary — save to push_queue, return immediately.

    One push_queue row per player_id is created, with the target player_id
    inlined into the payload so _deliver_game_summary knows the recipient.
    """
    try:
        payload = await request.json()
    except Exception as e:
        return web.json_response({"status": "error", "message": f"Invalid JSON: {e}"}, status=400)

    game_id = payload.get("game_id")
    text = payload.get("text", "")
    player_ids = payload.get("players", [])

    if not game_id or not text or not player_ids:
        return web.json_response({"status": "error", "message": "Missing game_id, text or players"}, status=400)

    inserted = 0
    for player_id in player_ids:
        per_player_payload = {**payload, "player_id": player_id}
        insert_push_message(
            player_id=player_id,
            push_type="game_summary",
            payload=json.dumps(per_player_payload, ensure_ascii=False),
            turn=None,
            game_id=game_id,
            db_path=DB_PATH,
        )
        inserted += 1

    logger.info(
        "[PUSH_GAME_SUMMARY] Queued %d summary message(s) for game %s",
        inserted,
        game_id,
    )
    return web.json_response({"status": "ok", "queued": inserted})


async def handle_push_language_changed(request: web.Request) -> web.Response:
    """Handle POST /push/language-changed — save to push_queue, return immediately.

    One push_queue row per player_id is created, with the target player_id
    inlined into the payload so _deliver_language_changed knows the recipient.
    """
    try:
        payload = await request.json()
    except Exception:
        logger.warning("[PUSH_LANGUAGE] Invalid JSON in request", exc_info=True)
        return web.json_response({"error": "Invalid JSON"}, status=400)

    game_id = payload.get("game_id")
    player_ids = payload.get("player_ids", [])

    if not game_id or not player_ids:
        return web.json_response({"error": "Missing game_id or player_ids"}, status=400)

    inserted = 0
    for player_id in player_ids:
        per_player_payload = {**payload, "player_id": player_id}
        insert_push_message(
            player_id=player_id,
            push_type="language_changed",
            payload=json.dumps(per_player_payload, ensure_ascii=False),
            turn=None,
            game_id=game_id,
            db_path=DB_PATH,
        )
        inserted += 1

    logger.info(
        "[PUSH_LANGUAGE] Queued %d language-changed message(s) for game %s",
        inserted,
        game_id,
    )
    return web.json_response({"status": "ok", "queued": inserted})


async def handle_push_turn_reminder(request: web.Request) -> web.Response:
    """Handle POST /push/turn-reminder — save to push_queue, return immediately.

    One push_queue row per player_id is created, with the target player_id
    inlined into the payload so _deliver_turn_reminder knows the recipient.
    """
    try:
        payload = await request.json()
    except Exception:
        logger.warning("[PUSH_REMINDER] Invalid JSON in request", exc_info=True)
        return web.json_response({"error": "Invalid JSON"}, status=400)

    game_id = payload.get("game_id")
    turn = payload.get("turn")
    level = payload.get("level")
    player_ids = payload.get("player_ids", [])

    if not game_id or turn is None or not player_ids or level not in (1, 2):
        return web.json_response({"error": "Missing game_id, turn, level or player_ids"}, status=400)

    inserted = 0
    for player_id in player_ids:
        per_player_payload = {**payload, "player_id": player_id}
        insert_push_message(
            player_id=player_id,
            push_type="turn_reminder",
            payload=json.dumps(per_player_payload, ensure_ascii=False),
            turn=turn,
            game_id=game_id,
            db_path=DB_PATH,
        )
        inserted += 1

    logger.info(
        "[PUSH_REMINDER] Queued %d turn-reminder(s) (level %d) for game %s turn %s",
        inserted,
        level,
        game_id,
        turn,
    )
    return web.json_response({"status": "ok", "queued": inserted})


async def handle_push_onboarding_ready(request: web.Request) -> web.Response:
    """Handle POST /push/onboarding-ready — save to push_queue, return immediately."""
    try:
        payload = await request.json()
    except Exception:
        logger.warning("[PUSH_ONBOARDING] Invalid JSON in request", exc_info=True)
        return web.json_response({"error": "Invalid JSON"}, status=400)

    player_id = payload.get("player_id")
    game_id = payload.get("game_id")

    if not player_id or not game_id:
        return web.json_response({"error": "Missing player_id or game_id"}, status=400)

    insert_push_message(
        player_id=player_id,
        push_type="onboarding",
        payload=json.dumps(payload, ensure_ascii=False),
        turn=None,
        game_id=game_id,
        db_path=DB_PATH,
    )

    logger.info(
        "[PUSH_ONBOARDING] Queued onboarding-ready for player %d, game %s",
        player_id,
        game_id,
    )
    return web.json_response({"status": "ok", "player_id": player_id})


async def handle_health(request: web.Request) -> web.Response:
    """Handle GET /health for health checks."""
    return web.json_response({"status": "ok"})


# ── Server entry point ─────────────────────────────────────────────


async def start_push_server(
    bot: Bot,
    language: str,
    last_sent_briefing_turn: dict[tuple[int, str], int] | None,
    mark_sent_fn: Callable[[int, str, int], None] | None,
    last_sent_outcome_turn: dict[tuple[int, str], int] | None,
    mark_outcome_sent_fn: Callable[[int, str, int], None] | None,
    last_sent_game_over_turn: dict[tuple[int, str], str] | None,
    mark_game_over_sent_fn: Callable[[int, str], None] | None,
    create_keyboard_fn: (Callable[[list[dict[str, Any]], str | None, int], InlineKeyboardMarkup] | None),
) -> web.AppRunner:
    """Start the push HTTP server with persistent delivery queue.

    1. Startup flush: fetch current turns from game-server, then
       synchronously deliver all pending messages.
    2. Start background sender worker.
    3. Start HTTP server.

    Args:
        bot: aiogram Bot instance
        language: Default bot language
        last_sent_briefing_turn: Shared dict for briefing dedup
        mark_sent_fn: Function to mark briefing as sent
        last_sent_outcome_turn: Shared dict for outcome dedup (loaded from DB)
        mark_outcome_sent_fn: Function to mark outcome as sent
        create_keyboard_fn: Function to create action keyboard

    Returns:
        web.AppRunner for graceful shutdown
    """
    if last_sent_briefing_turn is None:
        last_sent_briefing_turn = {}
    if mark_sent_fn is None:

        def _noop_mark_sent(pid: int, game_id: str, turn: int) -> None:
            pass

        mark_sent_fn = _noop_mark_sent
    if create_keyboard_fn is None:

        def _noop_keyboard(choices: list, selected_action_id: str | None, turn: int) -> InlineKeyboardMarkup:
            return InlineKeyboardMarkup(inline_keyboard=[[]])

        create_keyboard_fn = _noop_keyboard

    # Per-player outcome dedup dict (pre-populated from DB)
    last_sent_outcome: dict[tuple[int, str], int] = last_sent_outcome_turn.copy() if last_sent_outcome_turn else {}
    # Per-(player, game) game-over dedup dict (pre-populated from DB)
    last_sent_game_over: dict[tuple[int, str], str] = last_sent_game_over_turn.copy() if last_sent_game_over_turn else {}

    # Startup flush — deliver any messages that were pending from a
    # previous run before we start accepting new ones.
    await _startup_flush(
        bot,
        language,
        create_keyboard_fn,
        mark_sent_fn,
        last_sent_briefing_turn,
        last_sent_outcome,
        last_sent_game_over,
        mark_outcome_sent_fn,
        mark_game_over_sent_fn,
    )

    # Start background sender
    global _sender_task
    _sender_task = asyncio.create_task(
        _sender_loop(
            bot,
            language,
            create_keyboard_fn,
            mark_sent_fn,
            last_sent_briefing_turn,
            last_sent_outcome,
            last_sent_game_over,
            mark_outcome_sent_fn,
            mark_game_over_sent_fn,
            1.0,
        )
    )

    # Build aiohttp app
    app = web.Application()
    app["bot"] = bot
    app["language"] = language
    app["last_sent_briefing_turn"] = last_sent_briefing_turn
    app["mark_sent_fn"] = mark_sent_fn
    app["create_keyboard_fn"] = create_keyboard_fn

    app.router.add_post("/push/briefings", handle_push_briefings)
    app.router.add_post("/push/player-action", handle_push_player_chosen_action)
    app.router.add_post("/push/player-death", handle_push_player_death)
    app.router.add_post("/push/outcome", handle_push_outcome)
    app.router.add_post("/push/turn-video", handle_push_turn_video)
    app.router.add_post("/push/game-over", handle_push_game_over)
    app.router.add_post("/push/game-summary", handle_push_game_summary)
    app.router.add_post("/push/gm-notification", handle_gm_notification)
    app.router.add_post("/push/gm-text-review", handle_gm_text_review)
    app.router.add_post("/push/language-changed", handle_push_language_changed)
    app.router.add_post("/push/turn-reminder", handle_push_turn_reminder)
    app.router.add_post("/push/onboarding-ready", handle_push_onboarding_ready)
    app.router.add_get("/health", handle_health)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PUSH_SERVER_PORT)
    await site.start()

    logger.info("[PUSH_SERVER] Started on port %d", PUSH_SERVER_PORT)
    return runner
