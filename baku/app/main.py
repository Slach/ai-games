"""HTTP bridge over the ``ba`` (Baku), ``physika`` and ``blender`` command lines.

The bridge is the boundary of the baku container: a caller sends an argv
array, it is validated, the real CLI runs it in ``/files``, and its output
comes back as JSON. Scenes, takes and renders live under ``/files``. ``ba``
edits and renders scenes in Baku's Blender; ``physika`` and ``blender`` work
on saved ``.blend`` files in the Blender that carries the Physika add-on.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

if not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("baku_bridge")

FILES_ROOT = Path("/files")
BA_BIN = "ba"
PHYSIKA_BIN = "physika"
BLENDER_BIN = "blender"
PHYSIKA_PYTHON = "/opt/physika/bin/python"
DEFAULT_TIMEOUT_MS = 600_000
MAX_TIMEOUT_MS = 3_600_000
MAX_LOGGED_ARGS = 300
# Same rule as validate_session_id in baku's crates/ba-supervisor/src/paths.rs.
SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# ba update would replace the installation this image carries; the other three
# move the runtime or the prefix away from the image's layout.
BA_BLOCKED_ARGS = frozenset({"update", "--session", "--prefix", "--install-dir", "--runtime-dir"})

app = FastAPI(title="baku bridge")


class BaRequest(BaseModel):
    session: str
    args: list[str]
    stdin: str | None = None
    timeout_ms: int = Field(default=DEFAULT_TIMEOUT_MS, gt=0, le=MAX_TIMEOUT_MS)


class PhysikaRequest(BaseModel):
    args: list[str]
    timeout_ms: int = Field(default=DEFAULT_TIMEOUT_MS, gt=0, le=MAX_TIMEOUT_MS)


class BlenderRequest(BaseModel):
    script: str
    blend: str | None = None
    args: list[str] = []
    timeout_ms: int = Field(default=DEFAULT_TIMEOUT_MS, gt=0, le=MAX_TIMEOUT_MS)


def check_args(args: list[str], blocked: frozenset[str] = frozenset()) -> None:
    """Reject arguments that escape the container's layout or its ``/files`` folder.

    A value counts as a path unless it is ``-`` (stdin), an option name or a
    JSON document. Paths inside JSON documents are left to the CLIs.
    """
    hit = blocked & set(args)
    if hit:
        raise HTTPException(422, detail=f"Argument not allowed here: {sorted(hit)[0]}")
    for arg in args:
        value = arg.split("=", 1)[1] if arg.startswith("--") and "=" in arg else arg
        if value in ("", "-") or value[0] in "{[":
            continue
        path = Path(value)
        if path.is_absolute():
            outside = not path.is_relative_to(FILES_ROOT)
        else:
            outside = not (FILES_ROOT / path).resolve().is_relative_to(FILES_ROOT.resolve())
        if outside:
            raise HTTPException(422, detail=f"Path outside {FILES_ROOT}: {value}")


async def run_cli(argv: list[str], stdin: str | None, timeout_ms: int) -> dict:
    """Run a command line in ``/files`` and return its exit code and output.

    ``stdout`` is the parsed JSON document when the CLI printed one, else the
    raw text. ``stderr`` travels as text.
    """
    start = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=FILES_ROOT,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(stdin.encode() if stdin is not None else None), timeout_ms / 1000
        )
    except asyncio.TimeoutError:
        # Killing the client does not stop its session's job: that needs
        # job.cancel or session.shutdown, hence the hint in the response.
        proc.kill()
        await proc.wait()
        logger.warning("timed out after %s ms: %s", timeout_ms, " ".join(argv[:MAX_LOGGED_ARGS]))
        raise HTTPException(
            504,
            detail={
                "error": "timeout",
                "fix": "The command keeps running in its session. Stop it with job.cancel "
                "or session.shutdown, or raise timeout_ms.",
            },
        )
    stdout = out.decode(errors="replace")
    try:
        stdout = json.loads(stdout)
    except ValueError:
        pass
    return {
        "exit_code": proc.returncode,
        "stdout": stdout,
        "stderr": err.decode(errors="replace"),
        "duration_ms": round((time.monotonic() - start) * 1000),
    }


async def first_line(*argv: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd="/",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await asyncio.wait_for(proc.communicate(), 60)
    if proc.returncode != 0:
        raise RuntimeError(f"{argv[0]} exited with {proc.returncode}")
    return out.decode(errors="replace").splitlines()[0]


@app.get("/health")
async def health() -> dict:
    """Versions of the three tools; starts no session and touches no GPU."""
    physika_version = "from importlib.metadata import version; print(version('physika'))"
    ba, blender, physika = await asyncio.gather(
        first_line(BA_BIN, "--version"),
        first_line(BLENDER_BIN, "--version"),
        first_line(PHYSIKA_PYTHON, "-I", "-c", physika_version),
    )
    return {"ok": True, "ba": ba, "blender": blender, "physika": physika}


@app.post("/ba")
async def ba(request: BaRequest) -> dict:
    if not SESSION_RE.fullmatch(request.session):
        raise HTTPException(422, detail="Session: 1-64 of A-Z a-z 0-9 . _ -, letter or digit first")
    check_args(request.args, blocked=BA_BLOCKED_ARGS)
    argv = [BA_BIN, "--session", request.session, *request.args]
    logger.info("ba session=%s args=%s", request.session, " ".join(request.args)[:MAX_LOGGED_ARGS])
    result = await run_cli(argv, request.stdin, request.timeout_ms)
    logger.info("ba session=%s exit=%s ms=%s", request.session, result["exit_code"], result["duration_ms"])
    return result


@app.post("/physika")
async def physika(request: PhysikaRequest) -> dict:
    check_args(request.args)
    argv = [PHYSIKA_BIN, *request.args]
    logger.info("physika args=%s", " ".join(request.args)[:MAX_LOGGED_ARGS])
    result = await run_cli(argv, None, request.timeout_ms)
    logger.info("physika exit=%s ms=%s", result["exit_code"], result["duration_ms"])
    return result


@app.post("/blender")
async def blender(request: BlenderRequest) -> dict:
    """Run a Python script in the Blender that carries the Physika add-on.

    ``blend`` is the ``.blend`` file to open; ``args`` follow ``--`` and are
    the script's own. The flags are the physika CLI's own: background, no
    auto-executed scripts, and a failing script fails the process.
    """
    check_args([*request.args, *([request.blend] if request.blend else [])])
    descriptor, name = tempfile.mkstemp(dir=FILES_ROOT, prefix=".bridge-", suffix=".py")
    with os.fdopen(descriptor, "w") as script:
        script.write(request.script)
    try:
        argv = [BLENDER_BIN, "-b", *([request.blend] if request.blend else []),
                "--disable-autoexec", "--python-exit-code", "1",
                "--python", name, "--", *request.args]
        logger.info("blender args=%s", " ".join(request.args)[:MAX_LOGGED_ARGS])
        result = await run_cli(argv, None, request.timeout_ms)
    finally:
        Path(name).unlink(missing_ok=True)
    logger.info("blender exit=%s ms=%s", result["exit_code"], result["duration_ms"])
    return result
