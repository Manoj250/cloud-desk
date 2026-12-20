"""experiment.toml: the example, parsing with validation, and picking the machine."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from .. import compute, config, pricing, state, util
from . import common

EXAMPLE = '''# cloud-desk experiment. Run it:  cdesk exp run experiment.toml   (--dry-run to just plan)
name = "hello-exp"

[vm]
# Either an exact machine type ...
machine = "e2-standard-4"
# ... or leave machine out and ask for at least this much; the cheapest fit is picked:
# vcpu = 8
# ram_gb = 32
# family = ["e2", "n2d", "c2d"]   # families to compare (default e2). Also n1, n2, c3, c3d, g2
gpu = "none"            # none | t4 (on n1-*) | l4 (g2-* machines)
# gpu_count = 1
spot = true             # ~60-90% cheaper, but Google may reclaim it any time (see [spot])
region = "asia-south1"  # default: CDESK_REGION
# zone = "asia-south1-a"
disk_gb = 50
max_hours = 2           # HARD cap: the VM deletes itself after this long, no matter what
linger_minutes = 20     # after the run, wait this long for your PC to collect, then power off
# image = "ubuntu-2404-lts-amd64"       # image family
# image_project = "ubuntu-os-cloud"

[deps]
apt = []                # e.g. ["build-essential", "ffmpeg"]
pip = ["numpy"]         # goes into a venv at /opt/exp/.venv, which is first on PATH
# requirements = "requirements.txt"
# setup = """          # extra shell, run as root in the workdir
# curl -fsSL https://example.com/install.sh | sh
# """

[files]
upload = ["."]          # paths relative to this file; they land in /opt/exp (the workdir)
exclude = [".git", "__pycache__", ".venv", "runs", "*.pt"]

[build]
# cmd = "make -j$(nproc)"

[run]
cmd = "python train.py"
env = { EPOCHS = "5" }  # plus CDESK_ATTEMPT, CDESK_RESUMED, CDESK_EXP, CDESK_WORKDIR

[output]
files = ["results/**", "*.json"]   # globs in the workdir, copied back into <dest>/outputs/
dest = "runs/{name}-{ts}"          # relative to this file; also gets stdout.log, setup.log, result.json
sync_minutes = 10                  # also pull outputs while running (0 = only at the end)

[stream]
# websocket = "ws://localhost:9000/ingest"     # push every stdout line here (JSON messages)
# headers = { Authorization = "Bearer ..." }
# serve = 8765                                 # and/or serve them: ws://127.0.0.1:8765 + a viewer page

