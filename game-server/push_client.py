"""Push client that delivers briefings to telegram-bot with exponential retry."""

import asyncio
import logging
import os
import random
from datetime import datetime, timezone
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

# Config from environment
TELEGRAM_BOT_PUSH_URL = os.getenv(
    "TELEGRAM_BOT_PUSH_URL",
    "http://telegram-bot:9090/push/briefings",
)
TELEGRAM_BOT_ACTION_URL = os.getenv(
    "TELEGRAM_BOT_ACTION_URL",
    "http://telegram-bot:9090/push/player-action",
)
TELEGRAM_BOT_OUTCOME_URL = os.getenv(
    "TELEGRAM_BOT_OUTCOME_URL",
    "http://telegram-bot:9090/push/outcome",
)
TELEGRAM_BOT_GM_NOTIFICATION_URL = os.getenv(
    "TELEGRAM_BOT_GM_NOTIFICATION_URL",
    "http://telegram-bot:9090/push/gm-notification",
)
TELEGRAM_BOT_PLAYER_DEATH_URL = os.getenv(
    "TELEGRAM_BOT_PLAYER_DEATH_URL",
    "http://telegram-bot:9090/push/player-death",
)
TELEGRAM_BOT_GAME_OVER_URL = os.getenv(
    "TELEGRAM_BOT_GAME_OVER_URL",
    "http://telegram-bot:9090/push/game-over",
)
TELEGRAM_BOT_GAME_SUMMARY_URL = os.getenv(
    "TELEGRAM_BOT_GAME_SUMMARY_URL",
    "http://telegram-bot:9090/push/game-summary",
)
TELEGRAM_BOT_ONBOARDING_READY_URL = os.getenv(
    "TELEGRAM_BOT_ONBOARDING_READY_URL",
    "http://telegram-bot:9090/push/onboarding-ready",
)
TELEGRAM_BOT_LANGUAGE_CHANGED_URL = os.getenv(
    "TELEGRAM_BOT_LANGUAGE_CHANGED_URL",
    "http://telegram-bot:9090/push/language-changed",
)
TELEGRAM_BOT_TURN_REMINDER_URL = os.getenv(
    "TELEGRAM_BOT_TURN_REMINDER_URL",
    "http://telegram-bot:9090/push/turn-reminder",
)
TELEGRAM_BOT_GM_TEXT_REVIEW_URL = os.getenv(
    "TELEGRAM_BOT_GM_TEXT_REVIEW_URL",
    "http://telegram-bot:9090/push/gm-text-review",
)
TELEGRAM_BOT_VIDEO_URL = os.getenv(
    "TELEGRAM_BOT_VIDEO_URL",
    "http://telegram-bot:9090/push/turn-video",
)
# Where the telegram-bot downloads a rendered turn video from (served by this
# service; GAME_SERVER_URL is how the other services reach it).
GAME_SERVER_URL = os.getenv("GAME_SERVER_URL", "http://game-server:8000")
try:
    PUSH_MAX_RETRIES = int(os.getenv("PUSH_MAX_RETRIES", "7"))
except (ValueError, TypeError):
    logger.warning("Invalid PUSH_MAX_RETRIES, using default 7")
    PUSH_MAX_RETRIES = 7

try:
    PUSH_BASE_DELAY = float(os.getenv("PUSH_BASE_DELAY", "1.0"))
except (ValueError, TypeError):
    logger.warning("Invalid PUSH_BASE_DELAY, using default 1.0")
    PUSH_BASE_DELAY = 1.0

try:
    PUSH_REQUEST_TIMEOUT = int(os.getenv("PUSH_REQUEST_TIMEOUT", "120"))
except (ValueError, TypeError):
    logger.warning("Invalid PUSH_REQUEST_TIMEOUT, using default 120")
    PUSH_REQUEST_TIMEOUT = 120


