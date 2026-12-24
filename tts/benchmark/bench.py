"""TTS benchmark: speaks a corpus with every engine, measures what can be measured and
builds a blind page for what cannot — lexical stress, naturalness and emotion.

    PYTHONDONTWRITEBYTECODE=1 .venv/bin/python tts/benchmark/bench.py run --corpus ru_stress \\
        --engine qwen:sohee \\
        --engine 'acpp:omnivoice:OmniVoice-GGUF/omnivoice-q8_0.gguf,instruct=female, young adult, moderate pitch;language=ru' \\
        --out /tmp/tts_bench/stress

    PYTHONDONTWRITEBYTECODE=1 .venv/bin/python tts/benchmark/bench.py tally /tmp/tts_bench/stress ratings.json

Engines:

    qwen:<speaker>             the tts service, a preset CustomVoice speaker
    qwen-voice:<voice id>      the tts service, a stored (cloned) voice
    acpp:<family>:<package>    audio.cpp in Docker, a GGUF package under AUDIOCPP_MODELS
        ,<key=value>...        options, ";" between them (";" and "=" inside a value are
                               written \\; and \\=). `instruct`, `language` and `seed` stand
                               next to the text, the rest goes under `options`.
                               `design=<voice description>` wraps the text into
                               "(<design>, <emotion>)<text>", the voice design syntax of VoxCPM2;
                               `design_at=direct` or `design_at=option` sends "<design>, <emotion>"
                               as the instruct of the request instead (FireRedTTS3 with
                               `task=vdes;template_name=voice_design`).
                               `backend=cpu` and `threads=<n>` leave the GPU to the others.

    name=spec                  names the engine in the report and on disk

The emotion of a sentence is the one the game asks for at its danger level
(``tts_client.DANGER_LEVELS``); a sentence without a danger level is spoken calm.

    PYTHONDONTWRITEBYTECODE=1 .venv/bin/python tts/benchmark/bench.py serve /tmp/tts_bench --port 8099

serves the run directories with their ``rate.html``; the page saves every rating to
``<run>/ratings.json`` on the server and can also download the file for ``tally``.

What is measured: WER of the GigaAM transcript against the text (an ASR does not hear a
mis-stressed word as a wrong word, so this only catches broken and garbled speech; the
floor is the ASR's own error), characters of text per second of audio, the real time
factor, and — for an engine that logs the stress it put on the text (GigaEdge TTS) — how
many of the stressed words of the corpus it got right. Everything else is rated by ear
on ``rate.html`` and scored by ``tally``.
"""

import argparse
import base64
import difflib
import html
import json
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
import pathlib
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import wave

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "game-server"))

from tts_client import DANGER_LEVELS, NATIVE_SPEECH, TTS_LANGUAGES

QWEN_URL = os.getenv("TTS_URL_HOST", "http://127.0.0.1:8095")
AUDIOCPP_IMAGE = os.getenv("AUDIOCPP_IMAGE", "ghcr.io/0xshug0/audio.cpp:full-cuda13")
AUDIOCPP_MODELS = pathlib.Path(os.getenv("AUDIOCPP_MODELS", pathlib.Path.home() / ".cache/ai-games/audiocpp-models"))
ASR_PACKAGE = "GigaAM-ASR-GGUF/gigaam-multilingual-v2-rnnt-q8_0.gguf"
# the CLI options that stand next to --text; everything else is a request option
DIRECT_OPTIONS = {"instruct", "language", "seed"}
STRESS_MARK = "́"
VOWELS = "аеёиоуыэюя"
SCORES = (1, 2, 3, 4, 5)
RATED = ("stress", "natural", "emotion")


def emotion_of(sentence):
    """the emotion asked of a line, by the danger level of the corpus entry"""
    return DANGER_LEVELS[sentence.get("danger_level", 0)][1]


