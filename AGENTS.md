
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
  as the `baku` compose service (see [docs/BAKU.md](docs/BAKU.md)). Nothing calls it from
  the game code yet.

- **[Qwen3-TTS](https://github.com/QwenLM/Qwen3-TTS)** - speech for the turn
  videos, as the `tts` compose service (see [docs/TTS.md](docs/TTS.md)). Called by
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

### Reading service logs

Three tiers, described in [docs/LOGGING.md](docs/LOGGING.md): `docker compose
logs` (only since the last restart), the daily `logs/<service>-YYYY-MM-DD.log`
files (survive restarts), and the detailed
`logs/game_<game>_player<player>_turn<N>_<kind>_{llm,comfyui,tts}_{request,response}.log`
files with the full payloads. Find the event's one-liner in the daily file
first, then open its detailed file.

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

The TTS benchmark (`tts/benchmark`, stdlib only):

```bash
cd tts/benchmark && ../../.venv/bin/python -m unittest discover -s tests -t .
```

## Services with their own docs

Rules for them that are easy to break:

- **tts** — never put a stress mark (U+0301) or a capital letter into a line to
  fix a Russian stress: it breaks the line. Lines go to the service as written.
- **Turn videos** — building one never blocks the game and never fails a turn:
  a background task, one video per game at a time, a failure only logs.
- **baku** — GPL-3.0-or-later, so it stays a separate image: no other service
  imports it and nothing of it goes into the game images.
- **game-analyzer** — read-only over the databases and `comfyui/files/`.

The details live in the docs:

- [docs/TTS.md](docs/TTS.md) — the `tts` service (models, endpoints), the TTS
  benchmark (`tts/benchmark/bench.py`) and the turn videos.
- [docs/LOGGING.md](docs/LOGGING.md) — the three tiers of service logs.
- [docs/BAKU.md](docs/BAKU.md) — the `baku` service, its image and bridge.
- [docs/GAME_ANALYZER.md](docs/GAME_ANALYZER.md) — the pipeline graph UI.
