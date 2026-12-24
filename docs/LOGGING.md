# Service logs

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