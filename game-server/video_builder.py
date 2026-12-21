"""Turn videos: the turn's stills plus spoken lines rendered into an MP4.

The pictures already exist (ComfyUI URLs) and the lines are already spoken
(``tts_client``); this module times the cues, writes the subtitles and the
ffmpeg filter graph, and runs ffmpeg. Every intermediate stays next to the
video for inspection: the wavs, the ``.ass`` subtitles and the filter graph.

A shot is a picture with a camera framing and a list of cues::

    {"image": url, "framing": "wide" | "medium" | "close_up", "cues": [...],
     "portrait": bool}

``line`` cues are spoken (when they carry a ``voice``) and always subtitled
at the bottom; ``narration`` cues are read by the narrator and shown like
``caption`` cues, which are only subttled — actions are never voiced. A
portrait picture (a character's face in the upper third) is framed tighter
than other pictures.
"""

import asyncio
import hashlib
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

VIDEO_WIDTH, VIDEO_HEIGHT, VIDEO_FPS = 1080, 1080, 30

# Camera framing -> magnification of a portrait, and where the crop window
# looks: portraits put the face in the upper third, so closer framings center
# higher.
FRAMING_ZOOM = {"wide": 1.0, "medium": 1.5, "close_up": 2.2}
FRAMING_FOCUS = {"wide": (0.5, 0.5), "medium": (0.5, 0.42), "close_up": (0.5, 0.34)}
# The same framings on pictures without a portrait's composition (action
# shots, the shared stage): the subject is somewhere around the middle, so the
# camera comes closer less and stays centered.
STAGE_FRAMING_ZOOM = {"wide": 1.0, "medium": 1.25, "close_up": 1.6}
STAGE_FRAMING_FOCUS = {"wide": (0.5, 0.5), "medium": (0.5, 0.5), "close_up": (0.5, 0.5)}
KEN_BURNS_ZOOM = 1.10  # slow push-in over the shot
# Still size fed to zoompan; 3x the canvas keeps the slow zoom from jittering
UPSCALE = VIDEO_WIDTH * 3

LEAD_IN = 0.4          # a picture is fully faded in before its first cue
TAIL_OUT = 0.5         # after the last cue, before the next picture fades in
CROSSFADE = 0.4
TITLE_SECONDS = 2.6
LINE_GAP = 0.35        # silence after a spoken line
SUBTITLE_TAIL = 0.15   # a line's subtitle lingers this long after its audio
CAPTION_SECONDS = 2.2
CAPTION_CHARS_PER_SECOND = 18
CAPTION_MAX_CHARS = 70  # two subtitle lines
# A narration is spoken in sentence groups of this size, so every subtitle
# page has its own clip and the two stay in sync (about seven seconds).
NARRATION_MAX_CHARS = 120

FFMPEG_TIMEOUT = 600

_SENTENCE_END_RE = re.compile(r"(?<=[.!?…])\s+")

# Subtitle speaker colors (RGB hex); one per speaker, by a hash of the name
SPEAKER_COLORS = ("FF8A65", "7FD8FF", "B6F36A", "FFD166", "E0B0FF", "7FFFD4", "FF9EC4", "F5F5F5")

ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Line,DejaVu Sans,44,&H00FFFFFF,&H00FFFFFF,&H00141414,&H90000000,0,0,0,0,100,100,0,0,1,3,1,2,70,70,54,1
Style: Caption,DejaVu Sans,40,&H00E6F0FF,&H00E6F0FF,&H00141414,&H90000000,0,-1,0,0,100,100,0,0,1,3,1,8,90,90,54,1
Style: Title,DejaVu Sans,76,&H00FFFFFF,&H00FFFFFF,&H00141414,&H90000000,1,0,0,0,100,100,2,0,1,4,2,5,60,60,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def media_dir() -> Path:
    """Directory of the rendered videos (``media/`` next to this module)."""
    return Path(os.path.dirname(os.path.abspath(__file__))) / "media"


def line_cue(speaker: str, text: str, voice: str | None = None) -> dict:
    """A spoken line: voiced with ``voice`` when given, always subtitled."""
    return {"kind": "line", "speaker": speaker, "text": text, "voice": voice}