def parse_engine(spec):
    """(name, settings) of an engine spec"""
    named = re.match(r"^(?!(?:qwen|qwen-voice):)([A-Za-z0-9_-]+)=(.+)$", spec, re.S)
    name, spec = named.groups() if named else (None, spec)
    if spec.startswith("qwen:"):
        return name or f"qwen-{spec.split(':', 1)[1]}", {"kind": "qwen", "speaker": spec.split(":", 1)[1]}
    if spec.startswith("qwen-voice:"):
        voice = spec.split(":", 1)[1]
        return name or f"qwen-{voice.replace('/', '-')}", {"kind": "qwen-voice", "voice": voice}
    family, rest = spec.removeprefix("acpp:").split(":", 1)
    package, _, options = rest.partition(",")
    settings = {"kind": "acpp", "family": family, "package": package, "options": {}}
    for option in re.split(r"(?<!\\);", options) if options else ():
        key, value = re.split(r"(?<!\\)=", option, 1)
        settings["options"][key] = value.replace("\\;", ";").replace("\\=", "=")
    return name or f"acpp-{family}", settings


# ---- engines ---------------------------------------------------------------------------------------------------


def speak_qwen(settings, sentences, language, out_dir):
    """one /tts/lines call for the whole corpus, as game-server does it"""
    prefix = f"{NATIVE_SPEECH[language]}, "
    items = [
        {"id": s["id"], "text": s["text"], "speaker": settings["speaker"], "instruct": prefix + emotion_of(s)}
        if settings["kind"] == "qwen" else
        {"id": s["id"], "text": s["text"], "voice": settings["voice"]}
        for s in sentences
    ]
    started = time.monotonic()
    request = urllib.request.Request(
        f"{QWEN_URL}/tts/lines", data=json.dumps({"language": TTS_LANGUAGES[language], "items": items}).encode(),
        headers={"Content-Type": "application/json"},
    )
    answer = json.load(urllib.request.urlopen(request, timeout=3600))
    elapsed = time.monotonic() - started
    total = sum(item["duration"] for item in answer["items"])
    # the call speaks the corpus in one batch: every clip gets its share of the time
    rows = {item["id"]: {"synth_s": elapsed * item["duration"] / total} for item in answer["items"]}
    for item in answer["items"]:
        (out_dir / f"{item['id']}.wav").write_bytes(base64.b64decode(item["wav_base64"]))
    return rows


def speak_acpp(settings, sentences, language, out_dir):
    """one audio.cpp CLI run: the model loads once and speaks the corpus as a request sequence"""
    options = settings["options"]
    requests = []
    for sentence in sentences:
        emotion = f", {emotion_of(sentence)}" if "danger_level" in sentence else ""
        text = sentence["text"]
        request = {"id": sentence["id"]}
        if "voice_ref" in options:
            # a copy in the work directory: its path is read inside the container
            shutil.copy(options["voice_ref"], out_dir / "voice-ref.wav")
            request["voice_ref"] = "/work/voice-ref.wav"
            if "reference_text" in options:
                request["reference_text"] = options["reference_text"]
        for key, value in options.items():
            if key in ("design_at", "backend", "threads", "task", "voice_ref", "reference_text"):
                continue
            if key == "design" and options.get("design_at", "prefix") == "prefix":
                text = f"({value}{emotion}){text}"
            elif key == "design" and options.get("design_at") == "direct":
                request["instruct"] = value + emotion
            elif key == "design":
                request.setdefault("options", {})["instruct"] = value + emotion
            elif key in DIRECT_OPTIONS:
                request[key] = value
            else:
                request.setdefault("options", {})[key] = value
        request["text"] = text
        requests.append(request)
    (out_dir / "requests.json").write_text(json.dumps({"requests": requests}, ensure_ascii=False, indent=1), encoding="utf-8")
    output = run_audio_cpp(
        out_dir, "tts", settings["family"],
        [
            "--task", options.get("task", "tts"), "--family", settings["family"], "--model", f"/models/{settings['package']}",
            "--backend", options.get("backend", "cuda"), "--threads", options.get("threads", "4"),
            "--request-sequence", "/work/requests.json", "--out-dir", "/work", "--metrics", "--log",
        ],
    )
    rows = {}
    stressed, pending = {}, ""
    for line in output.splitlines():
        # the stress a front-end put on the text is logged before the id of its request
        marked = re.search(r"gigaedge_tts\.stressed (.+)$", line)
        if marked:
            pending = f"{pending} {marked.group(1)}".strip()
        request_id = re.match(r"request_id=(\S+)", line)
        if request_id:
            stressed[request_id.group(1)], pending = pending, ""
        metric = re.match(r"metrics\[(\w+)\]\.(\w+)=(-?[\d.]+)$", line)
        if metric:
            rows.setdefault(metric.group(1), {})[metric.group(2)] = float(metric.group(3))
    for sentence_id, row in rows.items():
        row["synth_s"] = row.pop("wall_ms") / 1000
        if stressed.get(sentence_id):
            row["stressed"] = stressed[sentence_id]
    return rows


