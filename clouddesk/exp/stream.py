"""Live output: a minimal RFC 6455 websocket client and server, and a hub that fans out log lines."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import socket
import ssl
import threading
import time
from collections import deque
from urllib.parse import urlparse

from .. import util
from . import common


def ws_frame(payload: bytes, mask: bool, opcode: int = 1) -> bytes:
    hdr = bytearray([0x80 | opcode])
    n, m = len(payload), 0x80 if mask else 0
    if n < 126:
        hdr.append(m | n)
    elif n < 65536:
        hdr += bytes([m | 126]) + n.to_bytes(2, "big")
    else:
        hdr += bytes([m | 127]) + n.to_bytes(8, "big")
    if mask:
        key = os.urandom(4)
        hdr += key
        payload = bytes(b ^ key[i & 3] for i, b in enumerate(payload))
    return bytes(hdr) + payload


def _ws_accept(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()


class Reader:
    """Buffered reads on a socket: the HTTP handshake, then frames (bytes that arrived right after the
    headers, e.g. a server's first frames, are kept, not lost)."""

    def __init__(self, sock: socket.socket):
        self.sock, self.buf = sock, b""

    def _fill(self) -> None:
        c = self.sock.recv(65536)
        if not c:
            raise OSError("connection closed")
        self.buf += c

    def headers(self, limit: int = 16384) -> str:
        while b"\r\n\r\n" not in self.buf:
            if len(self.buf) > limit:
                raise OSError("handshake too large")
            self._fill()
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        return head.decode("latin-1")

    def exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            self._fill()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out


def ws_read_frame(r: Reader) -> tuple[int, bytes]:
    b0, b1 = r.exact(2)
    n = b1 & 0x7F
    if n == 126:
        n = int.from_bytes(r.exact(2), "big")
    elif n == 127:
        n = int.from_bytes(r.exact(8), "big")
    key = r.exact(4) if b1 & 0x80 else None
    data = r.exact(n) if n else b""
    if key:
        data = bytes(b ^ key[i & 3] for i, b in enumerate(data))
    return b0 & 0x0F, data


class WsClient:
    """Minimal RFC 6455 client: connect, send text frames (masked). Enough to push log lines."""

    def __init__(self, url: str, headers: dict | None = None, timeout: float = 15):
        u = urlparse(url)
        secure = u.scheme == "wss"
        port = u.port or (443 if secure else 80)
        sock = socket.create_connection((u.hostname, port), timeout=timeout)
        if secure:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.hostname)
        key = base64.b64encode(os.urandom(16)).decode()
        host = u.hostname if not u.port else f"{u.hostname}:{u.port}"
        extra = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
        sock.sendall(
            (
                f"GET {(u.path or '/') + ('?' + u.query if u.query else '')} HTTP/1.1\r\nHost: {host}\r\n"
                f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n{extra}\r\n"
            ).encode()
        )
        self.reader = Reader(sock)
        head = self.reader.headers()
        if " 101 " not in head.split("\r\n", 1)[0] + " ":
            raise OSError(f"websocket handshake refused: {head.splitlines()[0]}")
        if _ws_accept(key).lower() not in head.lower():
            raise OSError("websocket handshake: bad Sec-WebSocket-Accept")
        self.sock = sock
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self):  # answer pings, notice closes
        try:
            while True:
                op, data = ws_read_frame(self.reader)
                if op == 9:
                    self.sock.sendall(ws_frame(data, True, 10))
                elif op == 8:
                    break
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def send(self, text: str) -> None:
        self.sock.sendall(ws_frame(text.encode("utf-8"), mask=True))

    def close(self) -> None:
        try:
            self.sock.sendall(ws_frame(b"", True, 8))
            self.sock.close()
        except OSError:
            pass


VIEWER = """<!doctype html><meta charset=utf-8><title>__NAME__ - cloud-desk experiment</title>
<style>body{margin:0;background:#0b0f17;color:#d6deeb;font:13px/1.45 ui-monospace,Consolas,monospace}
header{position:sticky;top:0;background:#121a28;padding:8px 14px;border-bottom:1px solid #22304a}
b{color:#7fdbca}#st{color:#ffcb6b}pre{margin:0;padding:10px 14px;white-space:pre-wrap;word-break:break-all}
.c{color:#82aaff}</style><header><b>__NAME__</b> &middot; <span id=st>connecting...</span></header><pre id=o></pre>
<script>const o=document.getElementById('o'),st=document.getElementById('st');
function go(){const ws=new WebSocket('ws://'+location.host+'/');ws.onopen=()=>st.textContent='live';
ws.onclose=()=>{st.textContent='disconnected, retrying...';setTimeout(go,2000)};
ws.onmessage=e=>{const m=JSON.parse(e.data),end=innerHeight+scrollY>=document.body.scrollHeight-40;
if(m.type==='line'){const d=document.createElement('span');if(m.line.startsWith('==> [cdesk]'))d.className='c';
d.textContent=m.line+'\\n';o.append(d)}else if(m.type==='status')st.textContent=m.status;
else if(m.type==='end')st.textContent='finished: exit '+m.exit;if(end)scrollTo(0,document.body.scrollHeight)}}
go()</script>"""


