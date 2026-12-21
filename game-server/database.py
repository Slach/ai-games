"""
SQLite database storage for Game Server API
"""

import json
from json import JSONDecodeError
import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from language import LANGUAGE_EN, LANGUAGE_RU, SHIP_ROLES_KEYS, get_ship_role_name, get_ship_role_name_en
from game_rules import normalize_mission

logger = logging.getLogger(__name__)


def _safe_json_loads(raw: str | None, default: Any) -> Any:
    """Parse JSON, returning *default* on corrupt/missing data."""
    if not raw:
        return default
    try:
        return json.loads(raw)
    except JSONDecodeError:
        logger.warning("Corrupt JSON in DB, using default %r", default)
        return default


# Minimum live players to start a game
try:
    GAME_START_MIN_PLAYERS = int(os.getenv("GAME_START_MIN_PLAYERS", "3"))
except (ValueError, TypeError):
    logger.warning("Invalid GAME_START_MIN_PLAYERS, using default 3")
    GAME_START_MIN_PLAYERS = 3

try:
    GAME_START_MAX_PLAYERS = int(os.getenv("GAME_START_MAX_PLAYERS", "10"))
except (ValueError, TypeError):
    logger.warning("Invalid GAME_START_MAX_PLAYERS, using default 10")
    GAME_START_MAX_PLAYERS = 10

# Database path
DB_PATH = Path(__file__).parent / "game_server.db"