def format_deadline(iso_string: str) -> str:
    """Format an ISO deadline for display: UTC, strftime with %Z only.

    Naive strings are treated as UTC (the scheduler always sends aware UTC).
    """
    dt = datetime.fromisoformat(iso_string)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M %Z")


async def push_briefings(
    game_id: str,
    turn: int,
    players_briefings: list[dict],
    bridge_url: str | None,
    mission: dict | None,
    crew_dialogues: list | None,
    is_first_turn: bool,
    force_resend: bool,
    global_narrative: str,
    was_restarted: bool,
    *,
    language: str,
    deadline: str | None = None,
) -> bool:
    """Push briefings to telegram-bot with exponential backoff retry.

    Args:
        game_id: Game identifier
        turn: Turn number number
        players_briefings: List of per-player briefing dicts, each containing
            player_id, briefing, choices, etc.
        bridge_url: URL of bridge image (for first turn)
        mission: Mission info dict with name, description
        crew_dialogues: List of NPC dialogue dicts with npc, dialogue
        is_first_turn: If True, bot also sends bridge image + mission info
        force_resend: If True, skip dedup check on telegram-bot side
            (used for regenerate-turn to re-deliver briefings)
        global_narrative: Shared narrative for all players (setting, conflict).
            Sent as a separate common-intro message before personal briefings.
        was_restarted: If True, telegram-bot will send a "game restarted"
            notification to all alive players before their briefings.
        language: Game language code used for UI messages (bridge, titles, etc.).
        deadline: ISO datetime (UTC) when the turn closes — rendered in the
            briefing as the "turn closes at" line. None = not shown.

    Returns:
        True if delivered successfully, False after all retries exhausted.
    """
    payload: dict = {
        "game_id": game_id,
        "turn": turn,
        "players": players_briefings,
        "is_first_turn": is_first_turn,
        "was_restarted": was_restarted,
        "language": language,
    }
    if force_resend:
        payload["force_resend"] = True
    if global_narrative:
        payload["global_narrative"] = global_narrative
    if bridge_url:
        payload["bridge_image_url"] = bridge_url
    if mission:
        payload["mission"] = mission
    if crew_dialogues:
        payload["crew_dialogues"] = crew_dialogues
    if deadline:
        payload["deadline"] = format_deadline(deadline)

    last_exception: Exception | None = None

    for attempt in range(PUSH_MAX_RETRIES):
        delay = PUSH_BASE_DELAY * (2**attempt)
        jitter = random.uniform(0, delay)

        try:
            async with (
                aiohttp.ClientSession() as session,
                session.post(
                    TELEGRAM_BOT_PUSH_URL,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=PUSH_REQUEST_TIMEOUT),
                ) as resp,
            ):
                if resp.status == 200:
                    body = await resp.json()
                    sent_count = body.get("queued", 0)
                    logger.info(f"[PUSH] Delivered turn {turn} for game {game_id}: {sent_count} players")
                    return True
                else:
                    error_text = await resp.text()
                    logger.warning(f"[PUSH] Attempt {attempt + 1}/{PUSH_MAX_RETRIES}: HTTP {resp.status} - {error_text}")
                    last_exception = Exception(f"HTTP {resp.status}: {error_text}")

        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.warning(f"[PUSH] Attempt {attempt + 1}/{PUSH_MAX_RETRIES}: {type(e).__name__}: {e}. Retrying in {jitter:.1f}s...")
            last_exception = e

        # Wait before retry (skip on last attempt)
        if attempt < PUSH_MAX_RETRIES - 1:
            await asyncio.sleep(jitter)

    logger.error(f"[PUSH] Failed to deliver turn {turn} for game {game_id} after {PUSH_MAX_RETRIES} attempts: {last_exception}", exc_info=last_exception)
    return False


