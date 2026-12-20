"""The shell scripts cloud-desk sends to its VMs (clouddesk/vm)."""

from __future__ import annotations

import hashlib

from . import config, util

SHUTDOWN_SCRIPT = (
    "#!/bin/bash\n[ -x /usr/local/bin/cdesk-shutdown-sync ] && /usr/local/bin/cdesk-shutdown-sync\nexit 0\n"
)


def recipe_hash() -> str:
    """Fingerprint of provision.sh's commands (comments and blank lines ignored); other images are stale."""
    lines = [ln.rstrip() for ln in util.lf(config.VM_DIR / "provision.sh").decode("utf-8").split("\n")]
    code = "\n".join(ln for ln in lines if ln.strip() and not ln.lstrip().startswith("#"))
    return hashlib.sha256(code.encode("utf-8")).hexdigest()[:12]


def metadata_files() -> str:
    """startup.sh + provision.sh (LF line endings) as a --metadata-from-file value."""
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    files = {}
    for key, src in (("startup-script", "startup.sh"), ("cdesk-provision", "provision.sh")):
        dst = config.STATE_DIR / src.replace(".sh", ".lf.sh")
        dst.write_bytes(util.lf(config.VM_DIR / src))
        files[key] = dst
    return ",".join(f"{k}={v}" for k, v in files.items())
