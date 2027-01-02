"""Loads scripts/rb3_songs.py and gives each test a store on a temporary database and a fake clock."""
from pathlib import Path
import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request

import pytest

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("rb3_songs", REPO / "scripts" / "rb3_songs.py")
rb3 = importlib.util.module_from_spec(_spec)
sys.modules["rb3_songs"] = rb3
_spec.loader.exec_module(rb3)

TOKEN = "test-worker-token"


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, minutes):
        self.now += minutes * 60


def candidate(n=1, **over):
    return {"candidate_id": f"rv-{n}", "title": f"Song {n}", "artist": "Mad Season", "charter": "someone",
            "instruments": {"vocals": "pitched"}, "audio_type": "multitrack", "downloads": 10, "has_ps3_pkg": True,
            "source_page": f"https://rhythmverse.co/song/{n}", "download_url": f"https://files.example/{n}.pkg",
            "updated_at": "2026-01-01", "file_name": f"song{n}_US.pkg", "pro_drums": None, **over}


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return rb3.Store(tmp_path / "songs.db", clock=clock, song_limit=100)


@pytest.fixture
def queue(store):
    """queue(n) stores candidate n and queues it; returns the job id."""
    def add(n=1, **over):
        store.save_candidates([candidate(n, **over)])
        return store.create_job(candidate_id=f"rv-{n}", requested_by="family-member")["job"]["id"]
    return add


@pytest.fixture
def api(store):
    """api(method, path, body=None, token=TOKEN) -> (status, parsed JSON or None) against a real server."""
    server = rb3.make_server(store, TOKEN, 0, host="127.0.0.1")
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()

    def call(method, path, body=None, token=TOKEN, raw=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}", data=data, method=method)
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                status, text = resp.status, resp.read()
        except urllib.error.HTTPError as err:
            with err:
                status, text = err.code, err.read()
        return status, json.loads(text) if text else None

    yield call
    server.shutdown()
    server.server_close()
