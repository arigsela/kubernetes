#!/usr/bin/env python3
"""rb3-songs: the song request queue for Rock Band 3 Deluxe on the gaming PC (§T.156).

One file, two processes that share one SQLite database:

    rb3_songs.py worker    # the HTTP API the Windows worker polls

The worker API is a contract shared word for word with the Windows worker's own document (plan
docs/plans/rb3dx-song-requests-implementation-plan.md); change both together:

    POST /worker/jobs/claim         200 with the oldest queued job, or 204
    POST /worker/jobs/{id}/status   {status, message, installed_as?}
    PUT  /worker/library            {songs: [{title, artist, pack}]}
    GET  /worker/health             200

Every call sends `Authorization: Bearer <WORKER_TOKEN>`. Errors are JSON, {"error": "..."}: 400 bad
body, 401 bad token, 404 unknown path or job, 409 a status change that is not allowed, 413 too large.

Environment: DB_PATH (/data/rb3-songs.db), WORKER_TOKEN and PORT (8080) for `worker`.

Standard library only: it runs on a plain python image from a ConfigMap.
"""
from __future__ import annotations

import contextlib
import hmac
import json
import os
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 16 * 1024 * 1024
MAX_TEXT = 2000
SILENCE = 30 * 60  # seconds without a report before an active job is queued again
MAX_ATTEMPTS = 3