def caption_cues(text: str) -> list[dict]:
    """Caption cues for a text, split into subtitle pages. Never voiced."""
    return [{"kind": "caption", "text": page} for page in _split_pages(text, CAPTION_MAX_CHARS)]


def narration_cues(text: str) -> list[dict]:
    """Cues for a text the narrator reads: sentence groups, voiced later."""
    return [
        {"kind": "narration", "text": page}
        for page in _group(_split_for_speech(text, NARRATION_MAX_CHARS), NARRATION_MAX_CHARS)
    ]


def make_shot(image_url: str, framing: str, cues: list[dict], *, portrait: bool = False) -> dict:
    """A shot; ``portrait`` pictures are framed for a face in the upper third."""
    return {"image": image_url, "framing": framing, "cues": cues, "portrait": portrait}


def collect_lines(shots: list[dict]) -> list[dict]:
    """Number the voiced cues (lines and narration) and return them for TTS.

    Sets ``key`` on each voiced cue — the id its synthesized audio comes back
    under. Lines without a voice (speaker not in the cast) stay unvoiced.
    """
    items = []
    for shot in shots:
        for cue in shot["cues"]:
            if cue["kind"] in ("line", "narration") and cue.get("voice"):
                cue["key"] = f"L{len(items):03d}"
                items.append({"id": cue["key"], "kind": cue["kind"], "text": cue["text"], "voice": cue["voice"]})
    return items


def validate_storyboard(storyboard: Any, image_keys: set[str], speakers: set[str]) -> list[str]:
    """Errors of an LLM storyboard against the pictures and speakers it was offered.

    An empty list means every shot names a known picture and every line a
    known speaker, so the storyboard can be rendered as is.
    """
    shots = storyboard.get("shots") if isinstance(storyboard, dict) else None
    if not isinstance(shots, list) or not shots:
        return ["shots is missing or empty"]
    errors: list[str] = []
    for number, shot in enumerate(shots, start=1):
        if not isinstance(shot, dict):
            errors.append(f"shot {number} is not an object")
            continue
        if shot.get("image") not in image_keys:
            errors.append(f"shot {number}: unknown image {shot.get('image')!r}")
        if shot.get("framing") not in FRAMING_ZOOM:
            errors.append(f"shot {number}: framing must be one of {sorted(FRAMING_ZOOM)}")
        for index, line in enumerate(shot.get("lines") or [], start=1):
            if not isinstance(line, dict):
                errors.append(f"shot {number} line {index} is not an object")
                continue
            if line.get("speaker") not in speakers:
                errors.append(f"shot {number} line {index}: unknown speaker {line.get('speaker')!r}")
            if not str(line.get("text") or "").strip():
                errors.append(f"shot {number} line {index}: empty text")
    return errors


def _split_pages(text: str, max_chars: int) -> list[str]:
    """Split text into pages of at most ``max_chars`` at sentence, then word bounds."""
    text = " ".join(text.split())
    if not text:
        return []
    pieces: list[str] = []
    for sentence in _SENTENCE_END_RE.split(text):
        pieces.extend([sentence] if len(sentence) <= max_chars else _split_words(sentence, max_chars))
    return _group(pieces, max_chars)


def _split_for_speech(text: str, max_chars: int) -> list[str]:
    """Split text where a reader pauses: at sentence ends and, for a sentence
    too long for one subtitle, at the last clause end (comma, dash, colon,
    semicolon) that fits — never in the middle of a clause. A sentence with no
    such mark inside ``max_chars`` stays whole.
    """
    text = " ".join(text.split())
    pieces: list[str] = []
    for sentence in _SENTENCE_END_RE.split(text):
        while len(sentence) > max_chars:
            cut = max(sentence.rfind(mark, 0, max_chars) for mark in ",—:;")
            if cut == -1:
                break
            end = cut + 1 + (sentence[cut + 1:cut + 2] == " ")
            pieces.append(sentence[:end].rstrip())
            sentence = sentence[end:]
        if sentence:
            pieces.append(sentence)
    return pieces


def _group(pieces: list[str], max_chars: int) -> list[str]:
    """Join pieces into pages of at most ``max_chars``, cut at the latest piece end."""
    pages: list[str] = []
    current = ""
    for piece in pieces:
        candidate = f"{current} {piece}".strip()
        if current and len(candidate) > max_chars:
            pages.append(current)
            current = piece
        else:
            current = candidate
    if current:
        pages.append(current)
    return pages


