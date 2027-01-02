"""The worker API (the contract shared with the Windows worker) over real HTTP."""
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

import rb3_songs as rb3
from conftest import TOKEN, candidate

CALLS = [("POST", "/worker/jobs/claim"), ("POST", "/worker/jobs/job_0001/status"),
         ("PUT", "/worker/library"), ("GET", "/worker/health")]


@pytest.mark.parametrize("method,path", CALLS)
@pytest.mark.parametrize("token", [None, "", "wrong", "test-worker-token-and-more", "t\u00e9st"])
def test_every_call_needs_the_token(api, queue, method, path, token):
    queue(1)
    status, _ = api(method, path, {"songs": [], "status": "installed"} if method != "GET" else None, token=token)
    assert status == 401
    assert api("POST", "/worker/jobs/claim")[0] == 200  # the refused call changed nothing


def test_the_server_refuses_to_start_without_a_token(store):
    with pytest.raises(ValueError):
        rb3.make_server(store, "", 0, host="127.0.0.1")


def test_health_is_200(api):
    assert api("GET", "/worker/health")[0] == 200


def test_claim_on_an_empty_queue_is_204_without_a_body(api):
    assert api("POST", "/worker/jobs/claim") == (204, None)


def test_a_claimed_job_has_exactly_the_contract_fields(api, queue):
    queue(1, title="River of Deceit")
    assert api("POST", "/worker/jobs/claim") == (200, {
        "id": "job_0001", "title": "River of Deceit", "artist": "Mad Season",
        "source_page": "https://rhythmverse.co/song/1", "download_url": "https://files.example/1.pkg",
        "format": "ps3_pkg", "requested_by": "family-member"})


def test_claims_come_oldest_first_and_only_once(api, queue):
    ids = [queue(n) for n in (1, 2, 3)]
    assert [api("POST", "/worker/jobs/claim")[1]["id"] for _ in ids] == ids
    assert api("POST", "/worker/jobs/claim")[0] == 204


def test_simultaneous_claims_never_get_the_same_job(api, queue):
    ids = [queue(n) for n in range(1, 6)]
    barrier = threading.Barrier(8)

    def claim(_):
        barrier.wait()
        return api("POST", "/worker/jobs/claim")

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(claim, range(8)))
    assert sorted(job["id"] for status, job in results if status == 200) == ids
    assert [status for status, _ in results].count(204) == 3


def test_a_job_runs_through_to_installed(api, queue, store):
    job = queue(1)
    api("POST", "/worker/jobs/claim")
    for status in ("downloading", "downloading", "installing"):
        assert api("POST", f"/worker/jobs/{job}/status", {"status": status, "message": "50%"})[0] == 200
    assert api("POST", f"/worker/jobs/{job}/status",
               {"status": "installed", "message": "done", "installed_as": "RDEC00001"})[0] == 200
    seen = store.get_job(job)
    assert (seen["status"], seen["message"], seen["installed_as"]) == ("installed", "done", "RDEC00001")


@pytest.mark.parametrize("status", ["needs_manual", "failed"])
def test_a_job_can_end_needing_a_person_but_must_say_why(api, queue, store, status):
    job = queue(1)
    api("POST", "/worker/jobs/claim")
    for body in ({"status": status}, {"status": status, "message": "  "}):
        assert api("POST", f"/worker/jobs/{job}/status", body)[0] == 400
    assert store.get_job(job)["status"] == "claimed"
    assert api("POST", f"/worker/jobs/{job}/status", {"status": status, "message": "Mega asks for a sign-in"})[0] == 200
    assert store.get_job(job)["message"] == "Mega asks for a sign-in"


@pytest.mark.parametrize("reached,asked", [
    (None, "downloading"),            # never claimed
    (None, "installed"),
    ("downloading", "claimed"),       # backwards
    ("installing", "downloading"),
    ("claimed", "queued"),            # only the server requeues
    ("installed", "downloading"),     # finished jobs stay finished
    ("installed", "failed"),
    ("failed", "installed"),
    ("needs_manual", "installing"),
])
def test_invalid_status_changes_are_409_and_change_nothing(api, queue, store, reached, asked):
    job = queue(1)
    if reached:
        api("POST", "/worker/jobs/claim")
        assert api("POST", f"/worker/jobs/{job}/status", {"status": reached, "message": "first"})[0] == 200
    before = store.get_job(job)
    assert api("POST", f"/worker/jobs/{job}/status", {"status": asked, "message": "second"})[0] == 409
    assert store.get_job(job) == before


def test_repeating_needs_manual_is_safe_after_the_library_closed_the_job(api, queue, store):
    job = queue(1)
    api("POST", "/worker/jobs/claim")
    body = {"status": "needs_manual", "message": "Mega asks for a sign-in"}
    assert api("POST", f"/worker/jobs/{job}/status", body)[0] == 200
    api("PUT", "/worker/library", {"songs": [{"title": "Song 1", "artist": "Mad Season", "pack": ""}]})
    assert api("POST", f"/worker/jobs/{job}/status", body)[0] == 200
    assert store.get_job(job)["status"] == "installed"
    assert api("POST", f"/worker/jobs/{job}/status", {"status": "failed", "message": "x"})[0] == 409


