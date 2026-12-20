"""Tests for push_server.py: onboarding-ready delivery, helpers, HTTP handler,
and the push-queue startup retry of terminal content (database.py).

The delivery function under test (_deliver_onboarding_ready) talks to three
async boundaries — game-server HTTP (splash lookup + image downloads), the
Telegram Bot API, and player_store. All three are replaced with fakes; the
character-card text is validated against the real language templates.
"""

import asyncio
import json
import os
import sqlite3
import sys
import unittest
from unittest import mock
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import aiohttp  # noqa: E402
from aiogram.exceptions import TelegramBadRequest  # noqa: E402
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup  # noqa: E402
from aiohttp import web  # noqa: E402

import push_server  # noqa: E402
from database import (  # noqa: E402
    DB_PATH,
    get_pending_push_messages,
    init_db,
    insert_push_message,
    mark_push_failed,
    reset_failed_terminal_push_messages,
)
from language import LANGUAGE_EN, get_onboarding  # noqa: E402

PLAYER_ID = 123
GAME_ID = "g1"
SESSION_ID = "s1"
SPLASH_URL = "http://fake/splash.png"
AVATAR_URL = "http://fake/avatar.png"

PROPOSAL = {
    "role": "Xenobiologist",
    "species": "Betazoid",
    "gender": "female",
    "role_description": "Studies newly discovered lifeforms.",
    "personality_traits": ["curious", "calm"],
    "avatar_url": AVATAR_URL,
}


def _payload(**overrides) -> dict:
    payload = {
        "player_id": PLAYER_ID,
        "game_id": GAME_ID,
        "session_id": SESSION_ID,
        "language": LANGUAGE_EN,
        "proposal": dict(PROPOSAL),
        "game_title": "",
        "welcome_message": "",
        "final": False,
    }
    payload.update(overrides)
    return payload


