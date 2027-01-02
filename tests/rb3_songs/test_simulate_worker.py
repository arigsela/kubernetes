"""scripts/simulate-rb3-worker.py: the whole contract locally, and nothing harmful against a live host."""
import os
import subprocess
import sys
import threading

import pytest

from conftest import REPO, TOKEN, rb3


def simulate(*args, token=TOKEN):
    return subprocess.run([sys.executable, str(REPO / "scripts" / "simulate-rb3-worker.py"), *args],
                          capture_output=True, text=True, timeout=60, env={**os.environ, "WORKER_TOKEN": token})


@pytest.fixture
def live(store):
    server = rb3.make_server(store, TOKEN, 0, host="127.0.0.1")
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def test_the_local_run_covers_the_whole_contract():
    result = simulate()
    assert result.returncode == 0, result.stdout + result.stderr
    for step in ("no token", "wrong token", "claimed", "installed", "nothing queued", "8000 songs"):
        assert step in result.stdout, step


def test_against_a_url_it_only_checks_the_token(live, store, queue):
    job = queue(1)
    store.replace_library([{"title": "Real", "artist": "Band", "pack": "p"}])
    result = simulate("--url", live)
    assert result.returncode == 0, result.stdout + result.stderr
    assert store.library_count() == 1 and store.get_job(job)["status"] == "queued"
    assert TOKEN not in result.stdout + result.stderr


def test_a_wrong_token_fails_the_run(live):
    assert simulate("--url", live, token="not-it").returncode == 1


def test_replace_library_uploads_and_leaves_no_invented_songs(live, store):
    result = simulate("--url", live, "--replace-library")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "8000 songs" in result.stdout and store.library_count() == 0


def test_a_real_job_stops_the_run_before_the_library_is_replaced(live, store, queue):
    job = queue(1)
    store.replace_library([{"title": "Real", "artist": "Band", "pack": "p"}])
    result = simulate("--url", live, "--replace-library")
    assert result.returncode == 1 and job in result.stdout
    assert store.library_count() == 1 and store.get_job(job)["status"] == "claimed"


def test_a_lost_reply_still_removes_the_invented_songs(live, store, monkeypatch):
    real, lost = store.replace_library, []

    def drop_the_first_reply(songs):
        count = real(songs)
        if not lost:
            lost.append(count)
            raise ConnectionResetError("the reply is lost after the commit")
        return count

    monkeypatch.setattr(store, "replace_library", drop_the_first_reply)
    result = simulate("--url", live, "--replace-library")
    assert result.returncode == 1 and lost == [8000]
    assert store.library_count() == 0


def test_a_library_it_cannot_empty_is_reported(live, store, monkeypatch):
    real = store.replace_library

    def refuse_the_empty_list(songs):
        if not songs:
            raise RuntimeError("down")
        return real(songs)

    monkeypatch.setattr(store, "replace_library", refuse_the_empty_list)
    result = simulate("--url", live, "--replace-library")
    assert result.returncode == 1 and "invented songs may still be in the library" in result.stdout
