"""The agent's tools: name matching, duplicate requests, and the MCP stdio protocol."""
import io
import json
import os
import re
import subprocess
import sys

import pytest

import rb3_songs as rb3
from conftest import REPO, candidate


def own(store, *songs):
    store.replace_library([{"title": t, "artist": a, "pack": "RB2"} for t, a in songs])


def test_before_the_first_upload_the_library_is_unknown_not_empty(store):
    assert store.check_library("Limelight", "Rush")["status"] == "unknown"
    store.replace_library([])
    assert store.check_library("Limelight", "Rush")["status"] == "not_installed"


@pytest.mark.parametrize("owned,asked", [
    (("Sweet Child o' Mine", "Guns N' Roses"), ("sweet child O’ mine", "Guns and Roses")),
    (("Sweet Child O' Mine", "Guns N' Roses"), ("Sweet Child of Mine", "Guns N Roses")),
    (("10,000 Days", "Tool"), ("10000 days", "TOOL")),
    (("パパ", "バンド"), ("パパ", "バンド")),
    (("Prelude in C♯ Minor", "Band"), ("Prelude in C# Minor", "Band")),
    (("Here Comes Your Man", "Pixies"), ("Here Comes Your Man", "The Pixies")),
    (("Ace of Spades", "Motörhead"), ("Ace of Spades", "Motorhead")),
    (("Say It Ain't So", "Weezer"), ("Say it aint so", "Weezer")),
    (("Me & Bobby McGee", "Janis Joplin"), ("Me and Bobby McGee", "Janis  Joplin")),
    (("T.N.T.", "AC/DC"), ("TNT", "ACDC")),
    (("Don't Stop Believin'", "Journey"), ("Dont Stop Believin", "Journey")),
    (("(Don't Fear) The Reaper", "Blue Öyster Cult"), ("Don't Fear the Reaper", "Blue Oyster Cult")),
    (("???", "Mystery"), ("???", "Mystery")),
])
def test_spelling_variants_of_an_owned_song_are_installed(store, owned, asked):
    own(store, owned, ("Other Song", "Other Band"))
    found = store.check_library(*asked)
    assert found["status"] == "installed"
    assert found["matches"] == [{"title": owned[0], "artist": owned[1], "pack": "RB2"}]


@pytest.mark.parametrize("owned,asked", [
    (("Limelight (Live)", "Rush"), ("Limelight", "Rush")),                # another version
    (("Everlong", "Foo Fighters"), ("Everlong (2x Bass Pedal)", "Foo Fighters")),
    (("Run to the Hills", "Iron Maiden"), ("Run to the Hils", "Iron Maiden")),  # a typo
    (("Hurt", "Nine Inch Nails"), ("Hurt", "Johnny Cash")),               # the same name by someone else
    (("The Trooper", "Iron Maiden"), ("Trooper", "Iron Maiden")),
])
def test_near_matches_are_offered_not_claimed(store, owned, asked):
    own(store, owned, ("Other Song", "Other Band"))
    found = store.check_library(*asked)
    assert found["status"] == "possible_match"
    assert [m["title"] for m in found["matches"]] == [owned[0]]


@pytest.mark.parametrize("owned,asked", [
    (("YYZ", "Rush"), ("Tom Sawyer", "Rush")),
    (("???", "Mystery"), ("!!!", "Mystery")),
    (("One", "Metallica"), ("Orion", "Metallica")),
])
def test_different_songs_are_not_installed(store, owned, asked):
    own(store, owned)
    assert store.check_library(*asked) == {"status": "not_installed", "matches": []}


