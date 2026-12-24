# Speech: the tts service, turn videos and the TTS benchmark

## The `tts` service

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

## TTS benchmark

`tts/benchmark/bench.py` compares speech engines on the game's own kinds of
lines (`tts/benchmark/corpora/`: `ru_stress` — words whose lexical stress is
easy to get wrong, with the normative stress for the rater; `ru_emotion` and
`en` — a line per danger level of the doom clock). It speaks a corpus with
every engine, scores the GigaAM transcript of each clip and builds a blind
page for what no ASR hears.

```bash
# once: the audio.cpp model packages (about 14 GB) for AUDIOCPP_MODELS
hf download audio-cpp/audio.cpp-gguf --include "OmniVoice-GGUF/omnivoice-q8_0.gguf" \
    "VoxCPM2-GGUF/voxcpm2-q8_0.gguf" "Supertonic-3-GGUF/supertonic-3-q8_0.gguf" \
    "GigaAM-ASR-GGUF/gigaam-multilingual-v2-rnnt-q8_0.gguf" \
    "Higgs-Audio-v3-TTS-4B-GGUF/higgs-audio-v3-tts-4b-q8_0.gguf" \
    "CosyVoice3-GGUF/cosyvoice3-q8_0.gguf" \
    --local-dir ~/.cache/ai-games/audiocpp-models
hf download amx-community/GigaEdge-TTS-GGUF gigaedge-tts-f16.gguf \
    --local-dir ~/.cache/ai-games/audiocpp-models/GigaEdge-TTS-GGUF

PYTHONDONTWRITEBYTECODE=1 .venv/bin/python tts/benchmark/bench.py run --corpus ru_stress \
    --engine qwen:sohee \
    --engine 'acpp:omnivoice:OmniVoice-GGUF/omnivoice-q8_0.gguf,instruct=female, young adult, moderate pitch;language=ru' \
    --engine 'acpp:gigaedge_tts:GigaEdge-TTS-GGUF/gigaedge-tts-f16.gguf,voice_id=voice_1;backend=cpu;threads=8' \
    --out /tmp/tts_bench/stress
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python tts/benchmark/bench.py serve /tmp/tts_bench --port 8099
```

`qwen:<speaker>` and `qwen-voice:<id>` go to the running `tts` service
(`TTS_URL_HOST`); `acpp:<family>:<package>,<key=value>;...` runs the official
audio.cpp image (`AUDIOCPP_IMAGE`, multiarch, CUDA 13) over a package of
`AUDIOCPP_MODELS` — every model of audio.cpp speaks through this one spec,
its families, languages and licenses are listed in the repository's README
and `docs/model_licenses.md`.

Serve the run directories and rate `rate.html` by ear through an ssh tunnel
(`ssh -L 8099:127.0.0.1:8099 …`); the page saves every rating to
`<run>/ratings.json` on the server. `bench.py tally <run dir>` fills the
rated columns of `report.md` from it. How to read `report.md`:

- WER is word errors of the GigaAM transcript: it catches broken and garbled
  speech, not a mis-stressed word, which an ASR hears as the same word. Its
  floor is the ASR's own error, so compare the engines with each other.
- "Stress right (front-end log)" exists only for an engine that logs the
  stress it put on the text (GigaEdge TTS): the share of the stressed words of
  the corpus it placed right, without a rater. The reference stress of `ru_stress`
  was checked against a dictionary, not by ear — keep it that way when adding words.
- Stress, naturalness and emotion of every other engine come from the rated
  columns only.
`acpp:cosyvoice3:…` and `acpp:higgs_audio_tts:…` clone a voice: they need
`voice_ref=<wav>` (and CosyVoice3 its `reference_text`); an emotion per line
goes to CosyVoice3 as `design=The speaker is;design_at=option;template_name=instruct`.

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
