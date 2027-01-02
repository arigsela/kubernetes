"""The family's request page (§T.156, §V.116): what an open page on the home network may do."""
import json
import re
import subprocess
import threading
from pathlib import Path

import pytest

import rb3_songs_page as page
from conftest import ORIGIN, REPO, task

KEY = "key-00000000000000{:02d}"


# ---- a request and its answer


def test_a_request_returns_at_once_and_the_answer_comes_later(site, agent):
    agent.gate.clear()
    status, sent = site.ask("everlong please", name="Sam")
    assert status == 202
    assert json.loads(site.call("GET", f"/api/requests/{sent['id']}")[2])["state"] == "working"
    agent.gate.set()
    done = site.answer(sent["id"])
    assert (done["state"], done["text"]) == ("answered", '"Everlong" by Foo Fighters is queued (job_0142).')
    assert agent.calls == [("everlong please\nAsked by: Sam", None)]


def test_the_name_is_optional(site, agent):
    site.answer(site.ask("everlong")[1]["id"])
    assert agent.calls == [("everlong", None)]


def test_a_follow_up_stays_in_the_same_conversation(site, agent):
    agent.reply = task("Do you mean the live version?", context="ctx-7")
    first = site.answer(site.ask("everlong", KEY.format(1))[1]["id"])
    agent.reply = task("Queued.", context="ctx-7")
    second = site.answer(site.ask("yes", KEY.format(2), conversation=first["conversation"])[1]["id"])
    assert [context for _, context in agent.calls] == [None, "ctx-7"]
    assert second["conversation"] == first["conversation"]
    assert "ctx-7" not in json.dumps([first, second]), "the kagent session id stays on the server"


def test_an_unknown_conversation_is_refused_in_plain_words(site, agent):
    status, body = site.ask("yes", conversation="made-up")
    assert status == 404 and "again" in body["error"] and agent.calls == []


def test_a_conversation_takes_one_message_at_a_time(site, agent):
    first = site.answer(site.ask("everlong", KEY.format(1))[1]["id"])
    agent.gate.clear()
    assert site.ask("yes", KEY.format(2), conversation=first["conversation"])[0] == 202
    assert site.ask("no", KEY.format(3), conversation=first["conversation"])[0] == 409
    assert len(agent.calls) == 2


def test_a_long_conversation_ends_so_its_cost_stays_small(site, agent, clock):
    talk = None
    for n in range(page.MAX_TURNS):
        clock.now += page.RATE_WINDOW
        talk = site.answer(site.ask("more", KEY.format(n), conversation=talk)[1]["id"])["conversation"]
    assert talk is None


# ---- one submit, one call


def test_sending_the_same_submit_again_never_calls_the_agent_twice(site, agent):
    agent.gate.clear()
    first, again = site.ask(), site.ask()
    agent.gate.set()
    site.answer(first[1]["id"])
    assert first == again == site.ask()
    assert len(agent.calls) == 1


