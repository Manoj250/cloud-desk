"""Errors, logging and small file helpers shared by every module."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable
from pathlib import Path

_sink: Callable[[str], None] = print


class CdeskError(Exception):
    """An expected failure with a message meant for the user. exit_code is the CLI's exit status."""

    exit_code = 1


class SetupFailed(CdeskError):
    """The desktop VM reported a failed setup."""

    exit_code = 2


def die(msg: str):
    raise CdeskError(msg)


def log(msg) -> None:
    _sink(str(msg))


def set_log(fn: Callable[[str], None]) -> None:
    """Send log lines somewhere else (the GUI collects them for its activity panel)."""
    global _sink
    _sink = fn


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def load_json(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2), encoding="utf-8")


def lf(path: Path) -> bytes:
    """File contents with Linux line endings (for scripts sent to VMs)."""
    return path.read_bytes().replace(b"\r\n", b"\n")
