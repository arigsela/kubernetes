"""Load scripts/rb3_songs_search.py and keep every test off the network."""
import importlib.util
import json
import pathlib
import socket

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "rb3_songs_search.py"
FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(scope="session")
def search():
    spec = importlib.util.spec_from_file_location("rb3_songs_search", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def only_loopback(monkeypatch):
    real = socket.socket.connect

    def connect(self, address):
        if not (isinstance(address, tuple) and address[0] == "127.0.0.1"):
            raise AssertionError(f"test tried to reach {address!r}")
        return real(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)


@pytest.fixture
def load():
    def _load(name):
        return json.loads((FIXTURES / name).read_text())

    return _load


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeSite:
    """Answers by game format; records when each request starts and ends."""

    def __init__(self, clock, answers, duration=0.0):
        self.clock, self.answers, self.duration = clock, answers, duration
        self.calls = []

    def __call__(self, url, body, headers):
        start = self.clock()
        self.clock.now += self.duration
        fmt = url.split("/api/")[1].split("/")[0]
        self.calls.append({"url": url, "format": fmt, "body": body,
                           "headers": headers, "start": start, "end": self.clock()})
        answer = self.answers[fmt]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, tuple):
            return answer
        return 200, "application/json", json.dumps(answer).encode()


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture(params=["memory", "file"])
def state(request, search, tmp_path):
    """Every client test runs on both: the shared one must behave like the simple one."""
    return search.MemoryState() if request.param == "memory" else search.FileState(tmp_path / "songs.db")


@pytest.fixture
def make(search, clock, state):
    def _make(duration=0.0, **answers):
        site = FakeSite(clock, answers, duration)
        return search.RhythmVerse(state, transport=site, clock=clock, sleep=clock.sleep), site

    return _make