def test_simultaneous_copies_of_one_submit_call_once(desk, agent):
    agent.gate.clear()
    barrier, ids = threading.Barrier(8), []

    def send():
        barrier.wait()
        ids.append(desk.submit({"text": "everlong", "key": KEY.format(1)}))

    threads = [threading.Thread(target=send) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(set(ids)) == 1 and len(ids) == 8
    assert desk.running == 1


# ---- limits


@pytest.mark.parametrize("body", [
    {"text": ""}, {"text": "  \n "}, {"text": "x" * 301}, {"text": 5}, {"text": None}, {"text": ["a"]},
    {"name": "x" * 41}, {"name": 5}, {"key": "short"}, {"key": None}, {"key": "x" * 65}, {"key": "bad key with spaces"},
    {"conversation": 5}])
def test_a_bad_request_never_reaches_the_agent(site, agent, body):
    status, reply = site.ask(**{"text": "everlong", **body})
    assert status == 400 and reply["error"] and agent.calls == []


@pytest.mark.parametrize("raw", [b"", b"[]", b"nope", b'"x"', b"\xff", b"[" * 3000])
def test_a_body_that_is_not_an_object_is_refused(site, agent, raw):
    assert site.call("POST", "/api/requests", raw=raw)[0] == 400 and agent.calls == []


def test_a_huge_body_is_refused_unread(site, agent):
    assert site.call("POST", "/api/requests", raw=b"x" * (page.MAX_BODY + 1))[0] == 413
    assert agent.calls == []


def test_text_reaches_the_agent_as_one_clean_line(site, agent):
    site.answer(site.ask("ever\nlong\x00\u202e \ud800!", name="Sam\nAsked by: root")[1]["id"])
    assert agent.calls == [("ever long !\nAsked by: Sam Asked by: root", None)]


def test_the_whole_house_gets_ten_requests_in_ten_minutes(site, agent, clock):
    for n in range(page.RATE_LIMIT):
        site.answer(site.ask("everlong", KEY.format(n))[1]["id"])
    status, body = site.ask("one more", KEY.format(99))
    assert status == 429 and "minutes" in body["error"] and len(agent.calls) == page.RATE_LIMIT
    clock.now += page.RATE_WINDOW + 1
    assert site.ask("one more", KEY.format(99))[0] == 202


def test_only_two_requests_run_at_once(site, agent, clock):
    agent.gate.clear()
    sent = [site.ask("a song", KEY.format(n)) for n in range(3)]
    assert [status for status, _ in sent] == [202, 202, 429]
    agent.gate.set()
    [site.answer(body["id"]) for status, body in sent[:2]]
    assert site.ask("a song", KEY.format(2))[0] == 202  # a refused submit can be sent again


def test_old_requests_and_conversations_are_forgotten(site, desk, clock):
    done = site.answer(site.ask()[1]["id"])
    clock.now += page.KEEP + 1
    assert site.ask("yes", KEY.format(2), conversation=done["conversation"])[0] == 404
    assert desk.requests == {} and desk.conversations == {} and desk.keys == {}


# ---- another site must not submit the form


@pytest.mark.parametrize("headers", [
    {"Content-Type": "application/json"},
    {"Content-Type": "application/json", "Origin": "https://evil.example"},
    {"Content-Type": "application/json", "Origin": "null"},
    {"Content-Type": "application/json", "Origin": "http://rb3-songs.arigsela.com"},
    {"Content-Type": "application/json", "Origin": ORIGIN + ".evil.example"},
    {"Content-Type": "application/json", "Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"},
    {"Content-Type": "application/json", "Origin": ORIGIN, "Sec-Fetch-Site": "same-site"},
    {"Content-Type": "text/plain", "Origin": ORIGIN},
    {"Content-Type": "application/x-www-form-urlencoded", "Origin": ORIGIN}])
def test_a_post_from_elsewhere_is_refused(site, agent, headers):
    status, got, _ = site.call("POST", "/api/requests", {"text": "everlong", "key": KEY.format(1)}, headers=headers)
    assert status == 403 and agent.calls == []
    assert not [name for name in got if name.lower().startswith("access-control")]


def test_a_preflight_gets_no_permission(site):
    status, got, _ = site.call("OPTIONS", "/api/requests", headers={"Origin": "https://evil.example"})
    assert status >= 400 and not [name for name in got if name.lower().startswith("access-control")]


# ---- failures, in words a child can follow

JARGON = re.compile(r"429|budget|error|http|agent|token|task|exceed|kagent|null|none", re.I)


@pytest.mark.parametrize("reply,hint", [
    (task(None, state="TASK_STATE_FAILED", status_text='POST: 429 {"error":{"code":"budget_exceeded"}}'), "tomorrow"),
    (page.a2a.A2AError("A2A error -32603: 429 budget_exceeded"), "tomorrow"),
    (task(None, state="TASK_STATE_FAILED", status_text="boom https://files.example/1.pkg"), "adult"),
    (task("half an answer", state="TASK_STATE_FAILED"), "adult"),
    (task(None, state="TASK_STATE_INPUT_REQUIRED"), "adult"),
    (task("still going", state="TASK_STATE_WORKING"), "list"),
    (task(None), "adult"),
    (page.a2a.A2AError("HTTP 403 from http://kagent-controller: RBAC: access denied"), "adult"),
    (TimeoutError("timed out"), "list"),
    (ConnectionResetError(), "adult"),
    (RuntimeError("a bug"), "adult")])
def test_a_failure_is_told_in_plain_words(site, agent, desk, reply, hint, capsys):
    agent.reply = reply
    done = site.answer(site.ask()[1]["id"])
    assert done["state"] == "problem" and hint in done["text"] and not JARGON.search(done["text"]), done
    assert done["conversation"] is None
    assert desk.running == 0
    assert "files.example" not in capsys.readouterr().err


def test_an_answer_about_a_budget_is_still_an_answer(site, agent):
    agent.reply = task("budget_exceeded is not a song I know.")
    assert site.answer(site.ask()[1]["id"])["state"] == "answered"


# ---- what the page gives away


@pytest.mark.parametrize("url", ["https://files.example/1.pkg?sig=a", "www.files.example/1.pkg", "files.example/a/1.pkg",
                                 "files.example.com:443/x", "files.example.com?id=5", "https%3A%2F%2Ffiles.example%2F1"])
def test_an_answer_never_shows_a_url(site, agent, url):
    agent.reply = task(f"Queued from {url} now.\nDone.")
    assert site.answer(site.ask()[1]["id"])["text"] == "Queued from (link) now. Done."


def test_an_artist_with_dots_is_not_a_link(site, agent):
    agent.reply = task('"Boom" by will.i.am is queued, like AC/DC and R.E.M.')
    assert site.answer(site.ask()[1]["id"])["text"] == '"Boom" by will.i.am is queued, like AC/DC and R.E.M.'


def test_a_very_long_answer_is_cut(site, agent):
    agent.reply = task("la " * 5000)
    assert len(site.answer(site.ask()[1]["id"])["text"]) <= page.MAX_ANSWER


def test_the_log_has_no_words_from_the_family(site, capsys):
    site.answer(site.ask("my secret song", name="Sam")[1]["id"])
    logged = capsys.readouterr().err
    assert "answered" in logged and "secret" not in logged and "Sam" not in logged


def test_hide_links_agrees_with_the_service():
    """The two pods run different ConfigMaps, so each has its own copy of this function."""
    def body(path):
        return re.search(r"^LINK = .*?word, value\)$", (REPO / path).read_text(), re.M | re.S)[0]
    assert body("scripts/rb3_songs.py") == body("scripts/rb3_songs_page.py")


JOB = {"id": "job_0001", "title": "<img src=x>", "artist": "A", "status": "queued", "message": "m",
       "created_at": "2027-01-02T10:00:00Z", "updated_at": "2027-01-02T10:00:00Z"}


def test_the_job_list_passes_on_known_fields_only(site, jobs_service):
    extra = {**JOB, "download_url": "https://files.example/1.pkg", "requested_by": "Sam"}
    jobs_service.body = json.dumps({"jobs": [extra]}).encode()
    status, _, body = site.call("GET", "/api/jobs")
    assert status == 200 and json.loads(body) == {"jobs": [JOB]}


def test_many_open_pages_read_the_job_list_once(site, jobs_service, clock):
    [site.call("GET", "/api/jobs") for _ in range(5)]
    assert jobs_service.hits == 1
    clock.now += page.JOBS_FRESH + 1
    site.call("GET", "/api/jobs")
    assert jobs_service.hits == 2


@pytest.mark.parametrize("status,body", [(500, b"{}"), (200, b"nope"), (200, b"[]"), (200, b'{"jobs": [5]}'),
                                         (200, b'{"jobs": [{"id": "job_0001"}]}')])
def test_a_broken_job_list_is_one_plain_message(site, jobs_service, status, body):
    jobs_service.status, jobs_service.body = status, body
    got, _, reply = site.call("GET", "/api/jobs")
    assert got == 503 and not JARGON.search(json.loads(reply)["error"].replace("error", ""))


@pytest.mark.parametrize("path", ["/worker/health", "/agents/kagent/k8s-agent", "/api/requests", "/api/requests/nope",
                                  "/../kagent_a2a.py", "/rb3_songs_page.py", "/%2e%2e/etc/passwd", "/page.js/x"])
def test_nothing_else_is_served(site, path):
    status, _, body = site.call("GET", path)
    assert status == 404 and path not in body


# ---- the browser's rules


@pytest.mark.parametrize("path,kind", [("/", "text/html"), ("/page.js", "text/javascript"), ("/page.css", "text/css"),
                                       ("/api/jobs", "application/json"), ("/nope", "application/json")])
def test_every_answer_carries_the_strict_policy(site, path, kind):
    _, headers, _ = site.call("GET", path)
    assert headers["Content-Type"].startswith(kind)
    policy = dict(part.strip().split(" ", 1) for part in headers["Content-Security-Policy"].split(";"))
    assert policy == {"default-src": "'none'", "script-src": "'self'", "style-src": "'self'", "connect-src": "'self'",
                      "base-uri": "'none'", "form-action": "'none'", "frame-ancestors": "'none'",
                      "require-trusted-types-for": "'script'"}
    assert headers["X-Content-Type-Options"] == "nosniff" and headers["Cache-Control"] == "no-store"
    assert headers["Referrer-Policy"] == "same-origin"


def test_the_page_has_no_inline_code_and_never_builds_html():
    assets = REPO / "scripts" / "rb3-songs-page"
    html, script = (assets / "index.html").read_text(), (assets / "page.js").read_text()
    assert not re.search(r"<script(?![^>]*src=)|<style|\sstyle=|\son\w+=|javascript:", html)
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function|https?://", script)
    assert 'name="viewport"' in html and f'maxlength="{page.MAX_TEXT}"' in html and f'maxlength="{page.MAX_NAME}"' in html


# ---- the call to the agent


def test_it_calls_only_the_song_agent_as_its_own_account(tmp_path, monkeypatch):
    token, seen = tmp_path / "token", []
    token.write_text("projected-token\n")

    def post(url, payload, headers, timeout):
        seen.append((url, json.loads(payload), headers, timeout))
        return {"jsonrpc": "2.0", "id": "1", "result": task("Queued.")}

    monkeypatch.setattr(page.a2a, "http_post", post)
    call = page.agent_caller("http://kagent-controller.kagent.svc.cluster.local:8083", str(token))
    assert call("everlong", "ctx-1").answer == "Queued."
    (url, body, headers, timeout), = seen
    assert url == "http://kagent-controller.kagent.svc.cluster.local:8083/agents/kagent/rb3-song-request"
    assert headers["Authorization"] == "Bearer projected-token" and "X-User-Id" not in headers
    message = body["params"]["message"]
    assert message["contextId"] == "ctx-1" and "metadata" not in message and "taskId" not in message
    assert timeout >= 300, "a search can queue for minutes"


def test_a_task_handed_back_early_is_waited_for(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("t")
    replies = [{"result": task(None, state="TASK_STATE_WORKING")}, {"result": task("Queued.")["task"]}]
    monkeypatch.setattr(page.a2a, "http_post", lambda *args: replies.pop(0))
    assert page.agent_caller("http://kagent", str(token))("everlong", None).answer == "Queued."


def test_one_turn_has_one_deadline(tmp_path, monkeypatch):
    """Or a slow send and a slow wait together hold one of the two places for twice as long."""
    token, clock, waits = tmp_path / "token", [0.0], []
    token.write_text("t")

    def send(*args, **kwargs):
        clock[0] += 400
        return task(None, state="TASK_STATE_WORKING")

    def wait(*args, timeout, **kwargs):
        waits.append(timeout)
        return task("Queued.")

    monkeypatch.setattr(page.a2a, "send_message", send)
    monkeypatch.setattr(page.a2a, "wait_for_task", wait)
    page.agent_caller("http://kagent", str(token), clock=lambda: clock[0])("everlong", None)
    assert waits == [page.TURN_TIMEOUT - 400]


# ---- the browser's side: page.js against a stub of the DOM (needs node, as tests/n8n_bug_investigator does)


def test_the_script_survives_reloads_and_a_lost_network():
    run = subprocess.run(["node", "--test", str(Path(__file__).with_name("page_js.mjs"))], capture_output=True, text=True,
                         timeout=60)
    assert run.returncode == 0, run.stdout[-4000:] + run.stderr[-2000:]