def get_db_connection():
    """Get a database connection with row factory"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# Migrations applied to upgrade existing databases to the latest schema.
# Each migration runs once, even on fresh databases — so never reference
# columns that may not exist yet (e.g. renaming a column that was already
# created with the new name in the up-to-date CREATE TABLE).
MIGRATIONS: list[tuple[int, str]] = [
    (1, "ALTER TABLE player_profiles ADD COLUMN player_name TEXT DEFAULT NULL;"),
    (
        2,
        "ALTER TABLE onboarding_sessions ADD COLUMN role_score_history TEXT DEFAULT '{}';",
    ),
    (
        3,
        "ALTER TABLE player_profiles ADD COLUMN species_primary_key TEXT DEFAULT NULL;",
    ),
    (
        4,
        """
        DELETE FROM player_briefings
        WHERE id NOT IN (
            SELECT MIN(id) FROM player_briefings
            GROUP BY day, COALESCE(player_id, -1), COALESCE(npc_key, ''), game_id
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_player_briefing
        ON player_briefings(day, COALESCE(player_id, -1), COALESCE(npc_key, ''), game_id);
        """.strip(),
    ),
    (5, "ALTER TABLE games ADD COLUMN welcome_text TEXT DEFAULT NULL;"),
    (
        6,
        """
        ALTER TABLE game_missions ADD COLUMN archetype TEXT DEFAULT '';
        ALTER TABLE game_missions ADD COLUMN seeds TEXT DEFAULT '{}';
        """.strip(),
    ),
    (
        7,
        "ALTER TABLE game_state ADD COLUMN last_death_day INTEGER DEFAULT 0;",
    ),
    (
        8,
        "ALTER TABLE game_missions ADD COLUMN short_description TEXT DEFAULT '';",
    ),
    (
        9,
        """
        ALTER TABLE game_days RENAME TO game_turns;
        ALTER TABLE game_state RENAME COLUMN day TO turn;
        ALTER TABLE game_turns RENAME COLUMN day TO turn;
        ALTER TABLE game_turns RENAME COLUMN previous_day_summary TO previous_turn_summary;
        ALTER TABLE player_actions RENAME COLUMN day TO turn;
        ALTER TABLE game_images RENAME COLUMN day TO turn;
        ALTER TABLE player_briefings RENAME COLUMN day TO turn;
        """.strip(),
    ),
    (
        10,
        """
        ALTER TABLE game_state ADD COLUMN finale_narrative TEXT DEFAULT '';
        ALTER TABLE game_state ADD COLUMN finale_outcome_type TEXT DEFAULT '';
        ALTER TABLE game_state ADD COLUMN finale_image_url TEXT DEFAULT '';
        """.strip(),
    ),
    (11, "ALTER TABLE player_kicks ADD COLUMN game_id TEXT NOT NULL DEFAULT 'default_game';"),
    (12, "ALTER TABLE player_briefings ADD COLUMN personal_title TEXT DEFAULT '';"),
    # Migration 7 originally added `last_death_day`, but the codebase later
    # renamed the concept to "turn". Migration 7 was (incorrectly) rewritten
    # in-place to `last_death_turn`, which never re-runs on databases that
    # had already applied version 7 — leaving them with `last_death_day`
    # while all code references `last_death_turn`. Restore migration 7 to
    # its actually-applied form and perform the rename here as a new step,
    # so both fresh and existing databases converge on `last_death_turn`.
    (
        13,
        "ALTER TABLE game_state RENAME COLUMN last_death_day TO last_death_turn;",
    ),
    (
        14,
        """
        ALTER TABLE player_profiles ADD COLUMN wound_severity TEXT DEFAULT NULL;
        ALTER TABLE npc_profiles ADD COLUMN wound_severity TEXT DEFAULT NULL;
        """.strip(),
    ),
    (
        15,
        """
        CREATE TABLE IF NOT EXISTS player_action_stats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id TEXT NOT NULL,
            player_id INTEGER NOT NULL,
            turn INTEGER NOT NULL,
            action_id TEXT NOT NULL,
            action_text TEXT DEFAULT '',
            consequence_kind TEXT DEFAULT '',
            crew_health INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_player_action_stats_game
            ON player_action_stats(game_id, turn);
        CREATE INDEX IF NOT EXISTS idx_player_action_stats_player
            ON player_action_stats(player_id, game_id);
        """.strip(),
    ),
    (16, "ALTER TABLE player_briefings ADD COLUMN image_prompt TEXT DEFAULT '';"),
    (
        17,
        # Enforce one mission per game so concurrent generation cannot create
        # duplicate/orphaned mission rows. Safe to apply: existing DBs verified
        # to have no game_id duplicates before this migration.
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_game_mission ON game_missions(game_id);",
    ),
    (
        18,
        # Legacy table of the old daily format, superseded by game_turns.
        # Empty (0 rows) everywhere; drop it.
        "DROP TABLE IF EXISTS game_days;",
    ),
    (
        19,
        # Persistent ship status: hull/shields/systems_offline become
        # code-owned state (the LLM reports only per-turn deltas).
        # crew_health is superseded by hull_integrity — the game now ends
        # via code when hull reaches 0, so the column is dropped.
        """
        ALTER TABLE game_state ADD COLUMN hull_integrity INTEGER DEFAULT 100;
        ALTER TABLE game_state ADD COLUMN shields INTEGER DEFAULT 100;
        ALTER TABLE game_state ADD COLUMN systems_offline TEXT DEFAULT '[]';
        ALTER TABLE game_state DROP COLUMN crew_health;
        """.strip(),
    ),
    (
        20,
        # The analytics snapshot column stored ship health; it now snapshots
        # hull integrity (crew_health no longer exists in game_state).
        "ALTER TABLE player_action_stats RENAME COLUMN crew_health TO hull_integrity;",
    ),
    (
        21,
        # Doom clock: code-owned threat level 0-100, grown every turn by
        # compute_threat_tick (game_rules.py). Reaching 100 ends the game
        # with end_game("overwhelmed").
        "ALTER TABLE game_state ADD COLUMN threat_level INTEGER DEFAULT 0;",
    ),
    (
        22,
        # NPC loyalty 0-100, code-owned state adjusted every turn by
        # game_rules.compute_loyalty_change. Two active NPCs at loyalty
        # <= MUTINY_LOYALTY_THRESHOLD end the game with end_game("mutiny").
        "ALTER TABLE npc_profiles ADD COLUMN loyalty INTEGER DEFAULT 70;",
    ),
    (
        23,
        # Turn deadline (ISO datetime, UTC): the moment the scheduler fires
        # the next generation, i.e. when auto-action fixes a "delay" for
        # players who never chose. NULL = unknown (e.g. first turn).
        "ALTER TABLE game_turns ADD COLUMN deadline TEXT DEFAULT NULL;",
    ),
    (
        24,
        # Onboarding 2.0: the current character proposal (role/species/gender
        # dice + LLM flavour + avatar URL) shown to the player with yes/no
        # buttons. current_question now counts rejections ("no" presses).
        "ALTER TABLE onboarding_sessions ADD COLUMN proposal TEXT DEFAULT NULL;",
    ),
    (
        25,
        # Structured mirror of the detailed LLM/ComfyUI file logs, written
        # from logging_utils right next to the file itself. The game-analyzer
        # service reads this table (read-only) to build its node graph and
        # full-text search. Unique key = log filename stem without the
        # request/response suffix, so a retry overwrites the previous attempt
        # (attempts counter increments), mirroring file-log semantics.
        """
        CREATE TABLE IF NOT EXISTS generation_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            log_file TEXT NOT NULL,
            game_id TEXT NOT NULL,
            player_id TEXT NOT NULL DEFAULT '',
            turn INTEGER NOT NULL DEFAULT 0,
            kind TEXT NOT NULL,
            stage TEXT NOT NULL DEFAULT '',
            backend TEXT NOT NULL,
            request_at TEXT DEFAULT NULL,
            response_at TEXT DEFAULT NULL,
            request_text TEXT DEFAULT '',
            response_text TEXT DEFAULT '',
            model TEXT DEFAULT '',
            params TEXT DEFAULT '',
            finish_reason TEXT DEFAULT '',
            usage TEXT DEFAULT '',
            image_url TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 1
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_generation_events_log_file
            ON generation_events(log_file);
        CREATE INDEX IF NOT EXISTS idx_generation_events_game
            ON generation_events(game_id, turn);
        CREATE VIRTUAL TABLE IF NOT EXISTS generation_events_fts USING fts5(content);
        """.strip(),
    ),
    (
        26,
        # The mission summary's "промедления" must count every action chosen
        # by the system on the player's behalf, not just the synthetic
        # 'delay' fallback (which only fires when the auto-choice LLM call
        # itself fails — a successful LLM auto-choice used to be recorded
        # like a manual one). is_auto=1 marks rows written by the auto-action
        # endpoint. Existing rows are backfilled from generation_events
        # (kind='player_auto_choice'), which is game-scoped — unlike
        # player_actions.choice='auto_selected'.
        """
        ALTER TABLE player_action_stats ADD COLUMN is_auto INTEGER NOT NULL DEFAULT 0;
        UPDATE player_action_stats SET is_auto = 1
        WHERE EXISTS (
            SELECT 1 FROM generation_events ge
            WHERE ge.kind = 'player_auto_choice'
              AND ge.game_id = player_action_stats.game_id
              AND ge.turn = player_action_stats.turn
              AND CAST(ge.player_id AS INTEGER) = player_action_stats.player_id
        );
        """.strip(),
    ),
    (
        27,
        # Location-keyed turn backgrounds: one shared backdrop per
        # (game, location) instead of one per turn, so the scenery stays
        # consistent while the crew remains in the same place.
        """
        ALTER TABLE game_images ADD COLUMN location_id TEXT;
        """.strip(),
    ),
    (
        28,
        # Short English visual scene description produced together with the
        # game title; the only thing fed into splash image prompts (the
        # literal title and the player-facing welcome text with its rules
        # block made image models render text into the pictures).
        "ALTER TABLE games ADD COLUMN splash_scene TEXT DEFAULT NULL;",
    ),
    (
        29,
        # Ship design language produced together with the bridge prompt
        # (materials, palette, lighting, console style). Backdrops of other
        # aboard-ship compartments reuse it so every room of one vessel looks
        # like the same ship (GM feedback 2026-11-14: "консистентно с
        # остальными задниками").
        "ALTER TABLE games ADD COLUMN ship_style TEXT DEFAULT '';",
    ),
    (
        30,
        # NPC choices come from the decision model or a bare action_id from
        # the generative fallback — no in-character rationale is generated
        # or stored anymore (A/B on khfan2 t3: outcome mechanics are
        # [tag]-bound, rationale added nothing measurable).
        "ALTER TABLE player_briefings DROP COLUMN choice_rationale;",
    ),
    (
        31,
        # Turn videos. character_image_url: the per-player portrait used to
        # live only in the in-memory briefing dict, but the video builder
        # reads it from the DB long after the briefing was pushed. voice_ref:
        # the preset speaker a character talks with in the videos (assigned
        # by tts_client when the character first speaks, kept for the whole
        # game) on both profile tables.
        """
        ALTER TABLE player_briefings ADD COLUMN character_image_url TEXT DEFAULT NULL;
        ALTER TABLE player_profiles ADD COLUMN voice_ref TEXT DEFAULT NULL;
        ALTER TABLE npc_profiles ADD COLUMN voice_ref TEXT DEFAULT NULL;
        """.strip(),
    ),
]

SHIP_ROLE_KEYS = SHIP_ROLES_KEYS


def init_db():
    """Initialize database: create all tables, apply pending migrations, seed defaults."""
    conn = get_db_connection()
    cursor = conn.cursor()
    conn.execute("PRAGMA journal_mode=WAL")
    cursor.executescript(
        """
    CREATE TABLE IF NOT EXISTS migrations (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS games (
        game_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        description TEXT,
        setting TEXT DEFAULT 'starship',
        status TEXT DEFAULT 'active',
        created_at TEXT NOT NULL,
        max_players INTEGER DEFAULT 10,
        started INTEGER DEFAULT 0,
        started_at TEXT DEFAULT NULL,
        language TEXT DEFAULT 'ru'
    );
    CREATE TABLE IF NOT EXISTS ship_roles (
        role_key TEXT NOT NULL,
        taken_by INTEGER DEFAULT NULL,
        game_id TEXT NOT NULL DEFAULT 'default_game',
        PRIMARY KEY (role_key, game_id)
    );
    CREATE TABLE IF NOT EXISTS game_state (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        game_id TEXT NOT NULL DEFAULT 'default_game',
        day INTEGER DEFAULT 1,
        status TEXT DEFAULT 'active',
        ship_alive INTEGER DEFAULT 1,
        crew_health INTEGER DEFAULT 100,
        last_updated TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS onboarding_sessions (
        session_id TEXT PRIMARY KEY,
        player_id INTEGER NOT NULL,
        current_question INTEGER DEFAULT 0,
        answers TEXT DEFAULT '{}',
        completed INTEGER DEFAULT 0,
        language TEXT DEFAULT 'en',
        questions TEXT DEFAULT '[]',
        shuffle_seed INTEGER DEFAULT 0,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS player_profiles (
        player_id INTEGER PRIMARY KEY,
        avatar_url TEXT,
        avatar_description TEXT,
        role TEXT NOT NULL,
        role_description TEXT,
        personality_traits TEXT DEFAULT '[]',
        game_id TEXT,
        last_poll TEXT,
        created_at TEXT NOT NULL,
        species TEXT DEFAULT NULL,
        gender TEXT DEFAULT NULL,
        species_description TEXT DEFAULT NULL,
        species_secondary TEXT DEFAULT NULL,
        gender_secondary TEXT DEFAULT NULL,
        is_dead INTEGER DEFAULT 0,
        is_spectator INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS game_days (
        day INTEGER NOT NULL,
        game_id TEXT NOT NULL DEFAULT 'default_game',
        story TEXT NOT NULL,
        crew_dialogues TEXT DEFAULT '[]',
        player_actions TEXT DEFAULT '[]',
        generated_content TEXT DEFAULT '{}',
        teaser TEXT,
        ship_alive INTEGER DEFAULT 1,
        crew_status TEXT DEFAULT '{}',
        previous_day_summary TEXT,
        global_circumstances TEXT DEFAULT '',
        combined_outcome TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        PRIMARY KEY (day, game_id)
    );
    CREATE TABLE IF NOT EXISTS player_actions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        player_id INTEGER NOT NULL,
        day INTEGER NOT NULL,
        action_id TEXT NOT NULL,
        choice TEXT NOT NULL,
        consequence_result TEXT DEFAULT '{}',
        created_at TEXT NOT NULL,
        FOREIGN KEY (player_id) REFERENCES player_profiles(player_id)
    );
    CREATE TABLE IF NOT EXISTS game_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        player_id INTEGER NOT NULL,
        message TEXT NOT NULL,
        message_type TEXT DEFAULT 'text',
        timestamp TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS game_images (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        type TEXT NOT NULL,
        game_id TEXT DEFAULT 'default_game',
        day INTEGER,
        image_url TEXT NOT NULL,
        prompt TEXT DEFAULT '',
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS npc_profiles (
        npc_key TEXT PRIMARY KEY,
        role_key TEXT NOT NULL,
        npc_name TEXT NOT NULL,
        role TEXT NOT NULL,
        role_description TEXT DEFAULT '',
        personality_traits TEXT DEFAULT '[]',
        species TEXT DEFAULT 'Human',
        gender TEXT DEFAULT 'Male',
        avatar_description TEXT DEFAULT '',
        game_id TEXT DEFAULT 'default_game',
        is_active INTEGER DEFAULT 1,
        replaces_player_id INTEGER DEFAULT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS player_kicks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kicked_player_id INTEGER NOT NULL,
        replaced_by_npc_key TEXT,
        reason TEXT DEFAULT '',
        kicked_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS player_briefings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        day INTEGER NOT NULL,
        player_id INTEGER,
        npc_key TEXT,
        is_npc INTEGER DEFAULT 0,
        briefing TEXT NOT NULL,
        choices TEXT DEFAULT '[]',
        selected_action_id TEXT DEFAULT NULL,
        choice_rationale TEXT DEFAULT '',
        consequence_result TEXT DEFAULT '{}',
        chosen_action_url TEXT DEFAULT NULL,
        game_id TEXT NOT NULL DEFAULT 'default_game',
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS game_missions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        game_id TEXT NOT NULL DEFAULT 'default_game',
        name TEXT NOT NULL,
        description TEXT NOT NULL,
        objectives TEXT DEFAULT '[]',
        stage_progress TEXT DEFAULT '{}',
        current_stage INTEGER DEFAULT 0,
        total_stages INTEGER DEFAULT 1,
        completed INTEGER DEFAULT 0,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS generation_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        game_id TEXT NOT NULL,
        turn INTEGER NOT NULL,
        job_type TEXT NOT NULL,
        status TEXT NOT NULL,
        current_step TEXT DEFAULT '',
        started_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        finished_at TEXT DEFAULT NULL,
        error TEXT DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_generation_jobs_status ON generation_jobs(status);
    CREATE INDEX IF NOT EXISTS idx_generation_jobs_lookup ON generation_jobs(game_id, turn);
    CREATE TABLE IF NOT EXISTS player_action_stats (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        game_id TEXT NOT NULL,
        player_id INTEGER NOT NULL,
        turn INTEGER NOT NULL,
        action_id TEXT NOT NULL,
        action_text TEXT DEFAULT '',
        consequence_kind TEXT DEFAULT '',
        crew_health INTEGER NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_player_action_stats_game
        ON player_action_stats(game_id, turn);
    CREATE INDEX IF NOT EXISTS idx_player_action_stats_player
        ON player_action_stats(player_id, game_id);
    CREATE TABLE IF NOT EXISTS generation_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        log_file TEXT NOT NULL,
        game_id TEXT NOT NULL,
        player_id TEXT NOT NULL DEFAULT '',
        turn INTEGER NOT NULL DEFAULT 0,
        kind TEXT NOT NULL,
        stage TEXT NOT NULL DEFAULT '',
        backend TEXT NOT NULL,
        request_at TEXT DEFAULT NULL,
        response_at TEXT DEFAULT NULL,
        request_text TEXT DEFAULT '',
        response_text TEXT DEFAULT '',
        model TEXT DEFAULT '',
        params TEXT DEFAULT '',
        finish_reason TEXT DEFAULT '',
        usage TEXT DEFAULT '',
        image_url TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 1
    );
    CREATE UNIQUE INDEX IF NOT EXISTS uq_generation_events_log_file
        ON generation_events(log_file);
    CREATE INDEX IF NOT EXISTS idx_generation_events_game
        ON generation_events(game_id, turn);
    CREATE VIRTUAL TABLE IF NOT EXISTS generation_events_fts USING fts5(content);
    """
    )
    cursor.execute("SELECT MAX(version) FROM migrations")
    current_version = cursor.fetchone()[0] or 0
    for version, sql in MIGRATIONS:
        if version > current_version:
            cursor.executescript(sql)
            cursor.execute(
                "INSERT INTO migrations (version, applied_at) VALUES (?, ?)",
                (version, datetime.now().isoformat()),
            )
            conn.commit()
    cursor.execute("SELECT COUNT(*) FROM games")
    if cursor.fetchone()[0] == 0:
        cursor.execute(
            """INSERT INTO games (game_id, name, description, setting, status, created_at, max_players)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                "default_game",
                "Starship Crew",
                "Join the crew of a starship in space exploration",
                "starship",
                "active",
                datetime.now().isoformat(),
                10,
            ),
        )
    conn.commit()
    conn.close()
    _ensure_game_state("default_game")
    _init_ship_roles("default_game")
    logger.info("Database initialized successfully")


def _init_ship_roles(game_id: str):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM ship_roles WHERE game_id = ?", (game_id,))
    if cursor.fetchone()[0] == 0:
        for role_key in SHIP_ROLE_KEYS:
            cursor.execute(
                "INSERT OR IGNORE INTO ship_roles (role_key, taken_by, game_id) VALUES (?, NULL, ?)",
                (role_key, game_id),
            )
        conn.commit()
        logger.info(f"Initialized {len(SHIP_ROLE_KEYS)} ship roles for game {game_id}")
    conn.close()


def _ensure_game_state(game_id: str):
    """Ensure a game_state row exists for the provided game_id."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM game_state WHERE game_id = ? LIMIT 1", (game_id,))
    row = cursor.fetchone()
    if row is None:
        cursor.execute(
            """INSERT INTO game_state (game_id, turn, status, ship_alive, hull_integrity, shields, systems_offline, threat_level, last_updated)
               VALUES (?, 1, 'active', 1, 100, 100, '[]', 0, ?)""",
            (game_id, datetime.now().isoformat()),
        )
        conn.commit()
    conn.close()


def _enrich_role(role_key: str, taken_by: int | None, language: str) -> dict[str, Any]:
    return {
        "role_key": role_key,
        "role_name": get_ship_role_name(role_key, language),
        "role_name_en": get_ship_role_name_en(role_key),
        **({"taken_by": taken_by} if taken_by is not None else {}),
    }


def get_available_roles(game_id: str, language: str) -> list[dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT role_key FROM ship_roles WHERE game_id = ? AND taken_by IS NULL",
        (game_id,),
    )
    rows = cursor.fetchall()
    conn.close()
    return [_enrich_role(row["role_key"], None, language=language) for row in rows]


def get_all_roles(game_id: str, language: str) -> list[dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT role_key, taken_by FROM ship_roles WHERE game_id = ?", (game_id,))
    rows = cursor.fetchall()
    conn.close()
    return [_enrich_role(row["role_key"], row["taken_by"], language) for row in rows]


def take_role(role_key: str, player_id: int, game_id: str) -> bool:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE ship_roles SET taken_by = ? WHERE role_key = ? AND game_id = ? AND taken_by IS NULL",
        (player_id, role_key, game_id),
    )
    updated = cursor.rowcount > 0

    if updated:
        # If a real player takes a role that had an active NPC filling it,
        # deactivate that NPC — the player replaces the NPC outright.
        # Also record which player replaced this NPC so we can distinguish
        # "replaced by player" from "killed in story" later.
        cursor.execute(
            "UPDATE npc_profiles SET is_active = 0, replaces_player_id = ? WHERE role_key = ? AND game_id = ? AND is_active = 1",
            (player_id, role_key, game_id),
        )
        deactivated = cursor.rowcount
        if deactivated:
            logger.info(f"[ROLE] Player {player_id} replaced NPC(s) for role '{role_key}' — deactivated {deactivated} NPC(s)")

    conn.commit()
    conn.close()
    return updated


def get_role_key_for_player(player_id: int, game_id: str) -> str | None:
    """Return the role_key currently held by player_id in a game, or None."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT role_key FROM ship_roles WHERE taken_by = ? AND game_id = ? LIMIT 1",
        (player_id, game_id),
    )
    row = cursor.fetchone()
    conn.close()
    return row["role_key"] if row else None


def release_role(role_key: str, game_id: str) -> bool:
    """Release a single role (set taken_by = NULL). Returns True if a row changed."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE ship_roles SET taken_by = NULL WHERE role_key = ? AND game_id = ?",
        (role_key, game_id),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def get_role_by_key(
    role_key: str,
    language: str,
    *,
    game_id: str,
) -> dict[str, Any] | None:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT role_key, taken_by FROM ship_roles WHERE role_key = ? AND game_id = ?",
        (role_key, game_id),
    )
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return _enrich_role(row["role_key"], row["taken_by"], language)


def reset_roles(game_id: str):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE ship_roles SET taken_by = NULL WHERE game_id = ?", (game_id,))
    conn.commit()
    conn.close()


def deactivate_replacement_npcs_for_player(player_id: int, game_id: str) -> int:
    """Deactivate active NPCs that were created to replace ``player_id`` in a game.

    Legacy-data guard: kicks/resets used to create an active replacement NPC
    (replaces_player_id) — new games never do, and take_role() deactivates the
    NPC in the same statement that writes replaces_player_id. If a player with
    such a legacy NPC re-onboards into a DIFFERENT role, take_role() only
    deactivates NPCs for the new role_key, so the old NPC stays active as a
    ghost duplicating the player in the team roster and turn generation. This
    clears any such ghost. Returns the number of NPCs deactivated.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE npc_profiles SET is_active = 0 "
        "WHERE is_active = 1 AND replaces_player_id = ? AND game_id = ?",
        (player_id, game_id),
    )
    deactivated = cursor.rowcount
    conn.commit()
    conn.close()
    return deactivated


def reset_active_npcs(game_id: str):
    """Deactivate all NPCs for a game so fresh ones are generated on next start."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE npc_profiles SET is_active = 0 WHERE game_id = ? AND is_active = 1",
        (game_id,),
    )
    conn.commit()
    conn.close()


# ============== Onboarding Sessions ==============


def create_onboarding_session(
    player_id: int,
    language: str,
) -> dict[str, Any]:
    """Create a new onboarding session"""
    conn = get_db_connection()
    cursor = conn.cursor()

    session_id = f"onboarding_{player_id}_{datetime.now().timestamp()}"
    created_at = datetime.now().isoformat()

    cursor.execute(
        """INSERT INTO onboarding_sessions
           (session_id, player_id, current_question, answers, completed, language, created_at)
           VALUES (?, ?, 0, '{}', 0, ?, ?)""",
        (
            session_id,
            player_id,
            language,
            created_at,
        ),
    )

    conn.commit()
    conn.close()

    return {
        "session_id": session_id,
        "player_id": player_id,
        "current_question": 0,
        "answers": {},
        "completed": False,
        "language": language,
        "proposal": None,
        "created_at": created_at,
    }


def reserve_onboarding_slot(session_id: str, expected_current_question: int) -> bool:
    """Atomically advance current_question by one, but only if its current DB
    value still equals ``expected_current_question``.

    current_question counts character rejections ("no" presses). Returns True
    on success, False if the row no longer matches (another concurrent "no"
    already advanced the counter). SQLite serialises the UPDATE, so at most
    one caller wins — this is the server-side guard against a player tapping
    the reroll button repeatedly while the first proposal is still generating.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """UPDATE onboarding_sessions
           SET current_question = current_question + 1
           WHERE session_id = ? AND current_question = ?""",
        (session_id, expected_current_question),
    )
    advanced = cursor.rowcount == 1
    conn.commit()
    conn.close()
    return advanced


def get_onboarding_session(session_id: str) -> dict[str, Any] | None:
    """Get an onboarding session by ID"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM onboarding_sessions WHERE session_id = ?", (session_id,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        return None

    return {
        "session_id": row["session_id"],
        "player_id": row["player_id"],
        "current_question": row["current_question"],
        "answers": _safe_json_loads(row["answers"], {}),
        "completed": bool(row["completed"]),
        "language": row["language"] or "en",
        "proposal": _safe_json_loads(row["proposal"], None),
        "created_at": row["created_at"],
    }


def update_onboarding_session(
    session_id: str,
    current_question: int,
    answers: dict[int, str],
    completed: bool,
    language: str | None,
    proposal: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Update an onboarding session"""
    conn = get_db_connection()
    cursor = conn.cursor()

    if language and proposal is not None:
        cursor.execute(
            """UPDATE onboarding_sessions
               SET current_question = ?, answers = ?, completed = ?, language = ?, proposal = ?
               WHERE session_id = ?""",
            (
                current_question,
                json.dumps(answers, ensure_ascii=False),
                1 if completed else 0,
                language,
                json.dumps(proposal, ensure_ascii=False),
                session_id,
            ),
        )
    elif language:
        cursor.execute(
            """UPDATE onboarding_sessions
               SET current_question = ?, answers = ?, completed = ?, language = ?
               WHERE session_id = ?""",
            (
                current_question,
                json.dumps(answers, ensure_ascii=False),
                1 if completed else 0,
                language,
                session_id,
            ),
        )
    elif proposal is not None:
        cursor.execute(
            """UPDATE onboarding_sessions
               SET current_question = ?, answers = ?, completed = ?, proposal = ?
               WHERE session_id = ?""",
            (
                current_question,
                json.dumps(answers, ensure_ascii=False),
                1 if completed else 0,
                json.dumps(proposal, ensure_ascii=False),
                session_id,
            ),
        )
    else:
        cursor.execute(
            """UPDATE onboarding_sessions
               SET current_question = ?, answers = ?, completed = ?
               WHERE session_id = ?""",
            (
                current_question,
                json.dumps(answers, ensure_ascii=False),
                1 if completed else 0,
                session_id,
            ),
        )

    conn.commit()
    conn.close()

    return get_onboarding_session(session_id)


def delete_onboarding_sessions_for_player(player_id: int) -> int:
    """Delete all onboarding sessions for a player. Returns the number of rows removed."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM onboarding_sessions WHERE player_id = ?", (player_id,))
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted


# ============== Player Profiles ==============


def create_player_profile(player_data: dict[str, Any]) -> dict[str, Any] | None:
    """Create or update a player profile"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        """INSERT OR REPLACE INTO player_profiles
           (player_id, avatar_url, avatar_description, role, role_description, personality_traits,
            game_id, last_poll, created_at, species, gender, species_description,
            species_secondary, gender_secondary, player_name, species_primary_key)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            player_data["player_id"],
            player_data.get("avatar_url"),
            player_data.get("avatar_description"),
            player_data["role"],
            player_data.get("role_description"),
            json.dumps(player_data.get("personality_traits", []), ensure_ascii=False),
            player_data.get("game_id"),
            None,  # last_poll initialized to None
            datetime.now().isoformat(),
            player_data.get("species"),
            player_data.get("gender"),
            player_data.get("species_description"),
            player_data.get("species_secondary"),
            player_data.get("gender_secondary"),
            player_data.get("player_name"),
            player_data.get("species_primary_key"),
        ),
    )

    conn.commit()
    conn.close()

    return get_player_profile(player_data["player_id"])


