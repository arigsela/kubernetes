"""The limits with real processes: agentgateway starts one child per MCP session, all on one database."""
import http.server
import signal
import subprocess
import sys
import threading
import time

import pytest

from conftest import FIXTURES, REPO, SCRIPT

GAP = 0.6
CHILD = """
import importlib.util, sys
script, db, base, gap, *queries = sys.argv[1:]
spec = importlib.util.spec_from_file_location("s", script)
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)
s.BASE, s.MIN_INTERVAL_SECONDS, s.TIMEOUT_SECONDS = base, float(gap), 3
client = s.RhythmVerse(s.FileState(db))
for query in queries:
    try:
        print(len(client.search(query)), flush=True)
    except s.RhythmVerseError as error:
        print(type(error).__name__, flush=True)
"""


@pytest.fixture
def site():
    """A loopback stand-in for the site that notes when each request starts and ends."""
    class Site:
        spans, active, peak, status, hold = [], 0, 0, 200, 0.1
        arrived = threading.Event()

    state, lock, body = Site(), threading.Lock(), (FIXTURES / "ps3_list.json").read_bytes()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            start = time.monotonic()
            with lock:
                state.active += 1
                state.peak = max(state.peak, state.active)
            self.rfile.read(int(self.headers["Content-Length"]))
            state.arrived.set()
            time.sleep(state.hold)
            with lock:
                state.active -= 1
                state.spans.append((start, time.monotonic()))
            try:
                self.send_response(state.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass  # the killed child

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def start(site, tmp_path):
    children = []

    def _start(*queries):
        child = subprocess.Popen([sys.executable, "-I", "-c", CHILD, str(SCRIPT), str(tmp_path / "songs.db"),
                                  site.url, str(GAP), *queries], stdout=subprocess.PIPE, text=True)
        children.append(child)
        return child

    yield _start
    for child in children:
        child.kill()
        child.wait()


def lines(child):
    out, _ = child.communicate(timeout=30)
    assert child.returncode == 0
    return out.split()


def gaps(site):
    spans = sorted(site.spans)
    return [later[0] - earlier[1] for earlier, later in zip(spans, spans[1:])]


def test_processes_share_the_pace_and_send_one_request_at_a_time(site, start):
    children = [start(f"{name}1", f"{name}2") for name in "abc"]
    assert [lines(child) for child in children] == [["5", "5"]] * 3
    assert len(site.spans) == 6 and site.peak == 1
    assert min(gaps(site)) >= GAP - 0.05


def test_processes_share_the_cache(site, start):
    assert lines(start("creed")) == lines(start("Creed")) == ["5"]
    assert len(site.spans) == 1


def test_a_block_outlives_every_process_until_a_person_clears_it(site, start, tmp_path):
    site.status = 403
    assert lines(start("a", "b")) == ["RhythmVerseBlocked"] * 2
    site.status = 200
    assert lines(start("c")) == ["RhythmVerseBlocked"]
    assert len(site.spans) == 1

    def clear():
        return subprocess.run([sys.executable, "-I", str(REPO / "scripts" / "rb3_songs.py"), "clear-block"],
                              env={"DB_PATH": str(tmp_path / "songs.db")}, capture_output=True, text=True, timeout=30)

    done = clear()
    assert done.returncode == 0 and "403" in done.stdout
    assert lines(start("c")) == ["5"]
    assert "no block" in clear().stdout


def test_a_running_process_sees_a_block_from_another(site, start):
    site.hold = 0.5
    site.status = 403
    first = start("a")
    assert site.arrived.wait(20)
    second = start("b")
    assert lines(first) == lines(second) == ["RhythmVerseBlocked"]
    assert len(site.spans) == 1


def test_a_killed_process_does_not_hold_up_the_others(site, start):
    site.hold = 1.0
    child = start("a")
    assert site.arrived.wait(20)
    child.send_signal(signal.SIGKILL)
    child.wait()
    assert lines(start("b")) == ["5"]
    # The site was still answering the killed request: that one has to end first.
    assert site.peak == 1 and len(site.spans) == 2 and min(gaps(site)) >= GAP - 0.05