class _FakeResponse:
    """Stands in for an aiohttp response context manager."""

    def __init__(self, status: int = 200, json_data=None, body: bytes = b""):
        self.status = status
        self._json_data = json_data
        self._body = body

    async def json(self):
        return self._json_data

    async def read(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _FakeHttpSession:
    """Stands in for aiohttp.ClientSession: routes GETs by URL substring."""

    def __init__(self, routes: list[tuple[str, _FakeResponse]] | None = None):
        self._routes = routes or []
        self.requests: list[tuple[str, dict]] = []

    def get(self, url: str, **kwargs) -> _FakeResponse:
        self.requests.append((url, kwargs))
        for fragment, response in self._routes:
            if fragment in url:
                return response
        return _FakeResponse(status=404)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _FakeBot:
    """Records send_photo / send_message calls; can raise from either."""

    def __init__(self):
        self.photos: list[dict] = []
        self.messages: list[dict] = []
        self.photo_error: Exception | None = None
        self.message_error: Exception | None = None

    async def send_photo(self, chat_id=None, photo=None, caption=None, parse_mode=None, reply_markup=None):
        if self.photo_error is not None:
            raise self.photo_error
        self.photos.append(
            {
                "chat_id": chat_id,
                "photo": photo,
                "caption": caption,
                "parse_mode": parse_mode,
                "reply_markup": reply_markup,
            }
        )

    async def send_message(self, chat_id=None, text=None, parse_mode=None, reply_markup=None):
        if self.message_error is not None:
            raise self.message_error
        self.messages.append(
            {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": parse_mode,
                "reply_markup": reply_markup,
            }
        )


class DeliverOnboardingReadyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.bot = _FakeBot()
        push_server._blocked_players.clear()
        patcher_state = mock.patch("player_store.update_player_state")
        self.update_state = patcher_state.start()
        self.addCleanup(patcher_state.stop)
        patcher_completion = mock.patch.object(push_server, "_onboarding_completion_fn", None)
        patcher_completion.start()
        self.addCleanup(patcher_completion.stop)

    async def _deliver(self, payload: dict, session: _FakeHttpSession) -> bool:
        with mock.patch.object(push_server.aiohttp, "ClientSession", lambda: session):
            return await push_server._deliver_onboarding_ready(payload, self.bot)

    def _expected_card(self, final: bool = False, **proposal_overrides) -> str:
        proposal = {**PROPOSAL, **proposal_overrides}
        key = "character_card_forced" if final else "character_card"
        return get_onboarding(LANGUAGE_EN)[key].format(
            role=proposal["role"],
            species=proposal["species"],
            gender=proposal["gender"],
            role_description=proposal["role_description"],
            traits="\n- ".join(proposal["personality_traits"]),
        )

    def _assert_card_keyboard(self, reply_markup) -> None:
        self.assertIsInstance(reply_markup, InlineKeyboardMarkup)
        buttons = reply_markup.inline_keyboard[0]
        self.assertEqual(
            [b.callback_data for b in buttons],
            [f"onb_dec:{SESSION_ID}:yes", f"onb_dec:{SESSION_ID}:no"],
        )

    async def test_first_proposal_sends_splash_with_welcome_then_card(self):
        session = _FakeHttpSession(
            [
                ("splash-image", _FakeResponse(json_data={"image_url": SPLASH_URL})),
                (SPLASH_URL, _FakeResponse(body=b"SPLASH")),
                ("avatar.png", _FakeResponse(body=b"AVATAR")),
            ]
        )
        ok = await self._deliver(
            _payload(game_title="Terra-7", welcome_message="Welcome aboard!"), session
        )
        self.assertTrue(ok)

        # Splash fetched once, scoped to the game
        splash_requests = [u for u, _ in session.requests if "splash-image" in u]
        self.assertEqual(splash_requests, [f"{push_server.GAME_SERVER_URL}/content/splash-image"])
        self.assertEqual(session.requests[0][1]["params"], {"game_id": GAME_ID})

        # Photo 1: splash with the welcome caption; Photo 2: character card
        self.assertEqual(len(self.bot.photos), 2)
        self.assertEqual(self.bot.photos[0]["photo"].filename, "splash.png")
        self.assertEqual(self.bot.photos[0]["caption"], "*Terra-7*\n\nWelcome aboard!")
        self.assertEqual(self.bot.photos[1]["photo"].filename, f"character_{SESSION_ID}.png")
        self.assertEqual(self.bot.photos[1]["caption"], self._expected_card())
        self._assert_card_keyboard(self.bot.photos[1]["reply_markup"])

        self.update_state.assert_called_once_with(
            PLAYER_ID, onboarding_session_id=SESSION_ID, game_id=GAME_ID, language=LANGUAGE_EN
        )

    async def test_reonboarding_without_welcome_sends_card_only(self):
        # Regression: re-onboarding (server sends no game_title/welcome_message)
        # must not pull a random splash from the pool — the card goes alone.
        session = _FakeHttpSession([("avatar.png", _FakeResponse(body=b"AVATAR"))])
        ok = await self._deliver(_payload(), session)
        self.assertTrue(ok)
        self.assertFalse([u for u, _ in session.requests if "splash-image" in u])
        self.assertEqual(len(self.bot.messages), 0)
        self.assertEqual(len(self.bot.photos), 1)
        self.assertEqual(self.bot.photos[0]["photo"].filename, f"character_{SESSION_ID}.png")

    async def test_missing_player_id_is_ignored(self):
        payload = _payload()
        payload.pop("player_id")
        session = _FakeHttpSession()
        ok = await self._deliver(payload, session)
        self.assertTrue(ok)
        self.assertEqual(session.requests, [])
        self.assertEqual(self.bot.photos, [])
        self.assertEqual(self.bot.messages, [])

    async def test_splash_endpoint_error_falls_back_to_welcome_text(self):
        session = _FakeHttpSession(
            [
                ("splash-image", _FakeResponse(status=500)),
                ("avatar.png", _FakeResponse(body=b"AVATAR")),
            ]
        )
        ok = await self._deliver(_payload(welcome_message="Welcome aboard!"), session)
        self.assertTrue(ok)
        self.assertEqual(len(self.bot.messages), 1)
        self.assertEqual(self.bot.messages[0]["text"], "Welcome aboard!")
        self.assertEqual(len(self.bot.photos), 1)  # card only

    async def test_splash_download_error_falls_back_to_welcome_text(self):
        session = _FakeHttpSession(
            [
                ("splash-image", _FakeResponse(json_data={"image_url": SPLASH_URL})),
                (SPLASH_URL, _FakeResponse(status=500)),
                ("avatar.png", _FakeResponse(body=b"AVATAR")),
            ]
        )
        ok = await self._deliver(_payload(welcome_message="Welcome aboard!"), session)
        self.assertTrue(ok)
        self.assertEqual(len(self.bot.messages), 1)
        self.assertEqual(self.bot.messages[0]["text"], "Welcome aboard!")
        self.assertEqual(len(self.bot.photos), 1)  # card only

    async def test_avatar_download_error_sends_card_as_text(self):
        session = _FakeHttpSession(
            [
                ("splash-image", _FakeResponse(status=500)),
                ("avatar.png", _FakeResponse(status=500)),
            ]
        )
        ok = await self._deliver(_payload(welcome_message="Welcome aboard!"), session)
        self.assertTrue(ok)
        self.assertEqual(self.bot.photos, [])
        self.assertEqual(len(self.bot.messages), 2)
        self.assertEqual(self.bot.messages[0]["text"], "Welcome aboard!")
        self.assertEqual(self.bot.messages[1]["text"], self._expected_card())
        self._assert_card_keyboard(self.bot.messages[1]["reply_markup"])

    async def test_overlong_card_caption_split_into_photo_plus_message(self):
        long_description = "Studies newly discovered lifeforms. " * 40
        session = _FakeHttpSession(
            [("avatar.png", _FakeResponse(body=b"AVATAR"))]
        )
        ok = await self._deliver(
            _payload(proposal={**PROPOSAL, "role_description": long_description}), session
        )
        self.assertTrue(ok)
        self.assertEqual(len(self.bot.photos), 1)
        self.assertIsNone(self.bot.photos[0]["caption"])
        self.assertEqual(len(self.bot.messages), 1)
        self.assertEqual(self.bot.messages[0]["text"], self._expected_card(role_description=long_description))
        self._assert_card_keyboard(self.bot.messages[0]["reply_markup"])

    async def test_forced_card_has_no_buttons_and_calls_completion(self):
        completion = {"game_id": GAME_ID, "role": PROPOSAL["role"]}
        session = _FakeHttpSession([("avatar.png", _FakeResponse(body=b"AVATAR"))])
        completion_mock = mock.AsyncMock()
        with mock.patch.object(push_server, "_onboarding_completion_fn", completion_mock):
            ok = await self._deliver(_payload(final=True, completion=completion), session)
        self.assertTrue(ok)
        self.assertEqual(len(self.bot.photos), 1)
        self.assertIsNone(self.bot.photos[0]["reply_markup"])
        self.assertIn("3 rejections used up", self.bot.photos[0]["caption"])
        completion_mock.assert_awaited_once_with(self.bot, PLAYER_ID, completion)

    async def test_blocked_player_returns_true_and_schedules_autokick(self):
        # A blocked user fails both photo and text sends. The photo failures
        # are swallowed by the per-block except handlers; the Telegram error
        # surfaces from send_message and must schedule the auto-kick.
        blocked = TelegramBadRequest(
            method="sendMessage", message="Bot was blocked by the user: USER_IS_BLOCKED"
        )
        self.bot.photo_error = blocked
        self.bot.message_error = blocked
        session = _FakeHttpSession(
            [
                ("splash-image", _FakeResponse(json_data={"image_url": SPLASH_URL})),
                (SPLASH_URL, _FakeResponse(body=b"SPLASH")),
                ("avatar.png", _FakeResponse(body=b"AVATAR")),
            ]
        )
        with mock.patch.object(push_server, "_auto_kick_blocked_player", new_callable=mock.AsyncMock) as kick:
            ok = await self._deliver(_payload(welcome_message="Welcome aboard!"), session)
            self.assertTrue(ok)
            for _ in range(3):
                await asyncio.sleep(0)
            kick.assert_awaited_once_with(PLAYER_ID)
        self.assertEqual(self.bot.photos, [])
        self.assertEqual(self.bot.messages, [])


class ResetFailedTerminalPushMessagesTests(unittest.TestCase):
    """Startup retry of one-shot content must not depend on a current turn.

    Regression for game jkzoi8: outcome/game-over pushes failed while the
    Telegram proxy was down, the game then ended, and
    reset_failed_for_current_turn never retried them because finished
    games have no current turn.
    """

    PLAYER_ID = 987201

    @classmethod
    def setUpClass(cls):
        init_db(DB_PATH)

    def _insert_failed(self, push_type: str, turn: int | None, game_id: str = GAME_ID) -> int:
        row_id = insert_push_message(self.PLAYER_ID, push_type, "{}", turn, game_id, DB_PATH)
        mark_push_failed(row_id, "proxy down", DB_PATH)
        return row_id

    def _row(self, row_id: int) -> tuple[str, str | None]:
        conn = sqlite3.connect(DB_PATH)
        try:
            row = conn.execute(
                "SELECT status, error FROM push_queue WHERE id = ?", (row_id,)
            ).fetchone()
        finally:
            conn.close()
        return row[0], row[1]

    def test_failed_content_reset_even_without_current_turn(self):
        outcome = self._insert_failed("outcome", turn=9, game_id="finished_game")
        game_over = self._insert_failed("game_over", turn=None, game_id="finished_game")
        death = self._insert_failed("player_death", turn=1, game_id="finished_game")

        reset = reset_failed_terminal_push_messages(DB_PATH)

        self.assertGreaterEqual(reset, 3)
        for row_id in (outcome, game_over, death):
            status, error = self._row(row_id)
            self.assertEqual(status, "pending")
            self.assertIsNone(error)

    def test_turn_bound_and_transient_types_stay_failed(self):
        briefing = self._insert_failed("briefing", turn=5)
        action = self._insert_failed("action", turn=5)
        reminder = self._insert_failed("turn_reminder", turn=5)
        language = self._insert_failed("language_changed", turn=None)

        reset_failed_terminal_push_messages(DB_PATH)

        for row_id in (briefing, action, reminder, language):
            status, error = self._row(row_id)
            self.assertEqual(status, "failed")
            self.assertEqual(error, "proxy down")

    def test_reset_rows_show_up_in_pending_queue(self):
        row_id = self._insert_failed("gm_notification", turn=12, game_id="finished_game")

        reset_failed_terminal_push_messages(DB_PATH)

        rows = [r for r in get_pending_push_messages(DB_PATH) if r["id"] == row_id]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["push_type"], "gm_notification")


