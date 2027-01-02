#!/usr/bin/env python3
"""The family's song request page: one form, one answer, and the list of recent jobs (§T.156, §V.116).

    GET  /                       the page (also /page.js, /page.css)
    POST /api/requests           {text, key, name?, conversation?} -> 202 {id}
    GET  /api/requests/{id}      {state: working | answered | problem, text, conversation}
    GET  /api/jobs               {jobs: [...]}, read from the rb3-songs service

The page has no login: only the home network reaches it. So it can do little. It sends text to one agent,
as its own service account, within the limits below, and it holds no secret, no database and no approval.
Every device at home arrives from one address, so the limits are for the whole house.

A turn can take minutes, because searches queue. A POST therefore returns at once, a thread calls the
agent, and the browser polls. `key` is made by the browser for each submit: a repeated key gets the first
request's id back, so a retry never asks twice. Everything here is in memory and a restart forgets it; the
jobs are in the service.

Environment: KAGENT_A2A_BASE, KAGENT_TOKEN_FILE, JOBS_URL, PUBLIC_ORIGIN, PAGE_ASSETS, PORT (8080).
Standard library only, on a plain python image from a ConfigMap (scripts/gen-rb3-songs-configmap.py).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sys
import threading
import time
import unicodedata
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kagent_a2a as a2a  # noqa: E402

AGENT = "kagent/rb3-song-request"
MAX_BODY = 4096
MAX_TEXT, MAX_NAME, MAX_ANSWER = 300, 40, 600
RATE_LIMIT, RATE_WINDOW = 10, 600.0  # requests, seconds
MAX_RUNNING = 2
MAX_TURNS = 10      # each turn sends the whole conversation to the model again
TURN_TIMEOUT = 600.0
KEEP = 3600.0       # seconds an answer or an idle conversation is kept
JOBS_FRESH = 5.0
JOB_FIELDS = ("id", "title", "artist", "status", "message", "created_at", "updated_at")
LINK = re.compile(r":/?[/\\]|%2f|www\.|[/\\].*\.pkg|[a-z0-9-]\.[a-z]{2,}(/|:\d|\?\S)", re.I)


def hide_links(value: str) -> str:
    """The text with each URL replaced: a worker's message can quote the download link."""
    def word(match):
        if not LINK.search(match[0]):
            return match[0]
        page = re.fullmatch(r"https://rhythmverse\.co(/[^\\]*)?", match[0], re.I) and ".pkg" not in match[0].lower()
        return "RhythmVerse" if page else "(link)"

    return re.sub(r"\S+", word, value)


SPENT = "That's all the songs I can look up today. Please ask again tomorrow."
BROKEN = "Sorry, something went wrong. Try again in a few minutes, or ask an adult for help."
SLOW = "This is taking too long. Check the song list below in a few minutes before you ask again."

HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "base-uri 'none'; form-action 'none'; frame-ancestors 'none'; "
                               "require-trusted-types-for 'script'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store",
}


class Refused(Exception):
    """A request we do not pass on; the text is for the person at the page."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def log(event: str, **fields) -> None:
    """One JSON line on stderr. Never what someone wrote, a name, or an error's text."""
    print(json.dumps({"event": event, **fields}), file=sys.stderr, flush=True)


def clean(value, limit: int, what: str) -> str:
    """One line of printable text, so a name cannot add lines of its own to the message."""
    if not isinstance(value, str):
        raise Refused(400, f"Please write {what}.")
    value = "".join(c if c.isspace() or unicodedata.category(c)[0] != "C" else "" for c in value)
    value = " ".join(value.split())
    if len(value) > limit:
        raise Refused(400, f"That is too long. Please keep {what} under {limit} letters.")
    return value


def agent_caller(base: str, token_file: str, clock=time.monotonic):
    """call(text, context_id) -> Reply: one turn with the one agent this page may use."""
    endpoint = a2a.resolve_endpoint(base, AGENT)

    def call(text: str, context_id: str | None) -> a2a.Reply:
        auth = {"user": None, "token_file": token_file}  # the kubelet rotates it: read on every call
        end = clock() + TURN_TIMEOUT
        reply = a2a.parse_result(a2a.send_message(endpoint, text, context_id=context_id, timeout=TURN_TIMEOUT, **auth))
        if not reply.settled and reply.task_id:
            reply = a2a.parse_result(a2a.wait_for_task(endpoint, reply.task_id, timeout=max(end - clock(), 1.0), **auth))
        return reply

    return call


