"""Moonlight on this PC and Sunshine on the VM: a fixed host identity, pairing and streaming.

Every VM gets the same Sunshine identity and pre-trusts this PC's Moonlight certificate,
so Moonlight pairs once and then connects to each new VM without a PIN.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import re
import shutil
import ssl
import subprocess
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from . import compute, config, gcp, pricing, util

ML_REG = r"Software\Moonlight Game Streaming Project\Moonlight"


def connect_help(st: dict) -> str:
    ip = compute.external_ip(compute.describe_vm(st)) or "?"
    return (
        f"READY ({ip}). Click Connect: it pairs Moonlight the first time and opens the desktop.\n"
        f"Connect streams at {st.get('mbps', config.STREAM_MBPS)} Mbps (change it under Stream bitrate).\n"
        f"Sunshine web UI login: {st['sunshine_user']} / {st['sunshine_pass']}"
    )


def sunshine_api(st: dict, path: str, body: dict | None = None, port: int = 47990, method: str | None = None) -> dict:
    """Call Sunshine's web API through an open IAP tunnel on localhost:port (self-signed cert)."""
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    auth = base64.b64encode(f"{st['sunshine_user']}:{st['sunshine_pass']}".encode()).decode()
    req = urllib.request.Request(
        f"https://localhost:{port}{path}",
        method=method or ("POST" if body else "GET"),
        data=json.dumps(body).encode() if body else None,
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=40) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise OSError(f"Sunshine {path} -> HTTP {e.code}: {e.read().decode(errors='replace')[:200]}") from None


def pair(st: dict, pin: str, name: str = "my-pc") -> str:
    """Answer the pairing request Moonlight is showing with its 4-digit PIN."""
    if not re.fullmatch(r"\d{4}", pin):
        util.die("the PIN is the 4 digits Moonlight shows")
    t = gcp.Tunnel(st)
    try:
        pending = sunshine_api(st, "/api/pin").get("pairings") or []
        if not pending:
            util.die(
                "no pairing request is waiting on the VM. In Moonlight, click the PC so it shows a PIN, "
                "then enter that PIN here."
            )
        # Sunshine accepts a client only if exactly one trusted entry matches its cert, so start clean.
        for cl in sunshine_api(st, "/api/clients/list").get("named_certs") or []:
            sunshine_api(st, "/api/clients/unpair", {"uuid": cl["uuid"]})
        r = sunshine_api(st, "/api/pin", {"pairing_id": pending[-1]["id"], "pin": pin, "name": name})
        if str(r.get("status")).lower() != "true":
            util.die("Sunshine rejected the PIN (wrong PIN, or the request expired). Try again.")
        return "paired: Moonlight can now open the desktop"
    except OSError as e:
        util.die(f"pairing failed ({e}). Fallback: open the Web UI and enter the PIN on its PIN page.")
    finally:
        t.close()


def identity() -> dict:
    """The fixed Sunshine identity (uniqueid + server cert/key), created once and kept in the state dir."""
    ident = util.load_json(config.IDENTITY_FILE)
    if ident:
        return ident
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Sunshine Gamestream Host")])
    t0 = util.now() - dt.timedelta(days=1)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(t0)
        .not_valid_after(t0 + dt.timedelta(days=20 * 365))
        .sign(key, hashes.SHA256())
    )
    ident = {
        "uniqueid": str(uuid.uuid4()).upper(),
        "cert": cert.public_bytes(serialization.Encoding.PEM).decode(),
        "key": key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode(),
    }
    util.save_json(config.IDENTITY_FILE, ident)
    util.log("created a fixed Sunshine identity (kept in the state dir, reused on every VM)")
    return ident


def _qt_bytes(v) -> str:
    """QSettings stores a QByteArray as '@ByteArray(...)' in the registry."""
    s = v.decode() if isinstance(v, bytes) else str(v)
    return s[len("@ByteArray(") : -1] if s.startswith("@ByteArray(") and s.endswith(")") else s