def _split_words(text: str, max_chars: int) -> list[str]:
    pieces: list[str] = []
    current = ""
    for word in text.split(" "):
        candidate = f"{current} {word}".strip()
        if current and len(candidate) > max_chars:
            pieces.append(current)
            current = word
        else:
            current = candidate
    if current:
        pieces.append(current)
    return pieces


def _reading_seconds(text: str) -> float:
    return max(CAPTION_SECONDS, len(text) / CAPTION_CHARS_PER_SECOND)


def plan_timeline(shots: list[dict], audio: dict[str, tuple[bytes, float]]) -> list[dict]:
    """Give every shot a start and duration, and every cue a start and end.

    Shots overlap by ``CROSSFADE`` (the video crossfades from one picture to
    the next); cue times are on the resulting timeline, so the first cue of a
    shot starts once its picture has faded in and the last one ends before it
    fades out.
    """
    planned: list[dict] = []
    cursor = 0.0
    for shot in shots:
        planned_cues = []
        at = cursor + LEAD_IN
        for cue in shot["cues"]:
            if cue["kind"] == "title":
                seconds = shown = TITLE_SECONDS
            elif cue.get("key") in audio:
                seconds = audio[cue["key"]][1] + LINE_GAP
                shown = audio[cue["key"]][1] + SUBTITLE_TAIL
            else:
                seconds = shown = _reading_seconds(cue["text"])
            planned_cues.append({**cue, "start": at, "end": at + shown, "duration": seconds})
            at += seconds
        content_end = at if planned_cues else cursor + LEAD_IN
        duration = content_end - cursor + TAIL_OUT
        planned.append({**shot, "start": cursor, "duration": duration, "cues": planned_cues})
        cursor = cursor + duration - CROSSFADE
    return planned


def total_duration(planned: list[dict]) -> float:
    last = planned[-1]
    return last["start"] + last["duration"]


