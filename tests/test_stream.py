"""Experiment output streaming: the local live view and pushing to a websocket endpoint."""

import base64
import json
import os
import socket
import threading
import time

from clouddesk.exp import stream


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def ws_connect(port: int) -> stream.Reader:
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall(
        f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode()
    )
    r = stream.Reader(sock)
    head = r.headers()
    assert " 101 " in head and stream._ws_accept(key) in head
    return r


def next_message(r: stream.Reader) -> dict:
    op, data = stream.ws_read_frame(r)
    assert op == 1
    return json.loads(data)


def test_served_live_view_gets_backlog_then_live_lines():
    port = free_port()
    hub = stream.Hub({"name": "demo", "ws_serve": port, "ws_serve_host": "127.0.0.1"}, "demo-1")
    try:
        hub.emit("line", line="before anyone connected")
        r = ws_connect(port)
        first = next_message(r)
        assert first["type"] == "line" and first["line"] == "before anyone connected" and first["exp"] == "demo-1"
        time.sleep(0.2)
        hub.emit("status", status="running")
        hub.emit("end", exit=0, status="done", outputs="runs/demo")
        assert next_message(r)["status"] == "running"
        end = next_message(r)
        assert end["type"] == "end" and end["exit"] == 0
    finally:
        hub.close()


def test_served_viewer_page():
    port = free_port()
    hub = stream.Hub({"name": "<demo>", "ws_serve": port, "ws_serve_host": "127.0.0.1"}, "demo-1")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            page = b""
            while chunk := s.recv(65536):
                page += chunk
        assert b"200 OK" in page and b"new WebSocket" in page and b"&lt;demo>" in page
    finally:
        hub.close()


def test_lines_are_pushed_to_a_websocket_endpoint():
    port = free_port()
    srv = socket.create_server(("127.0.0.1", port))
    got: dict = {"headers": "", "messages": []}

    def endpoint():
        c, _ = srv.accept()
        r = stream.Reader(c)
        head = r.headers()
        got["headers"] = head
        key = next(
            ln.split(":", 1)[1].strip() for ln in head.split("\r\n") if ln.lower().startswith("sec-websocket-key")
        )
        c.sendall(
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {stream._ws_accept(key)}\r\n\r\n".encode()
        )
        while True:
            op, data = stream.ws_read_frame(r)
            if op == 8:
                break
            got["messages"].append(json.loads(data))

    t = threading.Thread(target=endpoint, daemon=True)
    t.start()
    hub = stream.Hub(
        {"name": "demo", "ws_url": f"ws://127.0.0.1:{port}/ingest", "ws_headers": {"Authorization": "Bearer t0k"}},
        "demo-1",
    )
    hub.emit("line", line="step 1")
    hub.emit("end", exit=0, status="done", outputs="runs/demo")
    hub.close(grace=5)
    t.join(timeout=5)
    srv.close()
    assert "GET /ingest " in got["headers"] and "Authorization: Bearer t0k" in got["headers"]
    assert [m["type"] for m in got["messages"]] == ["line", "end"]
    assert got["messages"][0]["line"] == "step 1"
