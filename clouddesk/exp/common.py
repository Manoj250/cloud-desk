"""Paths and names shared by the experiment modules."""

from __future__ import annotations

from .. import config, util

EXP_DIR = config.STATE_DIR / "exps"
RUNNER = config.VM_DIR / "exp_runner.sh"
WORKDIR, RLOG = "/opt/exp", "/var/log/cdesk-exp"
USER = "exp"
DEFAULT_EXCLUDES = [
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".ipynb_checkpoints",
    "*.pyc",
    ".DS_Store",
    "runs",
]


def say(msg: str) -> None:
    util.log(f"[exp] {msg}")


def human(n: float) -> str:
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} GB"