def get_player_profile(player_id: int) -> dict[str, Any] | None:
    """Get a player profile by ID"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM player_profiles WHERE player_id = ?", (player_id,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        return None

    return {
        "player_id": row["player_id"],
        "avatar_url": row["avatar_url"],
        "avatar_description": row["avatar_description"],
        "role": row["role"],
        "role_description": row["role_description"],
        "personality_traits": _safe_json_loads(row["personality_traits"], []),
        "game_id": row["game_id"],
        "last_poll": row["last_poll"],
        "created_at": row["created_at"],
        "species": row["species"],
        "gender": row["gender"],
        "species_description": row["species_description"],
        "species_secondary": row["species_secondary"],
        "gender_secondary": row["gender_secondary"],
        "species_primary_key": row["species_primary_key"],
        "is_dead": bool(row["is_dead"]) if row["is_dead"] is not None else False,
        "is_spectator": bool(row["is_spectator"]) if row["is_spectator"] is not None else False,
        "player_name": row["player_name"],
        "wound_severity": row["wound_severity"],
        "voice_ref": row["voice_ref"],
    }


def delete_player_profile(player_id: int) -> bool:
    """Delete a player's profile entirely. Returns True if a row was removed."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM player_profiles WHERE player_id = ?", (player_id,))
    deleted = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return deleted


def player_has_played_in_game(player_id: int, game_id: str) -> bool:
    """Return True if ``player_id`` already participated in ``game_id``.

    An NPC row in ``npc_profiles`` with ``replaces_player_id = player_id``
    (active or not — deactivation only flips ``is_active``) is a permanent
    marker of a seat the player held: the NPC the player displaced by taking
    its role (take_role writes the marker), or a legacy replacement NPC from
    when kicks used to create them. It is used to block re-onboarding into
    the same still-active game after death.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT 1 FROM npc_profiles WHERE replaces_player_id = ? AND game_id = ? LIMIT 1",
        (player_id, game_id),
    )
    found = cursor.fetchone() is not None
    conn.close()
    return found


def should_reset_profile_for_reonboarding(
    existing_profile: dict[str, Any],
    requested_game_id: str,
) -> tuple[bool, str]:
    """Decide whether ``existing_profile`` should be deleted to allow re-onboarding.

    A player may re-onboard when joining a DIFFERENT game than their current
    profile's game, or when their previous game has ended. They are blocked
    when re-onboarding into the SAME still-active game — both while alive
    (prevents accidental loss of an in-progress character) and when dead /
    a spectator / already replaced by an NPC (a dead player must not be
    revived into the same active game: briefings for the current turn were
    generated before they re-onboarded, so they end up stuck as "waiting").
    Returns ``(allow_reset, reason)``.
    """
    old_game_id = existing_profile.get("game_id", "")
    is_dead = existing_profile.get("is_dead") or existing_profile.get("is_spectator")
    if old_game_id and old_game_id != requested_game_id:
        return (True, "different_game")
    game_ended = False
    if old_game_id:
        try:
            game_ended = get_game_state(old_game_id).get("status") != "active"
        except Exception:
            logger.warning(
                "Could not check game state for %s during re-onboarding check",
                old_game_id,
                exc_info=True,
            )
            game_ended = False
    if game_ended:
        return (True, "ended")
    # Same still-active game. Block dead/spectator players and anyone who
    # already played (was replaced by an NPC) in this game from reviving.
    player_id = existing_profile.get("player_id")
    already_played = is_dead or (
        player_id is not None and player_has_played_in_game(player_id, requested_game_id)
    )
    if already_played:
        return (False, "already_played_same_game")
    return (False, "active_same_game")


# ============== Game Turns ==============


def create_game_turn(turn_data: dict[str, Any], game_id: str) -> dict[str, Any] | None:
    """Create a new game turn"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        """INSERT OR REPLACE INTO game_turns
           (turn, story, crew_dialogues, player_actions, generated_content, teaser, ship_alive, crew_status, previous_turn_summary, global_circumstances, combined_outcome, created_at, game_id, deadline)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            turn_data["turn"],
            turn_data["story"],
            json.dumps(turn_data.get("crew_dialogues", []), ensure_ascii=False),
            json.dumps(turn_data.get("player_actions", []), ensure_ascii=False),
            json.dumps(turn_data.get("generated_content", {}), ensure_ascii=False),
            turn_data.get("teaser"),
            turn_data.get("ship_alive", 1),
            json.dumps(turn_data.get("crew_status", {}), ensure_ascii=False),
            turn_data.get("previous_turn_summary"),
            turn_data.get("global_circumstances", ""),
            turn_data.get("combined_outcome", ""),
            datetime.now().isoformat(),
            game_id,
            turn_data.get("deadline"),
        ),
    )

    conn.commit()
    conn.close()

    return get_game_turn(turn_data["turn"], game_id)