def _ass_time(seconds: float) -> str:
    centiseconds = round(seconds * 100)
    minutes, centiseconds = divmod(centiseconds, 6000)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{centiseconds // 100:02d}.{centiseconds % 100:02d}"


def _ass_text(text: str) -> str:
    # braces open an ASS override block, backslash starts a control code
    return text.replace("\\", "＼").replace("{", "｛").replace("}", "｝").replace("\n", "\\N")


def _speaker_color(speaker: str) -> str:
    digest = int.from_bytes(hashlib.sha1(speaker.encode("utf-8")).digest()[:4], "big")
    rgb = SPEAKER_COLORS[digest % len(SPEAKER_COLORS)]
    return f"&H00{rgb[4:6]}{rgb[2:4]}{rgb[0:2]}&"  # ASS wants &HAABBGGRR&


def build_ass(planned: list[dict]) -> str:
    """Subtitles of the whole video: title, speaker-colored lines, captions."""
    events = []
    for shot in planned:
        for cue in shot["cues"]:
            start, end = _ass_time(cue["start"]), _ass_time(cue["end"])
            text = _ass_text(cue["text"])
            if cue["kind"] == "title":
                events.append(f"Dialogue: 0,{start},{end},Title,,0,0,0,,{{\\fad(300,300)}}{text}")
            elif cue["kind"] == "line":
                speaker = f"{{\\c{_speaker_color(cue['speaker'])}\\b1}}{cue['speaker']}:{{\\c&HFFFFFF&\\b0}}"
                events.append(f"Dialogue: 0,{start},{end},Line,,0,0,0,,{{\\fad(120,120)}}{speaker} {text}")
            else:
                # narration reads like the captions it sits next to
                events.append(f"Dialogue: 0,{start},{end},Caption,,0,0,0,,{{\\fad(120,120)}}{text}")
    return ASS_HEADER.format(width=VIDEO_WIDTH, height=VIDEO_HEIGHT) + "\n".join(events) + "\n"


def _zoompan_options(shot: dict) -> str:
    """zoompan options: a window shrinking from the framing's magnification to
    a slow push-in, centered on the framing's focus and kept inside the picture."""
    zooms = FRAMING_ZOOM if shot.get("portrait") else STAGE_FRAMING_ZOOM
    focuses = FRAMING_FOCUS if shot.get("portrait") else STAGE_FRAMING_FOCUS
    zoom_start = zooms[shot["framing"]]
    zoom_end = zoom_start * KEN_BURNS_ZOOM
    frames = max(1, round(shot["duration"] * VIDEO_FPS))
    zoom = f"{zoom_start:.4f}+({zoom_end:.4f}-{zoom_start:.4f})*on/{frames - 1}" if frames > 1 else f"{zoom_start:.4f}"
    focus_x, focus_y = focuses[shot["framing"]]
    # "zoom" (not "z": that name only exists in the z expression) is the zoom
    # of the current frame; commas are escaped for the filter graph
    x = f"max(0\\,min(iw-iw/zoom\\,{focus_x}*iw-iw/zoom/2))"
    y = f"max(0\\,min(iw-iw/zoom\\,{focus_y}*iw-iw/zoom/2))"
    return f"zoompan=z='{zoom}':x='{x}':y='{y}':d={frames}:s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps={VIDEO_FPS}"


def _shot_chain(position: int, shot: dict) -> str:
    """Compose one picture on the canvas and push the camera in over the shot.

    The picture is fitted into the square canvas over a blurred, darkened copy
    of itself (non-square pictures keep their aspect), then zoompan crops a
    window that shrinks from the framing's magnification to a slow push-in.
    """
    tag = f"{position}"
    return (
        f"[pic{tag}]split=2[b{tag}][f{tag}];"
        f"[b{tag}]scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
        f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},gblur=sigma=40,eq=brightness=-0.22:saturation=0.8[bg{tag}];"
        f"[f{tag}]scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=decrease[fg{tag}];"
        f"[bg{tag}][fg{tag}]overlay=(W-w)/2:(H-h)/2,scale={UPSCALE}:{UPSCALE}:flags=lanczos,"
        f"{_zoompan_options(shot)},setsar=1,fps={VIDEO_FPS},settb=AVTB,format=yuv420p[v{tag}];"
    )


def _picture_splits(planned: list[dict]) -> str:
    """Fan each ffmpeg picture input out to the shots that show it.

    A filtergraph input can be consumed once; the title shot and the first
    real shot share the first picture.
    """
    users: dict[int, list[int]] = {}
    for position, shot in enumerate(planned):
        users.setdefault(shot["input"], []).append(position)
    parts = []
    for source, positions in users.items():
        labels = "".join(f"[pic{position}]" for position in positions)
        parts.append(f"[{source}:v]split={len(positions)}{labels};")
    return "".join(parts)


def build_filter_script(planned: list[dict], audio_inputs: list[tuple[str, float]], total: float) -> str:
    """ffmpeg filter graph: shots crossfaded, lines placed on the timeline, subtitles.

    ``audio_inputs`` are ``(ffmpeg input index as str, start seconds)`` of the
    spoken lines, in input order after the pictures. Every planned shot carries
    the ``input`` index of its picture.
    """
    parts = [_picture_splits(planned)]
    parts += [_shot_chain(position, shot) for position, shot in enumerate(planned)]

    stream = "[v0]"
    for position in range(1, len(planned)):
        # the crossfade starts where the next picture begins on the timeline
        offset = planned[position]["start"]
        parts.append(f"{stream}[v{position}]xfade=transition=fade:duration={CROSSFADE}:offset={offset:.3f}[x{position}];")
        stream = f"[x{position}]"
    parts.append(f"{stream}ass=filename=subtitles.ass[vout];")

    if audio_inputs:
        labels = []
        for n, (source, start) in enumerate(audio_inputs):
            delay = int(round(start * 1000))
            parts.append(
                f"[{source}:a]aformat=sample_fmts=fltp:sample_rates=24000:channel_layouts=stereo,"
                f"adelay={delay}|{delay}[a{n}];"
            )
            labels.append(f"[a{n}]")
        parts.append(
            f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0:dropout_transition=0,"
            f"apad=whole_dur={total:.3f}[aout]"
        )
    else:
        parts.append(f"anullsrc=r=24000:cl=stereo,atrim=0:{total:.3f}[aout]")
    return "\n".join(parts) + "\n"