[spot]
retries = 2                 # recreate the VM this many times after a reclaim
fallback_on_demand = false  # no spot capacity in any zone -> use on-demand instead
'''


_ITEM = re.compile(r"^\S+$")  # one apt/pip item (each is shell-quoted on the VM)


_GLOB = re.compile(r"^[\w.\-/*?\[\]]+$")


_ENVK = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _strlist(v, what: str) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        util.die(f"{what} must be a list of strings")
    return v


def load_spec(path: str | Path) -> dict:
    p = Path(path).resolve()
    if not p.is_file():
        util.die(f"no spec file at {p}")
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        util.die(f"{p.name}: {e}")
    known = {"name", "vm", "deps", "files", "build", "run", "output", "stream", "spot"}
    unknown = set(raw) - known
    if unknown:
        util.die(f"{p.name}: unknown section/key {', '.join(sorted(unknown))} (known: {', '.join(sorted(known))})")
    vm, deps, files = raw.get("vm", {}), raw.get("deps", {}), raw.get("files", {})
    run, out, stream, sp = raw.get("run", {}), raw.get("output", {}), raw.get("stream", {}), raw.get("spot", {})
    cfg = state.prefs()
    name = str(raw.get("name") or p.stem)
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:20].strip("-") or "exp"
    spot = bool(vm.get("spot", False))
    j = {
        "name": name,
        "slug": slug,
        "spec_file": str(p),
        "base": str(p.parent),
        "machine": vm.get("machine"),
        "vcpu": vm.get("vcpu"),
        "ram_gb": vm.get("ram_gb"),
        "family": _strlist(vm.get("family"), "vm.family") or ["e2"],
        "gpu": str(vm.get("gpu", "none")).lower(),
        "gpu_count": int(vm.get("gpu_count", 1)),
        "spot": spot,
        "region": vm.get("region") or cfg.get("region") or config.DEFAULT_REGION,
        "zone": vm.get("zone"),
        "disk_gb": int(vm.get("disk_gb", 50)),
        "max_hours": float(vm.get("max_hours", 4)),
        "linger_minutes": int(vm.get("linger_minutes", 20)),
        "image": vm.get("image", "ubuntu-2404-lts-amd64"),
        "image_project": vm.get("image_project", "ubuntu-os-cloud"),
        "apt": _strlist(deps.get("apt"), "deps.apt"),
        "pip": _strlist(deps.get("pip"), "deps.pip"),
        "requirements": str(deps.get("requirements") or ""),
        "setup": str(deps.get("setup") or ""),
        "upload": _strlist(files.get("upload", ["."]), "files.upload"),
        "exclude": _strlist(files.get("exclude", common.DEFAULT_EXCLUDES), "files.exclude"),
        "build": str((raw.get("build") or {}).get("cmd") or ""),
        "run": str(run.get("cmd") or ""),
        "env": {str(k): str(v) for k, v in (run.get("env") or {}).items()},
        "outputs": _strlist(out.get("files"), "output.files"),
        "dest": str(out.get("dest", "runs/{name}-{ts}")),
        "sync_minutes": float(out.get("sync_minutes", 10 if spot else 0)),
        "ws_url": stream.get("websocket"),
        "ws_headers": {str(k): str(v) for k, v in (stream.get("headers") or {}).items()},
        "ws_serve": stream.get("serve"),
        "ws_serve_host": str(stream.get("serve_host", "127.0.0.1")),
        "retries": int(sp.get("retries", 2)) if spot else 0,
        "fallback_on_demand": bool(sp.get("fallback_on_demand", False)),
    }
    # ---- validation (fail here, before anything is created)
    if not j["run"].strip():
        util.die("[run] cmd is required")
    if j["gpu"] not in config.GPUS:
        util.die(f"vm.gpu must be one of {', '.join(config.GPUS)}")
    if not j["machine"] and not (j["vcpu"] or j["ram_gb"]):
        util.die('[vm] needs machine = "...", or vcpu / ram_gb to pick the cheapest fit')
    for f in j["family"]:
        if f not in config.FAMILIES:
            util.die(f"vm.family {f!r} unknown (known: {', '.join(config.FAMILIES)})")
    if not 0.5 <= j["max_hours"] <= 24 * 14:
        util.die("vm.max_hours must be between 0.5 and 336")
    if not 10 <= j["disk_gb"] <= 4000:
        util.die("vm.disk_gb must be between 10 and 4000")
    if not 1 <= j["linger_minutes"] <= 24 * 60:
        util.die("vm.linger_minutes must be between 1 and 1440")
    for item in j["apt"] + j["pip"]:
        if not _ITEM.match(item):
            util.die(f"dependency {item!r}: one package (spec) per entry, no spaces")
    for k in j["env"]:
        if not _ENVK.match(k):
            util.die(f"run.env name {k!r} is not a valid environment variable name")
    for g in j["outputs"]:
        if not _GLOB.match(g) or g.startswith("/") or ".." in g.split("/"):
            util.die(f"output glob {g!r}: relative to the workdir, letters/digits/._-/*?[] only")
    if j["requirements"] and (j["requirements"].startswith("/") or ".." in j["requirements"]):
        util.die("deps.requirements is a path inside the upload (workdir)")
    if j["ws_url"] and not re.match(r"^wss?://", str(j["ws_url"])):
        util.die("stream.websocket must start with ws:// or wss://")
    if j["ws_serve"] is not None and not (isinstance(j["ws_serve"], int) and 1024 <= j["ws_serve"] <= 65535):
        util.die("stream.serve is a local port number (1024-65535)")
    if j["sync_minutes"] and j["sync_minutes"] < 1:
        util.die("output.sync_minutes: 0 (off) or at least 1")
    return j


def resolve_machine(j: dict, project: str, skus, dest: str | None, spot: bool | None = None):
    """(pricing.Spec, rates) for the spec: the exact machine, or the cheapest one meeting vcpu/ram_gb."""
    spot = j["spot"] if spot is None else spot
    if j["machine"]:
        fam = j["machine"].split("-", 1)[0]
        g = config.GPUS.get(j["gpu"])
        if g and fam != g["family"]:
            util.die(f"gpu {j['gpu']} needs a {g['family']}-* machine, not {j['machine']}")
        cands = [
            s
            for s in compute.machine_specs(project, j["region"], j["gpu"], spot, family=fam, max_vcpu=416)
            if s.machine == j["machine"]
        ]
        if not cands:
            util.die(f"{j['machine']} is not offered in {j['region']}" + (f" with a {j['gpu']} GPU" if g else ""))
    else:
        fams = [config.GPUS[j["gpu"]]["family"]] if config.GPUS.get(j["gpu"]) else j["family"]
        cands = []
        for fam in fams:
            cands += [
                s
                for s in compute.machine_specs(project, j["region"], j["gpu"], spot, family=fam, max_vcpu=416)
                if s.vcpu >= (j["vcpu"] or 0) and s.ram_gb >= (j["ram_gb"] or 0)
            ]
        if not cands:
            util.die(
                f"no {'/'.join(fams)} machine in {j['region']} has >= {j['vcpu'] or 0} vCPU and "
                f">= {j['ram_gb'] or 0} GB"
            )
    best = None
    for s in cands:
        if s.gpu != "none" and s.family == "n1":
            s.gpu_count = max(1, j["gpu_count"])
        r = pricing.rates(skus, j["region"], s, dest, disk_gb=j["disk_gb"])
        if r and (best is None or r["fixed_hr"] < best[1]["fixed_hr"]):
            best = (s, r)
    if not best:
        util.die(f"no price found for {', '.join(sorted({s.machine for s in cands}))[:200]} in {j['region']}")
    return best