def run_audio_cpp(work_dir, task, what, arguments):
    """stdout of an audio.cpp run over /models and the work directory; the output is kept there"""
    result = subprocess.run(
        [
            "docker", "run", "--rm", "--gpus", "all", "-v", f"{AUDIOCPP_MODELS}:/models:ro",
            "-v", f"{work_dir.resolve()}:/work", AUDIOCPP_IMAGE, "cli", *arguments,
        ],
        capture_output=True, text=True,
    )
    log_path = work_dir / f"{task}.log"
    log_path.write_text(result.stdout + "\n--- stderr ---\n" + result.stderr, encoding="utf-8")
    if result.returncode != 0:
        raise RuntimeError(f"audio.cpp {what} exited with {result.returncode}, see {log_path}")
    return result.stdout


def speak(settings, sentences, language, out_dir):
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True)
    rows = speak_qwen(settings, sentences, language, out_dir) if settings["kind"].startswith("qwen") else speak_acpp(settings, sentences, language, out_dir)
    for sentence in sentences:
        with wave.open(str(out_dir / f"{sentence['id']}.wav")) as wav:
            rows[sentence["id"]]["seconds"] = wav.getnframes() / wav.getframerate()
        rows[sentence["id"]]["chars"] = len(re.sub(r"\s+", "", sentence["text"]))
    return rows


def transcribe(clips, language, work_dir):
    """{clip id: transcript} from the ASR of audio.cpp, one batch over every clip"""
    # copies, not links: the batch directory is read inside the container
    names = {clip_id: f"c{index:03d}" for index, clip_id in enumerate(clips)}
    (work_dir / "in").mkdir(parents=True)
    for clip_id, name in names.items():
        shutil.copy(clips[clip_id], work_dir / "in" / f"{name}.wav")
    output = run_audio_cpp(
        work_dir, "asr", "asr",
        [
            "--task", "asr", "--family", "gigaam_asr", "--model", f"/models/{ASR_PACKAGE}", "--backend", "cuda",
            "--language", language, "--batch-audio-dir", "/work/in",
        ],
    )
    heard, name = {}, None
    for line in output.splitlines():
        request_id = re.match(r"request_id=(\S+)", line)
        text = re.match(r"text_output=(.*)$", line)
        if request_id:
            name = request_id.group(1)
        elif text and name:
            heard[name], name = text.group(1).strip(), None
    return {clip_id: heard[names[clip_id]] for clip_id in clips}


# ---- metrics ---------------------------------------------------------------------------------------------------


def words(text):
    """the words of a text: lowercase, without stress marks, 'ё' as 'e' — the ASR writes 'ё' when it
    hears a stressed vowel, the text may or may not"""
    return re.findall(r"[а-яеa-z0-9]+", text.lower().replace(STRESS_MARK, "").replace("+", "").replace("ё", "е"))


def stress_index(word):
    """index (over the vowels of a word) of the stressed one: the marked, else 'ё'; None when unmarked"""
    vowels = [position for position, char in enumerate(word) if char in VOWELS]
    for index, position in enumerate(vowels):
        if word[position + 1:position + 2] == STRESS_MARK or (position > 0 and word[position - 1] == "+"):
            return index
    return vowels.index(next(p for p, c in enumerate(word) if c == "ё")) if "ё" in word else None


def stress_right(sentence, stressed):
    """(stressed words of the corpus the engine placed right, stressed words of the corpus)"""
    reference = sentence["stress"].split()
    marked = [word for word in reference if stress_index(word) is not None]
    if len(stressed.split()) != len(reference):
        return 0, len(marked)
    return sum(stress_index(a) == stress_index(b) for a, b in zip(reference, stressed.split()) if stress_index(a) is not None), len(marked)