class Desk:
    """The requests in progress, their answers and the conversations, all in memory."""

    def __init__(self, call, clock=time.monotonic):
        self.call, self.clock = call, clock
        self.lock = threading.Lock()
        self.requests: dict[str, dict] = {}       # id -> state, text, conversation, at
        self.keys: dict[str, str] = {}            # a submit's key -> request id
        self.conversations: dict[str, dict] = {}  # id -> context_id, turns, busy, at
        self.recent: deque[float] = deque()
        self.running = 0

    def _forget(self, now: float) -> None:
        self.requests = {k: r for k, r in self.requests.items() if r["state"] == "working" or now - r["at"] <= KEEP}
        self.keys = {k: r for k, r in self.keys.items() if r in self.requests}
        self.conversations = {k: c for k, c in self.conversations.items() if c["busy"] or now - c["at"] <= KEEP}
        while self.recent and now - self.recent[0] >= RATE_WINDOW:
            self.recent.popleft()

    def submit(self, body: dict) -> str:
        """Start a turn and return the request's id; the same key returns the same id."""
        text = clean(body.get("text"), MAX_TEXT, "the name of a song")
        name = clean(body.get("name") or "", MAX_NAME, "your name")
        key, talk = body.get("key"), body.get("conversation")
        if not text:
            raise Refused(400, "Please write the name of a song.")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9-]{16,64}", key) or not isinstance(talk, str | None):
            raise Refused(400, "Please load this page again and try once more.")
        with self.lock:
            now = self.clock()
            self._forget(now)
            if key in self.keys:
                return self.keys[key]
            if talk is not None and talk not in self.conversations:
                raise Refused(404, "I forgot what we were talking about. Please ask for the song again.")
            if talk is not None and self.conversations[talk]["busy"]:
                raise Refused(409, "I'm still working on your last message. Please wait for the answer.")
            if self.running >= MAX_RUNNING:
                raise Refused(429, "I'm busy with other songs. Please try again in a minute.")
            if len(self.recent) >= RATE_LIMIT:
                raise Refused(429, "That's a lot of songs! Please wait ten minutes, then ask again.")
            self.recent.append(now)
            self.running += 1
            talk = talk or secrets.token_urlsafe(16)
            conversation = self.conversations.setdefault(talk, {"context_id": None, "turns": 0})
            conversation.update(busy=True, at=now)
            request_id = secrets.token_urlsafe(16)
            self.requests[request_id] = {"state": "working", "text": "", "conversation": None, "at": now}
            self.keys[key] = request_id
        message = f"{text}\nAsked by: {name}" if name else text
        threading.Thread(target=self._turn, args=(request_id, talk, message), daemon=True).start()
        return request_id

    def _turn(self, request_id: str, talk: str, message: str) -> None:
        began, reply, outcome, text = time.monotonic(), None, "broken", BROKEN
        try:
            reply = self.call(message, self.conversations[talk]["context_id"])
            if reply.completed and reply.answer and reply.answer.strip():
                outcome, text = "answered", hide_links(" ".join(reply.answer.split()))[:MAX_ANSWER]
            elif reply.failed and "budget_exceeded" in f"{reply.status_text} {reply.text}":
                outcome, text = "spent", SPENT
            elif not reply.settled:
                outcome, text = "slow", SLOW
            log(outcome, state=reply.state, seconds=round(time.monotonic() - began))
        except Exception as err:  # the browser must always get an end, whatever broke
            if isinstance(err, TimeoutError) or isinstance(getattr(err, "reason", None), TimeoutError):
                outcome, text = "slow", SLOW
            elif isinstance(err, a2a.A2AError) and "budget_exceeded" in str(err):
                outcome, text = "spent", SPENT
            http = re.match(r"HTTP \d{3}", str(err))
            log(outcome, error=type(err).__name__, http=http[0] if http else None, code=getattr(err, "code", None))
        with self.lock:
            now, conversation = self.clock(), self.conversations[talk]
            conversation.update(busy=False, at=now, turns=conversation["turns"] + 1)
            conversation["context_id"] = reply.context_id if reply else None
            goes_on = outcome == "answered" and conversation["context_id"] and conversation["turns"] < MAX_TURNS
            if not goes_on:
                del self.conversations[talk]
            self.requests[request_id] = {"state": "answered" if outcome == "answered" else "problem", "text": text,
                                         "conversation": talk if goes_on else None, "at": now}
            self.running -= 1

    def look(self, request_id: str) -> dict:
        with self.lock:
            request = self.requests.get(request_id)
        if request is None:
            raise Refused(404, "I lost track of that one. Check the song list below, then ask again if it isn't there.")
        return {k: request[k] for k in ("state", "text", "conversation")}


