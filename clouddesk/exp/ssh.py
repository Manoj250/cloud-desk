"""SSH to experiment VMs: a throwaway key per experiment, Windows OpenSSH, through an IAP tunnel."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

from .. import gcp, util
from . import common


def ssh_exe() -> str:
    win = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "OpenSSH" / "ssh.exe"
    return str(win) if win.exists() else (shutil.which("ssh") or util.die("ssh not found (install OpenSSH)"))


def make_key(d: Path) -> str:
    """Throwaway ed25519 key for this experiment; returns the public key line for metadata."""
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ed25519

    k = ed25519.Ed25519PrivateKey.generate()
    kp = d / "id_ed25519"
    kp.write_bytes(k.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.OpenSSH, ser.NoEncryption()))
    if os.name == "nt":  # OpenSSH refuses keys that other accounts can read
        who = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ['USERNAME']}".lstrip("\\")
        r = subprocess.run(
            ["icacls", str(kp), "/inheritance:r", "/grant:r", f"{who}:F"],
            capture_output=True,
            text=True,
            creationflags=gcp.NO_WINDOW,
        )
        if r.returncode:
            util.die(f"could not restrict the SSH key's permissions: {r.stdout or r.stderr}")
    else:
        kp.chmod(0o600)
    pub = k.public_key().public_bytes(ser.Encoding.OpenSSH, ser.PublicFormat.OpenSSH).decode()
    return f"{pub} {common.USER}"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TunnelDown(util.CdeskError):
    pass


class Conn:
    """SSH to the experiment VM through an IAP tunnel on a local port (reopened if it drops)."""

    def __init__(self, rec: dict):
        self.rec = rec
        self.dir = common.EXP_DIR / rec["id"]
        self.tunnel: gcp.Tunnel | None = None
        self.port = 0
        self.lock = threading.Lock()

    def _tunnel(self) -> int:
        with self.lock:
            if self.tunnel and self.tunnel.alive():
                return self.port
            self.close()
            self.port = free_port()
            # No start-up connection check: right after boot sshd isn't listening yet, and with the check
            # gcloud would exit instead of waiting; ssh retries take care of "not up yet".
            self.tunnel = gcp.Tunnel(
                self.rec,
                port=self.port,
                remote=22,
                name=self.rec["vm"],
                wait=0,
                extra=("--iap-tunnel-disable-connection-check",),
                log=self.dir / "tunnel.log",
            )
            for _ in range(60):
                try:
                    socket.create_connection(("127.0.0.1", self.port), 1).close()
                    break
                except OSError:
                    if not self.tunnel.alive():
                        raise TunnelDown("the IAP tunnel exited: " + self.tunnel_log_tail()) from None
                    time.sleep(0.5)
            return self.port

    def tunnel_log_tail(self, n: int = 3) -> str:
        p = self.dir / "tunnel.log"
        text = p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
        lines = [ln for ln in text.splitlines() if ln.strip() and "Testing if tunnel" not in ln]
        return " | ".join(lines[-n:]) or "(no output)"

    def args(self, cmd: str) -> list[str]:
        port = self._tunnel()
        fw = lambda p: str(p).replace("\\", "/")  # noqa: E731
        return [
            ssh_exe(),
            "-i",
            fw(self.dir / "id_ed25519"),
            "-p",
            str(port),
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            f"UserKnownHostsFile={fw(self.dir / ('known_hosts_' + str(self.rec['instance_id'])))}",
            "-o",
            "ConnectTimeout=25",
            "-o",
            "ServerAliveInterval=20",
            "-o",
            "ServerAliveCountMax=3",
            "-o",
            "LogLevel=ERROR",
            f"{common.USER}@127.0.0.1",
            cmd,
        ]

    def run(self, cmd: str, stdin=None, stdout=None, timeout: float | None = 300, tries: int = 3):
        r = None
        for i in range(tries):
            if stdin is not None and hasattr(stdin, "seek"):
                stdin.seek(0)
            if stdout is not None and hasattr(stdout, "seek"):
                stdout.seek(0)
                stdout.truncate()
            try:
                r = subprocess.run(
                    self.args(cmd),
                    stdin=stdin if stdin is not None else subprocess.DEVNULL,
                    stdout=stdout if stdout is not None else subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=timeout,
                    creationflags=gcp.NO_WINDOW,
                )
            except subprocess.TimeoutExpired:
                r = subprocess.CompletedProcess(cmd, 255, b"", b"timed out")
            except TunnelDown as e:
                r = subprocess.CompletedProcess(cmd, 255, b"", str(e).encode())
            if r.returncode != 255:  # 255 = ssh itself failed (tunnel/VM not reachable): reconnect
                return r
            self.close()
            time.sleep(3 + 2 * i)
        return r

    def popen(self, cmd: str) -> subprocess.Popen:
        return subprocess.Popen(
            self.args(cmd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=gcp.NO_WINDOW,
        )

    def wait_ready(self, minutes: float = 8) -> None:
        """Until sshd is up and the guest agent has created the user from our key."""
        t0, r = time.time(), None
        while time.time() - t0 < minutes * 60:
            r = self.run("true", timeout=40, tries=1)
            if r.returncode == 0:
                common.say(f"SSH ready after {time.time() - t0:.0f}s")
                return
            time.sleep(5)
        why = (r.stderr.decode(errors="replace").strip() if r and r.stderr else "") or "no answer"
        util.die(f"SSH to the VM did not come up in {minutes:g} min: {why[-300:]} | tunnel: {self.tunnel_log_tail()}")

    def close(self) -> None:
        if self.tunnel:
            self.tunnel.close()
            self.tunnel = None