@pytest.mark.parametrize("owned,asked", [
    ("パパ", "ハハ"), ("バス", "パス"), ("かき", "がき"), ("दिल", "दाल"), ("รัก", "รก"),
    ("Shine On You Crazy Diamond (Parts I-V)", "Shine On You Crazy Diamond (Parts IV)"),
    ("Ghosts I-II", "Ghosts III"), ("Part 1, 2", "Part 12"), ("1+1", "11"), ("2 + 2 = 5", "225"),
    ("I ♥ You", "I You"), ("The One", "One"), ("Prelude in C Minor", "Prelude in C# Minor"), ("100", "100%"),
])
def test_a_different_song_is_never_called_installed(store, owned, asked):
    """A false "installed" is the worst answer: create_job refuses the song and nobody can override it."""
    own(store, (owned, "Some Band"))
    assert store.check_library(asked, "Some Band")["status"] != "installed"
    assert store.create_job(title=asked, artist="Some Band")["created"] is True
    own(store, ("Song 1", owned))
    assert store.check_library("Song 1", asked)["status"] != "installed" or owned == "The One"


def test_near_matches_stop_at_three(store):
    own(store, *[("Hurt", f"Band {n}") for n in range(9)])
    assert len(store.check_library("Hurt", "Johnny Cash")["matches"]) == 3


def test_a_song_installed_since_the_last_upload_is_owned(store, queue, clock):
    store.replace_library([])
    clock.advance(1)
    job = queue(1)
    store.claim()
    store.report(job, "installed", "done")
    assert store.check_library("song 1", "Mad Season")["status"] == "installed"
    clock.advance(1)
    store.replace_library([])  # the next upload is the truth again
    assert store.check_library("song 1", "Mad Season")["status"] == "not_installed"


def test_an_owned_song_gets_no_job(store):
    own(store, ("Song 1", "Mad Season"))
    store.save_candidates([candidate(1)])
    answer = store.create_job(candidate_id="rv-1")
    assert (answer["created"], answer["reason"]) == (False, "already_installed")
    assert store.list_jobs()["total"] == 0


@pytest.mark.parametrize("progress", [None, "claimed", "installing"])
def test_a_second_request_for_a_song_on_its_way_returns_the_first_job(store, queue, progress):
    job = queue(1)
    if progress:
        store.claim()
        store.report(job, progress, "")
    store.save_candidates([candidate(2, title="song 1!", charter="someone else")])
    again = store.create_job(candidate_id="rv-2", requested_by="another-member")
    assert (again["created"], again["reason"], again["job"]["id"]) == (False, "already_requested", job)
    assert store.list_jobs()["total"] == 1


def test_a_failed_song_can_be_requested_again(store, queue):
    job = queue(1)
    store.claim()
    store.report(job, "failed", "disk full")
    assert store.create_job(candidate_id="rv-1")["created"] is True


def test_a_song_without_a_candidate_becomes_a_manual_job_a_person_can_finish(store):
    made = store.create_job(title="Wicked & Wild?", artist="Mad Season", requested_by="family-member")
    job = made["job"]
    assert (made["created"], job["status"]) == (True, "needs_manual")
    assert job["link"] == "https://rhythmverse.co/songfiles/game/rb3"
    # RhythmVerse has no address with search text in it, so the person types what the message says.
    for part in (job["link"], "Wicked & Wild?", "Mad Season"):
        assert part in job["message"]
    assert store.claim() is None
    again = store.create_job(title="wicked and wild", artist="Mad Season")
    assert (again["created"], again["job"]["id"]) == (False, job["id"])


def test_a_manual_job_closes_when_the_song_shows_up_in_the_library(store):
    done = store.create_job(title="Song 1", artist="Mad Season")["job"]["id"]
    waiting = store.create_job(title="Song 2", artist="Mad Season")["job"]["id"]
    own(store, ("SONG 1", "Mad Season"), ("Song 2", "Somebody Else"))
    assert store.get_job(done)["status"] == "installed"
    assert store.get_job(waiting)["status"] == "needs_manual"


def test_a_manual_song_can_still_be_downloaded_later(store):
    store.create_job(title="Song 1", artist="Mad Season")
    store.save_candidates([candidate(1)])
    made = store.create_job(candidate_id="rv-1")
    assert (made["created"], made["job"]["status"]) == (True, "queued")