class Hub:
    """Fans out experiment events: pushes to a websocket URL and/or serves a local websocket + viewer.
    Messages are JSON: {type: line|status|end, exp, t, ...}. Late viewers get the recent backlog."""

    def __init__(self, j: dict, exp_id: str):
        self.exp_id, self.name = exp_id, j["name"]
        self.backlog: deque[str] = deque(maxlen=5000)
        self.lock = threading.Lock()
        self.clients: list[tuple[socket.socket, threading.Lock]] = []
        self.q: queue.Queue[str] = queue.Queue(maxsize=20000)
        self.stop = threading.Event()
        self.url, self.headers = j.get("ws_url"), j.get("ws_headers") or {}
        self.srv = None
        if self.url:
            threading.Thread(target=self._push_loop, daemon=True).start()
        if j.get("ws_serve"):
            self.srv = socket.create_server((j["ws_serve_host"], int(j["ws_serve"])))
            threading.Thread(target=self._accept_loop, daemon=True).start()
            common.say(
                f"live view: http://{j['ws_serve_host']}:{j['ws_serve']}/  (websocket at ws://"
                f"{j['ws_serve_host']}:{j['ws_serve']}/)"
            )

    def emit(self, typ: str, **kw) -> None:
        msg = json.dumps({"type": typ, "exp": self.exp_id, "t": util.now().isoformat(timespec="seconds"), **kw})
        with self.lock:
            self.backlog.append(msg)
            clients = list(self.clients)
        frame = ws_frame(msg.encode("utf-8"), mask=False)
        for c, lk in clients:
            try:
                with lk:
                    c.sendall(frame)
            except OSError:
                self._drop(c)
        if self.url:
            try:
                self.q.put_nowait(msg)
            except queue.Full:  # endpoint down for a long time: drop the oldest
                try:
                    self.q.get_nowait()
                    self.q.put_nowait(msg)
                except queue.Empty:
                    pass

    # ---- push to a remote websocket, reconnecting with backoff
    def _push_loop(self):
        ws, backoff, warned = None, 1, False
        while not (self.stop.is_set() and self.q.empty()):
            try:
                msg = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            while True:
                try:
                    ws = ws or WsClient(self.url, self.headers)
                    ws.send(msg)
                    backoff, warned = 1, False
                    break
                except OSError as e:
                    ws = None
                    if not warned:
                        common.say(f"websocket {self.url}: {e} (retrying in the background)")
                        warned = True
                    if self.stop.is_set():
                        return
                    time.sleep(backoff)
                    backoff = min(30, backoff * 2)
        if ws:
            ws.close()

    # ---- local server: websocket on "/" (Upgrade), viewer page otherwise
    def _accept_loop(self):
        while not self.stop.is_set():
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._client, args=(c,), daemon=True).start()

    def _client(self, c: socket.socket):
        try:
            c.settimeout(15)
            rd = Reader(c)
            head = rd.headers()
            hdrs = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in head.split("\r\n")[1:])}
            if hdrs.get("upgrade", "").lower() != "websocket":
                body = VIEWER.replace("__NAME__", self.name.replace("<", "&lt;")).encode()
                c.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nCache-Control: no-store\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
                c.close()
                return
            c.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {_ws_accept(hdrs.get('sec-websocket-key', ''))}\r\n\r\n"
                ).encode()
            )
            c.settimeout(None)
            lk = threading.Lock()
            with lk:  # backlog first, then live lines (emit waits on lk)
                with self.lock:
                    self.clients.append((c, lk))
                    back = list(self.backlog)
                for m in back:
                    c.sendall(ws_frame(m.encode("utf-8"), mask=False))
            while True:
                op, data = ws_read_frame(rd)
                if op == 8:
                    break
                if op == 9:
                    with lk:
                        c.sendall(ws_frame(data, False, 10))
        except OSError:
            pass
        self._drop(c)

    def _drop(self, c):
        with self.lock:
            self.clients = [x for x in self.clients if x[0] is not c]
        try:
            c.close()
        except OSError:
            pass

    def close(self, grace: float = 5):
        t0 = time.time()
        while self.url and not self.q.empty() and time.time() - t0 < grace:
            time.sleep(0.2)
        self.stop.set()
        if self.srv:
            self.srv.close()
        with self.lock:
            for c, _ in self.clients:
                try:
                    c.close()
                except OSError:
                    pass
            self.clients = []
