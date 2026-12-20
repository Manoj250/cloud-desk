"""Optional passwords on storage profiles, kept as salted scrypt hashes in the local history database.

A lock stops cloud-desk on this PC from launching with, downloading or deleting the profile. It is not
encryption: anyone with access to the Google Cloud project can still read the buckets directly.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from contextlib import closing

from . import costs, util

MIN_LENGTH = 4
N, R, P = 2**15, 8, 3
MAXMEM = 128 * 2**20
SCHEMA = """
CREATE TABLE IF NOT EXISTS profile_locks (
  project TEXT NOT NULL, profile TEXT NOT NULL, hash TEXT NOT NULL, updated TEXT NOT NULL,
  PRIMARY KEY (project, profile)
)
"""


class Locked(util.CdeskError):
    """The profile has a password, and it was missing or wrong."""

    exit_code = 4


def _db():
    con = costs.db()
    con.execute(SCHEMA)
    return con


def hash_password(password: str) -> str:
    """scrypt$N$r$p$salt$digest, so the cost can be raised later without breaking stored hashes."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=N, r=R, p=P, maxmem=MAXMEM)
    return f"scrypt${N}${R}${P}${salt.hex()}${digest.hex()}"


def matches(password: str, stored: str) -> bool:
    _, n, r, p, salt, digest = stored.split("$")
    got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), maxmem=MAXMEM)
    return hmac.compare_digest(got, bytes.fromhex(digest))


def _stored(project: str, name: str) -> str | None:
    with closing(_db()) as con:
        row = con.execute("SELECT hash FROM profile_locks WHERE project=? AND profile=?", (project, name)).fetchone()
    return row["hash"] if row else None


def is_locked(project: str, name: str) -> bool:
    return _stored(project, name) is not None


def locked_names(project: str) -> set[str]:
    with closing(_db()) as con:
        return {r["profile"] for r in con.execute("SELECT profile FROM profile_locks WHERE project=?", (project,))}


def require(project: str, name: str, password: str | None) -> None:
    """Raise Locked unless the profile has no lock or the password is right."""
    stored = _stored(project, name)
    if stored is None:
        return
    if not password:
        raise Locked(f"profile {name!r} is locked: its password is needed")
    if not matches(password, stored):
        raise Locked(f"wrong password for profile {name!r}")


def check_new(password: str) -> str:
    if len(password or "") < MIN_LENGTH:
        util.die(f"the password needs at least {MIN_LENGTH} characters")
    return password


def set_password(project: str, name: str, new: str, current: str | None = None) -> None:
    """Lock the profile, or change its password (which needs the current one)."""
    require(project, name, current)
    hashed = hash_password(check_new(new))
    with closing(_db()) as con, con:
        con.execute(
            "INSERT OR REPLACE INTO profile_locks VALUES (?, ?, ?, ?)", (project, name, hashed, util.now().isoformat())
        )


def remove(project: str, name: str, current: str | None) -> None:
    require(project, name, current)
    forget(project, name)


def forget(project: str, name: str) -> None:
    """Drop the lock of a profile that no longer exists."""
    with closing(_db()) as con, con:
        con.execute("DELETE FROM profile_locks WHERE project=? AND profile=?", (project, name))
