"""How the client behaves towards the site: pacing, caching and stopping."""
import http.server
import io
import threading
import urllib.error
import urllib.parse

import pytest


def test_ps3_results_mean_one_request(make, load):
    client, site = make(rb3ps3=load("ps3_list.json"))
    assert len(client.search("creed")) == 5
    assert [c["format"] for c in site.calls] == ["rb3ps3"]


def test_all_formats_are_searched_only_when_ps3_is_empty(make, load):
    client, site = make(rb3ps3=load("empty.json"), rb3=load("rb3_alice_in_chains.json"))
    assert len(client.search("alice in chains")) == 4
    assert [c["format"] for c in site.calls] == ["rb3ps3", "rb3"]


def test_the_request_matches_the_sites_own(make, load):
    client, site = make(rb3ps3=load("ps3_list.json"))
    client.search("  Don\u2019t   Stop Dancing ")
    call = site.calls[0]
    assert call["url"] == "https://rhythmverse.co/api/rb3ps3/songfiles/search/live"
    assert dict(urllib.parse.parse_qsl(call["body"].decode())) == {
        "sort[0][sort_by]": "update_date", "sort[0][sort_order]": "DESC",
        "data_type": "full", "text": "Don't Stop Dancing", "page": "1", "records": "25"}


def test_the_user_agent_is_honest_and_has_no_personal_details(make, load):
    client, site = make(rb3ps3=load("ps3_list.json"))
    client.search("x")
    headers = site.calls[0]["headers"]
    assert "automated client" in headers["User-Agent"]
    assert not any(s in headers["User-Agent"] for s in ("@", "http", "Mozilla"))
    assert "Cookie" not in headers and "Authorization" not in headers


@pytest.mark.parametrize("query", ["", "   ", None, "x" * 201])
def test_a_bad_query_never_reaches_the_site(make, query):
    client, site = make()
    with pytest.raises(ValueError):
        client.search(query)
    assert site.calls == []


def test_requests_are_five_seconds_apart_from_end_to_start(make, load):
    client, site = make(duration=2.0, rb3ps3=load("empty.json"), rb3=load("empty.json"))
    client.search("a")
    client.search("b")
    gaps = [b["start"] - a["end"] for a, b in zip(site.calls, site.calls[1:])]
    assert len(site.calls) == 4 and gaps == [5.0, 5.0, 5.0]


def test_a_new_client_waits_before_its_first_request(make, load, clock):
    client, site = make(rb3ps3=load("ps3_list.json"))
    client.search("a")
    assert site.calls[0]["start"] == 1005.0


def test_a_slow_caller_does_not_wait_again(make, load, clock):
    client, _ = make(rb3ps3=load("ps3_list.json"))
    clock.now += 60
    client.search("a")
    assert clock.sleeps == []


def test_a_failed_request_also_counts_towards_the_limit(make, load, search):
    client, site = make(rb3ps3=OSError("timed out"))
    for query in ("a", "b"):
        with pytest.raises(search.RhythmVerseError):
            client.search(query)
    assert site.calls[1]["start"] - site.calls[0]["end"] == 5.0


