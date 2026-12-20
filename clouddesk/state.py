"""The running desktop session, as recorded on this PC."""

from __future__ import annotations

from . import config, util


def load() -> dict | None:
    return util.load_json(config.STATE_FILE)


def need() -> dict:
    st = load()
    if not st:
        util.die("no cloud-desk session recorded (launch one first)")
    return st


def save(st: dict) -> None:
    util.save_json(config.STATE_FILE, st)


def clear() -> None:
    config.STATE_FILE.unlink(missing_ok=True)


def prefs() -> dict:
    return util.load_json(config.PREFS_FILE, {}) or {}


def save_prefs(p: dict) -> None:
    util.save_json(config.PREFS_FILE, p)