def test_a_long_message_is_cut_not_refused(api, queue, store):
    """Refusing it would lose the worker's real error and end as a false "went silent"."""
    job = queue(1)
    api("POST", "/worker/jobs/claim")
    body = {"status": "failed", "message": "disk full " + "E" * 5000, "installed_as": "X" * 5000}
    assert api("POST", f"/worker/jobs/{job}/status", body)[0] == 200
    assert store.get_job(job)["message"].startswith("disk full EEE")
    assert len(store.get_job(job)["message"]) == rb3.MAX_TEXT


def test_the_log_never_holds_the_token_the_requester_or_the_url(api, queue, store, clock, capsys):
    job = queue(1)
    api("POST", "/worker/jobs/claim", token="stolen-token")
    api("POST", "/worker/jobs/claim")
    clock.advance(30)
    api("POST", "/worker/jobs/claim")
    api("POST", f"/worker/jobs/{job}/status", {"status": "bad"})
    api("POST", f"/worker/jobs/{job}/status", {"status": "installed", "message": "done"})
    logged = capsys.readouterr().err
    assert '"silent"' in logged and '"status"' in logged
    for secret in (TOKEN, "stolen-token", "family-member", "files.example"):
        assert secret not in logged


def test_repeating_the_final_report_is_safe(api, queue, store):
    job = queue(1)
    api("POST", "/worker/jobs/claim")
    body = {"status": "installed", "message": "done", "installed_as": "RDEC00001"}
    assert [api("POST", f"/worker/jobs/{job}/status", body)[0] for _ in range(2)] == [200, 200]
    assert store.get_job(job)["status"] == "installed"


@pytest.mark.parametrize("job", ["job_0999", "job_1", "job_00001", "nope", "job_99999999999999999999999"])
def test_an_unknown_job_is_404(api, queue, job):
    queue(1)
    assert api("POST", f"/worker/jobs/{job}/status", {"status": "downloading", "message": ""})[0] == 404


@pytest.mark.parametrize("raw", [b"", b"{", b"[]", b'"x"', b'{"message": "x"}', b'{"status": 5, "message": "x"}',
                                 b'{"status": "done", "message": "x"}', b'{"status": "downloading", "message": 5}',
                                 b'{"status": "downloading", "message": "\\ud800"}', b"\xff\xfe",
                                 b'{"status": "installed", "message": "x", "installed_as": []}'])
def test_a_bad_status_body_is_400(api, queue, store, raw):
    job = queue(1)
    api("POST", "/worker/jobs/claim")
    assert api("POST", f"/worker/jobs/{job}/status", raw=raw)[0] == 400
    assert store.get_job(job)["status"] == "claimed"


def test_a_library_upload_replaces_the_index(api, store):
    def songs(*titles):
        return {"songs": [{"title": t, "artist": "Rush", "pack": "RB2"} for t in titles]}

    assert api("PUT", "/worker/library", songs("Limelight", "YYZ"))[0] == 200
    assert api("PUT", "/worker/library", songs("YYZ", "Tom Sawyer"))[0] == 200
    assert store.library_count() == 2
    assert store.check_library("Limelight", "Rush")["status"] == "not_installed"
    assert store.check_library("Tom Sawyer", "Rush")["status"] == "installed"


def test_an_8000_song_upload_works(api, store):
    body = {"songs": [{"title": f"Song {n}", "artist": f"Artist {n % 400}", "pack": "RBN"} for n in range(8000)]}
    assert api("PUT", "/worker/library", body)[0] == 200
    assert store.library_count() == 8000


@pytest.mark.parametrize("body", [{}, {"songs": {}}, {"songs": ["YYZ"]}, {"songs": [{"title": "YYZ"}]},
                                  {"songs": [{"title": "YYZ", "artist": "Rush"}, {"title": 5, "artist": "Rush"}]},
                                  {"songs": [{"title": "YYZ", "artist": "Rush", "pack": 5}]}])
def test_a_bad_library_upload_is_400_and_keeps_the_old_index(api, store, body):
    api("PUT", "/worker/library", {"songs": [{"title": "Limelight", "artist": "Rush", "pack": "RB1"}]})
    assert api("PUT", "/worker/library", body)[0] == 400
    assert store.check_library("Limelight", "Rush")["status"] == "installed"


def test_an_oversized_upload_is_413(api, monkeypatch):
    monkeypatch.setattr(rb3, "MAX_BODY", 100)
    assert api("PUT", "/worker/library", raw=b"x" * 101)[0] == 413


def test_other_paths_are_404(api):
    assert api("GET", "/")[0] == 404
    assert api("GET", "/worker/jobs/claim")[0] == 404


def test_manual_jobs_are_never_claimable(api, store):
    store.save_candidates([candidate(1, has_ps3_pkg=False)])
    job = store.create_job(candidate_id="rv-1", requested_by="family-member")["job"]
    assert job["status"] == "needs_manual"
    assert api("POST", "/worker/jobs/claim") == (204, None)
