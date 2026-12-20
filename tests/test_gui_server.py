import http.client
import json
import threading

import pytest

from clouddesk.gui.server import make_server

TOKEN = "t0ken"


class FakeBackend:
    def __init__(self):
        self.ran: list[str] = []
        self.running: set[str] = set()
        self.logs: list[str] = []

    def snapshot(self, since):
        return {"seq": since, "jobs": sorted(self.running)}

    def init_payload(self):
        return {"ready": True}

    def busy(self, *labels):
        return next((j for j in labels if j in self.running), None)

    def run(self, label, fn, *args, on_done=None):
        self.ran.append(label)

    def log(self, msg):
        self.logs.append(msg)

    def __getattr__(self, name):  # every other action is a no-op
        return lambda *a, **k: None


@pytest.fixture
def server():
    b = FakeBackend()
    srv = make_server(b, TOKEN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], b
    srv.shutdown()


def request(port, method, path, token=TOKEN, host=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Host": host or f"127.0.0.1:{port}"}
    if token:
        headers["X-Token"] = token
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
    r = c.getresponse()
    return r.status, r.read()


def test_page_needs_the_token(server):
    port, _ = server
    assert request(port, "GET", "/")[0] == 403
    status, body = request(port, "GET", f"/?t={TOKEN}")
    assert status == 200 and TOKEN.encode() in body


def test_api_needs_token_and_local_host(server):
    port, _ = server
    assert request(port, "GET", "/api/state", token=None)[0] == 403
    assert request(port, "GET", "/api/state", token="wrong")[0] == 403
    assert request(port, "GET", "/api/state", host="evil.example:80")[0] == 403
    status, body = request(port, "GET", "/api/state?since=7")
    assert status == 200 and json.loads(body)["seq"] == 7


def test_actions_start_background_jobs(server):
    port, b = server
    status, body = request(port, "POST", "/api/profile-create", body={"name": "main", "region": "asia-south1"})
    assert status == 202 and json.loads(body)["label"] == "Creating profile"
    assert b.ran == ["Creating profile"]


def test_launch_waits_for_teardown(server):
    port, b = server
    b.running.add("Tearing down")
    status, body = request(port, "POST", "/api/launch", body={})
    assert status == 409 and b"Tearing down" in body


def test_unknown_routes(server):
    port, _ = server
    assert request(port, "GET", "/api/nope")[0] == 404
    assert request(port, "POST", "/api/nope", body={})[0] == 404
