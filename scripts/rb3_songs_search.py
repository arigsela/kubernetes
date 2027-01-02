"""Search RhythmVerse for Rock Band 3 charts. Standard library only.

`RhythmVerse(FileState(db_path)).search(query)` returns a list of candidates. The query must be a song
title OR an artist, spelled and punctuated as on the site. The site matches the text
literally against one field at a time: "Don't Stop Dancing" finds the song, but
"Don't Stop Dancing Creed" and "dont stop dancing" find nothing. Only the 25 most
recently updated matches come back.

The site's JSON calls, as its own pages make them (seen 2027-01-02):

  POST https://rhythmverse.co/api/<format>/songfiles/search/live
       sort[0][sort_by]=update_date  sort[0][sort_order]=DESC  data_type=full
       text=<query>  page=1  records=25        (form-encoded; no cookie or token)
  POST https://rhythmverse.co/api/<format>/songfiles/list
       the same fields without text; not used here

  <format> is rb3 (every Rock Band 3 file), or rb3xbox, rb3wii or rb3ps3.
  No JSON call for one file was seen. A search result already holds the full file
  record, and /songfile/<file_id> is its page for people.

  Each file is its own record, so a song with EU and US .pkg files gives two
  candidates; `file_name` is the only place the region shows. PS3 files are few
  (1,374 of 56,778), so PS3 is searched first and every format only if that is empty.

What the fields mean (None always means unknown):

  candidate_id    the site's file_id, used in its page and download addresses. Usually
                  32 hex digits; older files have ids like 59297999406f17.68910854.
  charter         the record's charter, else author.name, else the user slug.
  instruments     {name: {tier, difficulties}}; tier is 1 (easiest) to 7. None when the
                  site has no chart data for the file.
  pitched_vocals  False when vocals are unpitched or not charted.
  pro_drums       True or None, never False: the flag was 0 on every record sampled.
  has_ps3_pkg     True for a PS3 file named *.pkg, None for a PS3 file named otherwise.
  updated_at      the date of the last update, YYYY-MM-DD.
  download_url    absolute and percent-encoded; may point at another host. This module
                  never opens it.

Limits, enforced here: one request at a time, five seconds from the end of one request
to the start of the next, answers cached for a day, an honest User-Agent, no login. A
block, CAPTCHA or sign-in raises RhythmVerseBlocked, and nothing more is sent until a
person has looked at the site and run `rb3_songs.py clear-block`.

agentgateway starts one process per MCP session, so FileState shares all of that between
processes: the pace, the cache and the block are in the service's SQLite file, and a lock
file beside it (<db>.search-lock) is held for the length of a request. The system drops
that lock when a process dies, and the next request then also waits out the longest time the
dead one could still be running. No database transaction is open during a request, so the
worker API never waits for the site. MemoryState keeps the same things for one process.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import fcntl
import http.client
import json
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://rhythmverse.co"
USER_AGENT = "rb3-songs-search/0.1 (automated client)"
MIN_INTERVAL_SECONDS = 5.0
CACHE_SECONDS = 24 * 3600
CACHE_ENTRIES = 500
TIMEOUT_SECONDS = 30  # for each network step, and for reading the whole answer
QUEUE_SECONDS = 60
MAX_BYTES = 5_000_000
MAX_QUERY = 200
MAX_TEXT = 200
MAX_URL = 2000
BLOCK_SAVE_TRIES = 3
RESULTS = 25

DIFFICULTIES = (("e", "easy"), ("m", "medium"), ("h", "hard"), ("x", "expert"))
INSTRUMENTS = ("drums", "guitar", "bass", "vocals", "keys", "prokeys", "proguitar", "probass")
AUDIO_TYPES = {"full": "multitrack", "partial": "partial_multitrack",
               "single": "single", "karaoke": "karaoke"}

# Any other 4xx counts as a refusal.
ORDINARY_4XX = {400, 404, 408, 410, 413, 422}
CHALLENGE = re.compile(
    r"captcha|just a moment|cf[-_]chl|challenge-platform|checking your browser|access denied"
    r"|verify you are|please (?:log|sign)[ -]?in|(?:log|sign)[ -]?in to ", re.I)
REFUSAL = re.compile(
    r"captcha|\b(?:log(?:ged)?|sign(?:ed)?)[ -]?in\b|unauthori[sz]ed|not authori[sz]ed|forbidden"
    r"|access denied|\bhuman\b|\bbanned\b|\bblocked\b|too many requests|rate.?limit"
    r'|(?:http|errors?|status|code|message)[" :_\[]*(?:401|403|429)\b', re.I)
REASON_KEYS = ("status", "error", "errors", "message", "msg", "reason", "detail", "code",
               "error_message", "error_code", "status_code")
DATABASE_ERROR = re.compile(r"sqlstate|mysql|mariadb", re.I)
FILE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{7,63}")


class RhythmVerseError(Exception):
    """The search failed; trying again later is fine."""


class RhythmVerseBlocked(RhythmVerseError):
    """The site refused us or asked for a person. Stop; do not retry."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def http_post(url, body, headers):
    """POST once and return (status, content type, body). Redirects are not followed."""
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        response = _opener.open(request, timeout=TIMEOUT_SECONDS)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        kind = response.headers.get("Content-Type") or ""
        try:
            data, deadline = b"", time.monotonic() + TIMEOUT_SECONDS
            while len(data) <= MAX_BYTES and (chunk := response.read1(65536)):
                data += chunk
                if time.monotonic() > deadline:
                    raise TimeoutError("the answer took too long")
        except (OSError, http.client.HTTPException):
            # A refusal must not pass for a network fault.
            if response.status == 200:
                raise
            data = b""
        if response.status == 200 and len(data) > MAX_BYTES:
            raise OSError(f"answer is over {MAX_BYTES} bytes")
        return response.status, kind, data