async def _post_with_retry(url: str, payload: dict, label: str) -> bool:
    """Post JSON payload to a push endpoint with exponential backoff."""
    last_exception: Exception | None = None

    for attempt in range(PUSH_MAX_RETRIES):
        delay = PUSH_BASE_DELAY * (2**attempt)
        jitter = random.uniform(0, delay)

        try:
            async with (
                aiohttp.ClientSession() as session,
                session.post(
                    url,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=PUSH_REQUEST_TIMEOUT),
                ) as resp,
            ):
                if resp.status == 200:
                    logger.info(f"[PUSH] {label}: delivered successfully")
                    return True
                else:
                    error_text = await resp.text()
                    logger.warning(f"[PUSH] {label} attempt {attempt + 1}/{PUSH_MAX_RETRIES}: HTTP {resp.status} - {error_text}")
                    last_exception = Exception(f"HTTP {resp.status}: {error_text}")

        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.warning(f"[PUSH] {label} attempt {attempt + 1}/{PUSH_MAX_RETRIES}: {type(e).__name__}: {e}. Retrying in {jitter:.1f}s...")
            last_exception = e

        if attempt < PUSH_MAX_RETRIES - 1:
            await asyncio.sleep(jitter)

    logger.error(f"[PUSH] {label} failed after {PUSH_MAX_RETRIES} attempts: {last_exception}", exc_info=last_exception)
    return False


async def push_player_chosen_action(
    player_id: int,
    turn: int,
    chosen_action_url: str,
    game_id: str,
    action_text: str,
    *,
    language: str,
) -> bool:
    """Push a player's chosen action image to the telegram-bot.

    Delivers the action image directly to the player who performed the action.
    """
    payload: dict = {
        "player_id": player_id,
        "turn": turn,
        "chosen_action_url": chosen_action_url,
        "game_id": game_id,
        "action_text": action_text,
        "language": language,
    }
    label = f"action player={player_id} turn={turn}"
    return await _post_with_retry(TELEGRAM_BOT_ACTION_URL, payload, label)


async def push_player_death(
    player_id: int,
    turn: int,
    game_id: str,
    death_title: str,
    death_narrative: str,
    outcome_narrative: str,
    character_name: str,
    role: str,
    death_image_url: str | None,
    *,
    language: str,
) -> bool:
    """Push a one-time death notice to the player who just died this turn.

    Args:
        player_id: Telegram chat id of the dead player.
        turn: Turn number on which the death occurred.
        game_id: Game identifier.
        death_title: Dramatic per-character death title (replaces the canned
            "You died in the line of duty!" header). May be empty.
        death_narrative: Dramatic rendering of how the character died.
        outcome_narrative: General outcome narrative (shared context).
        character_name: Dead character's name (player_name).
        role: Dead character's ship role.
        death_image_url: Optional URL of a generated death scene image.
        language: Game language code for the message text.

    Returns:
        True if delivered to the bot's push queue, False after all retries.
    """
    payload: dict = {
        "player_id": player_id,
        "turn": turn,
        "game_id": game_id,
        "death_narrative": death_narrative,
        "outcome_narrative": outcome_narrative,
        "character_name": character_name,
        "role": role,
        "language": language,
    }
    if death_title:
        payload["death_title"] = death_title
    if death_image_url:
        payload["death_image_url"] = death_image_url
    label = f"player-death player={player_id} turn={turn}"
    return await _post_with_retry(TELEGRAM_BOT_PLAYER_DEATH_URL, payload, label)


