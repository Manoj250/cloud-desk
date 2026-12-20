"""The upload bundle: your files, restored outputs and the .cdesk/ job files, as one tarball."""

from __future__ import annotations

import fnmatch
import io
import shlex
import tarfile
import time
from pathlib import Path

from .. import config, util
from . import common


def _excluded(rel: str, pats: list[str]) -> bool:
    parts = rel.split("/")
    return any(fnmatch.fnmatch(rel, p) or any(fnmatch.fnmatch(x, p) for x in parts) for p in pats)


def bundle_files(j: dict, dest_dir: Path | None = None) -> list[tuple[Path, str]]:
    """(local file, path in the workdir) for everything in [files] upload, minus the excludes."""
    base = Path(j["base"])
    out: dict[str, Path] = {}
    for entry in j["upload"]:
        src = (base / entry).resolve()
        if not src.exists():
            util.die(f"files.upload: {entry!r} does not exist ({src})")
        root = base if src.is_relative_to(base) else src.parent
        items = [src] if src.is_file() else sorted(x for x in src.rglob("*") if x.is_file())
        for f in items:
            if dest_dir and f.is_relative_to(dest_dir):
                continue
            rel = f.relative_to(root).as_posix()
            if rel.startswith(".cdesk/") or _excluded(rel, j["exclude"]):
                continue
            out[rel] = f
    return [(f, rel) for rel, f in sorted(out.items())]


def _tar_add_bytes(tf: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644) -> None:
    ti = tarfile.TarInfo(name)
    ti.size, ti.mode, ti.mtime = len(data), mode, int(time.time())
    tf.addfile(ti, io.BytesIO(data))


def _lf(s: str) -> bytes:
    return s.replace("\r\n", "\n").encode("utf-8")


def build_bundle(rec: dict, path: Path) -> tuple[int, int]:
    """Write the tarball; after a spot reclaim it also carries the outputs synced so far."""
    j = rec["job"]
    dest = Path(rec["dest"])
    files = bundle_files(j, dest)
    n = 0
    with tarfile.open(path, "w:gz", compresslevel=5) as tf:
        for f, rel in files:
            tf.add(f, arcname=rel, recursive=False)
            n += 1
        restored = dest / "outputs"
        if rec["attempt"] > 1 and restored.is_dir():
            for f in sorted(x for x in restored.rglob("*") if x.is_file()):
                tf.add(f, arcname=f.relative_to(restored).as_posix(), recursive=False)
                n += 1
        q = shlex.quote
        job_env = (
            f"APT=({' '.join(q(x) for x in j['apt'])})\n"
            f"PIP=({' '.join(q(x) for x in j['pip'])})\n"
            f"REQS={q(j['requirements'])}\nGPU={'nvidia' if config.GPUS.get(j['gpu']) else 'none'}\n"
            f"LINGER_MIN={int(j['linger_minutes'])}\n"
        )
        env = dict(
            j["env"],
            CDESK_EXP=j["name"],
            CDESK_ID=rec["id"],
            CDESK_WORKDIR=common.WORKDIR,
            CDESK_ATTEMPT=str(rec["attempt"]),
            CDESK_RESUMED="1" if rec["attempt"] > 1 else "0",
        )
        user_env = "".join(f"{k}={q(v)}\n" for k, v in env.items())
        _tar_add_bytes(tf, ".cdesk/runner.sh", util.lf(common.RUNNER), 0o755)
        _tar_add_bytes(tf, ".cdesk/job.env", _lf(job_env))
        _tar_add_bytes(tf, ".cdesk/user.env", _lf(user_env))
        _tar_add_bytes(tf, ".cdesk/setup.sh", _lf(j["setup"]))
        _tar_add_bytes(tf, ".cdesk/build.sh", _lf(j["build"] + "\n" if j["build"] else ""))
        _tar_add_bytes(tf, ".cdesk/run.sh", _lf(j["run"] + "\n"))
    return n, path.stat().st_size
