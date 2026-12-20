"""`cdesk doctor`: check the setup and say how to fix what's missing."""

from __future__ import annotations

from .. import doctor, util
from .term import emit


def cmd_doctor(a) -> None:
    checks = doctor.run_all()
    failed = [c for c in checks if c.required and not c.ok]
    if a.json:
        emit({"ok": not failed, "checks": doctor.as_dicts(checks)})
    else:
        for c in checks:
            mark = "ok  " if c.ok else ("FAIL" if c.required else "warn")
            print(f"[{mark}] {c.name:34} {c.detail}")
            if not c.ok and c.fix:
                print(f"       fix: {c.fix}")
    if failed:
        util.die(f"{len(failed)} required check(s) failed")


def add(sub) -> None:
    s = sub.add_parser("doctor", help="check gcloud, login, project, billing, APIs, quota, image, Moonlight")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_doctor)