def get_game_turn(turn: int, game_id: str) -> dict[str, Any] | None:
    """Get a game turn by number"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM game_turns WHERE turn = ? AND game_id = ?", (turn, game_id))
    row = cursor.fetchone()
    conn.close()

    if not row:
        return None

    return {
        "turn": row["turn"],
        "story": row["story"],
        "crew_dialogues": _safe_json_loads(row["crew_dialogues"], []),
        "player_actions": _safe_json_loads(row["player_actions"], []),
        "generated_content": _safe_json_loads(row["generated_content"], {}),
        "teaser": row["teaser"],
        "ship_alive": bool(row["ship_alive"]),
        "crew_status": _safe_json_loads(row["crew_status"], {}),
        "previous_turn_summary": row["previous_turn_summary"],
        "created_at": row["created_at"],
        "global_circumstances": row["global_circumstances"] or "",
        "combined_outcome": row["combined_outcome"] or "",
        "game_id": row["game_id"],
        "deadline": row["deadline"],
    }


# ============== Player Actions ==============


def save_player_action(
    player_id: int,
    turn: int,
    action_id: str,
    choice: str,
    consequence_result: dict[str, Any] | None,
) -> dict[str, Any]:
    """Save a player action"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        """INSERT INTO player_actions (player_id, turn, action_id, choice, consequence_result, created_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            player_id,
            turn,
            action_id,
            choice,
            json.dumps(consequence_result or {}, ensure_ascii=False),
            datetime.now().isoformat(),
        ),
    )

    action_id_db = cursor.lastrowid
    conn.commit()
    conn.close()

    return {
        "id": action_id_db,
        "player_id": player_id,
        "turn": turn,
        "action_id": action_id,
        "choice": choice,
        "consequence_result": consequence_result or {},
    }


def get_player_actions(player_id: int, turn: int | None) -> list[dict[str, Any]]:
    """Get player actions, optionally filtered by turn"""
    conn = get_db_connection()
    cursor = conn.cursor()

    if turn:
        cursor.execute(
            "SELECT * FROM player_actions WHERE player_id = ? AND turn = ? ORDER BY created_at",
            (player_id, turn),
        )
    else:
        cursor.execute(
            "SELECT * FROM player_actions WHERE player_id = ? ORDER BY created_at",
            (player_id,),
        )

    rows = cursor.fetchall()
    conn.close()

    result = []
    for row in rows:
        action_dict = dict(row)
        action_dict["consequence_result"] = _safe_json_loads(row["consequence_result"], {})
        result.append(action_dict)

    return result


def count_turn_action_autos(turn: int, *, game_id: str) -> tuple[int, int]:
    """Count a turn's player decisions and how many were auto-selected.

    Auto-selection is marked by choice='auto_selected' in player_actions
    (the /game/auto-action path); manual choices record the bot's
    choice='selected'. player_actions has no game_id column, so rows are
    scoped via the players currently registered in the game. Returns
    (total, auto_count) — (0, 0) when nobody acted.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """SELECT COUNT(*) AS total,
                  SUM(CASE WHEN choice = 'auto_selected' THEN 1 ELSE 0 END) AS auto
           FROM player_actions
           WHERE turn = ? AND player_id IN (
               SELECT player_id FROM player_profiles WHERE game_id = ?
           )""",
        (turn, game_id),
    )
    row = cursor.fetchone()
    conn.close()
    total = row["total"] or 0
    auto = row["auto"] or 0
    return (total, auto)


# ============== Game Messages ==============


def add_game_message(player_id: int, message: str, message_type: str) -> dict[str, Any]:
    """Add a game message"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        """INSERT INTO game_messages (player_id, message, message_type, timestamp)
           VALUES (?, ?, ?, ?)""",
        (player_id, message, message_type, datetime.now().isoformat()),
    )

    message_id = cursor.lastrowid
    conn.commit()
    conn.close()

    return {
        "id": message_id,
        "player_id": player_id,
        "message": message,
        "message_type": message_type,
        "timestamp": datetime.now().isoformat(),
    }


def get_game_messages(player_id: int, limit: int) -> list[dict[str, Any]]:
    """Get recent game messages for a player"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        """SELECT * FROM game_messages
           WHERE player_id = ?
           ORDER BY timestamp DESC
           LIMIT ?""",
        (player_id, limit),
    )

    rows = cursor.fetchall()
    conn.close()

    return [dict(row) for row in rows]


# ============== Game State ==============


def get_game_state(game_id: str) -> dict[str, Any]:
    """Get current game state"""
    _ensure_game_state(game_id)
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM game_state WHERE game_id = ?", (game_id,))
    row = cursor.fetchone()
    conn.close()

    return {
        "turn": row["turn"],
        "status": row["status"],
        "ship_alive": bool(row["ship_alive"]),
        "hull_integrity": row["hull_integrity"],
        "shields": row["shields"],
        "systems_offline": _safe_json_loads(row["systems_offline"], []),
        "threat_level": row["threat_level"],
        "last_updated": row["last_updated"],
        "finale_narrative": row["finale_narrative"] if "finale_narrative" in row.keys() else "",
        "finale_outcome_type": row["finale_outcome_type"] if "finale_outcome_type" in row.keys() else "",
        "finale_image_url": row["finale_image_url"] if "finale_image_url" in row.keys() else "",
        "language": get_game_language(game_id),
    }


def update_game_state(
    turn: int,
    status: str,
    ship_alive: bool,
    *,
    game_id: str,
    hull_integrity: int | None = None,
    shields: int | None = None,
    systems_offline: list[str] | None = None,
    threat_level: int | None = None,
) -> dict[str, Any]:
    """Update game state.

    hull_integrity / shields / systems_offline / threat_level are updated
    only when passed: the ship status and doom clock are persistent and must
    survive turn advancement calls that don't touch them.
    """
    _ensure_game_state(game_id)
    conn = get_db_connection()
    cursor = conn.cursor()

    set_sql = "SET turn = ?, status = ?, ship_alive = ?"
    params: list[Any] = [turn, status, 1 if ship_alive else 0]
    if hull_integrity is not None:
        set_sql += ", hull_integrity = ?"
        params.append(hull_integrity)
    if shields is not None:
        set_sql += ", shields = ?"
        params.append(shields)
    if systems_offline is not None:
        set_sql += ", systems_offline = ?"
        params.append(json.dumps(list(systems_offline), ensure_ascii=False))
    if threat_level is not None:
        set_sql += ", threat_level = ?"
        params.append(threat_level)
    set_sql += ", last_updated = ?"
    params.append(datetime.now().isoformat())
    params.append(game_id)
    cursor.execute(f"UPDATE game_state {set_sql} WHERE game_id = ?", params)

    conn.commit()
    conn.close()

    return get_game_state(game_id)


def is_game_active(game_id: str) -> bool:
    """Check if game is still active"""
    state = get_game_state(game_id)
    return state["status"] == "active" and state["ship_alive"]


def end_game(reason: str, *, game_id: str) -> dict[str, Any]:
    """End the game: terminal status, ship not alive, games.status='ended'"""
    _ensure_game_state(game_id)
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        """UPDATE game_state
           SET status = ?, ship_alive = 0, last_updated = ?
           WHERE game_id = ?""",
        (reason, datetime.now().isoformat(), game_id),
    )

    cursor.execute(
        "UPDATE games SET status = 'ended' WHERE game_id = ?",
        (game_id,),
    )

    conn.commit()
    conn.close()

    return get_game_state(game_id)


def save_game_finale(
    game_id: str,
    finale_narrative: str,
    finale_outcome_type: str,
    finale_image_url: str,
) -> None:
    """Save the LLM-generated game-over finale to game_state."""
    _ensure_game_state(game_id)
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """UPDATE game_state
           SET finale_narrative = ?, finale_outcome_type = ?, finale_image_url = ?
           WHERE game_id = ?""",
        (finale_narrative, finale_outcome_type, finale_image_url, game_id),
    )
    conn.commit()
    conn.close()
    logger.info(f"[FINALE] Saved finale for {game_id}: {finale_outcome_type}")


# ============== Games ==============


def create_game(game_data: dict[str, Any]) -> dict[str, Any] | None:
    """Create a new game"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        """INSERT INTO games (game_id, name, description, setting, status, created_at, max_players, language)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            game_data["game_id"],
            game_data["name"],
            game_data.get("description"),
            game_data.get("setting", "starship"),
            game_data.get("status", "active"),
            datetime.now().isoformat(),
            game_data.get("max_players", 10),
            game_data.get("language", "ru"),
        ),
    )

    conn.commit()
    conn.close()

    _ensure_game_state(game_data["game_id"])
    _init_ship_roles(game_data["game_id"])

    return get_game(game_data["game_id"])


def get_game(game_id: str) -> dict[str, Any] | None:
    """Get a game by ID"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM games WHERE game_id = ?", (game_id,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        return None

    return {
        "game_id": row["game_id"],
        "name": row["name"],
        "description": row["description"],
        "setting": row["setting"],
        "status": row["status"],
        "created_at": row["created_at"],
        "max_players": row["max_players"],
        "language": row["language"] or "ru",
    }


def get_available_games() -> list[dict[str, Any]]:
    """Get all available (active) games"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM games WHERE status = 'active'")
    rows = cursor.fetchall()
    conn.close()

    return [dict(row) for row in rows]


