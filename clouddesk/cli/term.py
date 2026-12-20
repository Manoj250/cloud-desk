"""Terminal I/O for the CLI: prompts, JSON output and formatting."""

from __future__ import annotations

import getpass
import json
import sys

from .. import config, locks, state, util

PASSWORD_ENV = "CDESK_PROFILE_PASSWORD"


def ask(prompt: str, default: str = "") -> str:
    try:
        return input(prompt).strip().lstrip("\ufeff") or default
    except EOFError:
        return default


def confirm(prompt: str, yes: bool = False) -> bool:
    return yes or ask(f"{prompt} [y/N] ").lower() in ("y", "yes")


def new_password(name: str) -> str:
    """Ask twice for a profile's new password, without echoing it."""
    first = locks.check_new(getpass.getpass(f"New password for profile {name!r}: "))
    if getpass.getpass("Again: ") != first:
        util.die("the passwords don't match")
    return first


def profile_password(project: str, name: str, interactive: bool = True) -> str | None:
    """A locked profile's password, from the environment or a hidden prompt; None when there is no lock."""
    if not locks.is_locked(project, name):
        return None
    given = config.env(PASSWORD_ENV)
    if given:
        return given
    if not interactive:
        raise locks.Locked(f"profile {name!r} is locked: set {PASSWORD_ENV}, or run without -y/--json to be asked")
    return getpass.getpass(f"Password for profile {name!r}: ")


def pick(title: str, options: list[str], default: int = 1) -> int:
    """Numbered menu; returns the 0-based index."""
    print(f"\n{title}")
    for i, o in enumerate(options, 1):
        print(f"  {i:3}. {o}")
    a = ask(f"choose [{default}]: ", str(default))
    if not a.isdigit() or not 1 <= int(a) <= len(options):
        util.die(f"invalid choice {a!r}")
    return int(a) - 1


def emit(obj) -> None:
    """Machine-readable output for --json: one JSON document on stdout."""
    print(json.dumps(obj, indent=2, default=str))


def json_mode() -> None:
    """With --json, progress lines go to stderr so stdout holds only the JSON."""
    util.set_log(lambda m: print(m, file=sys.stderr, flush=True))


def egress_dest(interactive: bool = True) -> str:
    """Where this PC is (internet egress is priced by destination): CDESK_EGRESS_DEST, a saved choice, or a menu."""
    prefs = state.prefs()
    dest = config.env("CDESK_EGRESS_DEST") or prefs.get("egress_dest")
    if dest:
        return dest
    if not interactive:
        util.die("set CDESK_EGRESS_DEST in .env (where your PC is, e.g. India or Americas)")
    prefs["egress_dest"] = config.EGRESS_DESTS[
        pick("Where is your PC? (egress is priced by destination)", config.EGRESS_DESTS)
    ]
    state.save_prefs(prefs)
    return prefs["egress_dest"]


def fmt_bytes(n: int | None) -> str:
    if n is None:
        return "?"
    for u in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or u == "TiB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return "?"
