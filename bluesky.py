"""
Bluesky posts: fitting a message into Bluesky's length limit, and sending it.
Shared by picker_core.py and pick_album.py. Standard library only.

Posting signs in with the account's handle and an app password (made in Bluesky's
settings, not the account's own password) for each post, and creates one record:
https://bsky.network/docs/about-bluesky-content/posts/
"""

import json
import re
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timezone

import album_info

HOST = "https://bsky.social"  # signs in every account Bluesky hosts, and passes posts on to its server
MAX_CHARS = 300  # Bluesky counts graphemes; code points (Python's len) are never fewer, so counting them is safe
MIN_COMMENT = 60  # a comment with less room than this is left out rather than cut to a stub
MAX_RETRIES = 5
MAX_WAIT = 60  # seconds; the daily sign-in limit can take hours to reset, which isn't worth waiting for
APP_PASSWORD = re.compile(r"[a-z0-9]{4}(-[a-z0-9]{4}){3}")


# --- The message ---

def text(names, info=None, length=""):
    """The post as plain text: Bluesky has no bold, italics or block quotes. Nothing in it is
    marked as a mention or link, so an "@name" from a folder name or comment notifies nobody."""
    message = "💿 Up Next: {} — {}".format(*names) + (f" ({length})" if length else "")
    if (info or {}).get("comment"):  # emphasis that Discord would render; not the stars of M*A*S*H
        comment = re.sub(r"(?<![\w*])(\*{1,3})(?=[^\s*])([^*\n]*[^\s*])\1(?![\w*])", r"\2", info["comment"])
        message = album_info.with_info(message, {**info, "comment": comment}, quote="")
    return message


def comment_room(names):
    """How long a comment under these names can be."""
    return MAX_CHARS - len(text(names, {"comment": "-", "persona": "jaded"})) - 1  # the longest emoji


def fit(names, info=None, length=""):
    """(names, info) with whatever it takes left out for text() to fit Bluesky's limit; unchanged if
    it fits already. Discord's message is built from the same two, so both services say the same."""
    def over(some_info=None):
        return len(text(names, some_info, length)) - MAX_CHARS

    if over() > 0:  # the names alone are too long
        artist, album = names
        artist = album_info.shorten_comment(artist, MAX_CHARS // 3)
        names = (artist, album)
        if over() > 0:
            names = (artist, album_info.shorten_comment(album, len(album) - over()))
    if not (info or {}).get("comment") or over(info) <= 0:
        return names, info

    if info.get("mode") == "genres":
        facts = dict(info["facts"])

        def shorter():
            return {**info, "facts": facts, "comment": album_info.genres_line(facts)}

        while over(shorter()) > 0 and len(facts.get("genres") or []) > 1:
            facts["genres"] = facts["genres"][:-1]
        for key in ("artist_disambiguation", "artist_area", "artist_country", "genres"):
            if over(shorter()) > 0:
                facts.pop(key, None)
        return names, shorter() if over(shorter()) <= 0 else {**info, "comment": None}

    comment = info["comment"]
    while (extra := over({**info, "comment": comment})) > 0:
        if len(comment) - extra < MIN_COMMENT:
            return names, {**info, "comment": None}
        comment = album_info.shorten_comment(comment, len(comment) - extra)
    return names, {**info, "comment": comment}


# --- Posting ---

def clean_handle(handle):
    """The handle as Bluesky wants it: no leading @ or invisible characters (copying it from a
    profile can bring some along), and "name" as "name.bsky.social"."""
    handle = "".join(c for c in handle if unicodedata.category(c) != "Cf").strip().removeprefix("@")
    return f"{handle}.bsky.social" if handle and not re.search(r"[.:@]", handle) else handle


class _Error(Exception):
    """A failed request, in words for the status line."""


def _wait(headers):
    """Seconds until a rate limit resets."""
    try:
        return max(float(headers.get("Retry-After")), 1)
    except (TypeError, ValueError):
        return 5


def _call(method, body, token=""):
    """One API request, retried on HTTP 429. Returns the reply's JSON, or raises _Error."""
    headers = {"Content-Type": "application/json", "User-Agent": "AlbumPickerScript/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for attempt in range(MAX_RETRIES):
        req = urllib.request.Request(f"{HOST}/xrpc/{method}", data=json.dumps(body).encode("utf-8"),
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as res:
                return json.load(res)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait = _wait(e.headers)
                if wait > MAX_WAIT:
                    raise _Error("Bluesky's rate limit is reached, try again later")
                if attempt < MAX_RETRIES - 1:
                    time.sleep(wait)
                continue
            try:
                problem = json.loads(e.read().decode("utf-8"))
            except Exception:
                problem = None
            if not isinstance(problem, dict):
                problem = {}
            if problem.get("error") == "AuthFactorTokenRequired":
                raise _Error("that is the account's own password; use an app password")
            if method.endswith("createSession") and e.code == 401 and problem.get("error") != "AccountTakedown":
                raise _Error("Bluesky didn't accept the handle or app password")
            raise _Error(problem.get("message") or str(e))
        except Exception as e:
            raise _Error(str(e))
    raise _Error("still rate limited after the maximum retries")


def post(handle, app_password, message):
    """Post a message, retrying on HTTP 429. Returns (success, status string)."""
    try:
        session = _call("com.atproto.server.createSession",
                        {"identifier": clean_handle(handle), "password": app_password})
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        _call("com.atproto.repo.createRecord", {
            "repo": session["did"],
            "collection": "app.bsky.feed.post",
            "record": {"$type": "app.bsky.feed.post", "text": message, "createdAt": now, "langs": ["en"]},
        }, session["accessJwt"])
    except _Error as e:
        return False, f"Bluesky post failed: {e}"
    except (KeyError, TypeError):  # not the reply a Bluesky server gives
        return False, "Bluesky post failed: unexpected reply"
    return True, "Posted to Bluesky"