def get_all_games() -> list[dict[str, Any]]:
    """Get ALL games including ended ones"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM games ORDER BY status ASC")
    rows = cursor.fetchall()
    conn.close()

    return [dict(row) for row in rows]


def join_game(game_id: str, player_id: int) -> bool:
    """Join a game as a player"""
    conn = get_db_connection()
    cursor = conn.cursor()

    # Check if player is already in another game
    cursor.execute("SELECT game_id FROM player_profiles WHERE player_id = ?", (player_id,))
    existing_game = cursor.fetchone()

    if existing_game and existing_game["game_id"]:
        conn.close()
        return False  # Player already in a game

    # Check if game has room
    cursor.execute("SELECT COUNT(*) FROM player_profiles WHERE game_id = ?", (game_id,))
    current_players = cursor.fetchone()[0]

    game = get_game(game_id)
    if not game or current_players >= game["max_players"]:
        conn.close()
        return False  # Game is full

    # Update player profile with game_id
    cursor.execute(
        """UPDATE player_profiles SET game_id = ? WHERE player_id = ?""",
        (game_id, player_id),
    )

    conn.commit()
    conn.close()
    return True


def get_players_in_game(game_id: str) -> list[int]:
    """Get list of player IDs in a game"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT player_id FROM player_profiles WHERE game_id = ?", (game_id,))
    rows = cursor.fetchall()
    conn.close()

    return [row["player_id"] for row in rows]


def leave_game(player_id: int) -> bool:
    """Leave current game"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        """UPDATE player_profiles SET game_id = NULL WHERE player_id = ?""",
        (player_id,),
    )

    conn.commit()
    conn.close()
    return True


def update_player_profile_last_poll(player_id: int, last_poll: str):
    """Update player's last_poll timestamp"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        """UPDATE player_profiles SET last_poll = ? WHERE player_id = ?""",
        (last_poll, player_id),
    )

    conn.commit()
    conn.close()


def update_game_title(game_id: str, title: str) -> bool:
    """Update game title in the games table"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        """UPDATE games SET name = ? WHERE game_id = ?""",
        (title, game_id),
    )

    conn.commit()
    conn.close()
    return True


def get_game_title(game_id: str) -> str | None:
    """Get game title from the games table"""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT name FROM games WHERE game_id = ?", (game_id,))
    row = cursor.fetchone()
    conn.close()

    return row["name"] if row else None


def save_game_title_and_welcome(game_id: str, title: str, welcome_text: str, splash_scene: str) -> bool:
    """Persist the game title (ship name + mission), its welcome text and the
    splash scene description together.

    All are generated once when the game is created and shared by every player,
    so they are stored as a single immutable record per game.
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        """UPDATE games SET name = ?, welcome_text = ?, splash_scene = ? WHERE game_id = ?""",
        (title, welcome_text, splash_scene, game_id),
    )

    conn.commit()
    conn.close()
    return True


def get_game_welcome_text(game_id: str) -> str | None:
    """Get the welcome text for a game from the games table."""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT welcome_text FROM games WHERE game_id = ?", (game_id,))
    row = cursor.fetchone()
    conn.close()

    return row["welcome_text"] if row else None


def get_game_splash_scene(game_id: str) -> str | None:
    """Get the splash scene description for a game from the games table."""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT splash_scene FROM games WHERE game_id = ?", (game_id,))
    row = cursor.fetchone()
    conn.close()

    return row["splash_scene"] if row else None


def save_ship_style(game_id: str, ship_style: str) -> bool:
    """Persist the ship's design language (migration 29).

    Written once together with the bridge prompt; backdrops of other
    aboard-ship compartments reuse it so every room looks like the same ship.
    Empty string until the first bridge generation of this game.
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        "UPDATE games SET ship_style = ? WHERE game_id = ?",
        (ship_style, game_id),
    )

    conn.commit()
    conn.close()
    return True


def get_ship_style(game_id: str) -> str:
    """Get the ship design language for a game. Empty when not yet generated."""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT ship_style FROM games WHERE game_id = ?", (game_id,))
    row = cursor.fetchone()
    conn.close()

    return (row["ship_style"] or "") if row else ""


def get_game_language(game_id: str) -> str:
    """Get the language setting for a game. Returns 'ru' as default."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT language FROM games WHERE game_id = ?", (game_id,))
    row = cursor.fetchone()
    conn.close()
    return row["language"] if row and row["language"] else "ru"


def set_game_language(game_id: str, language: str) -> bool:
    """Set the language for a game."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE games SET language = ? WHERE game_id = ?",
        (language, game_id),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def is_game_started(game_id: str) -> bool:
    """Check if the game has officially started (>= 3 players)"""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT started FROM games WHERE game_id = ?", (game_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return False
    return bool(row["started"])


def start_game(game_id: str) -> bool:
    """Mark the game as started (when >= 3 players join)"""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE games SET started = 1, started_at = ? WHERE game_id = ? AND started = 0",
        (datetime.now().isoformat(), game_id),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def get_player_count_in_game(game_id: str) -> int:
    """Get the number of players in a game"""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) as cnt FROM player_profiles WHERE game_id = ?", (game_id,))
    row = cursor.fetchone()
    conn.close()
    return row["cnt"] if row else 0


# ============== Game Images (loading / splash) ==============


def save_game_image(
    type: str,
    image_url: str,
    game_id: str,
    turn: int | None,
    prompt: str,
    location_id: str | None = None,
) -> int | None:
    """Save a game image URL (loading or splash) to the database.

    Args:
        type: 'splash' or 'loading'
        image_url: ComfyUI URL for the image
        game_id: Game identifier
        turn: Game turn (None for loading or splash images)
        prompt: Generation prompt used
        location_id: Stable location key for turn_background images
            (same location across turns reuses one backdrop)

    Returns:
        The ID of the inserted row, or None on failure.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO game_images (type, game_id, turn, image_url, prompt, created_at, location_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (type, game_id, turn, image_url, prompt, datetime.now().isoformat(), location_id),
        )
        row_id = cursor.lastrowid
        conn.commit()
        conn.close()
        logger.info(f"[IMAGE] Saved {type} image #{row_id}: {image_url}...")
        return row_id
    except Exception as e:
        logger.error(f"[IMAGE] Failed to save {type} image: {e}", exc_info=True)
        return None


def get_random_game_image(
    type: str,
    game_id: str,
    turn: int | None,
) -> str | None:
    """Get a random game image URL by type.

    Args:
        type: 'splash' or 'loading'
        game_id: Game identifier
        turn: Game turn filter (only for 'splash' type)

    Returns:
        Random image URL, or None if none exist.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        if turn is not None:
            cursor.execute(
                """SELECT image_url FROM game_images
                   WHERE type = ? AND game_id = ? AND turn = ?
                   ORDER BY RANDOM() LIMIT 1""",
                (type, game_id, turn),
            )
        else:
            cursor.execute(
                """SELECT image_url FROM game_images
                   WHERE type = ? AND game_id = ?
                   ORDER BY RANDOM() LIMIT 1""",
                (type, game_id),
            )
        row = cursor.fetchone()
        conn.close()
        return row["image_url"] if row else None
    except Exception as e:
        logger.error(f"[IMAGE] Failed to get random {type} image: {e}", exc_info=True)
        return None


def get_game_image_count(
    type: str,
    game_id: str,
    turn: int | None,
) -> int:
    """Count images of a given type."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        if turn is not None:
            cursor.execute(
                "SELECT COUNT(*) as cnt FROM game_images WHERE type = ? AND game_id = ? AND turn = ?",
                (type, game_id, turn),
            )
        else:
            cursor.execute(
                "SELECT COUNT(*) as cnt FROM game_images WHERE type = ? AND game_id = ?",
                (type, game_id),
            )
        row = cursor.fetchone()
        conn.close()
        return row["cnt"] if row else 0
    except Exception as e:
        logger.error(f"[IMAGE] Failed to count {type} images: {e}", exc_info=True)
        return 0


def get_turn_background(game_id: str, turn: int) -> dict[str, Any] | None:
    """Get the shared per-turn background image (URL + generation prompt).

    Args:
        game_id: Game identifier.
        turn: Turn number.

    Returns:
        {"image_url": str, "prompt": str} or None when this turn has no
        shared background yet.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """SELECT image_url, prompt FROM game_images
               WHERE type = 'turn_background' AND game_id = ? AND turn = ?
               ORDER BY id DESC LIMIT 1""",
            (game_id, turn),
        )
        row = cursor.fetchone()
        conn.close()
        if row:
            return {"image_url": row["image_url"], "prompt": row["prompt"] or ""}
        return None
    except Exception as e:
        logger.error(f"[IMAGE] Failed to get turn_background for turn {turn}: {e}", exc_info=True)
        return None


def get_location_background(game_id: str, location_id: str) -> dict[str, Any] | None:
    """Get the shared per-location background image (URL + generation prompt).

    Args:
        game_id: Game identifier.
        location_id: Stable location key from global_circumstances.

    Returns:
        {"image_url": str, "prompt": str} or None when this location has no
        shared background yet.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """SELECT image_url, prompt FROM game_images
               WHERE type = 'turn_background' AND game_id = ? AND location_id = ?
               ORDER BY id DESC LIMIT 1""",
            (game_id, location_id),
        )
        row = cursor.fetchone()
        conn.close()
        if row:
            return {"image_url": row["image_url"], "prompt": row["prompt"] or ""}
        return None
    except Exception as e:
        logger.error(f"[IMAGE] Failed to get location_background for {location_id}: {e}", exc_info=True)
        return None


# ============== NPC Profiles ==============


def create_npc_profile(npc_data: dict[str, Any]) -> dict[str, Any] | None:
    """Create a persistent NPC profile."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """INSERT OR REPLACE INTO npc_profiles
           (npc_key, role_key, npc_name, role, role_description, personality_traits,
            species, gender, avatar_description, game_id, is_active, replaces_player_id, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            npc_data["npc_key"],
            npc_data.get("role_key", ""),
            npc_data["npc_name"],
            npc_data["role"],
            npc_data.get("role_description", ""),
            json.dumps(npc_data.get("personality_traits", []), ensure_ascii=False),
            npc_data.get("species", "Human"),
            npc_data.get("gender", "Male"),
            npc_data.get("avatar_description", ""),
            npc_data["game_id"],
            1 if npc_data.get("is_active", True) else 0,
            npc_data.get("replaces_player_id"),
            datetime.now().isoformat(),
        ),
    )
    conn.commit()
    conn.close()
    return get_npc_profile(npc_data["npc_key"])


def get_npc_profile(npc_key: str) -> dict[str, Any] | None:
    """Get an NPC profile by key."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM npc_profiles WHERE npc_key = ?", (npc_key,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return {
        "npc_key": row["npc_key"],
        "role_key": row["role_key"],
        "npc_name": row["npc_name"],
        "role": row["role"],
        "role_description": row["role_description"],
        "personality_traits": _safe_json_loads(row["personality_traits"], []),
        "species": row["species"],
        "gender": row["gender"],
        "avatar_description": row["avatar_description"],
        "game_id": row["game_id"],
        "is_active": bool(row["is_active"]),
        "replaces_player_id": row["replaces_player_id"],
        "created_at": row["created_at"],
        "wound_severity": row["wound_severity"],
        "loyalty": row["loyalty"],
        "voice_ref": row["voice_ref"],
    }


def get_all_active_npcs(game_id: str) -> list[dict[str, Any]]:
    """Get all active NPCs in a game."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM npc_profiles WHERE game_id = ? AND is_active = 1 ORDER BY created_at",
        (game_id,),
    )
    rows = cursor.fetchall()
    conn.close()
    return [
        {
            "npc_key": row["npc_key"],
            "role_key": row["role_key"],
            "npc_name": row["npc_name"],
            "role": row["role"],
            "role_description": row["role_description"],
            "personality_traits": _safe_json_loads(row["personality_traits"], []),
            "species": row["species"],
            "gender": row["gender"],
            "avatar_description": row["avatar_description"],
            "game_id": row["game_id"],
            "is_active": bool(row["is_active"]),
            "replaces_player_id": row["replaces_player_id"],
            "created_at": row["created_at"],
            "voice_ref": row["voice_ref"],
        }
        for row in rows
    ]


