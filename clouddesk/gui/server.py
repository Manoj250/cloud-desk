"""Local HTTP API for the GUI page.

Listens on 127.0.0.1 only. The page itself needs ?t=<token>; every API call must send the same token
in X-Token and use a 127.0.0.1/localhost Host header, so other sites and programs can't drive it.
"""

from __future__ import annotations

import json
import secrets
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .. import config, costs, util

PAGE = config.WEB_DIR / "index.html"

# Background jobs that must not overlap: launch, teardown and profile deletion touch the same VM.
EXCLUSIVE = {
    "/api/launch": ("Tearing down", "Deleting profile"),
    "/api/down": ("Launching VM",),
    "/api/profile-delete": ("Launching VM", "Tearing down"),
}


def _queries(b, q: dict) -> dict:
    spot = q.get("spot") == "1"
    return {
        "/api/init": lambda: b.init_payload(),
        "/api/state": lambda: b.snapshot(int(q.get("since", 0))),
        "/api/specs": lambda: b.specs(q["region"], q["gpu"], spot, q["dest"], q.get("disk")),
        "/api/choices": lambda: b.launch_choices(),
        "/api/storage": lambda: b.storage_view(),
        "/api/image-estimate": lambda: b.image_estimate(q["region"]),
        "/api/warnings": lambda: b.warnings(q["region"], q["gpu"], spot, q["machine"]),
        "/api/history": costs.history_rows,
        "/api/plan-down": lambda: {k: v for k, v in b.plan_down().items() if k in ("items", "final_sync")},
    }


def _actions(b, p: dict) -> dict:
    """path -> (job label, function, args)."""
    name, password = p.get("name", ""), p.get("password")
    return {
        "/api/launch": ("Launching VM", b.launch, (p,)),
        "/api/connect": ("Connecting Moonlight", b.connect, (p.get("mbps"),)),
        "/api/pair": ("Pairing with PIN", b.pair, (p.get("pin", ""),)),
        "/api/webui": ("Opening Sunshine web UI", b.webui, ()),
        "/api/allow-ip": ("Updating firewall to your IP", b.allow_ip, (p.get("ip"),)),
        "/api/serial": ("Reading VM log", b.serial, ()),
        "/api/cost-now": ("Updating cost", b.tick, ()),
        "/api/down": ("Tearing down", b.down, (bool(p.get("force")),)),
        "/api/profile-create": ("Creating profile", b.create_profile, (name, p.get("region", ""), password)),
        "/api/profile-lock": ("Updating profile password", b.lock_profile, (name, p.get("new"), password)),
        "/api/profile-delete": ("Deleting profile", b.delete_profile, (name, p.get("confirm", ""), password)),
        "/api/profile-pull": ("Downloading profile", b.pull_profile, (name, p.get("part"), password)),
        "/api/image-build": ("Building image", b.build_image, (p.get("region", ""),)),
        "/api/image-delete": ("Deleting image", b.delete_image, (p.get("name", ""),)),
    }


def make_server(backend, token: str, port: int = 0) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "cloud-desk"

        def log_message(self, *a):
            pass

        def _send(self, code: int, body, ctype: str = "application/json") -> None:
            data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self) -> bool:
            port_ = self.server.server_address[1]
            if self.headers.get("Host", "") not in (f"127.0.0.1:{port_}", f"localhost:{port_}"):  # DNS rebinding
                return False
            return secrets.compare_digest(self.headers.get("X-Token", ""), token)

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/":
                if not secrets.compare_digest(q.get("t", ""), token):
                    return self._send(403, b"forbidden", "text/plain")
                html = PAGE.read_text(encoding="utf-8").replace("__TOKEN__", token)
                return self._send(200, html.encode(), "text/html; charset=utf-8")
            if not self._authorized():
                return self._send(403, {"error": "forbidden"})
            fn = _queries(backend, q).get(u.path)
            if not fn:
                return self._send(404, {"error": "not found"})
            try:
                return self._send(200, fn())
            except (util.CdeskError, KeyError, ValueError) as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                return self._send(500, {"error": str(e)})

        def do_POST(self):
            if not self._authorized():
                return self._send(403, {"error": "forbidden"})
            n = int(self.headers.get("Content-Length") or 0)
            try:
                p = json.loads(self.rfile.read(n) or b"{}") if n else {}
            except json.JSONDecodeError:
                return self._send(400, {"error": "bad JSON"})
            path = urlparse(self.path).path
            action = _actions(backend, p).get(path)
            if not action:
                return self._send(404, {"error": "not found"})
            label, fn, args = action
            blocking = backend.busy(*EXCLUSIVE.get(path, ()))
            if blocking:
                return self._send(409, {"error": f"wait: {blocking} is still running"})
            on_done = backend.log if path in ("/api/connect", "/api/pair") else None
            try:
                backend.run(label, fn, *args, on_done=on_done)
            except util.CdeskError as e:
                return self._send(409, {"error": str(e)})
            self._send(202, {"ok": True, "label": label})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
