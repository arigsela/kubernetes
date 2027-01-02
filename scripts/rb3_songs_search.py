"""Search RhythmVerse for Rock Band 3 charts. Standard library only.

`search_rhythmverse(query)` returns a list of candidates. The query must be a song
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
  ps3_pkg         True for a PS3 file named *.pkg, None for a PS3 file named otherwise.
  download_url    absolute and percent-encoded; may point at another host. This module
                  never opens it.

Limits, enforced here: one request at a time, five seconds from the end of one request
to the start of the next, answers cached for a day, an honest User-Agent, no login. A
block, CAPTCHA or sign-in raises RhythmVerseBlocked, and the client then sends nothing
more until the process restarts, so a person can look first. The limits hold within one
process: run one.
"""
from __future__ import annotations

import copy
import datetime as _dt
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict

BASE = "https://rhythmverse.co"
USER_AGENT = "rb3-songs-search/0.1 (automated client)"
MIN_INTERVAL_SECONDS = 5.0
CACHE_SECONDS = 24 * 3600
CACHE_ENTRIES = 500
TIMEOUT_SECONDS = 30
MAX_BYTES = 5_000_000
MAX_QUERY = 200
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
    r"|\b(?:401|403|429)\b", re.I)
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
            data = response.read(MAX_BYTES + 1)
        except (OSError, http.client.HTTPException):
            # A refusal must not pass for a network fault.
            if response.status == 200:
                raise
            data = b""
        if response.status == 200 and len(data) > MAX_BYTES:
            raise OSError(f"answer is over {MAX_BYTES} bytes")
        return response.status, kind, data


class RhythmVerse:
    """One paced, caching client. Share a single instance per process."""

    def __init__(self, transport=http_post, clock=time.monotonic, sleep=time.sleep):
        self._transport, self._clock, self._sleep = transport, clock, sleep
        self._lock = threading.Lock()
        # Counting from start-up keeps a restart from breaking the interval.
        self._last_end = clock()
        self._cache = OrderedDict()
        self._blocked = None

    def search(self, query):
        text = _clean_query(query)
        with self._lock:
            return self._find("rb3ps3", text) or self._find("rb3", text)

    def _find(self, fmt, text):
        key = (fmt, text.casefold())
        hit = self._cache.get(key)
        if hit and self._clock() - hit[0] < CACHE_SECONDS:
            return copy.deepcopy(hit[1])
        if self._blocked:
            raise RhythmVerseBlocked(self._blocked)
        try:
            found = _parse(*self._post(fmt, text))
        except RhythmVerseBlocked as error:
            self._blocked = str(error)
            raise
        self._cache.pop(key, None)
        self._cache[key] = (self._clock(), found)
        while len(self._cache) > CACHE_ENTRIES:
            self._cache.popitem(last=False)
        return copy.deepcopy(found)

    def _post(self, fmt, text):
        body = urllib.parse.urlencode({
            "sort[0][sort_by]": "update_date", "sort[0][sort_order]": "DESC",
            "data_type": "full", "text": text, "page": 1, "records": RESULTS}).encode()
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json",
                   "Content-Type": "application/x-www-form-urlencoded"}
        wait = self._last_end + MIN_INTERVAL_SECONDS - self._clock()
        if wait > 0:
            self._sleep(wait)
        try:
            return self._transport(f"{BASE}/api/{fmt}/songfiles/search/live", body, headers)
        except Exception as error:
            raise RhythmVerseError(f"RhythmVerse could not be reached: {error}") from error
        finally:
            self._last_end = self._clock()


def _clean_query(query):
    if not isinstance(query, str):
        raise ValueError("query must be text")
    # Phones type curly apostrophes; the site's titles use straight ones.
    text = " ".join(query.replace("\u2019", "'").replace("\u2018", "'").split())
    if not text or len(text) > MAX_QUERY:
        raise ValueError(f"query must be 1 to {MAX_QUERY} characters")
    return text


def _parse(status, content_type, body):
    text = body.decode("utf-8", "replace")
    refused = 400 <= status < 500 and status not in ORDINARY_4XX
    if refused or 300 <= status < 400:
        raise RhythmVerseBlocked(f"RhythmVerse refused the request (HTTP {status})")
    if status >= 400:
        kind = RhythmVerseBlocked if CHALLENGE.search(text) else RhythmVerseError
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
        reason = json.dumps(answer)
        refused = REFUSAL.search(reason) and not DATABASE_ERROR.search(reason)
        kind = RhythmVerseBlocked if refused else RhythmVerseError
        raise kind(f"RhythmVerse reported an error: {reason[:200]}")
    data = answer.get("data")
    songs = data.get("songs") if isinstance(data, dict) else None
    if songs is False or songs == []:
        return []
    if not isinstance(songs, list) or not all(
            isinstance(s, dict) and isinstance(s.get("file"), dict) for s in songs):
        raise RhythmVerseError("RhythmVerse sent songs in an unexpected shape")
    found = [_candidate(s) for s in songs if FILE_ID.fullmatch(_text(s["file"].get("file_id")) or "")]
    if not found:
        raise RhythmVerseError("RhythmVerse sent songs without a usable file_id")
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
        "ps3_pkg": _ps3_pkg(record),
        "file_name": _text(record.get("file_name")),
        "source_page": f"{BASE}/songfile/{file_id}",
        "download_url": _download_url(record.get("download_url")),
        "updated": _date(record.get("update_date")),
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
    return True if (_text(record.get("file_name")) or "").lower().endswith(".pkg") else None


def _download_url(raw):
    if not isinstance(raw, str):
        return None
    try:
        if raw.startswith("/") and not raw.startswith("//"):
            return BASE + urllib.parse.quote(raw, safe="/")
        if re.match(r"https?://[^/\s]", raw, re.I):
            return urllib.parse.quote(raw, safe="%/:?#[]@!$&'()*+,;=~")
    except UnicodeEncodeError:
        pass
    return None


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
    return value if isinstance(value, str) and value else None


_client = None
_client_lock = threading.Lock()


def search_rhythmverse(query):
    """Search by title or by artist, through the one client this process shares."""
    global _client
    with _client_lock:
        if _client is None:
            _client = RhythmVerse()
    return _client.search(query)
