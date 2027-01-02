"""The read-only job list the request page reads: no token, so it must give nothing away (§V.116)."""
import json
import threading
import urllib.error
import urllib.request

import pytest

import rb3_songs as rb3


@pytest.fixture
def get(store):
    server = rb3.make_jobs_server(store, 0, host="127.0.0.1")
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()

    def call(path="/jobs", method="GET"):
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}", method=method,
                                     data=b"{}" if method in ("POST", "PUT") else None)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.read().decode()

    yield call
    server.shutdown()
    server.server_close()


def test_a_job_has_exactly_the_public_fields(get, queue):
    queue(1, title="River of Deceit")
    status, body = get()
    (job,) = json.loads(body)["jobs"]
    assert status == 200 and job == {
        "id": "job_0001", "title": "River of Deceit", "artist": "Mad Season", "status": "queued", "message": "",
        "created_at": "2027-01-15T08:00:00Z", "updated_at": "2027-01-15T08:00:00Z"}
    for secret in ("files.example", "family-member", "rv-1", "://"):
        assert secret not in body


def test_the_newest_twenty_come_first(get, queue):
    for n in range(1, 24):
        queue(n)
    jobs = json.loads(get()[1])["jobs"]
    assert [j["id"] for j in jobs] == [f"job_{n:04d}" for n in range(23, 3, -1)]


@pytest.mark.parametrize("message,shown", [
    ("Download failed: https://files.example/1.pkg (HTTP 500)", "Download failed: (link) (HTTP 500)"),
    ("HTTPS://FILES.EXAMPLE/1.PKG?sig=abc", "(link)"),
    ("ftp://files.example/a", "(link)"),
    ("got files.example/dir/1.pkg?sig=abc back", "got (link) back"),
    ("see www.files.example/x", "see (link)"),
    ("https:/\\files.example/1.pkg", "(link)"),
    ("An adult can get it from https://rhythmverse.co/song/1", "An adult can get it from RhythmVerse"),
    ("https://rhythmverse.co.evil.example/1", "(link)"),
    ("https://rhythmverse.co/dl/1.pkg", "(link)"),
    ("files.example.com:443/x", "(link)"),
    ("files.example.com?id=5", "(link)"),
    ("https%3A%2F%2Ffiles.example%2F1.pkg", "(link)"),
    ("HTTPSConnectionPool(host='files.example.com', port=443): Max retries exceeded with url: /dl/abc?sig=1",
     "(link) port=443): Max retries exceeded with url: (link)"),
    ("AC/DC 50% done", "AC/DC 50% done"),
    ('No PS3 .pkg to install for "Losing My Religion" by R.E.M. today.', 'No PS3 .pkg to install for "Losing My Religion" by R.E.M. today.'),
])
def test_a_message_never_shows_a_url(get, queue, store, message, shown):
    job = queue(1)
    store.claim()
    store.report(job, "failed", message)
    assert json.loads(get()[1])["jobs"][0]["message"] == shown


def test_a_url_in_a_title_is_hidden_too(get, queue):
    queue(1, title="Song https://files.example/1.pkg", artist="www.files.example")
    job = json.loads(get()[1])["jobs"][0]
    assert (job["title"], job["artist"]) == ("Song (link)", "(link)")


@pytest.mark.parametrize("path", ["/", "/worker/health", "/worker/jobs/claim", "/jobs/job_0001", "/jobsx",
                                  "/https://files.example/1.pkg"])
def test_every_other_path_is_404_and_quotes_nothing(get, queue, path):
    queue(1)
    assert get(path) == (404, '{"error": "not found"}')


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_it_only_answers_get(get, queue, store, method):
    job = queue(1)
    assert get(method=method)[0] in (405, 501)
    assert store.get_job(job)["status"] == "queued"


def test_an_error_gives_no_detail(get, store, monkeypatch, capsys):
    def broken(**_):
        raise OSError("cannot read https://files.example/1.pkg")
    monkeypatch.setattr(store, "list_jobs", broken)
    assert get() == (500, '{"error": "internal error"}')
    assert "files.example" not in capsys.readouterr().err


def test_the_worker_api_does_not_serve_the_list(api):
    assert api("GET", "/jobs")[0] == 404
    assert api("GET", "/jobs", token=None)[0] == 401