class EscapeMarkdownTests(unittest.TestCase):
    def test_escapes_special_characters(self):
        self.assertEqual(
            push_server._escape_md("last_stand *bold* `code` [link]"),
            "last\\_stand \\*bold\\* \\`code\\` \\[link]",
        )

    def test_plain_text_unchanged(self):
        self.assertEqual(push_server._escape_md("Terra-7: Последний дозор"), "Terra-7: Последний дозор")


class IsStaleTests(unittest.TestCase):
    def setUp(self):
        self._saved = dict(push_server._current_turns)
        push_server._current_turns.clear()
        push_server._current_turns.update({"g1": 4})

    def tearDown(self):
        push_server._current_turns.clear()
        push_server._current_turns.update(self._saved)

    def test_none_turn_or_game_is_never_stale(self):
        self.assertFalse(push_server._is_stale(None, "g1"))
        self.assertFalse(push_server._is_stale(3, None))

    def test_unknown_game_is_never_stale(self):
        self.assertFalse(push_server._is_stale(1, "unknown"))

    def test_older_turn_is_stale(self):
        self.assertTrue(push_server._is_stale(3, "g1"))

    def test_current_turn_is_not_stale(self):
        self.assertFalse(push_server._is_stale(4, "g1"))
        self.assertFalse(push_server._is_stale(5, "g1"))


class OnboardingReadyHandlerTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        init_db(DB_PATH)

    async def _post(self, body: bytes, content_type: str = "application/json"):
        app = web.Application()
        app.router.add_post("/push/onboarding-ready", push_server.handle_push_onboarding_ready)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"http://127.0.0.1:{port}/push/onboarding-ready",
                    data=body,
                    headers={"Content-Type": content_type},
                ) as resp:
                    return resp.status, await resp.json()
        finally:
            await runner.cleanup()

    async def test_valid_payload_queued(self):
        payload = _payload()
        payload["player_id"] = 987101
        status, data = await self._post(json.dumps(payload).encode())
        self.assertEqual(status, 200)
        self.assertEqual(data, {"status": "ok", "player_id": 987101})
        rows = [r for r in get_pending_push_messages(DB_PATH) if r["player_id"] == 987101]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["push_type"], "onboarding")
        self.assertEqual(rows[0]["game_id"], GAME_ID)
        self.assertEqual(json.loads(rows[0]["payload"])["session_id"], SESSION_ID)

    async def test_invalid_json_rejected(self):
        status, data = await self._post(b"not json {")
        self.assertEqual(status, 400)
        self.assertEqual(data, {"error": "Invalid JSON"})

    async def test_missing_player_id_or_game_id_rejected(self):
        status, data = await self._post(json.dumps({"game_id": GAME_ID}).encode())
        self.assertEqual(status, 400)
        self.assertEqual(data, {"error": "Missing player_id or game_id"})

        status, data = await self._post(json.dumps({"player_id": 987102}).encode())
        self.assertEqual(status, 400)
        self.assertEqual(data, {"error": "Missing player_id or game_id"})


