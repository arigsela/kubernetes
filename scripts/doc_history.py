"""When a knowledge document's text last changed, and whether a review covers it.

Shared by gen-okf.py (the export's `generated` and `verified`) and
validate-agent-docs.py (the "edited since last review" warning), so the two
cannot disagree about which docs are reviewed.

OKF v0.3 §5.3 counts a verification only when it is not older than the last
meaningful change to the content, and §5.2 says format, whitespace and link
repairs are not meaningful. So a commit counts as a change here only if it
alters the body, title or description once whitespace and link targets are
ignored. Bumping last_reviewed, or editing tags or sources, is not a change.
Anything else is, typo fixes included: telling those apart needs a judgement,
and a false "changed" only lowers trust.

Needs full git history. In a shallow clone the oldest commit appears to have
written every file; callers check is_shallow() first.
"""
import re
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import yaml

# Fields are \x1e-separated; trailer values within a field are \x1f-separated.
_COMMIT_FORMAT = (
    "%H%x1e%cI%x1e%an%x1e%ae%x1e"
    "%(trailers:key=Co-Authored-By,valueonly,separator=%x1f)%x1e"
    "%(trailers:key=Reviewed-by,valueonly,separator=%x1f)")

_LINK_TARGET = re.compile(r"\]\([^)\s]*\)")


def git(repo_root: Path, *args: str) -> str | None:
    try:
        out = subprocess.run(
            ["git", *args], cwd=repo_root, capture_output=True, text=True, check=True,
        ).stdout.rstrip("\n")  # not strip(): it also eats the \x1e/\x1f separators
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    return out or None


def is_shallow(repo_root: Path) -> bool:
    return git(repo_root, "rev-parse", "--is-shallow-repository") == "true"


def as_date(value) -> date:
    return value if isinstance(value, date) else datetime.strptime(str(value), "%Y-%m-%d").date()


def _commits(repo_root: Path, rel: str) -> list[dict]:
    """Commits touching rel, newest first."""
    out = git(repo_root, "log", f"--format={_COMMIT_FORMAT}", "--", rel)
    commits = []
    # split("\n"), not splitlines(): splitlines() also breaks on \x1e.
    for line in out.split("\n") if out else []:
        sha, at, name, email, coauthors, reviewers = line.split("\x1e")
        commits.append({
            "sha": sha, "at": at, "name": name, "email": email,
            "coauthors": [v.strip() for v in coauthors.split("\x1f") if v.strip()],
            "reviewers": [v.strip() for v in reviewers.split("\x1f") if v.strip()]})
    return commits


def _version(repo_root: Path, sha: str, rel: str) -> tuple | None:
    """(content, last_reviewed) of rel at a commit; None if it is absent there."""
    text = git(repo_root, "show", f"{sha}:{rel}")
    if text is None:
        return None
    fm, body = {}, text
    parts = text.split("---", 2)
    if text.startswith("---") and len(parts) == 3:
        try:
            loaded = yaml.safe_load(parts[1])
        except yaml.YAMLError:
            loaded = None
        if isinstance(loaded, dict):
            fm, body = loaded, parts[2]
    content = (" ".join(_LINK_TARGET.sub("]()", body).split()),
               str(fm.get("title")), str(fm.get("description")))
    return content, str(fm.get("last_reviewed"))


def history(repo_root: Path, rel: str) -> dict | None:
    """The commits that last changed rel's content and its last_reviewed.

    `changed` and `reviewed` are commits; `covered` is whether the review commit
    contains the current content. It comes from commit order, not timestamps:
    a rebase merge gives every commit in a PR the same second.
    """
    commits = _commits(repo_root, rel)
    if not commits:
        return None
    changed = reviewed = None
    newer = _version(repo_root, commits[0]["sha"], rel)
    for i, commit in enumerate(commits):
        older = _version(repo_root, commits[i + 1]["sha"], rel) if i + 1 < len(commits) else None
        if changed is None and (older is None or newer is None or newer[0] != older[0]):
            changed = i
        if reviewed is None and (older is None or newer is None or newer[1] != older[1]):
            reviewed = i
        if changed is not None and reviewed is not None:
            break
        newer = older
    return {"changed": commits[changed], "reviewed": commits[reviewed],
            "covered": reviewed <= changed}


def verified_at(hist: dict, last_reviewed) -> str:
    """The instant to export as `verified.at` for a last_reviewed date.

    last_reviewed is a date, so on its own it means midnight, before any commit
    that day: a doc reviewed and edited in one commit would look unreviewed. When
    the review covers the current text and is dated within a day of its commit,
    the commit's time is the better answer. Otherwise it is midnight UTC on the
    date given, never later than the commit that recorded it.
    """
    reviewed = as_date(last_reviewed)
    commit = datetime.fromisoformat(hist["reviewed"]["at"])
    if hist["covered"] and reviewed >= commit.date() - timedelta(days=1):
        return hist["reviewed"]["at"]
    day = min(reviewed, commit.astimezone(timezone.utc).date())
    return f"{day.isoformat()}T00:00:00Z"


def review_is_current(hist: dict, last_reviewed) -> bool:
    """OKF v0.3 §5.3: the verification is not older than the last change."""
    return (datetime.fromisoformat(verified_at(hist, last_reviewed))
            >= datetime.fromisoformat(hist["changed"]["at"]))