ACTIVE = ("claimed", "downloading", "installing")
FINAL = ("installed", "needs_manual", "failed")
STATUSES = ("queued", *ACTIVE, *FINAL)
JOB_FIELDS = ("id", "title", "artist", "source_page", "download_url", "format", "requested_by")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL, artist TEXT NOT NULL, title_key TEXT NOT NULL, artist_key TEXT NOT NULL,
  candidate_id TEXT, source_page TEXT NOT NULL, download_url TEXT NOT NULL, format TEXT NOT NULL,
  requested_by TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, message TEXT NOT NULL DEFAULT '', installed_as TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS library (
  title TEXT NOT NULL, artist TEXT NOT NULL, pack TEXT NOT NULL, title_key TEXT NOT NULL, artist_key TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS library_title ON library (title_key);
CREATE TABLE IF NOT EXISTS candidates (candidate_id TEXT PRIMARY KEY, data TEXT NOT NULL, stored_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value REAL NOT NULL);
"""


class RequestError(Exception):
    """A request we refuse; the text is for the caller."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def log(event: str, **fields) -> None:
    """One JSON line on stderr (stdout belongs to the MCP protocol). Never log a token or a requester."""
    print(json.dumps({"event": event, **fields}), file=sys.stderr, flush=True)


def text(value, name: str, *, required: bool = True, limit: int = MAX_TEXT) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise RequestError(f"{name} must be a string")
    try:
        value.encode()
    except UnicodeEncodeError:
        raise RequestError(f"{name} is not valid text") from None
    value = value.strip()
    if required and not value:
        raise RequestError(f"{name} must not be empty")
    if len(value) > limit:
        raise RequestError(f"{name} is longer than {limit} characters")
    return value


def song_key(value: str) -> str:
    """The form two spellings of one name share."""
    return value.casefold().strip()


def job_id(seq: int) -> str:
    return f"job_{seq:04d}"


def job_seq(job: str) -> int:
    match = re.fullmatch(r"job_([0-9]{4,15})", job) if isinstance(job, str) else None
    if not match or job_id(int(match[1])) != job:
        raise RequestError(f"no job {str(job)[:40]!r}", 404)
    return int(match[1])


def web_url(value) -> str:
    """The value if it is an https URL with a host, else an empty string."""
    try:
        parts = urllib.parse.urlsplit(value) if isinstance(value, str) else None
        return value if parts and parts.scheme == "https" and parts.hostname else ""
    except ValueError:
        return ""


class Store:
    """Jobs, the library index and search candidates in SQLite. Each call is one transaction."""

    def __init__(self, path, *, clock=time.time, song_limit: int = 7500):
        self.path, self.clock, self.song_limit = str(path), clock, song_limit
        with self._tx() as db:
            for statement in filter(str.strip, SCHEMA.split(";")):
                db.execute(statement)

    @contextlib.contextmanager
    def _tx(self):
        """A write transaction: IMMEDIATE, so two processes never act on the same read."""
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    def _recover(self, db) -> None:
        """Queue silent jobs again, or fail them after MAX_ATTEMPTS. Runs before every claim and read."""
        rows = db.execute("SELECT seq, attempts FROM jobs WHERE status IN ('claimed', 'downloading', 'installing')"
                          " AND updated_at <= ?", (self.clock() - SILENCE,)).fetchall()
        for row in rows:
            if row["attempts"] >= MAX_ATTEMPTS:
                status, message = "failed", (f"The gaming PC went silent {MAX_ATTEMPTS} times while working on this "
                                             "song. Check the worker there, then request the song again.")
            else:
                status, message = "queued", "The gaming PC went silent; waiting for it to try again."
            db.execute("UPDATE jobs SET status = ?, message = ?, updated_at = ? WHERE seq = ?",
                       (status, message, self.clock(), row["seq"]))
            log("silent", job=job_id(row["seq"]), status=status, attempts=row["attempts"])

    # ---- the worker's side

    def claim(self) -> dict | None:
        with self._tx() as db:
            self._recover(db)
            row = db.execute("SELECT * FROM jobs WHERE status = 'queued' ORDER BY seq LIMIT 1").fetchone()
            if row is None:
                return None
            db.execute("UPDATE jobs SET status = 'claimed', message = '', attempts = attempts + 1, updated_at = ?"
                       " WHERE seq = ?", (self.clock(), row["seq"]))
        job = {**dict(row), "id": job_id(row["seq"])}
        log("claimed", job=job["id"])
        return {field: job[field] for field in JOB_FIELDS}

    def report(self, job: str, status, message=None, installed_as=None) -> dict:
        """The worker's progress report: forward only, a repeat of the same status is a sign of life."""
        seq = job_seq(job)
        if status not in STATUSES:
            raise RequestError(f"status must be one of {', '.join(STATUSES)}")
        message = text(message, "message", required=status in ("needs_manual", "failed"))
        installed_as = text(installed_as, "installed_as", required=False) or None
        with self._tx() as db:
            row = db.execute("SELECT * FROM jobs WHERE seq = ?", (seq,)).fetchone()
            if row is None:
                raise RequestError(f"no job {job!r}", 404)
            now = row["status"]
            if now == "queued" and row["attempts"]:
                now = "claimed"  # a late report: requeued for silence and not claimed again yet
            if now in FINAL and status == now:
                return self._public(row)
            forward = now in ACTIVE and (status in FINAL or (
                status in ACTIVE and ACTIVE.index(status) >= ACTIVE.index(now)))
            if not forward:
                raise RequestError(f"{job} is {row['status']}; it cannot become {status}", 409)
            db.execute("UPDATE jobs SET status = ?, message = ?, installed_as = ?, updated_at = ? WHERE seq = ?",
                       (status, message, installed_as, self.clock(), seq))
            row = db.execute("SELECT * FROM jobs WHERE seq = ?", (seq,)).fetchone()
        log("status", job=job, status=status)
        return self._public(row)

    def replace_library(self, songs) -> int:
        if not isinstance(songs, list):
            raise RequestError("songs must be a list")
        rows = []
        for n, song in enumerate(songs):
            if not isinstance(song, dict):
                raise RequestError(f"songs[{n}] must be an object")
            title = text(song.get("title"), f"songs[{n}].title")
            artist = text(song.get("artist"), f"songs[{n}].artist")
            pack = text(song.get("pack"), f"songs[{n}].pack", required=False)
            rows.append((title, artist, pack, song_key(title), song_key(artist)))
        with self._tx() as db:
            db.execute("DELETE FROM library")
            db.executemany("INSERT INTO library VALUES (?, ?, ?, ?, ?)", rows)
            db.execute("INSERT OR REPLACE INTO meta VALUES ('library_uploaded_at', ?)", (self.clock(),))
        log("library", songs=len(rows))
        return len(rows)

    # ---- the agent's side

    def save_candidates(self, candidates: list[dict]) -> None:
        """Keep search results, so create_job takes an id and never a URL the model wrote."""
        with self._tx() as db:
            db.executemany("INSERT OR REPLACE INTO candidates VALUES (?, ?, ?)",
                           [(text(c.get("candidate_id"), "candidate_id"), json.dumps(c), self.clock())
                            for c in candidates])

    def library_count(self) -> int:
        with self._tx() as db:
            return db.execute("SELECT count(*) FROM library").fetchone()[0]

    @staticmethod
    def _uploaded_at(db) -> float | None:
        row = db.execute("SELECT value FROM meta WHERE key = 'library_uploaded_at'").fetchone()
        return row["value"] if row else None

    def _check_limit(self, db) -> None:
        """Count the library, what was installed since its upload, and what is on its way."""
        count = db.execute(
            "SELECT (SELECT count(*) FROM library) + (SELECT count(*) FROM jobs WHERE status IN"
            " ('queued', 'claimed', 'downloading', 'installing') OR (status = 'installed' AND updated_at > ?))",
            (self._uploaded_at(db) or 0,)).fetchone()[0]
        if count >= self.song_limit:
            raise RequestError(f"The song limit is reached: {count} songs installed or on their way, and the limit is "
                               f"{self.song_limit}, because Rock Band 3 Deluxe gets unstable near 8,000. An adult has "
                               "to remove songs or raise the limit first.", 409)

    def check_library(self, title, artist) -> dict:
        title, artist = text(title, "title"), text(artist, "artist")
        with self._tx() as db:
            row = db.execute("SELECT title, artist, pack FROM library WHERE title_key = ? AND artist_key = ?",
                             (song_key(title), song_key(artist))).fetchone()
        return {"status": "installed", "matches": [dict(row)]} if row else {"status": "not_installed", "matches": []}

    def create_job(self, *, candidate_id, requested_by="family") -> dict:
        candidate_id = text(candidate_id, "candidate_id")
        requested_by = text(requested_by, "requested_by", limit=60)
        with self._tx() as db:
            self._recover(db)
            row = db.execute("SELECT data FROM candidates WHERE candidate_id = ?", (candidate_id,)).fetchone()
            if row is None:
                raise RequestError(f"no candidate {candidate_id!r}: search again and use an id from the results", 404)
            found = json.loads(row["data"])
            title, artist = text(found.get("title"), "title"), text(found.get("artist"), "artist")
            url = web_url(found.get("download_url")) if found.get("has_ps3_pkg") is True else ""
            status = "queued" if url else "needs_manual"
            self._check_limit(db)
            seq = db.execute(
                "INSERT INTO jobs (title, artist, title_key, artist_key, candidate_id, source_page, download_url,"
                " format, requested_by, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (title, artist, song_key(title), song_key(artist), candidate_id, web_url(found.get("source_page")),
                 url, "ps3_pkg" if url else "", requested_by, status, self.clock(), self.clock())).lastrowid
            row = db.execute("SELECT * FROM jobs WHERE seq = ?", (seq,)).fetchone()
        log("created", job=job_id(seq), status=status)
        return {"created": True, "job": self._public(row)}

    def get_job(self, job) -> dict:
        seq = job_seq(job)
        with self._tx() as db:
            self._recover(db)
            row = db.execute("SELECT * FROM jobs WHERE seq = ?", (seq,)).fetchone()
        if row is None:
            raise RequestError(f"no job {job!r}", 404)
        return self._public(row)

    def list_jobs(self, status=None, limit: int = 20) -> dict:
        """The newest jobs first, and how many match in all."""
        if status is not None and status not in STATUSES:
            raise RequestError(f"status must be one of {', '.join(STATUSES)}")
        with self._tx() as db:
            self._recover(db)
            where, args = ("WHERE status = ?", (status,)) if status else ("", ())
            total = db.execute(f"SELECT count(*) FROM jobs {where}", args).fetchone()[0]
            rows = db.execute(f"SELECT * FROM jobs {where} ORDER BY seq DESC LIMIT ?", (*args, limit)).fetchall()
        return {"total": total, "jobs": [self._public(row) for row in rows]}

    @staticmethod
    def _public(row) -> dict:
        """A job as the agent sees it: no download URL."""
        def stamp(seconds):
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))

        return {"id": job_id(row["seq"]), "title": row["title"], "artist": row["artist"], "status": row["status"],
                "message": row["message"], "link": row["source_page"], "requested_by": row["requested_by"],
                "installed_as": row["installed_as"], "created_at": stamp(row["created_at"]),
                "updated_at": stamp(row["updated_at"])}