def test_a_download_the_worker_gave_up_on_is_not_tried_again(store, queue):
    job = queue(1)
    store.claim()
    store.report(job, "needs_manual", "Mega asks for a sign-in")
    assert store.create_job(candidate_id="rv-1")["job"]["id"] == job


@pytest.mark.parametrize("over", [{"has_ps3_pkg": False}, {"has_ps3_pkg": "yes"}, {"download_url": None},
                                  {"download_url": "http://files.example/1.pkg"}, {"download_url": "file:///etc/passwd"}])
def test_only_an_https_ps3_pkg_is_queued(store, over):
    store.save_candidates([candidate(1, **over)])
    job = store.create_job(candidate_id="rv-1")["job"]
    assert (job["status"], job["link"]) == ("needs_manual", "https://rhythmverse.co/song/1")
    assert job["link"] in job["message"]


def recorded_eu_name():
    """The EU file name in the recorded search results."""
    text = (REPO / "tests/rb3_songs_search/fixtures/ps3_list.json").read_text()
    return re.search(r'"file_name": "([^"]*-EU-[^"]*)"', text)[1]


@pytest.mark.parametrize("name", [None, "Song-EU.pkg", "Song_eu_v2.pkg", "Song (EU).pkg", "Song EU"])
def test_an_eu_file_is_never_queued(store, name):
    """The game is the US version (owner, 2027-01-02), so an EU .pkg would not work in it."""
    store.save_candidates([candidate(1, file_name=name or recorded_eu_name())])
    job = store.create_job(candidate_id="rv-1")["job"]
    assert (job["status"], job["link"]) == ("needs_manual", "https://rhythmverse.co/song/1")
    for part in ("EU version", "Song 1", "Mad Season", "The EU file's page is " + job["link"]):
        assert part in job["message"]
    assert store.claim() is None


@pytest.mark.parametrize("name", ["Song-RB3DX-US-1.0.pkg", "Song-EU-US.pkg", "Song_US_EU.pkg", "Song-RB3DX-1.0.pkg",
                                  "Europe-Final.pkg", "Queue.pkg", "Museum_v2.pkg", "", None, 7])
def test_a_file_not_marked_eu_only_is_queued(store, name):
    store.save_candidates([candidate(1, file_name=name)])
    assert store.create_job(candidate_id="rv-1")["job"]["status"] == "queued"


@pytest.mark.parametrize("title, artist, name, status", [
    ("Us and Them", "Pink Floyd", "Us-and-Them-EU.pkg", "needs_manual"),
    ("Us and Them", "Pink Floyd", "Us-and-Them-US.pkg", "queued"),
    ("Eu Te Amo", "Somebody", "Eu-Te-Amo.pkg", "queued"),
    ("Eu Te Amo", "Somebody", "Eu-Te-Amo-EU.pkg", "needs_manual"),
    ("Live (EU)", "NonEntity", "NonEntity-Live-RB3DX-EU-1.0.pkg", "needs_manual"),
    ("Live [RB3DX EU]", "NonEntity", "Live-EU.pkg", "needs_manual")])
def test_a_word_of_the_song_is_not_a_region(store, title, artist, name, status):
    store.save_candidates([candidate(1, title=title, artist=artist, file_name=name)])
    assert store.create_job(candidate_id="rv-1")["job"]["status"] == status


def test_the_us_file_can_still_be_queued_after_the_eu_one(store):
    store.save_candidates([candidate(1, file_name="Song-EU.pkg"), candidate(2, title="Song 1", file_name="Song-US.pkg")])
    store.create_job(candidate_id="rv-1")
    made = store.create_job(candidate_id="rv-2")
    assert (made["created"], made["job"]["status"]) == (True, "queued")


def test_a_candidate_link_off_rhythmverse_is_replaced_by_our_own(store):
    store.save_candidates([candidate(1, has_ps3_pkg=False, source_page="https://evil.example/x")])
    assert store.create_job(candidate_id="rv-1")["job"]["link"] == rb3.BROWSE_PAGE


# ---- the protocol