def test_only_one_request_is_in_flight(search, load):
    active, peak, gate = [], [], threading.Lock()
    body = __import__("json").dumps(load("ps3_list.json")).encode()
    ticks = iter(range(0, 100000, 10))

    def transport(url, data, headers):
        with gate:
            active.append(1)
            peak.append(len(active))
        threading.Event().wait(0.02)
        with gate:
            active.pop()
        return 200, "application/json", body

    client = search.RhythmVerse(transport=transport, clock=lambda: next(ticks),
                                sleep=lambda s: None)
    threads = [threading.Thread(target=client.search, args=(f"q{i}",)) for i in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(peak) == 6 and max(peak) == 1


def test_repeat_searches_come_from_the_cache(make, load):
    client, site = make(rb3ps3=load("ps3_list.json"))
    first = client.search("Creed")
    first[0]["title"] = "changed by the caller"
    assert client.search(" creed ")[0]["title"] == "Non-Entity (Live)"
    assert len(site.calls) == 1


def test_empty_results_are_cached_too(make, load):
    client, site = make(rb3ps3=load("empty.json"), rb3=load("empty.json"))
    assert client.search("a") == client.search("a") == []
    assert len(site.calls) == 2


def test_the_cache_expires(make, load, clock, search):
    client, site = make(rb3ps3=load("ps3_list.json"))
    client.search("a")
    clock.now += search.CACHE_SECONDS + 1
    client.search("a")
    assert len(site.calls) == 2


def test_the_cache_is_bounded(make, load, search, monkeypatch):
    monkeypatch.setattr(search, "CACHE_ENTRIES", 2)
    client, site = make(rb3ps3=load("ps3_list.json"))
    for query in ("a", "b", "c", "c", "a"):
        client.search(query)
    assert len(site.calls) == 4


def test_failures_are_not_cached(make, load, search):
    client, site = make(rb3ps3=(500, "text/plain", b"oops"))
    with pytest.raises(search.RhythmVerseError) as caught:
        client.search("a")
    assert not isinstance(caught.value, search.RhythmVerseBlocked)
    site.answers["rb3ps3"] = load("ps3_list.json")
    assert client.search("a")


HTML = "text/html; charset=UTF-8"
BLOCKS = {
    "forbidden": (403, HTML, b"<html>Access denied</html>"),
    "sign-in status": (401, "application/json", b"{}"),
    "rate limited": (429, "text/plain", b"slow down"),
    "challenge": (503, HTML, b"<title>Just a moment...</title>"),
    "captcha page": (200, HTML, b"<form class='g-recaptcha'></form>"),
    "sign-in redirect": (302, HTML, b""),
    "sign-in page": (200, HTML, b"<form action='/login'>"),
    "html sent as json": (200, "application/json", b"  <!doctype html><p>Sign in</p>"),
    "json refusal": (200, "application/json",
                     b'{"status":"error","error":{"message":"Please log in to continue"}}'),
    "accepted challenge": (202, HTML, b"<script src='challenge.js'></script>"),
    "sign-in while unavailable": (503, HTML, b"<p>Please sign in</p>"),
    "refusal outside error": (200, "application/json",
                              b'{"status":"error","message":"Please log in"}'),
    "refusal code": (200, "application/json", b'{"status":"error","error":{"code":401}}'),
    "late refusal": (200, "application/json", b'{"status":"error","error":"'
                     + b"x" * 400 + b' forbidden"}'),
}
BLOCKS.update({f"bare {code}": (code, "", b"") for code in (401, 403, 405, 406, 407, 429, 451)})
BLOCKS.update({text: (200, "application/json",
                      ('{"status":"error","error":{"message":"%s"}}' % text).encode())
               for text in ("You are not authorized", "Please verify you are human",
                            "Your IP has been banned", "Too many requests")})


@pytest.mark.parametrize("answer", BLOCKS.values(), ids=BLOCKS.keys())
def test_a_block_stops_the_client_for_good(make, load, search, answer):
    client, site = make(rb3ps3=load("ps3_list.json"))
    client.search("cached")
    site.answers["rb3ps3"] = answer
    with pytest.raises(search.RhythmVerseBlocked):
        client.search("a")
    site.answers["rb3ps3"] = load("ps3_list.json")
    with pytest.raises(search.RhythmVerseBlocked):
        client.search("b")
    assert [c["format"] for c in site.calls] == ["rb3ps3", "rb3ps3"]
    assert client.search("cached")


@pytest.mark.parametrize("answer", [
    (502, HTML, b"<html>Bad gateway <a href='/login'>Log in</a></html>"),
    (503, "text/plain", b"maintenance"), (404, HTML, b"<html>Not found</html>"),
    (200, HTML, b""),
    (200, "application/json", b'{"status":"error","error":"Too many connections"}'),
    (200, "application/json", b'{"status":"error","error":"Error assigning rows"}'),
    (200, "application/json",
     b'{"status":"error","error":"SQLSTATE[HY000] Access denied for user"}')])
def test_an_outage_is_not_a_block(make, load, search, answer):
    client, site = make(rb3ps3=answer)
    with pytest.raises(search.RhythmVerseError) as caught:
        client.search("a")
    assert not isinstance(caught.value, search.RhythmVerseBlocked)
    site.answers["rb3ps3"] = load("ps3_list.json")
    assert client.search("a")


def test_song_data_with_an_html_content_type_is_read(make, load):
    import json
    client, _ = make(rb3ps3=(200, HTML, json.dumps(load("ps3_list.json")).encode()))
    assert len(client.search("a")) == 5


@pytest.mark.parametrize("body", [
    b"[" * 200000, b"not json", b"[]", b'{"status":"success"}', b'{"status":"success","data":{"songs":7}}',
    b'{"status":"error","error":{"message":"database"}}',
    b'{"status":"success","data":{"songs":[{"data":{}}]}}'])
def test_an_unexpected_answer_is_an_error_not_an_empty_result(make, search, body):
    client, _ = make(rb3ps3=(200, "application/json", body))
    with pytest.raises(search.RhythmVerseError) as caught:
        client.search("a")
    assert not isinstance(caught.value, search.RhythmVerseBlocked)


@pytest.fixture
def server():
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, dict(self.headers), body))
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/login")
            else:
                self.send_response(403 if self.path == "/deny" else 200)
                self.send_header("Content-Type", "application/json")
            self.end_headers()
            if self.path != "/redirect":
                self.wfile.write(b"x" * 100)

        do_GET = do_POST

        def log_message(self, *args):
            pass

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}", seen
    httpd.shutdown()
    httpd.server_close()