def word_errors(reference, hypothesis):
    """(edited words, words in the reference)"""
    matcher = difflib.SequenceMatcher(None, reference, hypothesis, autojunk=False)
    edits = sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != "equal")
    return edits, len(reference)


def summarize(manifest, sentences, heard):
    """per engine: the row of the report"""
    rows = []
    for engine in manifest["engines"]:
        name = engine["name"]
        clips = [(s, manifest["clips"][f"{name}/{s['id']}"], heard[f"{name}/{s['id']}"]) for s in sentences]
        total = sum(len(words(s["text"])) for s, _, _ in clips)
        edits = sum(word_errors(words(s["text"]), words(text))[0] for s, _, text in clips)
        audio = sum(clip["seconds"] for _, clip, _ in clips)
        stressed = [stress_right(s, clip["stressed"]) for s, clip, _ in clips if "stressed" in clip and "stress" in s]
        row = {
            "engine": name,
            "wer": edits / total,
            "exact": sum(words(s["text"]) == words(text) for s, _, text in clips) / len(clips),
            "chars_per_s": sum(clip["chars"] for _, clip, _ in clips) / audio,
            "rtf": sum(clip["synth_s"] for _, clip, _ in clips) / audio,
            "stress_auto": sum(right for right, _ in stressed) / sum(total for _, total in stressed) if stressed else None,
        }
        rows.append(row)
    return rows


