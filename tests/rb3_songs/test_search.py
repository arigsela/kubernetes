"""The search_rhythmverse tool, and which of its results may become a download."""
import io
import json
import os
import subprocess
import sys

import pytest

import rb3_songs as rb3
from conftest import REPO, candidate

search = rb3.rhythmverse


class FakeSearch:
    """Stands in for the RhythmVerse client: returns or raises what it is given."""

    def __init__(self, answer):
        self.answer, self.queries = answer, []

    def search(self, query):
        self.queries.append(query)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def call(store, answer, tool="search_rhythmverse", **args):
    server = rb3.McpServer(store, FakeSearch(answer), out=io.StringIO())
    result = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": tool, "arguments": args}})["result"]
    return result["isError"], result["content"][0]["text"]


def test_results_are_saved_and_shown_without_their_download_url(store):
    error, answer = call(store, [candidate(1), candidate(2)], query="Mad Season")
    assert not error
    shown = json.loads(answer)["candidates"]
    assert [c["candidate_id"] for c in shown] == ["rv-1", "rv-2"]
    assert shown[0] == {k: v for k, v in candidate(1).items() if k != "download_url"}
    assert "files.example" not in answer
    assert store.create_job(candidate_id="rv-2")["job"]["status"] == "queued"
    assert store.claim()["download_url"] == "https://files.example/2.pkg"


def test_no_results_is_an_answer_not_an_error(store):
    error, answer = call(store, [], query="nothing")
    assert (error, json.loads(answer)) == (False, {"candidates": []})


def test_the_description_says_title_or_artist_never_both():
    tool = next(t for t in rb3.TOOLS if t["name"] == "search_rhythmverse")
    assert "title OR the artist, never both" in tool["description"]
    assert tool["annotations"]["openWorldHint"] is True


@pytest.mark.parametrize("raised, says", [
    (search.RhythmVerseBlocked("RhythmVerse refused the request (HTTP 403)"), "do not search again"),
    (search.RhythmVerseError("RhythmVerse answered HTTP 502"), "later"),
])
def test_a_failed_search_points_to_the_manual_path(store, raised, says):
    error, message = call(store, raised, query="Creed")
    assert error and says in message.lower()
    assert "create_job" in message and "title and artist" in message and "needs_manual" in message
    manual, job = call(store, raised, tool="create_job", title="One Last Breath", artist="Creed")
    assert not manual and json.loads(job)["job"]["status"] == "needs_manual"


def test_a_bad_query_is_a_tool_error(store):
    error, message = call(store, ValueError("query must be 1 to 200 characters"), query=" ")
    assert error and message == "query must be 1 to 200 characters"


GOOD = ["https://files.example/1.pkg", "https://rhythmverse.co/download_file/u/id/Creed%20-%20Song.PKG",
        "https://files.example:443/a/b.pkg?token=x"]
BAD = {
    "http": "http://files.example/1.pkg",
    "not a pkg": "https://files.example/1.zip",
    "a page about a pkg": "https://drive.google.com/file/d/EXAMPLE/view?name=1.pkg",
    "pkg only in the fragment": "https://files.example/x#1.pkg",
    "ipv4": "https://10.0.1.50/1.pkg",
    "public ipv4": "https://93.184.216.34/1.pkg",
    "ipv6": "https://[::1]/1.pkg",
    "decimal ip": "https://2130706433/1.pkg",
    "hex ip": "https://0x7f000001/1.pkg",
    "dotted hex ip": "https://0x7f.0.0.0x1/1.pkg",
    "short ip": "https://127.1/1.pkg",
    "localhost": "https://localhost/1.pkg",
    "single label": "https://vault/1.pkg",
    "cluster service": "https://vault.vault.svc.cluster.local/1.pkg",
    "short service": "https://vault.vault.svc/1.pkg",
    "home domain": "https://argocd.arigsela.com/1.pkg",
    "home domain in capitals": "https://ARGOCD.ARIGSELA.COM/1.pkg",
    "lan name": "https://nas.lan/1.pkg",
    "router name": "https://router.home.arpa/1.pkg",
    "router box": "https://fritz.box/1.pkg",
    "router label": "https://gw.router/1.pkg",
    "default namespace": "https://kubernetes.default/1.pkg",
    "trailing dot": "https://files.example./1.pkg",
    "credentials": "https://user:pw@files.example/1.pkg",
    "other port": "https://files.example:8443/1.pkg",
    "bad port": "https://files.example:99999/1.pkg",
    "bad bracket": "https://[secret-host/1.pkg",
    "unicode dots": "https://127\u30020\u30020\u30021/1.pkg",
    "odd unicode": "https://files\u2100.example/1.pkg",
    "backslash": "https://files.example\\@10.0.0.1/1.pkg",
    "space": "https://files.example/a b.pkg",
    "newline": "https://files.example/1.pkg\n",
    "too long": "https://files.example/" + "a" * 3000 + ".pkg",
    "not text": {"url": "https://files.example/1.pkg"},
    "missing": None,
}


@pytest.mark.parametrize("url", GOOD)
def test_an_https_pkg_link_is_queued(store, url):
    store.save_candidates([candidate(1, download_url=url)])
    assert store.create_job(candidate_id="rv-1")["job"]["status"] == "queued"
    assert store.claim()["download_url"] == url


@pytest.mark.parametrize("url", BAD.values(), ids=BAD.keys())
def test_any_other_link_becomes_a_manual_job_and_never_reaches_a_log(store, url, capsys):
    error, shown = call(store, [candidate(1, download_url=url)], query="Song 1")
    assert not error
    error, made = call(store, [], tool="create_job", candidate_id="rv-1")
    job = json.loads(made)["job"]
    assert (job["status"], job["link"]) == ("needs_manual", "https://rhythmverse.co/song/1")
    assert store.claim() is None
    logged = capsys.readouterr()
    for output in (shown, made, logged.out, logged.err):
        assert "1.pkg" not in output and "secret-host" not in output and "a" * 50 not in output


def test_an_unexpected_error_is_logged_without_its_text(store, capsys):
    error, message = call(store, RuntimeError("https://[secret-host/1.pkg"), query="x")
    assert error and message == "internal error: RuntimeError"
    logged = capsys.readouterr().err
    assert "RuntimeError" in logged and "secret-host" not in logged


def test_a_recorded_block_reaches_the_agent_through_the_real_process(tmp_path):
    """A new mcp child on a blocked database says so; it must not try the site (the proxy would refuse it)."""
    db = tmp_path / "songs.db"
    search.FileState(db).block("RhythmVerse refused the request (HTTP 403)", 1_800_000_000)
    line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "search_rhythmverse", "arguments": {"query": "Creed"}}})
    run = subprocess.run([sys.executable, "-I", str(REPO / "scripts" / "rb3_songs.py"), "mcp"], input=line,
                         capture_output=True, text=True, timeout=30,
                         env={**os.environ, "DB_PATH": str(db), "https_proxy": "http://127.0.0.1:9"})
    result = json.loads(run.stdout)["result"]
    assert result["isError"] and "HTTP 403" in result["content"][0]["text"]


def test_the_sites_own_words_stay_out_of_the_log(store, capsys):
    call(store, search.RhythmVerseBlocked("RhythmVerse reported an error: see https://secret-host/1.pkg"), query="x")
    call(store, search.RhythmVerseError("RhythmVerse reported an error: see https://secret-host/1.pkg"), query="x")
    logged = capsys.readouterr().err
    assert "search_blocked" in logged and "search_failed" in logged and "secret-host" not in logged