def rpc(server, method, params=None):
    return server.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def call(server, name, **args):
    result = rpc(server, "tools/call", {"name": name, "arguments": args})["result"]
    return result["isError"], result["content"][0]["text"]


@pytest.fixture
def server(store):
    return rb3.McpServer(store, None, out=io.StringIO())


def test_the_server_offers_exactly_its_five_tools(server):
    tools = rpc(server, "tools/list")["result"]["tools"]
    assert [t["name"] for t in tools] == ["check_library", "search_rhythmverse", "create_job", "get_job", "list_jobs"]
    assert all(t["inputSchema"]["additionalProperties"] is False for t in tools)
    assert "download_url" not in json.dumps(tools)


def test_a_request_through_the_tools(server, store):
    store.save_candidates([candidate(1)])
    assert json.loads(call(server, "check_library", title="Song 1", artist="Mad Season")[1])["status"] == "unknown"
    error, made = call(server, "create_job", candidate_id="rv-1", requested_by="family-member")
    assert not error
    job = json.loads(made)["job"]
    assert json.loads(call(server, "get_job", id=job["id"])[1]) == job
    assert json.loads(call(server, "list_jobs", status="queued")[1]) == {"total": 1, "jobs": [job]}
    assert "files.example" not in made


@pytest.mark.parametrize("name,args", [
    ("create_job", {}), ("create_job", {"candidate_id": "rv-404"}), ("create_job", {"title": "Only a title"}),
    ("create_job", {"title": "x", "artist": "y", "download_url": "https://evil.example/x.pkg"}),
    ("create_job", {"title": "x" * 300, "artist": "y"}), ("create_job", {"title": 5, "artist": "y"}),
    ("check_library", {"title": "x"}), ("get_job", {"id": "job_0404"}), ("get_job", {"id": 5}), ("get_job", {}),
    ("list_jobs", {"status": "lost"}), ("list_jobs", {"status": ["queued"]}), ("search", {}), ("search_rhythmverse", {}),
])
def test_bad_calls_are_tool_errors_and_create_nothing(server, store, name, args):
    error, message = call(server, name, **args)
    assert error and message and "internal error" not in message
    assert store.list_jobs()["total"] == 0


@pytest.mark.parametrize("message,code", [
    ({"jsonrpc": "2.0", "id": 1, "method": "nope"}, -32601),
    ({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}}, -32602),
    ([], -32600), ({"id": 1, "method": "ping"}, -32600),
])
def test_protocol_errors(server, message, code):
    assert server.handle(message)["error"]["code"] == code


def test_notifications_get_no_answer(server):
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_the_mcp_process_speaks_only_the_protocol_on_stdout(tmp_path):
    lines = ['{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}',
             "not json", "",
             '{"jsonrpc":"2.0","method":"notifications/initialized"}',
             '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"create_job",'
             '"arguments":{"title":"Señorita","artist":"Mad Season"}}}']
    run = subprocess.run([sys.executable, "-I", str(REPO / "scripts" / "rb3_songs.py"), "mcp"], input="\n".join(lines),
                         capture_output=True, text=True, timeout=30,
                         env={**os.environ, "DB_PATH": str(tmp_path / "x.db"), "SONG_LIMIT": "5"})
    assert run.returncode == 0, run.stderr
    first, parse, made = [json.loads(line) for line in run.stdout.splitlines()]
    assert first["result"]["protocolVersion"] == "2025-03-26"
    assert parse["error"]["code"] == -32700
    assert json.loads(made["result"]["content"][0]["text"])["job"]["title"] == "Señorita"


def test_the_worker_process_refuses_to_run_without_a_token(tmp_path):
    run = subprocess.run([sys.executable, "-I", str(REPO / "scripts" / "rb3_songs.py"), "worker"],
                         capture_output=True, text=True, timeout=30,
                         env={"PATH": os.environ["PATH"], "DB_PATH": str(tmp_path / "x.db")})
    assert run.returncode != 0 and "WORKER_TOKEN" in run.stderr