def write_report(out, corpus, summary):
    lines = [
        f"# TTS benchmark: {corpus}", "",
        "| Engine | WER | Exact | Chars/s of audio | RTF | Stress right (front-end log) | Stress right (rated) | Naturalness | Emotion |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in summary:
        rated = []
        for key in RATED:
            if row.get(key) is None:
                rated.append("—")
            elif key == "stress":
                rated.append(f"{row[key]:.0%} ({row['stress_n']})")
            else:
                rated.append(f"{row[key]:.2f}")
        auto = "—" if row["stress_auto"] is None else f"{row['stress_auto']:.0%}"
        measured = f"{row['wer']:.1%} | {row['exact']:.0%} | {row['chars_per_s']:.1f} | {row['rtf']:.2f}"
        lines.append(f"| {row['engine']} | {measured} | {auto} | {' | '.join(rated)} |")
    lines += [
        "",
        "WER is word errors of the GigaAM transcript against the text: it catches broken and garbled",
        "speech, not a mis-stressed word, which an ASR hears as the same word. Its floor is the ASR's",
        "own error on clean speech, so compare the engines with each other. The stress of a front-end",
        "log is the share of the stressed words of the corpus that the engine placed right. The rated",
        "columns come from `rate.html` through `bench.py tally`.",
    ]
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_rating_page(out, corpus, sentences, engines, emotional):
    """rate.html with blinded clips: per sentence the engines in a random order under letters"""
    blind = out / "blind"
    shutil.rmtree(blind, ignore_errors=True)
    blind.mkdir()
    order = random.Random(0)
    letters = {}
    for sentence in sentences:
        shuffled = engines[:]
        order.shuffle(shuffled)
        letters[sentence["id"]] = {chr(ord("A") + index): engine for index, engine in enumerate(shuffled)}
        for letter, engine in letters[sentence["id"]].items():
            shutil.copy(out / "clips" / engine / f"{sentence['id']}.wav", blind / f"{sentence['id']}-{letter}.wav")
    (out / "blinding.json").write_text(json.dumps(letters, ensure_ascii=False, indent=1), encoding="utf-8")
    score = "<select data-score='{}'><option value=''></option>" + "".join(f"<option>{n}</option>" for n in SCORES) + "</select>"
    rows = []
    for sentence in sentences:
        cells = []
        for letter in sorted(letters[sentence["id"]]):
            stress = (
                "<div class='stress'><button data-stress='yes'>ударения ✓</button><button data-stress='no'>✗</button></div>"
                if "stress" in sentence else ""
            )
            emotion = f"<div class='row'>эмоция {score.format('emotion')}</div>" if emotional else ""
            cells.append(
                f"<td class='clip' data-clip='{sentence['id']}/{letter}'>"
                f"<audio controls preload='none' src='blind/{sentence['id']}-{letter}.wav'></audio>{stress}"
                f"<div class='row'>естественность {score.format('natural')}</div>{emotion}</td>"
            )
        reference = f"<div class='reference'>как должно быть: {html.escape(sentence['stress'])}</div>" if "stress" in sentence else ""
        rows.append(f"<tr><th class='text'>{html.escape(sentence['text'])}{reference}</th>{''.join(cells)}</tr>")
    header = "".join(f"<th>{letter}</th>" for letter in sorted(letters[sentences[0]["id"]]))
    page = f"""<!doctype html><meta charset="utf-8"><title>TTS benchmark: {html.escape(corpus)}</title>
<style>
body{{font:15px/1.45 system-ui,sans-serif;margin:16px;background:#111;color:#ddd}}
table{{border-collapse:collapse}}th,td{{border:1px solid #333;padding:6px;vertical-align:top}}
thead th{{position:sticky;top:0;background:#1b1b1b}}
.text{{width:26em;text-align:left;font-weight:600}}audio{{width:210px;display:block}}
.reference{{color:#7fb3ff;font-weight:400}}
.stress button{{background:#222;color:#ddd;border:1px solid #444;padding:2px 8px;cursor:pointer}}
.stress button.on{{background:#2d6a4f;border-color:#52b788}}
.row select{{margin:4px 0}}td.done{{background:#16281f}}
#save{{font:inherit;padding:6px 12px;cursor:pointer}}
</style>
<h1>TTS benchmark: {html.escape(corpus)}</h1>
<p>Движки скрыты под буквами, порядок у каждой фразы свой. Оценивайте на слух: ударения (все ли слова
ударены верно — эталон синим под фразой), естественность и, где есть, убедительность эмоции от 1 до 5.
Оценки хранятся в браузере и сохраняются на сервер при каждом изменении (<code>ratings.json</code>
в папке прогона); кнопка внизу выгружает тот же файл.</p>
<table><thead><tr><th class="text">Фраза</th>{header}</tr></thead>
<body>{''.join(rows)}</body></table>
<p><span id="stored"></span> <button id="save">Скачать оценки</button> <span id="progress"></span></p>
<script>
const key = clip => 'tts-bench:' + location.pathname + ':' + clip;
const emotional = {'true' if emotional else 'false'};
const ratings = {{}};
for (const cell of document.querySelectorAll('td.clip')) {{
  const clip = cell.dataset.clip;
  ratings[clip] = JSON.parse(localStorage.getItem(key(clip)) || '{{}}');
  const save = () => {{
    localStorage.setItem(key(clip), JSON.stringify(ratings[clip]));
    store();
    const needsStress = cell.querySelector('[data-stress]') !== null;
    const complete = (!needsStress || ratings[clip].stress !== undefined) && ratings[clip].natural
      && (!emotional || ratings[clip].emotion);
    cell.classList.toggle('done', complete);
    document.getElementById('progress').textContent =
      document.querySelectorAll('td.clip.done').length + ' / ' + document.querySelectorAll('td.clip').length;
  }};
  for (const button of cell.querySelectorAll('[data-stress]')) {{
    button.classList.toggle('on', ratings[clip].stress === (button.dataset.stress === 'yes'));
    button.onclick = () => {{
      ratings[clip].stress = button.dataset.stress === 'yes';
      for (const other of cell.querySelectorAll('[data-stress]')) other.classList.toggle('on', other === button);
      save();
    }};
  }}
  for (const select of cell.querySelectorAll('[data-score]')) {{
    select.value = ratings[clip][select.dataset.score] || '';
    select.onchange = () => {{ ratings[clip][select.dataset.score] = select.value ? Number(select.value) : undefined; save(); }};
  }}
  save();
}}
let storing;
const store = () => {{
  clearTimeout(storing);
  storing = setTimeout(async () => {{
    document.getElementById('stored').textContent = 'сохраняю…';
    const response = await fetch('ratings', {{method: 'POST', body: JSON.stringify(ratings)}});
    document.getElementById('stored').textContent = response.ok ? 'сохранено на сервере' : 'не сохранилось: ' + response.status;
  }}, 300);
}};
document.getElementById('save').onclick = () => {{
  const blob = new Blob([JSON.stringify(ratings, null, 1)], {{type: 'application/json'}});
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = 'ratings.json';
  link.click();
}};
</script>
"""
    (out / "rate.html").write_text(page, encoding="utf-8")


# ---- commands --------------------------------------------------------------------------------------------------


def command_run(args):
    manifest_path = pathlib.Path(__file__).with_name("corpora").joinpath(f"{args.corpus}.json")
    corpus = json.loads(manifest_path.read_text(encoding="utf-8"))
    sentences, language = corpus["sentences"], corpus["language"]
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    manifest = {"corpus": args.corpus, "language": language, "engines": [], "clips": {}}
    print(f"{args.corpus}: {len(sentences)} sentences, {len(args.engine)} engines")
    for spec in args.engine:
        name, settings = parse_engine(spec)
        started = time.monotonic()
        rows = speak(settings, sentences, language, out / "clips" / name)
        manifest["engines"].append({"name": name, "settings": settings})
        manifest["clips"].update({f"{name}/{sentence_id}": row for sentence_id, row in rows.items()})
        print(f"   {name}: {len(rows)} clips, {sum(row['seconds'] for row in rows.values()):.0f}s of audio in {time.monotonic() - started:.0f}s")
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    clips = {f"{engine['name']}/{s['id']}": out / "clips" / engine["name"] / f"{s['id']}.wav" for engine in manifest["engines"] for s in sentences}
    shutil.rmtree(out / "asr", ignore_errors=True)
    heard = transcribe(clips, language, out / "asr")
    (out / "heard.json").write_text(json.dumps(heard, ensure_ascii=False, indent=1), encoding="utf-8")
    summary = summarize(manifest, sentences, heard)
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    write_report(out, args.corpus, summary)
    write_rating_page(out, args.corpus, sentences, [engine["name"] for engine in manifest["engines"]], any("danger_level" in s for s in sentences))
    print(f"report: {out / 'report.md'}\nblind page: {out / 'rate.html'}")


def command_serve(args):
    root = pathlib.Path(args.root).resolve()

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *handler_args, **kwargs):
            super().__init__(*handler_args, directory=str(root), **kwargs)

        def do_POST(self):
            # rate.html of a run posts its ratings to <run>/ratings
            run = (root / self.path.lstrip("/").removesuffix("/ratings")).resolve()
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if run.is_dir() and run.is_relative_to(root) and (run / "rate.html").is_file():
                json.loads(body)
                (run / "ratings.json").write_bytes(body)
                self.send_response(204)
            else:
                self.send_response(404)
            self.end_headers()

    print(f"serving {root} on http://127.0.0.1:{args.port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


def command_tally(args):
    out = pathlib.Path(args.run)
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    letters = json.loads((out / "blinding.json").read_text(encoding="utf-8"))
    ratings = json.loads((out / args.ratings).read_text(encoding="utf-8"))
    scores = {}
    for clip, rating in ratings.items():
        sentence_id, letter = clip.split("/")
        row = scores.setdefault(letters[sentence_id][letter], {key: [] for key in RATED})
        for key in RATED:
            if rating.get(key) is not None:
                row[key].append(rating[key])
    summary_path = out / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    for entry in summary:
        row = scores.get(entry["engine"], {})
        for key in RATED:
            entry[key] = sum(row[key]) / len(row[key]) if row.get(key) else None
        entry["stress_n"] = len(row.get("stress", []))
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    write_report(out, manifest["corpus"], summary)
    print((out / "report.md").read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="speak the corpus with every engine, measure, build the blind page")
    run.add_argument("--corpus", required=True, help="a file of corpora/ without .json")
    run.add_argument("--engine", action="append", required=True, help="an engine spec, see above; repeat for every engine")
    run.add_argument("--out", required=True, help="the run directory")
    run.set_defaults(handler=command_run)
    tally = commands.add_parser("tally", help="score the ratings saved by rate.html")
    tally.add_argument("run", help="the run directory")
    tally.add_argument("ratings", nargs="?", default="ratings.json", help="saved by rate.html in the run directory")
    tally.set_defaults(handler=command_tally)
    serve = commands.add_parser("serve", help="serve run directories; rate.html saves its ratings back")
    serve.add_argument("root", help="the directory holding the run directories")
    serve.add_argument("--port", type=int, default=8099)
    serve.set_defaults(handler=command_serve)
    args = parser.parse_args()
    args.handler(args)


if __name__ == "__main__":
    main()