async def push_gm_notification(
    game_id: str,
    turn: int,
    status: str,
    error: str,
    players: int,
    npcs: int,
    *,
    language: str,
    title: str = "",
    mission_name: str = "",
    duration_seconds: float | None = None,
    outcome_type: str = "",
    end_reason: str = "",
) -> bool:
    """Push a notification to the Game Server about turn generation status.

    Called after background turn generation completes (success or failure)
    so the GM gets a Telegram message without waiting for the HTTP response.

    Args:
        game_id: Game identifier
        turn: Turn number number that was being generated
        status: "success" or "error", or "language_changed" /
            "language_changed_error" for the async language-change flow.
        error: Error message (only when status indicates an error)
        players: Number of players (only when status="success")
        npcs: Number of NPCs (only when status="success")
        language: Game language code for the notification message.
        title: Regenerated game title (only for status="language_changed").
        mission_name: Regenerated mission name (only for status="language_changed").
        duration_seconds: Turn generation duration (only for status="success").
        outcome_type: Finale verdict token, e.g. "triumph"/"victory"/"pyrrhic"/
            "stalemate"/"defeat" (only for status="game_ended").
        end_reason: Terminal game_state status token, e.g. "mission_complete"/
            "ship_destroyed"/"crew_wiped"/"overwhelmed"/"mutiny"
            (only for status="game_ended").

    Returns:
        True if delivered successfully, False after all retries exhausted.
    """
    payload: dict = {
        "game_id": game_id,
        "turn": turn,
        "status": status,
        "error": error,
        "players": players,
        "npcs": npcs,
        "language": language,
        "title": title,
        "mission_name": mission_name,
        "duration_seconds": duration_seconds,
        "outcome_type": outcome_type,
        "end_reason": end_reason,
    }
    label = f"gm-notification game={game_id} turn={turn} status={status}"
    return await _post_with_retry(TELEGRAM_BOT_GM_NOTIFICATION_URL, payload, label)


async def push_gm_text_review(
    game_id: str,
    turn: int,
    entries: list[dict],
    outcome_narrative: str,
    *,
    language: str,
) -> bool:
    """Push the turn's generated texts to the GM text-review flow.

    Carries per-crew-member briefings with their action choices (hidden
    consequences already stripped by the caller) plus the previous turn's
    outcome narrative. The bot renders them with 👍/👎/🤔 verdict buttons
    whose presses land in logs/gm_feedback-*.jsonl — the text counterpart
    of the image feedback loop.
    """
    payload: dict = {
        "game_id": game_id,
        "turn": turn,
        "entries": entries,
        "language": language,
    }
    if outcome_narrative:
        payload["outcome_narrative"] = outcome_narrative
    label = f"gm-text-review game={game_id} turn={turn} entries={len(entries)}"
    return await _post_with_retry(TELEGRAM_BOT_GM_TEXT_REVIEW_URL, payload, label)


async def push_language_changed(
    game_id: str,
    player_ids: list[int],
    language: str,
) -> bool:
    """Notify players that the Game Master changed the game language.

    Called from /admin/set-language after regenerating mission/title/splash,
    so players who started or finished onboarding know the content was
    regenerated in the new language.

    Args:
        game_id: Game identifier
        player_ids: Telegram chat ids (= player_ids) to notify
        language: New game language code ("ru"/"en") for the message text.

    Returns:
        True if delivered to the bot's push queue, False after all retries.
    """
    payload: dict = {
        "game_id": game_id,
        "player_ids": player_ids,
        "language": language,
    }
    label = f"language-changed game={game_id} lang={language} players={len(player_ids)}"
    return await _post_with_retry(TELEGRAM_BOT_LANGUAGE_CHANGED_URL, payload, label)


async def push_turn_reminder(
    game_id: str,
    turn: int,
    level: int,
    player_ids: list[int],
    *,
    language: str,
) -> bool:
    """Push a turn-deadline reminder to players who haven't chosen an action.

    Args:
        game_id: Game identifier
        turn: Turn number the reminder is about
        level: 1 = ~2 hours before the deadline, 2 = ~30 minutes before
        player_ids: Telegram chat ids (= player ids) to remind
        language: Game language code for the message text

    Returns:
        True if delivered to the bot's push queue, False after all retries.
    """
    payload: dict = {
        "game_id": game_id,
        "turn": turn,
        "level": level,
        "player_ids": player_ids,
        "language": language,
    }
    label = f"turn-reminder game={game_id} turn={turn} level={level} players={len(player_ids)}"
    return await _post_with_retry(TELEGRAM_BOT_TURN_REMINDER_URL, payload, label)