class JobList:
    """The service's job list, read at most once every JOBS_FRESH seconds however many pages are open."""

    def __init__(self, url: str, clock=time.monotonic):
        self.url, self.clock, self.lock = url, clock, threading.Lock()
        self.at, self.jobs = None, None

    def read(self) -> list[dict]:
        with self.lock:
            if self.at is None or self.clock() - self.at > JOBS_FRESH:
                self.jobs = None
                try:
                    with urllib.request.urlopen(self.url, timeout=5) as resp:
                        jobs = json.loads(resp.read(1024 * 1024))["jobs"]
                    self.jobs = [{field: hide_links(job[field]) for field in JOB_FIELDS} for job in jobs]
                except Exception as err:  # the service restarting, or an answer we cannot read
                    log("jobs_failed", error=type(err).__name__)
                self.at = self.clock()
            if self.jobs is None:
                raise Refused(503, "I can't see the song list right now.")
            return self.jobs


def make_server(desk: Desk, jobs: JobList, origin: str, port: int, host: str = "0.0.0.0",
                assets: Path | None = None) -> ThreadingHTTPServer:
    assets = assets or Path(os.environ.get("PAGE_ASSETS") or Path(__file__).with_name("rb3-songs-page"))
    files = {path: ((assets / name).read_bytes(), kind) for path, name, kind in (
        ("/", "index.html", "text/html"), ("/page.js", "page.js", "text/javascript"),
        ("/page.css", "page.css", "text/css"))}

    class Handler(BaseHTTPRequestHandler):
        timeout = 30  # a stalled client frees its thread

        def log_message(self, *args):
            pass

        def _reply(self, status: int, body: bytes | dict, kind: str = "application/json") -> None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            for name, value in HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def _answer(self, work) -> None:
            try:
                self._reply(*work())
            except Refused as err:
                self._reply(err.status, {"error": str(err)})
            except OSError:
                raise  # the client went away
            except Exception as err:
                log("error", error=type(err).__name__)
                self._reply(500, {"error": BROKEN})

        def do_GET(self) -> None:
            self._answer(self._get)

        def _get(self) -> tuple:
            path = self.path.partition("?")[0]
            if path in files:
                return 200, *files[path]
            if path == "/healthz":
                return 200, {"status": "ok"}
            if path == "/api/jobs":
                return 200, {"jobs": jobs.read()}
            if path.startswith("/api/requests/"):
                return 200, desk.look(path.removeprefix("/api/requests/"))
            raise Refused(404, "There is nothing here.")

        def do_POST(self) -> None:
            self._answer(self._post)

        def _post(self) -> tuple:
            length = self.headers.get("Content-Length") or ""
            if not re.fullmatch(r"[0-9]{1,9}", length) or self.headers.get("Transfer-Encoding"):
                raise Refused(411, BROKEN)
            if int(length) > MAX_BODY:
                raise Refused(413, "That is too long.")
            body = self.rfile.read(int(length))
            if self.path != "/api/requests":
                raise Refused(404, "There is nothing here.")
            # Another site can make a browser here send a form, but not with our Origin and a JSON type.
            if (self.headers.get("Origin") != origin or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
                    or self.headers.get_content_type() != "application/json"):
                raise Refused(403, "Please use the song page to ask.")
            try:
                data = json.loads(body)
            except (ValueError, RecursionError):
                data = None
            if not isinstance(data, dict):
                raise Refused(400, "Please load this page again and try once more.")
            return 202, {"id": desk.submit(data)}

    class Server(ThreadingHTTPServer):
        request_queue_size = 64
        daemon_threads = True

    return Server((host, port), Handler)


def main() -> int:
    call = agent_caller(os.environ.get("KAGENT_A2A_BASE", a2a.IN_CLUSTER_BASE),
                        os.environ.get("KAGENT_TOKEN_FILE", "/var/run/kagent/token"))
    jobs = JobList(os.environ.get("JOBS_URL", "http://rb3-songs-jobs.rb3-songs.svc.cluster.local:8081/jobs"))
    server = make_server(Desk(call), jobs, os.environ.get("PUBLIC_ORIGIN", "https://rb3-songs.arigsela.com"),
                         int(os.environ.get("PORT", "8080")))
    log("listening", port=server.server_port)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
