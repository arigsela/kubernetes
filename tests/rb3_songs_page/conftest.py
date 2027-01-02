"""Runs scripts/rb3_songs_page.py against a fake agent and a fake job list, over real HTTP."""
import importlib.util
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("rb3_songs_page", REPO / "scripts" / "rb3_songs_page.py")
page = importlib.util.module_from_spec(_spec)
sys.modules["rb3_songs_page"] = page
_spec.loader.exec_module(page)

ORIGIN = "https://rb3-songs.arigsela.com"


def task(text, *, state="TASK_STATE_COMPLETED", context="ctx-1", status_text=None):
    """A SendMessage result as kagent returns it: tool results are data parts, the answer is text."""
    status = {"state": state}
    if status_text:
        status["message"] = {"parts": [{"text": status_text}]}
    return {"task": {"id": "task-1", "contextId": context, "status": status, "artifacts": [
        {"parts": [{"data": {"name": "create_job", "response": {"link": "https://files.example/1.pkg"}}}]},
        *([{"parts": [{"text": text}]}] if text else [])]}}


class FakeAgent:
    """Answers with .reply (a result, or an exception to raise); holds calls while .gate is clear."""

    def __init__(self):
        self.calls, self.reply, self.gate = [], task('"Everlong" by Foo Fighters is queued (job_0142).'), threading.Event()
        self.gate.set()

    def __call__(self, text, context_id):
        self.calls.append((text, context_id))
        assert self.gate.wait(10)
        if isinstance(self.reply, Exception):
            raise self.reply
        return page.a2a.parse_result(self.reply)


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def agent():
    fake = FakeAgent()
    yield fake
    fake.gate.set()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def desk(agent, clock):
    return page.Desk(agent, clock=clock)


class Site:
    def __init__(self, port):
        self.port = port

    def call(self, method, path, body=None, headers=None, raw=None):
        data = raw if raw is not None else None if body is None else json.dumps(body).encode()
        if headers is None:
            headers = {"Origin": ORIGIN, "Content-Type": "application/json"} if method == "POST" else {}
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        for name, value in headers.items():
            req.add_header(name, value)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.headers, resp.read().decode()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.headers, err.read().decode()

    def ask(self, text="Everlong", key="key-0000000000000001", **more):
        status, _, body = self.call("POST", "/api/requests", {"text": text, "key": key, **more})
        return status, json.loads(body)

    def answer(self, request_id):
        for _ in range(500):
            status, _, body = self.call("GET", f"/api/requests/{request_id}")
            assert status == 200, body
            if json.loads(body)["state"] != "working":
                return json.loads(body)
            time.sleep(0.01)
        raise AssertionError("no answer")


@pytest.fixture
def jobs_service():
    """A stand-in for the service's GET /jobs: set .status and .body."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.server.hits += 1
            self.send_response(self.server.status)
            self.end_headers()
            self.wfile.write(self.server.body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.status, server.body, server.hits = 200, b'{"jobs": []}', 0
    server.url = f"http://127.0.0.1:{server.server_port}/jobs"
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def site(desk, clock, jobs_service):
    server = page.make_server(desk, page.JobList(jobs_service.url, clock=clock), ORIGIN, 0, host="127.0.0.1")
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield Site(server.server_port)
    server.shutdown()
    server.server_close()
