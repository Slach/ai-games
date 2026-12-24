# baku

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