# ---------------------------------------------------------------------------- the worker API


def make_server(store: Store, token: str, port: int, host: str = "0.0.0.0") -> ThreadingHTTPServer:
    if not token:
        raise ValueError("WORKER_TOKEN is empty")
    expected = f"Bearer {token}".encode()

    class Handler(BaseHTTPRequestHandler):
        timeout = 30  # a stalled client frees its thread

        def log_message(self, *args):
            pass

        def _reply(self, status: int, body: dict | None = None) -> None:
            data = b"" if body is None else json.dumps(body).encode()
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self, keep: bool) -> bytes:
            """The body, read in full even to discard it: closing on unread data can lose our reply."""
            length = self.headers.get("Content-Length") or "0"
            if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,12}", length):
                raise RequestError("send the body with a Content-Length", 411)
            if int(length) > MAX_BODY:
                raise RequestError(f"the body is larger than {MAX_BODY} bytes", 413)
            if keep:
                return self.rfile.read(int(length))
            left = int(length)
            while left > 0 and (chunk := self.rfile.read(min(left, 65536))):
                left -= len(chunk)
            return b""

        def _json(self, body: bytes) -> dict:
            try:
                data = json.loads(body)
            except (ValueError, RecursionError):
                raise RequestError("the body is not JSON") from None
            if not isinstance(data, dict):
                raise RequestError("the body must be a JSON object")
            return data

        def _route(self, body: bytes) -> tuple[int, dict | None]:
            call = f"{self.command} {self.path.partition('?')[0]}"
            if call == "GET /worker/health":
                return 200, {"status": "ok"}
            if call == "POST /worker/jobs/claim":
                job = store.claim()
                return (200, job) if job else (204, None)
            if call == "PUT /worker/library":
                return 200, {"songs": store.replace_library(self._json(body).get("songs"))}
            match = re.fullmatch(r"POST /worker/jobs/([^/]+)/status", call)
            if match:
                data = self._json(body)
                job = store.report(match[1], data.get("status"), data.get("message"), data.get("installed_as"))
                return 200, {"id": job["id"], "status": job["status"]}
            raise RequestError("not found", 404)

        def _serve(self) -> None:
            try:
                given = (self.headers.get("Authorization") or "").encode("utf-8", "replace")
                allowed = hmac.compare_digest(given, expected)
                body = self._body(keep=allowed)
                if not allowed:
                    raise RequestError("missing or wrong token", 401)
                status, reply = self._route(body)
            except RequestError as err:
                status, reply = err.status, {"error": str(err)}
            except OSError:
                raise  # the client went away
            except Exception as err:
                log("error", path=self.path, error=repr(err))
                status, reply = 500, {"error": "internal error"}
            self._reply(status, reply)

        do_GET = do_POST = do_PUT = _serve

    class Server(ThreadingHTTPServer):
        request_queue_size = 64  # the default of 5 resets connections in a burst

    return Server((host, port), Handler)


def main(argv: list[str]) -> int:
    store = Store(os.environ.get("DB_PATH", "/data/rb3-songs.db"))
    if argv == ["worker"]:
        server = make_server(store, os.environ.get("WORKER_TOKEN", ""), int(os.environ.get("PORT", "8080")))
        log("listening", port=server.server_port)
        server.serve_forever()
        return 0
    print("usage: rb3_songs.py worker", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
