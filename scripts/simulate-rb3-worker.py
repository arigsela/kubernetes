#!/usr/bin/env python3
"""Play the Windows worker against the rb3-songs API with curl (§T.156).

    scripts/simulate-rb3-worker.py
        Starts the service here on a temporary database and runs the whole contract.

    WORKER_TOKEN=... scripts/simulate-rb3-worker.py --url https://rb3-songs.arigsela.com
        Checks the host and the token. Changes nothing.

    ... --url https://rb3-songs.arigsela.com --replace-library
        Also claims, and uploads 8,000 invented songs and then an empty list. Only before the real
        worker is connected: its own upload has to follow, or every song reads as not installed.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SERVICE = Path(__file__).resolve().with_name("rb3_songs.py")
SONGS = [{"title": f"Cançó {n} (Live)", "artist": f"Artist {n % 900}", "pack": f"Pack {n % 40}"} for n in range(8000)]


class Worker:
    def __init__(self, url: str, token: str):
        self.url, self.token = url.rstrip("/"), token

    def call(self, method: str, path: str, body=None, token: str | None = None) -> tuple[int, dict | None, str]:
        """(HTTP status, JSON reply, seconds). token="" sends none."""
        token = self.token if token is None else token
        with tempfile.NamedTemporaryFile("w", suffix=".json") as file:
            command = ["curl", "-sS", "--max-time", "60", "-X", method, "-w", "\n%{http_code} %{time_total}"]
            if body is not None:
                json.dump(body, file)
                file.flush()
                command += ["-H", "Content-Type: application/json", "--data-binary", f"@{file.name}"]
            # The header comes on stdin, so the token is in no process list.
            header = f'header = "Authorization: Bearer {token}"\n' if token else ""
            done = subprocess.run([*command, "-K", "-", self.url + path], input=header, capture_output=True, text=True)
        if done.returncode:
            raise SystemExit(f"FAIL {method} {path}: {done.stderr.strip()}")
        text, _, tail = done.stdout.rpartition("\n")
        status, seconds = tail.split()
        try:
            reply = json.loads(text) if text.strip() else None
        except ValueError:
            reply = None  # the Gateway's own refusals are plain text
        return int(status), reply, seconds

    def expect(self, what: str, want: int, method: str, path: str, body=None, token: str | None = None):
        status, reply, seconds = self.call(method, path, body, token)
        print(f"{'ok  ' if status == want else 'FAIL'} {status} {seconds}s  {what}")
        if status != want:
            raise SystemExit(f"{method} {path} answered {status}, expected {want}: {reply}")
        return reply


def check_token(worker: Worker) -> None:
    worker.expect("health with the token", 200, "GET", "/worker/health")
    worker.expect("no token is refused", 401, "GET", "/worker/health", token="")
    worker.expect("wrong token is refused", 401, "GET", "/worker/health", token="wrong")


def upload(worker: Worker) -> None:
    reply = worker.expect("library upload, 8000 songs", 200, "PUT", "/worker/library", {"songs": SONGS})
    if reply != {"songs": len(SONGS)}:
        raise SystemExit(f"the upload stored {reply}")


def run_job(worker: Worker) -> None:
    job = worker.expect("claimed the oldest job", 200, "POST", "/worker/jobs/claim")
    for status in ("downloading", "installing", "installed"):
        body = {"status": status, "message": "", **({"installed_as": "song_US.pkg"} if status == "installed" else {})}
        worker.expect(f"{job['id']} {status}", 200, "POST", f"/worker/jobs/{job['id']}/status", body)
    worker.expect("an installed job cannot go back", 409, "POST", f"/worker/jobs/{job['id']}/status",
                  {"status": "downloading", "message": ""})
    worker.expect("nothing queued", 204, "POST", "/worker/jobs/claim")


def local() -> None:
    sys.path.insert(0, str(SERVICE.parent))
    import rb3_songs

    with tempfile.TemporaryDirectory() as folder:
        database, token = Path(folder) / "songs.db", "local-token"
        store = rb3_songs.Store(database)
        store.save_candidates([{"candidate_id": "demo", "title": "River of Deceit", "artist": "Mad Season",
                                "has_ps3_pkg": True, "source_page": "https://rhythmverse.co/song/demo",
                                "download_url": "https://files.example/demo.pkg"}])
        store.create_job(candidate_id="demo")
        env = {**os.environ, "DB_PATH": str(database), "WORKER_TOKEN": token, "PORT": "0"}
        service = subprocess.Popen([sys.executable, str(SERVICE), "worker"], env=env, stderr=subprocess.PIPE, text=True)
        try:
            line = service.stderr.readline()
            worker = Worker(f"http://127.0.0.1:{json.loads(line)['port']}", token)
            check_token(worker)
            run_job(worker)
            upload(worker)
        finally:
            service.terminate()
            service.wait(10)
            service.stderr.close()


def remote(worker: Worker, replace_library: bool) -> None:
    check_token(worker)
    if not replace_library:
        return
    status, job, _ = worker.call("POST", "/worker/jobs/claim")
    if status == 200:
        print(f"FAIL took a real job, {job['id']}. It is queued again after 30 minutes. Nothing was uploaded.")
        raise SystemExit(1)
    if status != 204:
        raise SystemExit(f"FAIL claim answered {status}: {job}")
    print("ok   204  nothing queued")
    try:
        upload(worker)
    finally:  # also when only the reply was lost: the songs may be stored
        try:
            worker.expect("library emptied", 200, "PUT", "/worker/library", {"songs": []})
        except SystemExit:
            print("The invented songs may still be in the library, and every request would hit the song limit. "
                  "Run this again, or have the real worker upload its list.")
            raise
    print("Now have the real worker upload its song list.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", help="a running service; the token comes from WORKER_TOKEN")
    parser.add_argument("--replace-library", action="store_true", help="with --url: also claim and upload")
    args = parser.parse_args()
    if not args.url:
        local()
    elif not os.environ.get("WORKER_TOKEN"):
        parser.error("set WORKER_TOKEN")
    else:
        remote(Worker(args.url, os.environ["WORKER_TOKEN"]), args.replace_library)
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