def get_all_npcs(game_id: str) -> list[dict[str, Any]]:
    """Get ALL NPCs (active and inactive) in a game."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM npc_profiles WHERE game_id = ? ORDER BY created_at",
        (game_id,),
    )
    rows = cursor.fetchall()
    conn.close()
    return [
        {
            "npc_key": row["npc_key"],
            "role_key": row["role_key"],
            "npc_name": row["npc_name"],
            "role": row["role"],
            "role_description": row["role_description"],
            "personality_traits": _safe_json_loads(row["personality_traits"], []),
            "species": row["species"],
            "gender": row["gender"],
            "avatar_description": row["avatar_description"],
            "game_id": row["game_id"],
            "is_active": bool(row["is_active"]),
            "replaces_player_id": row["replaces_player_id"],
            "voice_ref": row["voice_ref"],
        }
        for row in rows
    ]


def get_npc_by_role(role_key: str, game_id: str) -> dict[str, Any] | None:
    """Find an active NPC by role key."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM npc_profiles WHERE role_key = ? AND game_id = ? AND is_active = 1 LIMIT 1",
        (role_key, game_id),
    )
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return {
        "npc_key": row["npc_key"],
        "role_key": row["role_key"],
        "npc_name": row["npc_name"],
        "role": row["role"],
        "role_description": row["role_description"],
        "personality_traits": _safe_json_loads(row["personality_traits"], []),
        "species": row["species"],
        "gender": row["gender"],
        "avatar_description": row["avatar_description"],
        "game_id": row["game_id"],
        "is_active": bool(row["is_active"]),
        "replaces_player_id": row["replaces_player_id"],
        "created_at": row["created_at"],
    }


def deactivate_npc(npc_key: str) -> bool:
    """Deactivate an NPC profile."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE npc_profiles SET is_active = 0 WHERE npc_key = ?",
        (npc_key,),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


# ============== Player Kicks ==============


def record_kick(kicked_player_id: int, reason: str, *, game_id: str) -> dict[str, Any]:
    """Record a player kick scoped to a specific game.

    The vacated seat stays empty — no NPC is created for the kicked player.
    Legacy rows may still carry a replaced_by_npc_key from when kicks created
    an NPC replacement; nothing writes that column anymore.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """INSERT INTO player_kicks (kicked_player_id, reason, game_id, kicked_at)
           VALUES (?, ?, ?, ?)""",
        (kicked_player_id, reason, game_id, datetime.now().isoformat()),
    )
    kick_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return {
        "id": kick_id,
        "kicked_player_id": kicked_player_id,
        "reason": reason,
        "game_id": game_id,
    }


def save_player_action_stats(
    *,
    game_id: str,
    player_id: int,
    turn: int,
    action_id: str,
    action_text: str,
    consequence_kind: str,
    hull_integrity: int,
    is_auto: bool = False,
) -> dict[str, Any]:
    """Record one player action choice for analytics.

    Append-only log of every submitted action with its pre-authored kind and the
    hull integrity snapshot at the moment of choice. Lets us reconstruct a player's
    choice history across ended games (which player_profiles.game_id loses).
    is_auto=True marks actions the auto-action endpoint chose on the player's
    behalf (LLM auto-choice and the synthetic delay fallback alike).
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """INSERT INTO player_action_stats
             (game_id, player_id, turn, action_id, action_text,
              consequence_kind, hull_integrity, is_auto, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            game_id, player_id, turn, action_id, action_text,
            consequence_kind, hull_integrity, int(is_auto), datetime.now().isoformat(),
        ),
    )
    stat_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return {
        "id": stat_id,
        "game_id": game_id,
        "player_id": player_id,
        "turn": turn,
        "action_id": action_id,
        "action_text": action_text,
        "consequence_kind": consequence_kind,
        "hull_integrity": hull_integrity,
        "is_auto": is_auto,
    }


def get_game_action_stats(*, game_id: str) -> dict[str, Any]:
    """Aggregate per-player action counts for a game from player_action_stats.

    Auto actions are rows the system chose on the player's behalf:
    is_auto=1 (written by the auto-action endpoint) or the code-assigned
    'delay' hesitation fallback. player_actions.choice='auto_selected'
    cannot be used — that table has no game_id, so its rows can only be
    scoped via the players' CURRENT game, which breaks for ended games
    whose players have moved on.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """SELECT player_id,
                  COUNT(*) AS actions,
                  SUM(CASE WHEN is_auto = 1 OR consequence_kind = 'delay' THEN 1 ELSE 0 END) AS auto_actions
           FROM player_action_stats
           WHERE game_id = ?
           GROUP BY player_id
           ORDER BY player_id""",
        (game_id,),
    )
    rows = cursor.fetchall()
    conn.close()
    players = [
        {
            "player_id": row["player_id"],
            "actions": row["actions"] or 0,
            "auto_actions": row["auto_actions"] or 0,
        }
        for row in rows
    ]
    return {
        "players": players,
        "total_actions": sum(p["actions"] for p in players),
        "auto_actions": sum(p["auto_actions"] for p in players),
    }


def clear_kicks_for_returning_player(player_id: int, game_id: str) -> int:
    """Clear kick records for a player who has rejoined ``game_id``.

    /admin/reset-player and kick flow append to player_kicks, and
    is_player_kicked() treats any row as "still kicked". When the player
    re-onboards into the same game, those stale rows would otherwise keep them
    excluded from briefing pushes forever (e.g. player 281412419 never received
    turn 2 after a reset+reonboard cycle). Returns the number of rows deleted.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "DELETE FROM player_kicks WHERE kicked_player_id = ? AND game_id = ?",
        (player_id, game_id),
    )
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted


def get_kicked_players() -> list[dict[str, Any]]:
    """Get all kicked players."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM player_kicks ORDER BY kicked_at DESC")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def is_player_kicked(player_id: int, game_id: str) -> bool:
    """Check if a player has been kicked in a specific game."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT COUNT(*) as cnt FROM player_kicks WHERE kicked_player_id = ? AND game_id = ?",
        (player_id, game_id),
    )
    row = cursor.fetchone()
    conn.close()
    return row["cnt"] > 0 if row else False


# ============== Player Briefings (per-player game turn content) ==============


def save_player_briefing(briefing_data: dict[str, Any], game_id: str) -> dict[str, Any] | None:
    """Save a per-player daily briefing with choices and consequences."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """INSERT OR REPLACE INTO player_briefings
           (turn, player_id, npc_key, is_npc, briefing, choices,
            selected_action_id, consequence_result, chosen_action_url, personal_title, image_prompt, created_at, game_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            briefing_data["turn"],
            briefing_data.get("player_id"),
            briefing_data.get("npc_key"),
            1 if briefing_data.get("is_npc", False) else 0,
            briefing_data["briefing"],
            json.dumps(briefing_data.get("choices", []), ensure_ascii=False),
            briefing_data.get("selected_action_id"),
            json.dumps(briefing_data.get("consequence_result", {}), ensure_ascii=False),
            briefing_data.get("chosen_action_url"),
            briefing_data.get("personal_title", ""),
            briefing_data.get("image_prompt", ""),
            datetime.now().isoformat(),
            game_id,
        ),
    )
    briefing_id = cursor.lastrowid
    conn.commit()
    conn.close()
    briefing_data["id"] = briefing_id
    briefing_data["game_id"] = game_id
    return briefing_data


def get_player_briefing(turn: int, player_id: int, game_id: str) -> dict[str, Any] | None:
    """Get a player's briefing for a specific turn."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM player_briefings WHERE turn = ? AND player_id = ? AND game_id = ? AND is_npc = 0",
        (turn, player_id, game_id),
    )
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return _briefing_row_to_dict(row)


def get_npc_briefing(turn: int, npc_key: str, game_id: str) -> dict[str, Any] | None:
    """Get an NPC's briefing for a specific turn."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM player_briefings WHERE turn = ? AND npc_key = ? AND game_id = ? AND is_npc = 1",
        (turn, npc_key, game_id),
    )
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return _briefing_row_to_dict(row)


def _briefing_row_to_dict(row) -> dict[str, Any]:
    """Convert a player_briefings row from the database to a dict."""
    return {
        "id": row["id"],
        "turn": row["turn"],
        "player_id": row["player_id"],
        "npc_key": row["npc_key"],
        "is_npc": bool(row["is_npc"]),
        "briefing": row["briefing"],
        "choices": _safe_json_loads(row["choices"], []),
        "selected_action_id": row["selected_action_id"],
        "consequence_result": _safe_json_loads(row["consequence_result"], {}),
        "chosen_action_url": row["chosen_action_url"],
        "character_image_url": row["character_image_url"] if "character_image_url" in row.keys() else None,
        "personal_title": row["personal_title"] if "personal_title" in row.keys() else "",
        "image_prompt": row["image_prompt"] if "image_prompt" in row.keys() else "",
        "created_at": row["created_at"],
        "game_id": row["game_id"],
    }


def get_all_briefings_for_turn(turn: int, game_id: str) -> list[dict[str, Any]]:
    """Get all briefings (player + NPC) for a specific turn."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM player_briefings WHERE turn = ? AND game_id = ? ORDER BY is_npc, created_at",
        (turn, game_id),
    )
    rows = cursor.fetchall()
    conn.close()
    result = []
    for row in rows:
        result.append(_briefing_row_to_dict(row))
    return result


def delete_briefing(turn: int, npc_key: str, game_id: str) -> bool:
    """Delete an NPC briefing row for a specific turn.

    Used when a player inherits an NPC's role mid-game: the NPC's briefing is
    cloned into the player's slot, and the original NPC row is removed so the
    turn outcome resolves only the player's decision (no double-counting).
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "DELETE FROM player_briefings WHERE turn = ? AND npc_key = ? AND game_id = ? AND is_npc = 1",
        (turn, npc_key, game_id),
    )
    deleted = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return deleted


