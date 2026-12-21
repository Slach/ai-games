
# AI Games

## Technology Stack

- **Python** - Primary backend language for game logic and AI integration
- **TypeScript** - Frontend and client-side development for Telegram Mini App

### Python Code Style

- **All imports must be at the top of the file.** Never place `import` or
  `from ... import` statements inside functions, methods, `if` blocks,
  `try/except` blocks, or any other conditional/local scope. This ensures
  clarity, consistency, and avoids hidden import paths that make code harder
  to read and debug.

- **Use actual UTF-8 characters, not `\uXXXX` escape sequences.** Never write
  `\u041a\u043e\u0440\u043f\u0443\u0441` — write `Корпус` directly.
  Unicode escapes make source files unreadable and harder to maintain.
  Python handles UTF-8 source files natively; there is no technical reason to
  use escape sequences.

### AI Systems

- **OpenAI API** - For model-driven game master functionality. Currently
  implemented and handling game state management, narrative progression,
  NPC dialogue generation, and content prompt generation via OpenAI API.

### Content Generation

- **[ComfyUI](https://github.com/comfyanonymous/ComfyUI)** - GPU-accelerated
  content generation backend for images, videos, and comics.
  Called directly via HTTP API.

- **[Baku](https://github.com/anomalyco/baku) + [Physika](https://github.com/voyager-so/physika)**
  - headless Blender 5.3 for agents with rigid-body and destruction bakes,
  as the `baku` compose service (see [baku](#baku)). Nothing calls it from
  the game code yet.

- **[Qwen3-TTS](https://github.com/QwenLM/Qwen3-TTS)** - speech for the turn
  videos, as the `tts` compose service (see [tts](#tts)). Called by
  game-server over HTTP (`tts_client.py`).

## Deployment

- Always use PYTHONDONTWRITEBYTECODE=1 for running python code
- The system will be deployed using docker compose
- ComfyUI running as a service that can be called by the Python code to
  generate content on demand.

## Important Rules

- **LLM prompts go in `prompts.py`.** All system prompts, user prompts,
  character proposal generation, outcome generation, NPC dialogue, and daily
  briefings must be defined in `game-server/prompts.py`. Never embed
  prompt strings in handlers, routers, or other modules.

- **Use `language.py` constants, never raw strings.** Never compare against
  `== 'ru'` or `== 'en'` directly — always import and use `LANGUAGE_RU` /
  `LANGUAGE_EN` from `telegram-bot/language.py` (or `game-server/language.py`
  depending on the service). This keeps locale checks consistent and
  grep-friendly.

- **Fix causes, not symptoms.** Never add workarounds, post-processing, or
  data-cleaning functions that paper over incorrect output from an upstream
  source (LLM, external API, etc.). Instead, fix the upstream — correct the
  prompt, fix the API caller, or adjust the data format at the source. A
  `_clean_*` or `_sanitize_*` shim means you chose to treat the symptom
  instead of the disease.

- **Never swallow exceptions silently.** This includes:
  - `contextlib.suppress(...)` — silently swallows errors and makes debugging impossible.
  - `except Exception: pass` / `except KeyError: pass` — same effect, same problem.
  Always use explicit `try`/`except` blocks with at minimum `logger.warning(..., exc_info=True)`.
  If an exception is genuinely harmless (e.g. `.pop()` on a key that may not exist),
  either check with `.get()` first or add a comment explaining why the log is omitted.

- **Every `logger.error(...)` must include a stacktrace.** Never log an
  error without showing where it came from:
  - Inside `except` blocks: add `exc_info=True` to include the exception traceback.
  - Outside `except` blocks (logical errors, validation failures): add
    `stack_info=True` to print the current call stack.
  - When logging a saved exception after retries: pass `exc_info=<variable>`
    with the saved exception object.

- Avoid over-engineering. Only make changes that are directly requested or clearly necessary. Keep solutions
simple and focused.

- Don't add features, refactor code, or make "improvements" beyond what was asked. A bug fix doesn't need surrounding code cleaned up.
A simple feature doesn't need extra configurability. Don't add docstrings,
comments, or type annotations to code you didn't change. Only add comments where the logic isn't self-
evident.

- Don't add error handling, fallbacks, or validation for scenarios that can't happen. Trust internal code and
framework guarantees. Only validate at system boundaries (user input, external APIs).
Don't use feature flags or backwards-compatibility shims when you can just change the code.

- Don't create helpers, utilities, or abstractions for one-time operations. Don't design for hypothetical
future requirements. The right amount of complexity is the minimum needed for the current task—three similar
lines of code is better than a premature abstraction.

- Avoid backwards-compatibility hacks like renaming unused _vars, re-exporting types, adding // removed
comments for removed code, etc. If you are certain that something is unused, you can delete it completely.

- **llama.cpp is an external service** - Do not add llama.cpp service to
  docker-compose.yaml. It's already running on the spark-network.

- **spark-network is external** - The Docker network `spark-network` is
  created externally. Do not try to create it in docker-compose.

- **Use health checks** - Always use `condition: service_healthy` for
  service dependencies when possible.

- **game-scheduler for debugging** - The `game-scheduler` scheduler can be run
  manually with `docker compose run --rm game-scheduler` for local debugging
  without Telegram bot.

- **Renaming files** - Always use `git mv <old> <new>` instead of `mv` +
  `git rm` to preserve file history.

- **Database schema changes** — All changes to `database.py` must be done
  through the `MIGRATIONS` list. Never add columns directly to `CREATE TABLE`
  statements — only add them via a new migration entry. This keeps existing
  databases in sync with fresh ones. See comment at the `MIGRATIONS`
  definition for the rationale.

- **`game_id` is always passed explicitly, never defaulted.** Never give
  `game_id` a default value — no `game_id: str = "default_game"` (or any
  other default) in a function signature, and no `Query("default_game")`
  default on an endpoint. Every function that takes `game_id` and every
  call site (bot, scheduler, internal) must pass it explicitly,
  positionally or as a keyword argument. A silent `default_game` default
  once routed a player's action to the wrong game's turn: the bot fetched
  the current turn for `default_game` (a stale, completed game) but
  submitted the action for the player's real game — 404 "No active game
  turn". The only legitimate use of the literal `"default_game"` is
  seeding it in `init_db()`. Loading/splash images use a global pool
  under `game_id="all"`, not `"default_game"`. When a
  `game_id` parameter would otherwise sit after an optional parameter,
  make it keyword-only (`*, game_id: str`) instead of reordering — this
  keeps existing positional callers valid.

- **Format datetime with `strftime`, never string concatenation.**
  When displaying a datetime with a timezone label, use `dt.strftime("%Y-%m-%d %H:%M %Z")` —
  `%Z` produces `UTC`, `MSK`, etc. directly from the `tzinfo` object.
  Never do `strftime(...) + " UTC"` or any other manual timezone string concatenation —
  it hardcodes a timezone that may be wrong and defeats the purpose of being timezone-aware.

- **Never log full LLM/ComfyUI payloads to the main log.** Every
  LLM and ComfyUI call writes its full request/response to a dedicated
  file in `logs/` via `logging_utils.write_llm_log` /
  `logging_utils.write_comfyui_log` (named by game/player/turn/kind). The
  main log stream must contain only compact one-liners — never prompt
  text, never workflow JSON, never raw API response bodies. When adding a
  new LLM or image-generation call site, pass `kind` / `game_id` /
  `player_id` / `turn` through to `generate_image` or the `GameServer`
  method so the detailed log file is named correctly; do not add
  `logger.info(json.dumps(...))` for workflow or prompt content.

- **Language model.** Server-side logging is always in English. Telegram UI
  messages use the player's stored language preference (`player_store.py`).
  Game content (narrative, NPC dialogue) uses the language set when the game
  was created. There is no "bot language" or "game language" env var —
  language is always determined per-player or per-game.

## Useful Commands

### Apply code changes without wiping data (mutations, business logic, etc.)

Stops only the target containers (preserving DB volumes and ComfyUI outputs),
rebuilds them from the current source, and starts fresh containers.

```bash
docker compose --progress=plain stop telegram-bot game-scheduler game-server --timeout=1 && docker compose --progress=plain up -d --force-recreate telegram-bot game-scheduler game-server
```

These three services run from a bind mount, so the recreate above picks up
new code. `tts` copies its code into the image — after changing it, rebuild:
`docker compose up -d --build --force-recreate tts`.

### Full wipe — destroy all game data, ComfyUI outputs, and rebuild from scratch

```bash
docker compose down \
  && rm -rfv ./*/*.db \
  && rm -rf ./logs/*.log \
  && rm -fv ./comfyui/output/*_.png \
  && docker compose up -d --build
```

After running this, you must generate a new turn via Telegram:
`/gm_start <game_id>` (first turn) then `/gm_continue <game_id>`
for subsequent turns, since all sessions/game state is deleted.

### Reading service logs (three tiers — use the right one)

Logs live in **three places** with different granularity. When debugging an
event, pick the source that actually contains what you need:

1. **`docker compose logs`** — container stdout, **only since the last
   container restart**. Fine for live/recent activity, but useless for
   anything older than the last `up --force-recreate` (game creation, NPC
   creation, events from previous days).

   ```bash
   docker compose logs -t > /tmp/compose.logs             # all services, dump to file
   docker compose logs -t telegram-bot | grep cmd_team    # one service, filtered
   ```

2. **Daily `YYYY-MM-DD.log` files in `logs/`** — each service mirrors its
   full log to a date-stamped file in the shared `logs/` directory (mounted
   as a Docker volume). These **survive restarts and span days**:

   - `logs/game-server-YYYY-MM-DD.log`
   - `logs/game-scheduler-YYYY-MM-DD.log`
   - `logs/telegram-bot-YYYY-MM-DD.log`
   - ComfyUI: `comfyui/user/comfyui.log` (current) plus `comfyui.prev.log`,
     `comfyui.prev2.log` (rotated)

   The main log contains only **compact one-liners** for LLM and ComfyUI
   calls — no request bodies, no prompt text, no workflow JSON.

   ```bash
   # Search one service's full history for a specific day
   grep -nE "cmd_team|NPC_AVATAR|1553177251" logs/game-server-2026-07-06.log
   # All services, today's files, errors only
   grep -Hn "ERROR" logs/*"$(date +%F)".log
   ```

3. **Detailed request/response files in `logs/`** — every LLM and ComfyUI
   call writes its full payload to a dedicated file. These are named by
   context (game, player, turn, kind) so you can trace exactly which call
   produced what:

   - LLM:
     `logs/game_{game_id}_player{player_id}_turn{tN}_{kind}_llm_request.log`
     `logs/game_{game_id}_player{player_id}_turn{tN}_{kind}_llm_response.log`
   - ComfyUI:
     `logs/game_{game_id}_player{player_id}_turn{tN}_{kind}_comfyui_request.log`
     `logs/game_{game_id}_player{player_id}_turn{tN}_{kind}_comfyui_response.log`
   - TTS (written by game-server for every `tts` service call):
     `logs/game_{game_id}_player{player_id}_turn{tN}_{kind}_tts_request.log`
     `logs/game_{game_id}_player{player_id}_turn{tN}_{kind}_tts_response.log`

   The `kind` reflects the purpose: `avatar`, `npc_avatar`, `bridge`,
   `scene`, `outcome`, `player_action`, `loading`, `splash`,
   `character_scene`, `player_briefing`, etc. The turn videos add
   `turn_storyboard` (LLM), `voice_design`, `voice_scene` and
   `voice_outcome` (TTS).

   ComfyUI request files contain the full prompt text AND workflow JSON.
   ComfyUI response files contain the generated image URL and prompt ID.
   LLM files contain the full system/user prompts and raw API responses.
   TTS request files contain the spoken lines with their speaker and emotion
   (or, for `voice_design`, the narrator's voice description); the audio
   itself is not logged.

   ```bash
   # Find all ComfyUI requests for game c39q8a
   ls logs/game_c39q8a_*_comfyui_request.log
   # See what prompt produced a specific NPC avatar
   head -20 logs/game_c39q8a_player*none_turn*t0_npc_avatar_comfyui_request.log
   # Count how many LLM calls happened for turn 3
   ls logs/game_*_player*_turn*t3_*_llm_request.log | wc -l
   ```

Rule of thumb: first locate the event's compact entry in the daily `.log`
file (fast grep for game/player/turn), then open the matching detailed
request/response file for the full payload. `docker compose logs` is only
useful for live tailing.

### Run tests

Activate the virtual environment and use `unittest` from `game-server/`:

```bash
cd game-server && ../.venv/bin/python -m unittest discover -s tests
```

Or run specific test modules:

```bash
cd game-server && ../.venv/bin/python -m unittest tests.test_game_rules tests.test_mission_db
```

`telegram-bot/` has the same layout. The `-t .` is required: without it
unittest imports test modules as top-level files and skips
`tests/__init__.py`, which redirects `PLAYER_STATE_DB` and root logging
before `bot.py` (with its container-oriented module-level side effects)
gets imported:

```bash
cd telegram-bot && ../.venv/bin/python -m unittest discover -s tests -t .
```

`game-scheduler/` has the same layout and also requires `-t .`: its
`tests/__init__.py` redirects `FileHandler` paths (the `logs/` dir is
owned by the container) before `main.py` gets imported:

```bash
cd game-scheduler && ../.venv/bin/python -m unittest discover -s tests -t .
```

`game-analyzer/backend` (same layout, also needs `-t .`):

```bash
cd game-analyzer/backend && ../../.venv/bin/python -m unittest discover -s tests -t .
```

The `baku` bridge (`baku/app`, same layout; fake CLIs, so no GPU or image):

```bash
cd baku/app && ../../.venv/bin/python -m unittest discover -s tests -t .
```

The `tts` service (`tts/`, same layout; its `tests/__init__.py` stubs torch
and qwen_tts, which exist only in the Docker image):

```bash
cd tts && ../.venv/bin/python -m unittest discover -s tests -t .
```

## game-analyzer

Web UI (FastAPI + Svelte/SvelteFlow, http://127.0.0.1:8002) that renders a
game's full generation pipeline as an expandable node graph. Read-only over
`game-server/game_server.db`, `telegram-bot/player_states.db` and
`comfyui/files/` (mounted ro in docker-compose).

Its data source is the `generation_events` table (migration 25) — a structured
mirror of the detailed file logs, written from `logging_utils.write_llm_log` /
`write_comfyui_log` right next to the file itself, plus an FTS5 index
(`generation_events_fts`). File logs remain unchanged and authoritative.

Legacy files (everything generated before the table existed) are imported
once via `POST /admin/import-log-events` on game-server (the analyzer's
"Import legacy logs" button calls it through `/api/import-logs`). The
importer is idempotent — it skips files whose stem already has an event row.

## baku

Headless Blender 5.3 for agents ([Baku](https://github.com/anomalyco/baku):
Psychoscript, snapshots, render) with [Physika](https://github.com/voyager-so/physika)
rigid-body and destruction bakes. It is its own compose service (`baku`,
http://127.0.0.1:8093) built from `baku/Dockerfile.spark`; no other service
imports it, and nothing in the game code calls it yet. Both projects are
GPL-3.0-or-later, which is one more reason it stays a separate image.

Neither ships linux/arm64 builds, so the image builds every native piece from
pinned sources:

- `libbaku` — Blender without Python, by baku's own `tools/build-blender.sh`
  over Blender's official `lib/linux_arm64` precompiled libraries;
- `/opt/blender` — stock Blender with Python, for the Physika add-on, from the
  same source archive and libraries (the shim patch reverted: it only builds
  without Python);
- `ba`, `ba-daemon` — the Rust workspace;
- `/opt/physika` — the Physika wheel, with `baku/patches/physika-linux-arm64.patch`
  adding the `linux-arm64` target.

The first build takes about half an hour on the GB10 (`docker compose build
baku`, 12 jobs); later ones reuse the layer cache. The container runs as the
host user (`UID`/`GID`), because `ba` insists on owning its shader cache. Pins (`BAKU_COMMIT`, `PHYSIKA_COMMIT`,
`BLENDER_LIBS_COMMIT`) are `ARG`s at the top of the Dockerfile.

The bridge (`baku/app/main.py`) runs the real CLIs in `/files`, which is
`./baku/files/` on the host. Every answer is
`{exit_code, stdout, stderr, duration_ms}`; `stdout` is parsed JSON when the
CLI printed one.

- `POST /ba` `{session, args, stdin?, timeout_ms?}` — `ba --session <session>
  <args>`. A script for `ba script -` travels in `stdin`.
- `POST /physika` `{args}` — `physika <args>` (`bake`, `preview`, `doctor`,
  `inspect`; add `--json`).
- `POST /blender` `{script, blend?, args?}` — runs the Python script in the
  Blender that carries the Physika add-on; `blend` is the `.blend` to open and
  `args` are the script's own. This is where Physika effects are declared
  (`v.fracture`, `v.debris`).

Baku edits and renders; Physika bakes what Baku saved. A destruction shot is
`/ba` building the scene and saving `shot.blend`, `/blender` declaring the
fracture, `/physika` baking `shot.baked.blend`, then `/ba` opening the baked
file and rendering it. Physika writes the motion to F-curves and leaves the
rigid body world behind, which Baku's GPU renders refuse as an unbaked cache:
call `bpy.ops.rigidbody.world_remove()` after `session.open`. A session keeps
its scene between calls, so start a new shot with `session.reset`.
`baku/files/cross-pipeline/cross.py` runs the whole loop against the bridge. Paths outside `/files`, `ba update` and the flags
that move the runtime or the install prefix are refused.

## tts

Qwen3-TTS speech service for the turn videos (`tts/Dockerfile.spark`,
http://127.0.0.1:8095, its own Python environment). It is deliberately not a
ComfyUI custom node: `qwen-tts` pins `transformers==4.57.3`, and that pin must
not leak into the ComfyUI image that renders the pictures.

Three models stay loaded, pulled into the shared HuggingFace cache on the
first start (about 13 GB):

- `Qwen3-TTS-12Hz-1.7B-CustomVoice` speaks the characters with its nine preset
  speakers; the `instruct` of a line is its emotion.
- `Qwen3-TTS-12Hz-1.7B-VoiceDesign` creates a voice from a description. Only
  the narrator's voice is made this way — one per language.
- `Qwen3-TTS-12Hz-1.7B-Base` clones a designed voice for every later line.

The characters are preset speakers because emotion lives in the model, not in
a designed voice: a voice designed at several emotions is a different person
each time (measured median pitch jumps by up to an octave), a preset speaker
stays recognisable.

Known limit: Qwen3-TTS sometimes misplaces the lexical stress of a Russian
word, and the text cannot correct it. A stress mark on the vowel (U+0301) or
a capital letter in its place breaks the line instead (measured by ASR: word
intelligibility falls from 99% to 37–60%). Lines go to the service as they
are written.

- `GET /health` — 200 once the models are loaded.
- `POST /tts/design` `{text, language, instruct, save_as}` — creates the
  reference clip of a voice, stored as `/voices/<save_as>.wav` + `.txt`
  (`./tts/voices/` on the host).
- `POST /tts/lines` `{language, items: [{id, text, voice | speaker, instruct?}]}`
  — speaks the lines in one call; answers
  `{sample_rate, items: [{id, duration, wav_base64}]}`. An item names either a
  stored `voice` (cloned) or a preset `speaker` with an optional `instruct`.
  Every line comes leveled into a window of speech level (`LINE_LEVEL_DB`):
  an emotion can make a line a whisper, and next to its neighbours a whisper
  is lost. Inside the window the model's dynamics are kept.

## Turn videos

Two slideshow videos per turn, built by game-server from the pictures the
turn already has (`video_builder.py`, ffmpeg in the game-server image):

- **scene** — at turn start: the setting read by the narrator, then the crew
  dialogue (`game_turns.crew_dialogues`), every line voiced and shown on the
  speaker's picture.
- **outcome** — at turn end: one captioned shot per action, then the LLM
  storyboard of spoken reactions (`turn_storyboard`), then deaths and the
  finale, read by the narrator.

Lines and narration are voiced, actions are only subtitled. A character speaks
with one preset speaker for the whole game (`voice_ref` on the profile tables,
picked by `tts_client.pick_speaker`). How afraid it sounds follows the doom
clock: the emotion of a video's lines is the danger level of its
`threat_level` (`tts_client.DANGER_LEVELS`) — the scene at the clock of the
turn's start, the outcome at the clock after the turn's tick. Videos are
rendered to `game-server/media/{game_id}/` next to their subtitles and line
wavs, served by `GET /game/turn-video/{game_id}/{turn}/{part}`, and pushed to
the players by telegram-bot (`/push/turn-video`).

Building a video never blocks the game: it runs as a background task, videos
of one game are built one at a time, and any failure only logs an error.
`POST /admin/generate-turn-video?game_id=…&turn=N&part=scene|outcome` rebuilds
one from the stored turn data, spoken at the game's current doom clock.
