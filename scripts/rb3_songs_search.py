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
  charter         author.name, or the user slug when the record has no author.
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

BLOCK_STATUSES = {401, 403, 407, 429, 451}
CHALLENGE = re.compile(
    r"captcha|just a moment|cf[-_]chl|challenge-platform|checking your browser|access denied", re.I)
REFUSAL = re.compile(
    r"captcha|log.?in|sign.?in|unauthori[sz]ed|forbidden|denied|blocked|too many|rate limit", re.I)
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
        data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise OSError(f"answer is over {MAX_BYTES} bytes")
        return response.status, response.headers.get("Content-Type") or "", data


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
    if status in BLOCK_STATUSES or 300 <= status < 400 or CHALLENGE.search(text[:20000]) and (
            status != 200 or _is_html(content_type, text)):
        raise RhythmVerseBlocked(f"RhythmVerse refused the request (HTTP {status})")
    if status != 200:
        raise RhythmVerseError(f"RhythmVerse answered HTTP {status}")
    if _is_html(content_type, text):
        raise RhythmVerseBlocked("RhythmVerse sent a web page instead of data")
    try:
        answer = json.loads(text)
    except ValueError as error:
        raise RhythmVerseError("RhythmVerse sent an answer that is not JSON") from error
    if not isinstance(answer, dict):
        raise RhythmVerseError("RhythmVerse sent an unexpected answer")
    if answer.get("status") != "success":
        reason = json.dumps(answer.get("error"))[:200]
        kind = RhythmVerseBlocked if REFUSAL.search(reason) else RhythmVerseError
        raise kind(f"RhythmVerse reported an error: {reason}")
    data = answer.get("data")
    songs = data.get("songs") if isinstance(data, dict) else None
    if songs is False or songs == []:
        return []
    if not isinstance(songs, list) or not all(
            isinstance(s, dict) and isinstance(s.get("file"), dict) for s in songs):
        raise RhythmVerseError("RhythmVerse sent songs in an unexpected shape")
    return [_candidate(s) for s in songs if FILE_ID.fullmatch(str(s["file"].get("file_id")))]


def _is_html(content_type, text):
    return "html" in content_type.lower() or text.lstrip()[:1] == "<"


def _candidate(song):
    record = song["file"]
    entry = song.get("data") if isinstance(song.get("data"), dict) else {}
    author = record.get("author") if isinstance(record.get("author"), dict) else {}
    instruments = _instruments(record)
    parts = _int(record.get("vocal_parts_authored"))
    audio = AUDIO_TYPES.get(record.get("audio_type"))
    return {
        "candidate_id": record["file_id"],
        "title": record.get("file_title") or entry.get("title") or None,
        "artist": record.get("file_artist") or entry.get("artist") or None,
        "charter": record.get("charter") or author.get("name") or record.get("user") or None,
        "instruments": instruments,
        "pitched_vocals": _pitched(record, instruments, parts),
        "vocal_parts": parts if parts and parts > 0 else None,
        "pro_drums": True if _int(record.get("pro_drums")) == 1 else None,
        "audio_type": audio,
        "multitrack": None if audio is None else audio == "multitrack",
        "downloads": _int(record.get("downloads")),
        "format": record.get("gameformat") or None,
        "ps3_pkg": _ps3_pkg(record),
        "file_name": record.get("file_name") or None,
        "source_page": f"{BASE}/songfile/{record['file_id']}",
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
        if name not in charted and (charted or tier is None):
            continue
        levels = charted.get(name)
        levels = levels if isinstance(levels, dict) else {}
        found[name] = {"tier": tier,
                       "difficulties": [label for key, label in DIFFICULTIES
                                        if levels.get(key)] or None}
    return found or None


def _pitched(record, instruments, parts):
    flag = _int(record.get("unpitched"))
    if flag == 1:
        return False
    if instruments is not None and "vocals" not in instruments:
        return False
    if flag == 0 and (instruments is not None or parts):
        return True
    return None


def _ps3_pkg(record):
    fmt = record.get("gameformat")
    if fmt != "rb3ps3":
        return False if fmt else None
    return True if str(record.get("file_name")).lower().endswith(".pkg") else None


def _download_url(raw):
    if not isinstance(raw, str):
        return None
    if raw.startswith("/") and not raw.startswith("//"):
        return BASE + urllib.parse.quote(raw, safe="/")
    if re.match(r"https?://[^/\s]", raw, re.I):
        return urllib.parse.quote(raw, safe="%/:?#[]@!$&'()*+,;=~")
    return None


def _date(raw):
    try:
        return _dt.datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").date().isoformat()
    except (TypeError, ValueError):
        return None


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


_client = None
_client_lock = threading.Lock()


def search_rhythmverse(query):
    """Search by title or by artist, through the one client this process shares."""
    global _client
    with _client_lock:
        if _client is None:
            _client = RhythmVerse()
    return _client.search(query)