class SendLongMessageReplyMarkupTests(unittest.IsolatedAsyncioTestCase):
    """The outcome narrative is rated SEPARATELY from the outcome image
    (stage "otext"): its verdict keyboard rides on the LAST chunk of a
    possibly-split long message."""

    async def test_short_message_keeps_markup(self):
        bot = _FakeBot()
        marker = object()
        await push_server._send_long_message(bot, 1, "short text", reply_markup=marker)
        self.assertEqual(len(bot.messages), 1)
        self.assertIs(bot.messages[0]["reply_markup"], marker)

    async def test_markup_rides_on_last_chunk(self):
        bot = _FakeBot()
        marker = object()
        long_text = "\n\n".join(["параграф " * 40] * 16)  # > 4096 chars
        self.assertGreater(len(long_text), 4096)
        await push_server._send_long_message(bot, 1, long_text, reply_markup=marker)
        self.assertGreater(len(bot.messages), 1)
        self.assertIsNone(bot.messages[0]["reply_markup"])
        self.assertIs(bot.messages[-1]["reply_markup"], marker)

    async def test_no_markup_by_default(self):
        bot = _FakeBot()
        await push_server._send_long_message(bot, 1, "параграф " * 600)
        self.assertTrue(all(m["reply_markup"] is None for m in bot.messages))


class DeliverGameOverTests(unittest.IsolatedAsyncioTestCase):
    """The finale push carries the game's last turn in the payload so the
    "finale" verdict keyboard can address its feedback rows (regression:
    the keyboard call referenced an undefined `turn` and the whole
    image+text delivery crashed for every alive player)."""

    def _payload(self, **overrides) -> dict:
        payload = {
            "game_id": GAME_ID,
            "language": LANGUAGE_EN,
            "finale_narrative": "The ship made it home.",
            "finale_image_url": "http://fake/finale.png",
            "outcome_type": "victory",
            "alive_players": [PLAYER_ID],
            "available_games": [],
            "turn": 9,
        }
        payload.update(overrides)
        return payload

    async def _deliver(self, payload: dict) -> _FakeBot:
        bot = _FakeBot()
        with mock.patch.object(push_server, "_download_image", return_value=b"FINALE"), \
             mock.patch.object(push_server, "FEEDBACK_IDS", {PLAYER_ID}):
            ok = await push_server._deliver_game_over(
                payload, bot, current_player_id=PLAYER_ID, last_sent={}, mark_fn=None,
            )
        self.assertTrue(ok)
        return bot

    async def test_finale_photo_carries_turn_in_feedback_keyboard(self):
        bot = await self._deliver(self._payload())
        self.assertEqual(len(bot.photos), 1)
        kb = bot.photos[0]["reply_markup"]
        self.assertIsInstance(kb, InlineKeyboardMarkup)
        buttons = [b.callback_data for b in kb.inline_keyboard[0]]
        self.assertEqual(
            buttons,
            [f"gmfb:v:{GAME_ID}:9:finale:up", f"gmfb:v:{GAME_ID}:9:finale:down", f"gmfb:v:{GAME_ID}:9:finale:meh"],
        )
        # Narrative follows the photo, continuation keyboard closes the flow
        texts = [m["text"] for m in bot.messages]
        self.assertTrue(any("The ship made it home." in t for t in texts))

    async def test_payload_without_turn_still_delivers(self):
        # Old payloads (pre-turn) must not crash: turn_label falls back to 0
        payload = self._payload()
        payload.pop("turn")
        bot = await self._deliver(payload)
        self.assertEqual(len(bot.photos), 1)
        kb = bot.photos[0]["reply_markup"]
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, f"gmfb:v:{GAME_ID}:0:finale:up")