async def push_turn_outcome(
    game_id: str,
    turn: int,
    outcome_text: str,
    alive_players: list[int],
    outcome_image_url: str | None,
    ship_status: str | None,
    mission_progress: list[dict] | None,
    mission_stages_recap: list[dict] | None,
    death_notices: list[dict] | None,
    injury_notices: list[dict] | None,
    personal_outcomes: list[dict] | None,
    action_images: list[dict] | None,
    ship_hull_integrity: int | None,
    ship_shields: int | None,
    ship_systems_offline: list[str] | None,
    threat_level: int | None,
    total_crew_count: int | None,
    alive_crew_count: int | None,
    *,
    language: str,
) -> bool:
    """Push the combined turn outcome to all alive players.

    Args:
        game_id: Game identifier
        turn: Turn number
        outcome_text: Narrative description of the outcome
        alive_players: List of player IDs still alive
        outcome_image_url: Optional URL to an outcome scene image
        ship_status: Current ship status ("alive" / "destroyed")
        mission_progress: Dict with stage progress info
        mission_stages_recap: List of all mission stages with name, progress,
            threshold, completed flag — for the per-turn progress recap display
        death_notices: List of death notice dicts with player_id and role
        injury_notices: List of injury notice dicts with name, role, severity
        personal_outcomes: List of personal outcome dicts with character_name, role, outcome_text
        action_images: List of action image dicts with image_url, caption, player_id/npc_key
            Format: [{"image_url": str, "caption": "Ход X — Имя — Роль — Действие",
                     "player_id": int | None, "npc_key": str | None}]
        ship_hull_integrity: Hull integrity percentage (0-100)
        ship_shields: Shield strength percentage (0-100)
        ship_systems_offline: List of offline/damaged systems
        threat_level: Doom-clock level after this turn (0-100)
        total_crew_count: Total crew members (NPCs + players) at start of turn
        alive_crew_count: Crew members still alive after this turn
        language: Game language code for UI messages (titles, status labels, etc.)
    """
    payload: dict = {
        "game_id": game_id,
        "turn": turn,
        "outcome_text": outcome_text,
        "alive_players": alive_players,
        "language": language,
    }
    if outcome_image_url:
        payload["outcome_image_url"] = outcome_image_url
    if ship_status:
        payload["ship_status"] = ship_status
    if mission_progress:
        payload["mission_progress"] = mission_progress
    if mission_stages_recap:
        payload["mission_stages_recap"] = mission_stages_recap
    if death_notices:
        payload["death_notices"] = death_notices
    if injury_notices:
        payload["injury_notices"] = injury_notices
    if personal_outcomes:
        payload["personal_outcomes"] = personal_outcomes
    if action_images:
        payload["action_images"] = action_images
    if ship_hull_integrity is not None:
        payload["ship_hull_integrity"] = ship_hull_integrity
    if ship_shields is not None:
        payload["ship_shields"] = ship_shields
    if ship_systems_offline is not None:
        payload["ship_systems_offline"] = ship_systems_offline
    if threat_level is not None:
        payload["threat_level"] = threat_level
    if total_crew_count is not None:
        payload["total_crew_count"] = total_crew_count
    if alive_crew_count is not None:
        payload["alive_crew_count"] = alive_crew_count

    label = f"outcome turn={turn} game={game_id}"
    return await _post_with_retry(TELEGRAM_BOT_OUTCOME_URL, payload, label)


def turn_video_url(game_id: str, turn: int, part: str) -> str:
    """URL of a rendered turn video as this service serves it."""
    return f"{GAME_SERVER_URL.rstrip('/')}/game/turn-video/{game_id}/{turn}/{part}"