class MemoryState:
    """The pace, the cache and the block for one process. The service uses FileState."""

    def __init__(self):
        self._lock = threading.Lock()
        self._last = self._started = self._blocked = None
        self._cache = {}

    @contextlib.contextmanager
    def hold(self, seconds):
        if not self._lock.acquire(timeout=seconds):
            raise RhythmVerseError("the search is busy with earlier requests")
        try:
            yield
        finally:
            self._lock.release()

    def last(self):
        return self._last

    def started(self):
        return self._started

    def start(self, now):
        self._started = now

    def mark(self, now):
        self._last, self._started = now, None

    def blocked(self):
        return self._blocked

    def block(self, reason, now):
        self._blocked = reason

    def clear_block(self):
        reason, self._blocked = self._blocked, None
        return reason

    def get(self, key, now):
        stored_at, data = self._cache.get(key, (0, None))
        return json.loads(data) if data and 0 <= now - stored_at < CACHE_SECONDS else None

    def put(self, key, found, now):
        self._cache.pop(key, None)
        self._cache[key] = (now, json.dumps(found))
        while len(self._cache) > CACHE_ENTRIES:
            del self._cache[next(iter(self._cache))]


class FileState:
    """The same, shared by every process that uses one SQLite file."""

    def __init__(self, path):
        self.path = str(path)
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS search_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS search_cache"
                       " (key TEXT PRIMARY KEY, data TEXT NOT NULL, stored_at REAL NOT NULL)")

    @contextlib.contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        finally:
            db.close()  # without a COMMIT this rolls back

    @contextlib.contextmanager
    def hold(self, seconds):
        deadline = time.monotonic() + seconds
        with open(self.path + ".search-lock", "a") as handle:
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RhythmVerseError("the search is busy with earlier requests") from None
                    time.sleep(0.05)
            yield

    def _value(self, key):
        with self._db() as db:
            row = db.execute("SELECT value FROM search_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def last(self):
        """When the last finished request ended."""
        value = self._value("last_request_at")
        return float(value) if value else None

    def started(self):
        """When a request began that nobody recorded the end of, or None."""
        value = self._value("request_started_at")
        return float(value) if value else None

    def start(self, now):
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO search_state VALUES ('request_started_at', ?)", (repr(now),))

    def mark(self, now):
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO search_state VALUES ('last_request_at', ?)", (repr(now),))
            db.execute("DELETE FROM search_state WHERE key = 'request_started_at'")

    def blocked(self):
        return self._value("blocked")

    def block(self, reason, now):
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now))
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO search_state VALUES ('blocked', ?)", (f"{reason}, {when}",))

    def clear_block(self):
        """Forget a recorded block and return its reason, or None when there was none."""
        with self._db() as db:
            row = db.execute("SELECT value FROM search_state WHERE key = 'blocked'").fetchone()
            db.execute("DELETE FROM search_state WHERE key = 'blocked'")
        return row[0] if row else None

    def get(self, key, now):
        with self._db() as db:
            row = db.execute("SELECT data FROM search_cache WHERE key = ? AND stored_at > ? AND stored_at <= ?",
                             (key, now - CACHE_SECONDS, now)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, key, found, now):
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO search_cache VALUES (?, ?, ?)", (key, json.dumps(found), now))
            db.execute("DELETE FROM search_cache WHERE stored_at <= ? OR key NOT IN"
                       " (SELECT key FROM search_cache ORDER BY stored_at DESC, rowid DESC LIMIT ?)",
                       (now - CACHE_SECONDS, CACHE_ENTRIES))