class _FakeVideoBot(_FakeBot):
    """Also records send_video calls; can raise from it."""

    def __init__(self):
        super().__init__()
        self.videos: list[dict] = []
        self.video_error: Exception | None = None

    async def send_video(self, chat_id=None, video=None, caption=None, parse_mode=None, supports_streaming=None):
        if self.video_error is not None:
            raise self.video_error
        self.videos.append(
            {
                "chat_id": chat_id,
                "video": video,
                "caption": caption,
                "parse_mode": parse_mode,
                "supports_streaming": supports_streaming,
            }
        )


def _video_payload(player_id: int, recipients: list[int], part: str = "outcome") -> dict:
    return {
        "game_id": GAME_ID,
        "turn": 4,
        "part": part,
        "video_url": "http://game-server:8000/game/turn-video/g1/4/outcome",
        "recipients": recipients,
        "language": LANGUAGE_EN,
        "player_id": player_id,
    }


class DeliverTurnVideoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        push_server._turn_video_cache.clear()
        self.addCleanup(push_server._turn_video_cache.clear)
        push_server._blocked_players.clear()

    async def test_sends_the_downloaded_video_with_the_part_caption(self):
        bot = _FakeVideoBot()
        with mock.patch.object(push_server, "_download_image", AsyncMock(return_value=b"MP4")) as download:
            ok = await push_server._deliver_turn_video(_video_payload(PLAYER_ID, [PLAYER_ID]), bot)
        self.assertTrue(ok)
        download.assert_awaited_once_with("http://game-server:8000/game/turn-video/g1/4/outcome", 300)
        (video,) = bot.videos
        self.assertEqual(video["chat_id"], PLAYER_ID)
        self.assertEqual(video["caption"], "🎬 *Turn 4 — outcome video*")
        self.assertEqual((video["parse_mode"], video["supports_streaming"]), ("Markdown", True))
        self.assertEqual(video["video"].filename, "turn_4_outcome.mp4")
        # the last recipient releases the cached bytes
        self.assertEqual(push_server._turn_video_cache, {})

    async def test_scene_part_uses_its_own_caption(self):
        bot = _FakeVideoBot()
        with mock.patch.object(push_server, "_download_image", AsyncMock(return_value=b"MP4")):
            await push_server._deliver_turn_video(_video_payload(PLAYER_ID, [PLAYER_ID], part="scene"), bot)
        self.assertEqual(bot.videos[0]["caption"], "🎭 *Turn 4 — crew scene*")
        self.assertEqual(bot.videos[0]["video"].filename, "turn_4_scene.mp4")

    async def test_video_is_downloaded_once_for_all_recipients(self):
        bot = _FakeVideoBot()
        recipients = [101, 102, 103]
        with mock.patch.object(push_server, "_download_image", AsyncMock(return_value=b"MP4")) as download:
            for player_id in recipients[:2]:
                self.assertTrue(await push_server._deliver_turn_video(_video_payload(player_id, recipients), bot))
            self.assertEqual(len(push_server._turn_video_cache), 1)
            self.assertTrue(await push_server._deliver_turn_video(_video_payload(recipients[2], recipients), bot))
        self.assertEqual(download.await_count, 1)
        self.assertEqual([v["chat_id"] for v in bot.videos], recipients)
        self.assertEqual(push_server._turn_video_cache, {})

    async def test_oversized_video_is_not_sent(self):
        bot = _FakeVideoBot()
        big = b"x" * (push_server.TURN_VIDEO_MAX_BYTES + 1)
        with mock.patch.object(push_server, "_download_image", AsyncMock(return_value=big)):
            ok = await push_server._deliver_turn_video(_video_payload(PLAYER_ID, [PLAYER_ID]), bot)
        self.assertTrue(ok)
        self.assertEqual(bot.videos, [])
        self.assertEqual(push_server._turn_video_cache, {})

    async def test_download_failure_is_retried_later(self):
        bot = _FakeVideoBot()
        with mock.patch.object(push_server, "_download_image", AsyncMock(return_value=None)):
            ok = await push_server._deliver_turn_video(_video_payload(PLAYER_ID, [PLAYER_ID]), bot)
        self.assertFalse(ok)
        self.assertEqual(bot.videos, [])
        self.assertEqual(push_server._turn_video_cache, {})

    async def test_blocked_player_auto_kicks(self):
        bot = _FakeVideoBot()
        bot.video_error = TelegramBadRequest(method="send_video", message="Bad Request: USER_IS_BLOCKED")
        with mock.patch.object(push_server, "_download_image", AsyncMock(return_value=b"MP4")), \
             mock.patch.object(push_server, "_auto_kick_blocked_player", AsyncMock()) as kick:
            ok = await push_server._deliver_turn_video(_video_payload(PLAYER_ID, [PLAYER_ID]), bot)
        self.assertTrue(ok)
        for _ in range(3):
            await asyncio.sleep(0)
        kick.assert_awaited_once_with(PLAYER_ID)

    async def test_payload_without_a_url_is_ignored(self):
        bot = _FakeVideoBot()
        payload = _video_payload(PLAYER_ID, [PLAYER_ID])
        payload.pop("video_url")
        self.assertTrue(await push_server._deliver_turn_video(payload, bot))
        self.assertEqual(bot.videos, [])


class TurnVideoHandlerTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        init_db(DB_PATH)

    async def _post(self, body: bytes):
        app = web.Application()
        app.router.add_post("/push/turn-video", push_server.handle_push_turn_video)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"http://127.0.0.1:{port}/push/turn-video", data=body,
                    headers={"Content-Type": "application/json"},
                ) as resp:
                    return resp.status, await resp.json()
        finally:
            await runner.cleanup()

    async def test_one_queue_row_per_recipient(self):
        recipients = [987301, 987302]
        status, data = await self._post(json.dumps({
            "game_id": GAME_ID, "turn": 4, "part": "scene", "video_url": "http://x/v.mp4",
            "recipients": recipients, "language": LANGUAGE_EN,
        }).encode())
        self.assertEqual((status, data), (200, {"status": "ok", "queued": 2}))
        rows = sorted(
            (r for r in get_pending_push_messages(DB_PATH) if r["player_id"] in recipients),
            key=lambda r: r["player_id"],
        )
        self.assertEqual([r["push_type"] for r in rows], ["turn_video", "turn_video"])
        payloads = [json.loads(r["payload"]) for r in rows]
        self.assertEqual([p["player_id"] for p in payloads], recipients)
        # every row keeps the whole recipient list: the last one frees the video
        self.assertEqual(payloads[0]["recipients"], recipients)

    async def test_incomplete_payload_rejected(self):
        base = {"game_id": GAME_ID, "turn": 4, "part": "scene", "video_url": "http://x/v.mp4",
                "recipients": [987303], "language": LANGUAGE_EN}
        for field, value in (("recipients", []), ("part", "bloopers"), ("video_url", ""), ("turn", None)):
            with self.subTest(field=field, value=value):
                status, data = await self._post(json.dumps({**base, field: value}).encode())
                self.assertEqual(status, 400)
                self.assertEqual(data["status"], "error")


if __name__ == "__main__":

    unittest.main()