async def push_turn_video(
    *,
    game_id: str,
    turn: int,
    part: str,
    recipients: list[int],
    language: str,
) -> bool:
    """Push a rendered turn video to the telegram-bot for the given players.

    Args:
        game_id: Game identifier
        turn: Turn number
        part: "scene" (turn start) or "outcome" (turn end)
        recipients: Player IDs (Telegram chat ids) to deliver the video to
        language: Game language code for the caption
    """
    payload: dict = {
        "game_id": game_id,
        "turn": turn,
        "part": part,
        "video_url": turn_video_url(game_id, turn, part),
        "recipients": recipients,
        "language": language,
    }
    label = f"turn video part={part} turn={turn} game={game_id}"
    return await _post_with_retry(TELEGRAM_BOT_VIDEO_URL, payload, label)


async def push_game_over(
    game_id: str,
    finale_narrative: str,
    finale_image_url: str | None,
    outcome_type: str,
    alive_players: list[int],
    available_games: list[dict],
    language: str,
    turn: int = 0,
) -> bool:
    """Push the game-over finale to all alive players.

    Args:
        game_id: Game identifier that just ended
        finale_narrative: The LLM-generated finale narrative text
        finale_image_url: URL to the finale scene image
        outcome_type: "victory" or "defeat"
        alive_players: List of player IDs still alive to receive the message
        available_games: List of other active games for the continuation keyboard
        language: Game language code
    """
    payload: dict = {
        "game_id": game_id,
        "finale_narrative": finale_narrative,
        "outcome_type": outcome_type,
        "alive_players": alive_players,
        "available_games": available_games,
        "language": language,
        "turn": turn,
    }
    if finale_image_url:
        payload["finale_image_url"] = finale_image_url

    label = f"game-over game={game_id} type={outcome_type}"
    return await _post_with_retry(TELEGRAM_BOT_GAME_OVER_URL, payload, label)


async def push_game_summary(
    game_id: str,
    text: str,
    player_ids: list[int],
) -> bool:
    """Push the post-finale mission summary to the given players.

    Delivered as a separate message right after the finale narrative.

    Args:
        game_id: Game identifier that just ended
        text: Pre-formatted localized summary text (Telegram Markdown)
        player_ids: Telegram chat ids (= player ids) to deliver to
    """
    payload: dict = {
        "game_id": game_id,
        "players": player_ids,
        "text": text,
    }
    label = f"game-summary game={game_id} players={len(player_ids)}"
    return await _post_with_retry(TELEGRAM_BOT_GAME_SUMMARY_URL, payload, label)


async def push_onboarding_ready(
    player_id: int,
    game_id: str,
    session_id: str,
    proposal: dict | None,
    game_title: str,
    welcome_message: str,
    *,
    language: str,
    final: bool = False,
    completion: dict | None = None,
) -> bool:
    """Push a character proposal card to the telegram-bot with retry.

    Called from the background task after the proposal (flavour + avatar) is
    generated. The bot uses this to send the character card with yes/no
    buttons to the player. When ``final`` is set, the card carries no buttons
    and ``completion`` holds the /onboarding/complete payload so the bot can
    show the welcome-aboard message directly.

    Args:
        player_id: Player's Telegram ID
        game_id: Game identifier
        session_id: Onboarding session ID
        proposal: Character proposal dict (role, species, gender, avatar_url, ...)
        game_title: Game title text (first proposal only)
        welcome_message: Welcome text (first proposal only)
        language: Game language code
        final: True when the character was force-assigned after 3 rejections
        completion: Completion payload for final pushes

    Returns:
        True if delivered successfully, False after all retries exhausted.
    """
    payload: dict[str, Any] = {
        "player_id": player_id,
        "game_id": game_id,
        "session_id": session_id,
        "language": language,
        "final": final,
    }
    if proposal:
        payload["proposal"] = proposal
    if game_title:
        payload["game_title"] = game_title
    if welcome_message:
        payload["welcome_message"] = welcome_message
    if completion:
        payload["completion"] = completion

    label = f"onboarding-ready player={player_id} session={session_id}"
    return await _post_with_retry(TELEGRAM_BOT_ONBOARDING_READY_URL, payload, label)