class RhythmVerse:
    """A paced, caching client. Every client of one state shares its limits."""

    def __init__(self, state, transport=http_post, clock=time.time, sleep=time.sleep):
        self._state, self._transport, self._clock, self._sleep = state, transport, clock, sleep
        self._born = clock()
        self._unsaved_block = None

    def search(self, query):
        text = _clean_query(query)
        try:
            found = self._cached(text)
            if found is None:
                with self._state.hold(QUEUE_SECONDS):
                    found = self._cached(text)
                    if found is None:
                        found = self._find("rb3ps3", text) or self._find("rb3", text)
            return found
        except (sqlite3.Error, OSError) as error:
            raise RhythmVerseError("the search could not use its database") from error

    def _cached(self, text):
        """The stored answer, or None when a request is needed."""
        found = self._state.get(_key("rb3ps3", text), self._clock())
        return found or (None if found is None else self._state.get(_key("rb3", text), self._clock()))

    def _find(self, fmt, text):
        """One format's answer, from the cache or the site. Call it only while holding the lock."""
        found = self._state.get(_key(fmt, text), self._clock())
        if found is not None:
            return found
        unsaved = self._unsaved_block
        if unsaved:
            self._save_block(unsaved)
        blocked = unsaved or self._state.blocked()
        if blocked:
            raise RhythmVerseBlocked(blocked)
        try:
            found = _parse(*self._post(fmt, text))
        except RhythmVerseBlocked as error:
            self._save_block(str(error))
            raise
        if found is None:
            return []
        with contextlib.suppress(sqlite3.Error):
            self._state.put(_key(fmt, text), found, self._clock())
        return found

    def _save_block(self, reason):
        """Record a block for every process; until that works, this client keeps it and tries again."""
        self._unsaved_block = reason
        for attempt in range(BLOCK_SAVE_TRIES):
            if attempt:
                self._sleep(1)
            with contextlib.suppress(sqlite3.Error):
                self._state.block(reason, self._clock())
                self._unsaved_block = None
                return

    def _wait(self):
        now, started, last = self._clock(), self._state.started(), self._state.last()
        if started is not None:
            # Its process died or could not save the end, and the site may still be working on it.
            longest = TIMEOUT_SECONDS + MIN_INTERVAL_SECONDS
            wait = max(MIN_INTERVAL_SECONDS, min(started + longest - now, longest))
        else:
            last = self._born if last is None else last
            wait = min(last + MIN_INTERVAL_SECONDS - now, MIN_INTERVAL_SECONDS)
        if wait > 0:
            self._sleep(wait)

    def _post(self, fmt, text):
        body = urllib.parse.urlencode({
            "sort[0][sort_by]": "update_date", "sort[0][sort_order]": "DESC",
            "data_type": "full", "text": text, "page": 1, "records": RESULTS}).encode()
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json",
                   "Content-Type": "application/x-www-form-urlencoded"}
        self._wait()
        self._state.start(self._clock())
        try:
            return self._transport(f"{BASE}/api/{fmt}/songfiles/search/live", body, headers)
        except Exception as error:
            raise RhythmVerseError("RhythmVerse could not be reached") from error
        finally:
            # If this fails, the start stays recorded and the next request waits longer.
            with contextlib.suppress(sqlite3.Error):
                self._state.mark(self._clock())


def _key(fmt, text):
    return f"{fmt} {text.casefold()}"


def _clean_query(query):
    if not isinstance(query, str):
        raise ValueError("query must be text")
    # Phones type curly apostrophes; the site's titles use straight ones.
    text = " ".join(query.replace("\u2019", "'").replace("\u2018", "'").split())
    if not text or len(text) > MAX_QUERY:
        raise ValueError(f"query must be 1 to {MAX_QUERY} characters")
    return text