def test_the_real_transport_posts_and_never_follows_a_redirect(search, server):
    base, seen = server
    assert search.http_post(base + "/ok", b"a=1", {"User-Agent": "t"}) == (
        200, "application/json", b"x" * 100)
    assert search.http_post(base + "/deny", b"a=1", {})[0] == 403
    assert search.http_post(base + "/redirect", b"a=1", {})[0] == 302
    assert [path for path, _, _ in seen] == ["/ok", "/deny", "/redirect"]
    assert seen[0][1]["User-Agent"] == "t" and seen[0][2] == b"a=1"


@pytest.mark.parametrize("status", [403, 302])
def test_a_refusal_survives_an_unreadable_body(search, monkeypatch, status):
    class Broken(io.BytesIO):
        def read(self, *args):
            raise TimeoutError("read timed out")

    def refuse(request, timeout):
        assert timeout == search.TIMEOUT_SECONDS
        raise urllib.error.HTTPError(request.full_url, status, "no", {}, Broken())

    monkeypatch.setattr(search._opener, "open", refuse)
    assert search.http_post("http://127.0.0.1/", b"", {}) == (status, "", b"")


def test_an_oversized_answer_is_refused(search, server, monkeypatch):
    monkeypatch.setattr(search, "MAX_BYTES", 10)
    with pytest.raises(OSError):
        search.http_post(server[0] + "/ok", b"", {})


def test_the_module_function_shares_one_client(search, load, clock, make, monkeypatch):
    client, site = make(rb3ps3=load("ps3_list.json"))
    monkeypatch.setattr(search, "_client", client)
    assert search.search_rhythmverse("a") == search.search_rhythmverse("a")
    assert len(site.calls) == 1


def test_the_shared_client_is_created_once(search, load, make, monkeypatch):
    client, _ = make(rb3ps3=load("ps3_list.json"))
    made = []
    monkeypatch.setattr(search, "_client", None)
    monkeypatch.setattr(search, "RhythmVerse", lambda: made.append(1) or client)
    search.search_rhythmverse("a")
    search.search_rhythmverse("b")
    assert made == [1]
