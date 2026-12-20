"""Google Cloud access: the gcloud CLI, REST calls with its token, and IAP tunnels."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import config, util

GCLOUD = shutil.which("gcloud")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console windows from the GUI on Windows

_token: dict = {}


class GcloudError(util.CdeskError):
    pass


def gcloud(*args: str, project: str | None = None, fmt_json: bool = True, check: bool = True):
    """Run gcloud. Returns parsed JSON (or text with fmt_json=False); None on failure when check=False."""
    if not GCLOUD:
        util.die("gcloud CLI not found on PATH")
    cmd = [GCLOUD, *args, "--quiet"]
    if project:
        cmd.append(f"--project={project}")
    if fmt_json:
        cmd.append("--format=json")
    r = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=NO_WINDOW,
    )
    if r.returncode != 0:
        if check:
            raise GcloudError(r.stderr.strip() or r.stdout.strip())
        return None
    if not fmt_json:
        return r.stdout.strip()
    return json.loads(r.stdout) if r.stdout.strip() else None


def active_project() -> str:
    """CDESK_PROJECT, else gcloud's default project. Every call passes --project explicitly."""
    p = config.env("CDESK_PROJECT") or gcloud("config", "get-value", "project", fmt_json=False)
    if not p:
        util.die("no project configured: set CDESK_PROJECT in .env")
    return p


def token() -> str:
    if not _token or time.time() - _token["t"] > 30 * 60:  # tokens live ~60 min
        _token.update(v=gcloud("auth", "print-access-token", fmt_json=False), t=time.time())
    return _token["v"]


def api_get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token()}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


class Tunnel:
    """IAP tunnel from localhost:port to a VM port (default: Sunshine's web UI, never open to the internet)."""

    def __init__(
        self,
        st: dict,
        port: int = 47990,
        remote: int = 47990,
        name: str = config.VM,
        wait: float = 6,
        extra: tuple[str, ...] = (),
        log: Path | None = None,
    ):
        self.port = port
        err = open(log, "ab") if log else subprocess.DEVNULL
        try:
            self.p = subprocess.Popen(
                [
                    GCLOUD,
                    "compute",
                    "start-iap-tunnel",
                    name,
                    str(remote),
                    f"--local-host-port=localhost:{port}",
                    f"--zone={st['zone']}",
                    f"--project={st['project']}",
                    *extra,
                ],
                stdout=subprocess.DEVNULL,
                stderr=err,
                stdin=subprocess.DEVNULL,
                creationflags=NO_WINDOW,
            )
        finally:
            if log:
                err.close()
        time.sleep(wait)

    def alive(self) -> bool:
        return self.p.poll() is None

    def close(self) -> None:
        if self.p.poll() is not None:
            return
        if sys.platform == "win32":
            # gcloud is a .cmd wrapper: kill the whole tree, or the Python child holding the tunnel survives.
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(self.p.pid)], capture_output=True, creationflags=NO_WINDOW
            )
        else:
            self.p.terminate()
        try:
            self.p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.p.kill()