async def _download(session: aiohttp.ClientSession, url: str, dest: Path) -> None:
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=60)) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Image download failed: HTTP {resp.status} for {url}")
        dest.write_bytes(await resp.read())


async def _run_ffmpeg(args: list[str], cwd: Path) -> None:
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=str(cwd),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=FFMPEG_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    if proc.returncode != 0:
        tail = stderr.decode("utf-8", errors="replace")[-2000:]
        raise RuntimeError(f"ffmpeg exited with {proc.returncode}:\n{tail}")


def ffmpeg_args(picture_paths: list[Path], wav_names: list[str], filter_script: Path, total: float, output: Path) -> list[str]:
    """The ffmpeg command line of a video: pictures, then the line wavs, then the graph."""
    args = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for path in picture_paths:
        args += ["-i", str(path)]
    for name in wav_names:
        args += ["-i", name]
    args += [
        "-filter_complex_script", str(filter_script),
        "-map", "[vout]", "-map", "[aout]", "-t", f"{total:.3f}",
        "-r", str(VIDEO_FPS), "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
        str(output),
    ]
    return args


async def build_turn_video(
    *,
    game_id: str,
    turn: int,
    part: str,
    title: str,
    shots: list[dict],
    audio: dict[str, tuple[bytes, float]],
) -> Path:
    """Render the video of one part of a turn and return the MP4 path.

    Args:
        part: ``scene`` (turn start) or ``outcome`` (turn end).
        title: Shown over the first picture before its first cue.
        shots: Shots from :func:`make_shot`; line cues carry the ``key`` set by
            :func:`collect_lines`.
        audio: ``{line key: (wav bytes, seconds)}`` from the TTS client.

    Raises:
        RuntimeError: When a picture cannot be downloaded or ffmpeg fails.
    """
    if not shots:
        raise ValueError("Cannot build a turn video without shots")

    # The title is a shot of its own over the first picture, so both read
    # picture input 0 and the real shot k reads input k - 1.
    title_shot = make_shot(shots[0]["image"], "wide", [{"kind": "title", "text": title}])
    planned = [title_shot, *shots]
    for position, shot in enumerate(planned):
        shot["input"] = 0 if position == 0 else position - 1
    planned = plan_timeline(planned, audio)
    total = total_duration(planned)

    out_dir = media_dir() / game_id / f"turn_{turn}_{part}"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "subtitles.ass").write_text(build_ass(planned), encoding="utf-8")

    # ffmpeg runs in out_dir: subtitles.ass and the wavs are addressed by name
    audio_inputs: list[tuple[str, float]] = []
    wav_names: list[str] = []
    for shot in planned:
        for cue in shot["cues"]:
            if cue.get("key") in audio:
                name = f"line_{cue['key']}.wav"
                (out_dir / name).write_bytes(audio[cue["key"]][0])
                audio_inputs.append((str(len(shots) + len(wav_names)), cue["start"]))
                wav_names.append(name)

    picture_count = len(shots)
    filter_script = out_dir / "filter.txt"
    filter_script.write_text(build_filter_script(planned, audio_inputs, total), encoding="utf-8")

    with tempfile.TemporaryDirectory(prefix=f"turn_video_{game_id}_") as tmp:
        tmp_dir = Path(tmp)
        picture_paths = [tmp_dir / f"img_{i:03d}.png" for i in range(picture_count)]
        async with aiohttp.ClientSession() as session:
            await asyncio.gather(*[
                _download(session, shot["image"], path)
                for shot, path in zip(shots, picture_paths, strict=True)
            ])
        await _run_ffmpeg(
            ffmpeg_args(picture_paths, wav_names, filter_script, total, out_dir / "video.mp4"),
            cwd=out_dir,
        )

    video_path = media_dir() / game_id / f"turn_{turn}_{part}.mp4"
    (out_dir / "video.mp4").replace(video_path)
    logger.info(
        "[TURN_VIDEO] Rendered game=%s turn=%s part=%s | shots=%d lines=%d duration=%.1fs | %s",
        game_id, turn, part, len(shots), len(wav_names), total, video_path,
    )
    return video_path
