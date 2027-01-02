"""Jobs lost by a worker crash come back, give up after three tries, and the song limit holds (fake clock)."""
import pytest

import rb3_songs as rb3
from conftest import candidate


@pytest.mark.parametrize("reached", ["claimed", "downloading", "installing"])
def test_an_active_job_silent_for_30_minutes_is_queued_again(store, queue, clock, reached):
    job = queue(1)
    store.claim()
    store.report(job, reached, "working")
    clock.advance(29.9)
    assert store.claim() is None
    clock.advance(0.1)
    assert store.get_job(job)["status"] == "queued"
    assert store.claim()["id"] == job


def test_every_report_restarts_the_30_minutes(store, queue, clock):
    job = queue(1)
    store.claim()
    for _ in range(4):
        clock.advance(20)
        store.report(job, "downloading", "still going")
    assert store.get_job(job)["status"] == "downloading"


def test_the_third_silence_fails_the_job_with_a_message(store, queue, clock):
    job, other = queue(1), queue(2)
    for _ in range(3):
        assert store.claim()["id"] == job
        clock.advance(30)
    seen = store.get_job(job)
    assert seen["status"] == "failed"
    assert "3 times" in seen["message"] and "gaming PC" in seen["message"]
    assert store.claim()["id"] == other


@pytest.mark.parametrize("end", ["installed", "needs_manual", "failed"])
def test_finished_and_waiting_jobs_never_time_out(store, queue, clock, end):
    done, waiting = queue(1), queue(2)
    store.claim()
    store.report(done, end, "over")
    clock.advance(60 * 24 * 30)
    assert store.get_job(done)["status"] == end
    assert store.get_job(waiting)["status"] == "queued"


def test_a_late_report_after_the_requeue_still_counts(store, queue, clock):
    """One slow worker, not a dead one: its result stands unless the job was claimed again."""
    job = queue(1)
    store.claim()
    clock.advance(31)
    assert store.get_job(job)["status"] == "queued"
    store.report(job, "installed", "done")
    assert store.get_job(job)["status"] == "installed"
    assert store.claim() is None


def silent_three_times(store, clock):
    for _ in range(3):
        store.claim()
        clock.advance(30)
    store.list_jobs()  # any read notices the silence


@pytest.mark.parametrize("end", ["installed", "needs_manual", "failed"])
def test_a_late_result_replaces_our_own_went_silent_failure(store, queue, clock, end):
    job = queue(1)
    silent_three_times(store, clock)
    assert store.get_job(job)["status"] == "failed"
    store.report(job, end, "the real result")
    assert (store.get_job(job)["status"], store.get_job(job)["message"]) == (end, "the real result")
    with pytest.raises(rb3.RequestError):  # the worker's own result is final
        store.report(job, "needs_manual" if end == "installed" else "installed", "changed my mind")


@pytest.mark.parametrize("progress", ["claimed", "downloading", "installing"])
def test_a_late_progress_report_does_not_revive_a_failed_job(store, queue, clock, progress):
    job = queue(1)
    silent_three_times(store, clock)
    with pytest.raises(rb3.RequestError):
        store.report(job, progress, "")
    assert store.get_job(job)["status"] == "failed"


def library(store, count):
    store.replace_library([{"title": f"Owned {n}", "artist": "Rush", "pack": "RB2"} for n in range(count)])


def test_jobs_past_the_song_limit_are_refused_with_the_reason(store, queue):
    library(store, 98)
    queue(1)
    queue(2)
    with pytest.raises(rb3.RequestError, match="100") as refused:
        queue(3)
    assert "limit" in str(refused.value)
    assert [job["title"] for job in store.list_jobs()["jobs"]] == ["Song 2", "Song 1"]


def test_an_installed_song_counts_once_before_and_after_the_next_upload(store, queue, clock):
    library(store, 98)
    clock.advance(1)
    queue(1)
    store.claim()
    store.report("job_0001", "installed", "done")
    clock.advance(1)
    queue(2)
    with pytest.raises(rb3.RequestError):
        queue(3)
    store.replace_library([{"title": f"Owned {n}", "artist": "Rush"} for n in range(97)]
                          + [{"title": "Song 1", "artist": "Mad Season"}])
    queue(3)


def test_a_song_requested_again_and_then_installed_late_counts_once(store, queue, clock):
    library(store, 98)
    first = queue(1)
    silent_three_times(store, clock)
    assert store.create_job(candidate_id="rv-1")["created"] is True
    store.report(first, "installed", "done")
    assert len(store.check_library("Song 1", "Mad Season")["matches"]) == 1
    queue(2)  # the 100th song
    store.claim()
    store.report("job_0002", "installed", "done")
    assert len(store.check_library("Song 1", "Mad Season")["matches"]) == 1
    with pytest.raises(rb3.RequestError, match="100 songs"):
        queue(3)


def test_a_manual_job_closed_by_an_upload_counts_once(store, clock):
    library(store, 98)
    store.create_job(title="Song 1", artist="Mad Season")
    clock.advance(1)
    store.replace_library([{"title": f"Owned {n}", "artist": "Rush"} for n in range(98)]
                          + [{"title": "Song 1", "artist": "Mad Season"}])
    store.create_job(title="Song 2", artist="Mad Season")


def test_failed_jobs_free_their_place(store, queue):
    library(store, 99)
    job = queue(1)
    store.claim()
    store.report(job, "failed", "disk full")
    queue(2)


def test_manual_jobs_are_refused_past_the_limit_too(store):
    library(store, 100)
    store.save_candidates([candidate(1, has_ps3_pkg=False)])
    with pytest.raises(rb3.RequestError, match="limit"):
        store.create_job(candidate_id="rv-1")


def test_an_existing_database_keeps_its_jobs(store, queue, clock, tmp_path):
    job = queue(1)
    assert rb3.Store(tmp_path / "songs.db", clock=clock).get_job(job)["status"] == "queued"