def update_briefing_choice(
    briefing_id: int,
    selected_action_id: str,
    consequence_result: dict[str, Any] | None,
    choices: list[dict[str, Any]] | None = None,
) -> bool:
    """Update a briefing with the player/NPC's choice.

    ``choices`` optionally rewrites the stored choices — used by the
    auto-select fallback to append the synthetic delay action so the
    selected id resolves for every consumer.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    if choices is not None:
        cursor.execute(
            "UPDATE player_briefings SET choices = ? WHERE id = ?",
            (json.dumps(choices, ensure_ascii=False), briefing_id),
        )
    cursor.execute(
        """UPDATE player_briefings
           SET selected_action_id = ?, consequence_result = ?
           WHERE id = ?""",
        (
            selected_action_id,
            json.dumps(consequence_result or {}, ensure_ascii=False),
            briefing_id,
        ),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def update_briefing_chosen_action_url(briefing_id: int, chosen_action_url: str | None) -> bool:
    """Store a chosen action image URL in a player's briefing."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE player_briefings SET chosen_action_url = ? WHERE id = ?",
        (chosen_action_url, briefing_id),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def update_briefing_character_image_url(briefing_id: int, character_image_url: str) -> bool:
    """Store the portrait generated for a player's briefing (used by turn videos)."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE player_briefings SET character_image_url = ? WHERE id = ?",
        (character_image_url, briefing_id),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def update_player_voice_ref(player_id: int, voice_ref: str) -> bool:
    """Store the preset speaker a player's character speaks with."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE player_profiles SET voice_ref = ? WHERE player_id = ?",
        (voice_ref, player_id),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def update_npc_voice_ref(npc_key: str, voice_ref: str) -> bool:
    """Store the preset speaker an NPC speaks with."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE npc_profiles SET voice_ref = ? WHERE npc_key = ?",
        (voice_ref, npc_key),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def get_players_who_need_to_choose(turn: int, game_id: str) -> list[dict[str, Any]]:
    """Get real players who haven't made their choice for the turn yet.

    Dead/spectator players are excluded so their (possibly stale, leftover
    from the death race) briefing doesn't block the turn outcome forever.
    Kicked players are excluded too: leave_game clears their profile's
    game_id, so the LEFT JOIN yields no profile row — requiring one keeps
    reminders and auto-selection away from people no longer in the game.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """SELECT pb.* FROM player_briefings pb
           LEFT JOIN player_profiles pp ON pp.player_id = pb.player_id AND pp.game_id = pb.game_id
           WHERE pb.turn = ? AND pb.game_id = ? AND pb.is_npc = 0 AND pb.selected_action_id IS NULL
             AND pp.player_id IS NOT NULL
             AND (pp.is_dead IS NULL OR pp.is_dead = 0)
             AND (pp.is_spectator IS NULL OR pp.is_spectator = 0)
           ORDER BY pb.created_at""",
        (turn, game_id),
    )
    rows = cursor.fetchall()
    conn.close()
    result = []
    for row in rows:
        result.append(
            {
                "id": row["id"],
                "turn": row["turn"],
                "player_id": row["player_id"],
                "briefing": row["briefing"],
                "choices": _safe_json_loads(row["choices"], []),
                "game_id": row["game_id"],
            }
        )
    return result


def update_game_turn_outcome(turn: int, combined_outcome: str, game_id: str) -> bool:
    """Update the combined outcome for a game turn after all choices are analyzed."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE game_turns SET combined_outcome = ? WHERE turn = ? AND game_id = ?",
        (combined_outcome, turn, game_id),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def update_game_turn_global_circumstances(turn: int, circumstances: str, game_id: str) -> bool:
    """Update global circumstances for a game turn."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE game_turns SET global_circumstances = ? WHERE turn = ? AND game_id = ?",
        (circumstances, turn, game_id),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


# ============== Mission Management ==============


def create_mission(mission_data: dict[str, Any], game_id: str) -> dict[str, Any] | None:
    """Create a mission for a game.

    Enforces one mission per game via the ``uq_game_mission`` unique index: if
    a concurrent caller already inserted a mission for this game, the INSERT
    is a no-op and the existing mission is returned instead.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """INSERT INTO game_missions
           (game_id, name, description, short_description, objectives, stage_progress, current_stage, total_stages, completed, archetype, seeds, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
           ON CONFLICT(game_id) DO NOTHING""",
        (
            game_id,
            mission_data["name"],
            mission_data["description"],
            mission_data.get("short_description", ""),
            json.dumps(mission_data.get("objectives", []), ensure_ascii=False),
            json.dumps(mission_data.get("stage_progress", {}), ensure_ascii=False),
            mission_data.get("current_stage", 1),
            mission_data.get("total_stages") or len(mission_data.get("objectives", []) or []) or 1,
            mission_data.get("archetype", ""),
            json.dumps(mission_data.get("seeds", {}), ensure_ascii=False),
            datetime.now().isoformat(),
        ),
    )
    mission_id = cursor.lastrowid
    conn.commit()
    conn.close()
    # lastrowid is None/0 when ON CONFLICT skipped the insert — fall back to
    # the latest mission for this game.
    return get_mission(mission_id or None, game_id=game_id)


def get_mission(mission_id: int | None, *, game_id: str) -> dict[str, Any] | None:
    """Get the latest mission for a game, or a specific mission by ID."""
    conn = get_db_connection()
    cursor = conn.cursor()
    if mission_id:
        cursor.execute(
            "SELECT * FROM game_missions WHERE id = ? AND game_id = ?",
            (mission_id, game_id),
        )
    else:
        cursor.execute(
            "SELECT * FROM game_missions WHERE game_id = ? ORDER BY created_at DESC LIMIT 1",
            (game_id,),
        )
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return normalize_mission(
        {
            "id": row["id"],
            "game_id": row["game_id"],
            "name": row["name"],
            "description": row["description"],
            "objectives": _safe_json_loads(row["objectives"], []),
            "stage_progress": _safe_json_loads(row["stage_progress"], {}),
            "current_stage": row["current_stage"],
            "total_stages": row["total_stages"],
            "completed": bool(row["completed"]),
            "created_at": row["created_at"],
            "archetype": row["archetype"] if "archetype" in row.keys() else "",
            "seeds": _safe_json_loads(row["seeds"], {}) if "seeds" in row.keys() else {},
            "short_description": row["short_description"] if "short_description" in row.keys() else "",
        }
    )


def update_mission_stage_progress(
    stage_progress: dict[str, Any],
    current_stage: int,
    game_id: str,
    completed: bool,
) -> bool:
    """Update stage progress for a mission."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """UPDATE game_missions
           SET stage_progress = ?, current_stage = ?, completed = ?
           WHERE game_id = ? AND id = (SELECT id FROM game_missions WHERE game_id = ? ORDER BY created_at DESC LIMIT 1)""",
        (
            json.dumps(stage_progress, ensure_ascii=False),
            current_stage,
            1 if completed else 0,
            game_id,
            game_id,
        ),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def mark_player_dead(player_id: int, game_id: str) -> bool:
    """Mark a player as dead (crew member died)."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """UPDATE player_profiles
           SET is_dead = 1, is_spectator = 1
           WHERE player_id = ? AND game_id = ?""",
        (player_id, game_id),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def set_player_wound_severity(player_id: int, game_id: str, severity: str | None) -> bool:
    """Set a player's wound severity. None means fully healed / healthy."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """UPDATE player_profiles
           SET wound_severity = ?
           WHERE player_id = ? AND game_id = ?""",
        (severity, player_id, game_id),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def set_npc_wound_severity(npc_key: str, severity: str | None) -> bool:
    """Set an NPC's wound severity. None means fully healed / healthy."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE npc_profiles SET wound_severity = ? WHERE npc_key = ?",
        (severity, npc_key),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def adjust_npc_loyalty(npc_key: str, delta: int) -> int:
    """Shift an NPC's loyalty by delta, clamped to [0, 100].

    Returns the new loyalty value. Loyalty is code-owned state adjusted
    every turn by game_rules.compute_loyalty_change; the LLM never writes it.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT loyalty FROM npc_profiles WHERE npc_key = ?", (npc_key,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return 0
    current = row["loyalty"] if row["loyalty"] is not None else 70
    new_value = max(0, min(100, int(current) + delta))
    cursor.execute(
        "UPDATE npc_profiles SET loyalty = ? WHERE npc_key = ?",
        (new_value, npc_key),
    )
    conn.commit()
    conn.close()
    return new_value


def get_dead_players(game_id: str) -> list[int]:
    """Get IDs of dead players in a game (spectators)."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT player_id FROM player_profiles WHERE game_id = ? AND is_dead = 1",
        (game_id,),
    )
    rows = cursor.fetchall()
    conn.close()
    return [row["player_id"] for row in rows]


def get_live_players(game_id: str) -> list[int]:
    """Get IDs of live (non-dead, non-spectator) players in a game."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT player_id FROM player_profiles WHERE game_id = ? AND (is_dead IS NULL OR is_dead = 0)",
        (game_id,),
    )
    rows = cursor.fetchall()
    conn.close()
    return [row["player_id"] for row in rows]


def revive_player(player_id: int) -> bool:
    """Revive a dead player (rejoin game in new role)."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE player_profiles SET is_dead = 0, is_spectator = 0 WHERE player_id = ?",
        (player_id,),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


# ============== Game Reset / Regeneration ==============


def delete_game_state_for_game(game_id: str) -> bool:
    """Delete game_state rows for a specific game."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM game_state WHERE game_id = ?", (game_id,))
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted > 0


def reset_game_state_to_turn1(game_id: str) -> dict[str, Any]:
    """Reset game state back to turn 1 with a pristine ship and doom clock."""
    _ensure_game_state(game_id)
    return update_game_state(
        1,
        "active",
        True,
        hull_integrity=100,
        shields=100,
        systems_offline=[],
        threat_level=0,
        game_id=game_id,
    )


def delete_game_turn(turn: int, game_id: str) -> bool:
    """Delete a specific game turn."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM game_turns WHERE turn = ? AND game_id = ?", (turn, game_id))
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted > 0


def delete_all_game_turns(game_id: str) -> int:
    """Delete all game turns for a specific game. Returns count deleted."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM game_turns WHERE game_id = ?", (game_id,))
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted


def delete_player_briefings_for_turn(turn: int, game_id: str) -> int:
    """Delete all briefings (player + NPC) for a specific game turn."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM player_briefings WHERE turn = ? AND game_id = ?", (turn, game_id))
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted


def delete_all_player_briefings(game_id: str) -> int:
    """Delete all player briefings for a game."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM player_briefings WHERE game_id = ?", (game_id,))
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted


def delete_player_actions_for_turn(turn: int, game_id: str) -> int:
    """Delete player actions for a specific turn.

    This is tricky because player_actions doesn't have a game_id column.
    We find actions by matching player_ids who belong to this game.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """DELETE FROM player_actions WHERE turn = ? AND player_id IN (
            SELECT player_id FROM player_profiles WHERE game_id = ?
        )""",
        (turn, game_id),
    )
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted


def delete_all_player_actions(game_id: str) -> int:
    """Delete all player actions for a game."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """DELETE FROM player_actions WHERE player_id IN (
            SELECT player_id FROM player_profiles WHERE game_id = ?
        )""",
        (game_id,),
    )
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted


def delete_all_game_messages(game_id: str) -> int:
    """Delete all game messages for players in a game."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """DELETE FROM game_messages WHERE player_id IN (
            SELECT player_id FROM player_profiles WHERE game_id = ?
        )""",
        (game_id,),
    )
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted


def clear_game_started(game_id: str) -> bool:
    """Mark the game as not started anymore."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE games SET started = 0, started_at = NULL WHERE game_id = ?",
        (game_id,),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def delete_mission(game_id: str) -> bool:
    """Delete the mission for a game."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM game_missions WHERE game_id = ?", (game_id,))
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted > 0


def get_onboarding_count_in_game(game_id: str) -> int:
    """Count players who started onboarding but haven't completed it for a game.

    The game_id is stored in the onboarding_sessions.answers JSON as key "-1".
    We count distinct player_ids with completed=0 whose answers match the game.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """SELECT COUNT(DISTINCT player_id) as cnt
               FROM onboarding_sessions
               WHERE completed = 0
                 AND json_extract(answers, '$."-1"') = ?""",
            (game_id,),
        )
        row = cursor.fetchone()
        return row["cnt"] if row else 0
    except Exception as e:
        logger.error(f"Failed to count onboarding players for game {game_id}: {e}", exc_info=True)
        return 0
    finally:
        conn.close()


def get_onboarding_player_ids_in_game(game_id: str) -> list[int]:
    """Get player IDs who started onboarding but haven't completed it for a game.

    The game_id is stored in the onboarding_sessions.answers JSON as key "-1".
    Returns distinct player_ids with completed=0 whose answers match the game.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """SELECT DISTINCT player_id
               FROM onboarding_sessions
               WHERE completed = 0
                 AND json_extract(answers, '$."-1"') = ?""",
            (game_id,),
        )
        rows = cursor.fetchall()
        return [row["player_id"] for row in rows]
    except Exception as e:
        logger.error(f"Failed to get onboarding player ids for game {game_id}: {e}", exc_info=True)
        return []
    finally:
        conn.close()


def delete_game_images(game_id: str) -> int:
    """Delete all images associated with a game (splash, bridge, etc.),
    but preserve loading images since they are shared."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM game_images WHERE game_id = ? AND type != 'loading'", (game_id,))
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted


# ── Generation job tracking (resumable turn generation) ────────────────
# A generation job marks a start/continue run as in_progress so that an
# interrupted run (process killed mid-generation) can be detected and
# resumed on the next startup. Status lifecycle:
#   in_progress -> done | failed

JOB_IN_PROGRESS = "in_progress"
JOB_DONE = "done"
JOB_FAILED = "failed"


def _generation_job_row_to_dict(row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "game_id": row["game_id"],
        "turn": row["turn"],
        "job_type": row["job_type"],
        "status": row["status"],
        "current_step": row["current_step"],
        "started_at": row["started_at"],
        "updated_at": row["updated_at"],
        "finished_at": row["finished_at"],
        "error": row["error"],
    }


def start_generation_job(game_id: str, turn: int, job_type: str) -> dict[str, Any]:
    """Record that a generation job has started (status=in_progress)."""
    now = datetime.now().isoformat()
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """INSERT INTO generation_jobs
           (game_id, turn, job_type, status, current_step, started_at, updated_at)
           VALUES (?, ?, ?, ?, '', ?, ?)""",
        (game_id, turn, job_type, JOB_IN_PROGRESS, now, now),
    )
    job_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return {"id": job_id, "game_id": game_id, "turn": turn, "job_type": job_type, "status": JOB_IN_PROGRESS, "current_step": "", "started_at": now, "updated_at": now, "finished_at": None, "error": ""}


def update_generation_job_step(job_id: int, step: str) -> bool:
    """Advance the recorded current_step of an in_progress job (checkpoint)."""
    now = datetime.now().isoformat()
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE generation_jobs SET current_step = ?, updated_at = ? WHERE id = ? AND status = ?",
        (step, now, job_id, JOB_IN_PROGRESS),
    )
    changed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return changed


def complete_generation_job(job_id: int) -> bool:
    """Mark a generation job as done."""
    now = datetime.now().isoformat()
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE generation_jobs SET status = ?, updated_at = ?, finished_at = ? WHERE id = ?",
        (JOB_DONE, now, now, job_id),
    )
    changed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return changed


def fail_generation_job(job_id: int, error: str) -> bool:
    """Mark a generation job as failed with an error message."""
    now = datetime.now().isoformat()
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE generation_jobs SET status = ?, error = ?, updated_at = ?, finished_at = ? WHERE id = ?",
        (JOB_FAILED, error, now, now, job_id),
    )
    changed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return changed


def get_active_generation_job(game_id: str) -> dict[str, Any] | None:
    """Return the in_progress generation job for a game, if any (lock check)."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM generation_jobs WHERE game_id = ? AND status = ? ORDER BY id DESC LIMIT 1",
        (game_id, JOB_IN_PROGRESS),
    )
    row = cursor.fetchone()
    conn.close()
    return _generation_job_row_to_dict(row) if row else None


def get_in_progress_generation_jobs() -> list[dict[str, Any]]:
    """Return all in_progress generation jobs (used by the startup sweep)."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM generation_jobs WHERE status = ? ORDER BY started_at ASC",
        (JOB_IN_PROGRESS,),
    )
    rows = cursor.fetchall()
    conn.close()
    return [_generation_job_row_to_dict(row) for row in rows]


# ---------------------------------------------------------------------------
# Generation events — structured mirror of the detailed LLM/ComfyUI file logs
# (see migration 25). Written by logging_utils, read by game-analyzer.
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fts_sync(conn: sqlite3.Connection, event_id: int) -> None:
    """Re-index one event row: FTS content = request + response text."""
    row = conn.execute(
        "SELECT request_text, response_text FROM generation_events WHERE id = ?",
        (event_id,),
    ).fetchone()
    if row is None:
        return
    conn.execute("DELETE FROM generation_events_fts WHERE rowid = ?", (event_id,))
    text = "\n".join(part for part in (row["request_text"], row["response_text"]) if part)
    if text:
        conn.execute(
            "INSERT INTO generation_events_fts(rowid, content) VALUES (?, ?)",
            (event_id, text),
        )


def record_generation_request(
    *,
    log_file: str,
    game_id: str,
    player_id: str,
    turn: int,
    kind: str,
    stage: str,
    backend: str,
    content: str,
    model: str = "",
    params: str = "",
    ts: str | None = None,
) -> None:
    """Insert or refresh the request half of a generation event.

    Keyed by log_file (the filename stem shared by the request/response file
    pair), so a retry overwrites the previous attempt and bumps ``attempts`` —
    the same semantics the file logs have. ``ts`` overrides the timestamp
    (used by the backfill importer, which takes it from file mtime).
    """
    now = ts or _utc_now_iso()
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO generation_events
                (log_file, game_id, player_id, turn, kind, stage, backend,
                 request_at, request_text, model, params, status, attempts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 1)
            ON CONFLICT(log_file) DO UPDATE SET
                request_at = excluded.request_at,
                request_text = excluded.request_text,
                model = excluded.model,
                params = excluded.params,
                stage = excluded.stage,
                status = 'pending',
                response_at = NULL,
                response_text = '',
                finish_reason = '',
                usage = '',
                image_url = '',
                attempts = generation_events.attempts + 1
            """,
            (log_file, game_id, player_id, turn, kind, stage, backend, now, content, model, params),
        )
        event_id = cursor.execute(
            "SELECT id FROM generation_events WHERE log_file = ?", (log_file,)
        ).fetchone()[0]
        _fts_sync(conn, event_id)
        conn.commit()
    finally:
        conn.close()


def record_generation_response(
    *,
    log_file: str,
    game_id: str,
    player_id: str,
    turn: int,
    kind: str,
    stage: str,
    backend: str,
    content: str,
    model: str = "",
    params: str = "",
    finish_reason: str = "",
    usage: str = "",
    image_url: str = "",
    status: str = "ok",
    ts: str | None = None,
) -> None:
    """Fill in the response half of a generation event (matches by log_file).

    If the matching request row is missing (should not happen, but the file
    logs allow the same), a minimal row is created. ``ts`` overrides the
    timestamp (used by the backfill importer).
    """
    now = ts or _utc_now_iso()
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE generation_events SET
                response_at = ?, response_text = ?, finish_reason = ?,
                usage = ?, image_url = ?, status = ?,
                model = CASE WHEN ? != '' THEN ? ELSE model END,
                params = CASE WHEN ? != '' THEN ? ELSE params END
            WHERE log_file = ?
            """,
            (now, content, finish_reason, usage, image_url, status,
             model, model, params, params, log_file),
        )
        if cursor.rowcount == 0:
            cursor.execute(
                """
                INSERT INTO generation_events
                    (log_file, game_id, player_id, turn, kind, stage, backend,
                     response_at, response_text, model, params, finish_reason,
                     usage, image_url, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (log_file, game_id, player_id, turn, kind, stage, backend, now,
                 content, model, params, finish_reason, usage, image_url, status),
            )
        event_id = cursor.execute(
            "SELECT id FROM generation_events WHERE log_file = ?", (log_file,)
        ).fetchone()[0]
        _fts_sync(conn, event_id)
        conn.commit()
    finally:
        conn.close()


def _generation_event_row_to_dict(row) -> dict[str, Any]:
    return dict(row)


def generation_event_exists(log_file: str) -> bool:
    """True if an event row already exists for this log filename stem."""
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT 1 FROM generation_events WHERE log_file = ?", (log_file,)
        ).fetchone()
    finally:
        conn.close()
    return row is not None


def generation_event_has_response(log_file: str) -> bool:
    """True if the event for this stem already has its response half."""
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT 1 FROM generation_events WHERE log_file = ? AND response_at IS NOT NULL",
            (log_file,),
        ).fetchone()
    finally:
        conn.close()
    return row is not None


def list_generation_events(
    *,
    game_id: str,
    player_id: str | None = None,
    turn: int | None = None,
    kinds: list[str] | None = None,
    backend: str | None = None,
    limit: int = 2000,
) -> list[dict[str, Any]]:
    """List generation events for a game, optionally filtered."""
    sql = "SELECT * FROM generation_events WHERE game_id = ?"
    args: list[Any] = [game_id]
    if player_id is not None:
        sql += " AND player_id = ?"
        args.append(player_id)
    if turn is not None:
        sql += " AND turn = ?"
        args.append(turn)
    if kinds is not None:
        sql += f" AND kind IN ({','.join('?' * len(kinds))})"
        args.extend(kinds)
    if backend is not None:
        sql += " AND backend = ?"
        args.append(backend)
    sql += " ORDER BY id ASC LIMIT ?"
    args.append(limit)
    conn = get_db_connection()
    try:
        rows = conn.execute(sql, args).fetchall()
    finally:
        conn.close()
    return [_generation_event_row_to_dict(row) for row in rows]


def get_generation_events_by_ids(ids: list[int]) -> list[dict[str, Any]]:
    """Fetch events by id (used for the node detail chain)."""
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    conn = get_db_connection()
    try:
        rows = conn.execute(
            f"SELECT * FROM generation_events WHERE id IN ({placeholders}) ORDER BY id ASC",
            ids,
        ).fetchall()
    finally:
        conn.close()
    return [_generation_event_row_to_dict(row) for row in rows]


def search_generation_events(
    query: str,
    *,
    game_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Full-text search over event request/response text.

    Uses the FTS5 index with prefix matching; falls back to a LIKE substring
    scan when FTS finds nothing (e.g. the query is a mid-word fragment).
    """
    tokens = [t for t in query.replace('"', " ").split() if t]
    results: list[dict[str, Any]] = []
    conn = get_db_connection()
    try:
        if tokens:
            match_expr = " ".join(f'"{t}"*' for t in tokens)
            sql = """
                SELECT e.id, e.game_id, e.player_id, e.turn, e.kind, e.stage,
                       e.backend, e.status, e.request_at, e.response_at,
                       snippet(generation_events_fts, 0, '[', ']', '…', 14) AS snippet
                FROM generation_events_fts f
                JOIN generation_events e ON e.id = f.rowid
                WHERE generation_events_fts MATCH ?
            """
            args: list[Any] = [match_expr]
            if game_id:
                sql += " AND e.game_id = ?"
                args.append(game_id)
            sql += " ORDER BY e.id DESC LIMIT ?"
            args.append(limit)
            results = [dict(r) for r in conn.execute(sql, args).fetchall()]
        if not results:
            sql = """
                SELECT e.id, e.game_id, e.player_id, e.turn, e.kind, e.stage,
                       e.backend, e.status, e.request_at, e.response_at,
                       substr(CASE WHEN instr(e.request_text, ?) > 0
                              THEN e.request_text ELSE e.response_text END,
                              max(1, instr(CASE WHEN instr(e.request_text, ?) > 0
                              THEN e.request_text ELSE e.response_text END, ?) - 120),
                              320) AS snippet
                FROM generation_events e
                WHERE (e.request_text LIKE ? OR e.response_text LIKE ?)
            """
            like = f"%{query}%"
            args = [query, query, query, like, like]
            if game_id:
                sql += " AND e.game_id = ?"
                args.append(game_id)
            sql += " ORDER BY e.id DESC LIMIT ?"
            args.append(limit)
            results = [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()
    return results