def client_cert() -> str | None:
    """Moonlight's public client certificate from the registry (its private key is never read)."""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, ML_REG) as k:
            cert = _qt_bytes(winreg.QueryValueEx(k, "certificate")[0])
        return cert if "BEGIN CERTIFICATE" in cert else None
    except (ImportError, OSError):
        return None


def known_hosts() -> list[dict]:
    """Hosts Moonlight remembers: uuid, name, address and whether it is paired (holds a server cert)."""
    out = []
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, ML_REG + r"\hosts") as hk:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(hk, i)
                except OSError:
                    break
                i += 1
                with winreg.OpenKey(hk, sub) as h:

                    def val(n):
                        try:
                            return winreg.QueryValueEx(h, n)[0]
                        except OSError:
                            return ""

                    body = re.sub(r"-----[A-Z ]+-----|\s|\\n", "", _qt_bytes(val("srvcert")))
                    out.append(
                        {
                            "uuid": str(val("uuid")).upper(),
                            "name": str(val("hostname")),
                            "address": str(val("manualaddress")),
                            "paired": len(body) > 200,
                        }
                    )
    except (ImportError, OSError):
        pass
    return out


def exe() -> str | None:
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"), os.environ.get("LOCALAPPDATA")):
        if base:
            p = Path(base) / "Moonlight Game Streaming" / "Moonlight.exe"
            if p.exists():
                return str(p)
    return shutil.which("Moonlight") or shutil.which("moonlight")


def running() -> bool:
    if os.name != "nt":
        return False
    r = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq Moonlight.exe", "/NH"],
        capture_output=True,
        text=True,
        creationflags=gcp.NO_WINDOW,
    )
    return "moonlight.exe" in r.stdout.lower()


def connect(st: dict, stream: bool = True, mbps: int | None = None) -> str:
    """Open the VM's Desktop in Moonlight (`Moonlight stream <host> Desktop`), or explain first-time pairing."""
    path = exe() or util.die("Moonlight not found; install it first")
    ip = compute.external_ip(compute.describe_vm(st)) or util.die("VM has no IP (is it running?)")
    uid = (st.get("sunshine_uniqueid") or "").upper()
    hosts = known_hosts()
    stale = [h for h in hosts if h["address"] == ip and h["uuid"] != uid]
    if stale:
        util.die(
            f"Moonlight remembers an older '{stale[0]['name'] or 'cdesk-vm'}' at {ip} with a different "
            "identity. In Moonlight, right-click that PC → Delete PC, then click Connect again."
        )
    if not any(h["uuid"] == uid and h["paired"] for h in hosts):
        # Moonlight's CLI pairing saves an empty server cert, so pairing goes through its own screen.
        if not running():
            subprocess.Popen([path])
        return (
            f"FIRST-TIME PAIRING: in Moonlight click the cdesk-vm PC (or + → {ip}). It shows a 4-digit "
            "PIN: type it into the PIN box here and click Pair. Then click Connect again. "
            "Future VMs reuse this pairing, no PIN needed."
        )
    mbps = int(mbps or st.get("mbps") or config.STREAM_MBPS)
    if not 1 <= mbps <= 150:
        util.die(f"bitrate {mbps} Mbps is out of range (1-150)")
    if not stream:
        return "paired"
    subprocess.Popen(
        [
            path,
            "stream",
            ip,
            "Desktop",
            "--resolution",
            st.get("res", "1280x720"),
            "--bitrate",
            str(mbps * 1000),
            "--fps",
            "60",
        ]
    )
    per_hr = pricing.egress_gib_per_hr(mbps) * st["rates"]["egress_gib"]
    return (
        f"streaming {ip} → Desktop at {st.get('res')} / {mbps} Mbps "
        f"(≈${per_hr:.2f}/hr data at a busy screen; Ctrl+Alt+Shift+Q to quit)"
    )