def _parse(status, content_type, body):
    """The candidates, or None when no song has file data: odd enough not to remember."""
    text = body.decode("utf-8", "replace")
    refused = 400 <= status < 500 and status not in ORDINARY_4XX
    if refused or 300 <= status < 400:
        raise RhythmVerseBlocked(f"RhythmVerse refused the request (HTTP {status})")
    if status >= 400:
        challenged = CHALLENGE.search(text) and not DATABASE_ERROR.search(text)
        kind = RhythmVerseBlocked if challenged else RhythmVerseError
        raise kind(f"RhythmVerse answered HTTP {status}")
    try:
        answer = json.loads(text)
    except (ValueError, RecursionError) as error:
        if text.strip() and _is_html(content_type, text):
            raise RhythmVerseBlocked("RhythmVerse sent a web page instead of data") from error
        raise RhythmVerseError("RhythmVerse sent an answer that is not JSON") from error
    if status != 200 or not isinstance(answer, dict):
        raise RhythmVerseError(f"RhythmVerse sent an unexpected answer (HTTP {status})")
    if answer.get("status") != "success":
        reason = json.dumps({key: answer[key] for key in REASON_KEYS if key in answer})
        refused = REFUSAL.search(reason) and not DATABASE_ERROR.search(reason)
        kind = RhythmVerseBlocked if refused else RhythmVerseError
        raise kind(f"RhythmVerse reported an error: {reason[:200]}")
    data = answer.get("data")
    songs = data.get("songs") if isinstance(data, dict) else None
    if songs is False or songs == []:
        return []
    if not isinstance(songs, list):
        raise RhythmVerseError("RhythmVerse sent songs in an unexpected shape")
    records = [s for s in songs if isinstance(s, dict) and isinstance(s.get("file"), dict)]
    if not records and all(isinstance(s, dict) for s in songs):
        return None
    found = [_candidate(s) for s in records if FILE_ID.fullmatch(_text(s["file"].get("file_id")) or "")]
    if not found:
        raise RhythmVerseError("RhythmVerse sent no usable song record")
    return found


def _is_html(content_type, text):
    return "html" in content_type.lower() or text.lstrip()[:1] == "<"


def _candidate(song):
    record = song["file"]
    entry = song.get("data") if isinstance(song.get("data"), dict) else {}
    author = record.get("author") if isinstance(record.get("author"), dict) else {}
    instruments = _instruments(record)
    parts = _int(record.get("vocal_parts_authored"))
    audio = AUDIO_TYPES.get(_text(record.get("audio_type")))
    file_id = _text(record["file_id"])
    return {
        "candidate_id": file_id,
        "title": _text(record.get("file_title")) or _text(entry.get("title")),
        "artist": _text(record.get("file_artist")) or _text(entry.get("artist")),
        "charter": (_text(record.get("charter")) or _text(author.get("name"))
                    or _text(record.get("user"))),
        "instruments": instruments,
        "pitched_vocals": _pitched(record, instruments, parts),
        "vocal_parts": parts if parts and parts > 0 else None,
        "pro_drums": True if _int(record.get("pro_drums")) == 1 else None,
        "audio_type": audio,
        "multitrack": None if audio is None else audio == "multitrack",
        "downloads": _int(record.get("downloads")),
        "format": _text(record.get("gameformat")),
        "has_ps3_pkg": _ps3_pkg(record),
        "file_name": _text(record.get("file_name")),
        "source_page": f"{BASE}/songfile/{file_id}",
        "download_url": _download_url(record.get("download_url")),
        "updated_at": _date(record.get("update_date")),
    }


def _instruments(record):
    charted = record.get("difficulties")
    charted = charted if isinstance(charted, dict) else {}
    found = {}
    for name in INSTRUMENTS:
        tier = _int(record.get(f"diff_{name}"))
        tier = tier if tier and tier > 0 else None
        if name not in charted and tier is None:
            continue
        levels = charted.get(name)
        levels = levels if isinstance(levels, dict) else {}
        found[name] = {"tier": tier,
                       "difficulties": [label for key, label in DIFFICULTIES
                                        if _int(levels.get(key)) == 1] or None}
    return found or None


def _pitched(record, instruments, parts):
    flag = _int(record.get("unpitched"))
    if flag == 1:
        return False
    if instruments is not None and "vocals" not in instruments and not parts:
        return False
    if flag == 0 and (instruments is not None or parts):
        return True
    return None


def _ps3_pkg(record):
    fmt = _text(record.get("gameformat"))
    if fmt != "rb3ps3":
        return False if fmt else None
    return True if str(record.get("file_name")).lower().endswith(".pkg") else None


def _download_url(raw):
    if not isinstance(raw, str):
        return None
    url = ""
    with contextlib.suppress(UnicodeEncodeError):
        if raw.startswith("/") and not raw.startswith("//"):
            url = BASE + urllib.parse.quote(raw, safe="/")
        elif re.match(r"https?://[^/\s]", raw, re.I):
            url = urllib.parse.quote(raw, safe="%/:?#[]@!$&'()*+,;=~")
    return url if 0 < len(url) <= MAX_URL else None


def _date(raw):
    try:
        return _dt.datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").date().isoformat()
    except (TypeError, ValueError):
        return None


def _int(value):
    # The site sends false for a missing value, and numbers as either type.
    if value is False:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _text(value):
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not value:
        return None
    return value[:MAX_TEXT].encode("utf-8", "replace").decode()
