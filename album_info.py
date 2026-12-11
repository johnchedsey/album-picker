#!/usr/bin/env python3
"""
album_info.py - a short Claude take on an album, kept honest by a MusicBrainz lookup.

Used by the GUI (Settings → "Add an AI comment about the album to Discord posts") and by
pick_album.py (ALBUM_INFO constant) to add a one- or two-sentence note under the Discord post.

Pipeline:
    raw CSV artist/album strings
      -> clean_artist / clean_album   (strip folder-name noise, pull out a year)
      -> MusicBrainz release-group + artist lookup (real facts: the guardrail)
      -> Anthropic API (an opinion from Claude's own knowledge, checked against those facts)

Secrets and contact info come from .env next to the scripts (see .env.example), or real
environment variables of the same name:
    ANTHROPIC_API_KEY     - needed for the comment
    MUSICBRAINZ_CONTACT   - optional email or URL for the MusicBrainz User-Agent (they ask for one)

Usage (CLI):
    python album_info.py "Chesterfield Kings, the" "2024 - We're Still All The Same"
    python album_info.py "Chesterfield Kings, the" "2024 - We're Still All The Same" --facts   # no LLM call

Usage (import):
    from album_info import describe
    result = describe(artist, album)
    result["facts"]    # dict of MusicBrainz facts, or None if no match
    result["comment"]  # str, or None if there was no match or the LLM call failed / was skipped
    result["error"]    # short reason when there is no comment, else None

Dependencies: Python standard library only (like the rest of the app, so the exe needs nothing extra).
"""

import argparse
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from envfile import ANTHROPIC_KEY, MUSICBRAINZ_CONTACT_KEY, get_env
from version import __version__

# --- Config ---------------------------------------------------------------

MB_BASE = "https://musicbrainz.org/ws/2"
MB_MIN_INTERVAL = 1.1   # MusicBrainz allows ~1 request/second
MB_MIN_SCORE = 90       # search score (0-100) required to accept a match
MB_RETRIES = 3          # extra tries when MusicBrainz answers 503 (rate limited)

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
MODEL = "claude-haiku-5-5"   # cheap and plenty for a one-liner
# Haiku 5.5 thinks by default. "medium" (its default) follows the guardrail rules noticeably better
# than "low"; the headroom stops thinking from crowding out the reply (only tokens used are billed).
EFFORT = "medium"
MAX_TOKENS = 1024
MAX_COMMENT_CHARS = 600  # Discord messages are capped at 2000 characters

SYSTEM_PROMPT = (
    "You write a one- or two-sentence take on today's album pick, posted under it in a Discord "
    "channel of music-nerd friends. Sound like a friend who knows their records dropping a quick "
    "opinion in the chat: relaxed, conversational, a little wry is fine.\n\n"
    "Draw on what you know about this artist and album: what they sound like, where the record "
    "sits in their catalog, what it's known for, why it's worth a spin or what to listen for. "
    "Have an opinion. Don't recite release dates or years active unless that is genuinely the "
    "point.\n\n"
    "The facts in the user message come from MusicBrainz and are your guardrail, not your "
    "material. Use them to make sure you're thinking of the right artist (many bands share a "
    "name: check the country, area, active years, and description), and never say anything that "
    "contradicts them. If you don't actually know this artist, or can't tell whether what you "
    "remember is about this same one, don't invent specifics (songs, members, labels, history, "
    "reception); give a lighter take on the vibe their genres suggest instead, stated just as "
    "confidently, without hedging or saying you don't know it.\n\n"
    "Write only the comment itself, as the friend would post it. Never mention your own knowledge "
    "or its limits (no \"I can't speak to\", \"I don't know this one\", \"from what I "
    "remember\"), and no remarks about the comment itself. No hype words (\"masterpiece\", \"must-listen\"), no "
    "emoji, no hashtags, and don't mention MusicBrainz or \"tags\"."
)


def user_agent():
    """MusicBrainz wants "App/version ( contact )"; the contact is optional, from .env."""
    contact = get_env(MUSICBRAINZ_CONTACT_KEY).strip()
    return f"AlbumPicker/{__version__}" + (f" ( {contact} )" if contact else "")


def _log(msg):
    # The windowed exe has no stderr; print() to a None stream is a no-op there.
    if sys.stderr:
        print(msg, file=sys.stderr)


# --- Cleaning raw CSV strings --------------------------------------------

# Words that mark a bracketed group as release-format noise rather than part
# of the title, e.g. "[flac, cd]", "[WEB FLAC]", "(2006 Reissue)", "[24BIT]".
NOISE_TOKENS = {
    "flac", "mp3", "web", "cd", "vinyl", "lp", "ep", "24bit", "16bit", "320",
    "v0", "v2", "lossless", "cbr", "vbr", "reissue", "reissued", "remaster",
    "remastered", "split", "deluxe", "bonus", "tracks", "digital", "wav",
}
YEAR_RE = r"(?:19|20)\d{2}"


def clean_artist_candidates(raw):
    """Return plausible artist spellings, best guess first.

    "Bouncing Souls, the" -> ["The Bouncing Souls", "Bouncing Souls, the"]
    "Cruise, Julee"       -> ["Cruise, Julee", "Julee Cruise"]
    """
    raw = raw.strip()
    candidates = []
    m = re.match(r"^(.*),\s*(the|a|an)$", raw, re.I)
    if m:
        candidates.append(f"{m.group(2).capitalize()} {m.group(1).strip()}")
    else:
        candidates.append(raw)
        parts = [p.strip() for p in raw.split(",")]
        if len(parts) == 2 and all(parts):
            candidates.append(f"{parts[1]} {parts[0]}")  # "Last, First" -> "First Last"
    if raw not in candidates:
        candidates.append(raw)
    return candidates


def _is_noise_group(content):
    tokens = [t for t in re.split(r"[^a-z0-9]+", content.lower()) if t]
    return bool(tokens) and all(t in NOISE_TOKENS or t.isdigit() for t in tokens)


def clean_album(raw, artist_candidates):
    """Return (title, year_or_None) from a messy folder-style album string.

    "2004 The Unsustainable Lifestyle"                -> ("The Unsustainable Lifestyle", "2004")
    "Haunt [2020 #1] Mind Freeze [flac, cd]"          -> ("Mind Freeze", "2020")  (after artist strip)
    "Kestrels - Dream or Don't Dream (2020) [WEB FLAC]" -> ("Dream or Don't Dream", "2020")
    """
    s = raw.strip()
    year = None

    # Drop bracketed/parenthesised noise; remember any year found inside.
    def group_repl(m):
        nonlocal year
        content = m.group(1)
        if _is_noise_group(content):
            found = re.search(YEAR_RE, content)
            if found and not year:
                year = found.group(0)
            return " "
        return m.group(0)

    s = re.sub(r"[\[\(\{]([^\]\)\}]*)[\]\)\}]", group_repl, s)

    # Leading year / artist prefix, repeated because they can nest
    # ("Underdog - 1989 - Vanishing Point").
    for _ in range(2):
        m = re.match(rf"^\s*[\[\(]?({YEAR_RE})[\]\)]?\s*[-_.–]?\s*", s)
        if m:
            year = year or m.group(1)
            s = s[m.end():]
        for a in artist_candidates:
            # Separator may be a dash or just whitespace (e.g. after a removed
            # "[2021]"). Only strip if something is left, so self-titled
            # albums ("Sugar Wounds" by Sugar Wounds) survive.
            stripped = re.sub(rf"^\s*{re.escape(a)}(?:\s*[-_–—:]\s*|\s+)", "", s, flags=re.I)
            if stripped.strip(" -_.") and stripped != s:
                s = stripped

    # Trailing " - FLAC" style tags.
    s = re.sub(r"[\s\-_]+(flac|mp3|web|cd)\s*$", "", s, flags=re.I)

    s = re.sub(r"\s+", " ", s).strip(" -_.")
    return s, year


# --- MusicBrainz ----------------------------------------------------------

_last_mb_call = 0.0
_mb_lock = threading.Lock()  # the GUI can post (and so look up) from two threads at once


def mb_get(path, params):
    """GET a MusicBrainz endpoint, rate limited. Returns parsed JSON or None.

    MusicBrainz answers 503 when it is rate limiting; those are retried a few times with a growing pause.
    """
    global _last_mb_call
    url = f"{MB_BASE}/{path}?{urllib.parse.urlencode({**params, 'fmt': 'json'})}"
    with _mb_lock:
        for attempt in range(MB_RETRIES + 1):
            wait = MB_MIN_INTERVAL * (attempt + 1) - (time.time() - _last_mb_call)
            if wait > 0:
                time.sleep(wait)
            req = urllib.request.Request(
                url, headers={"User-Agent": user_agent(), "Accept": "application/json"}
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as res:
                    return json.load(res)
            except urllib.error.HTTPError as e:
                if e.code == 503 and attempt < MB_RETRIES:
                    continue
                _log(f"MusicBrainz HTTP {e.code} for {path}")
            except Exception as e:
                _log(f"MusicBrainz request failed for {path}: {e}")
            finally:
                _last_mb_call = time.time()
            return None
        return None


def _lucene_escape(s):
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _top_genres(entity, limit=5):
    """Prefer curated 'genres'; fall back to user 'tags'. Sorted by vote count."""
    items = entity.get("genres") or entity.get("tags") or []
    items = sorted(items, key=lambda g: g.get("count", 0), reverse=True)
    return [g["name"] for g in items[:limit]]


def find_release_group(artist_candidates, title):
    for artist in artist_candidates:
        q = f'releasegroup:"{_lucene_escape(title)}" AND artist:"{_lucene_escape(artist)}"'
        data = mb_get("release-group", {"query": q, "limit": 5})
        for rg in (data or {}).get("release-groups", []):
            if rg.get("score", 0) >= MB_MIN_SCORE:
                return rg
    return None


def find_artist(artist_candidates):
    for artist in artist_candidates:
        data = mb_get("artist", {"query": f'artist:"{_lucene_escape(artist)}"', "limit": 3})
        for a in (data or {}).get("artists", []):
            if a.get("score", 0) >= MB_MIN_SCORE:
                return a
    return None


def lookup_facts(artist_raw, album_raw):
    """Return a dict of facts from MusicBrainz, or None if nothing matched."""
    candidates = clean_artist_candidates(artist_raw)
    title, year = clean_album(album_raw, candidates)

    facts = {}
    artist_id = None

    # 1. Try the specific album.
    rg_hit = find_release_group(candidates, title) if title else None
    if rg_hit:
        rg = mb_get(
            f"release-group/{rg_hit['id']}",
            {"inc": "genres+tags+artist-credits"},
        ) or rg_hit
        facts["album"] = rg.get("title", title)
        kinds = [k for k in [rg.get("primary-type")] + (rg.get("secondary-types") or []) if k]
        if kinds:
            facts["album_type"] = ", ".join(kinds)
        if rg.get("first-release-date"):
            facts["first_release_date"] = rg["first-release-date"]
        genres = _top_genres(rg)
        if genres:
            facts["album_genres"] = genres
        credits = rg.get("artist-credit") or rg_hit.get("artist-credit") or []
        if credits:
            artist_id = credits[0].get("artist", {}).get("id")

    # 2. Artist-level info (also the fallback when the album wasn't found).
    if not artist_id:
        a_hit = find_artist(candidates)
        artist_id = a_hit["id"] if a_hit else None

    if artist_id:
        a = mb_get(f"artist/{artist_id}", {"inc": "genres+tags"}) or {}
        if a:
            facts["artist"] = a.get("name")
            if a.get("type"):
                facts["artist_type"] = a["type"]
            if a.get("country"):
                facts["artist_country"] = a["country"]
            area = (a.get("area") or {}).get("name")
            if area:
                facts["artist_area"] = area
            span = a.get("life-span") or {}
            if span.get("begin"):
                facts["artist_active"] = f"{span['begin']} - {span.get('end') or 'present'}"
            if a.get("disambiguation"):
                facts["artist_disambiguation"] = a["disambiguation"]
            genres = _top_genres(a)
            if genres:
                facts["artist_genres"] = genres

    if not facts:
        return None
    facts.setdefault("album_title_searched", title)
    if year:
        facts.setdefault("year_from_filename", year)
    return facts


# --- Claude comment -------------------------------------------------------

def write_comment(facts, api_key=None):
    """Ask Claude for a short comment based only on `facts`. Returns (comment or None, error or None)."""
    key = api_key or get_env(ANTHROPIC_KEY)
    if not key:
        return None, f"{ANTHROPIC_KEY} is not set"

    body = {
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "output_config": {"effort": EFFORT},
        "system": SYSTEM_PROMPT,
        "messages": [
            {"role": "user", "content": "Facts:\n" + json.dumps(facts, indent=2, ensure_ascii=False)}
        ],
    }
    req = urllib.request.Request(
        ANTHROPIC_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "x-api-key": key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            data = json.load(res)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail)["error"]["message"]
        except Exception:
            detail = detail[:200]
        return None, f"Anthropic API HTTP {e.code}: {detail}"
    except Exception as e:
        return None, f"Anthropic API request failed: {e}"

    stop = data.get("stop_reason")
    if stop == "refusal":
        return None, "Claude declined to comment"
    if stop == "max_tokens":
        return None, "Claude's comment was cut off"
    # Only text blocks: with thinking on, the reply can also hold (empty) thinking blocks.
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
    if not text:
        return None, "Claude returned an empty comment"
    if len(text) > MAX_COMMENT_CHARS:
        text = text[:MAX_COMMENT_CHARS - 1].rstrip() + "…"
    return text, None


# --- Public entry points --------------------------------------------------

def describe(artist_raw, album_raw, use_llm=True, api_key=None):
    """Look up facts and (optionally) generate a comment.

    Returns {"facts": dict | None, "comment": str | None, "error": str | None}.
    If MusicBrainz finds nothing, no LLM call is made.
    """
    facts = lookup_facts(artist_raw, album_raw)
    if facts is None:
        return {"facts": None, "comment": None, "error": "no MusicBrainz match"}
    if not use_llm:
        return {"facts": facts, "comment": None, "error": None}
    comment, error = write_comment(facts, api_key)
    return {"facts": facts, "comment": comment, "error": error}


def with_comment(message, comment):
    """The Discord message with the comment quoted underneath (unchanged if there is none)."""
    if not comment:
        return message
    quoted = "\n".join("> " + line for line in comment.splitlines() if line.strip())
    return f"{message}\n{quoted}"


def main():
    ap = argparse.ArgumentParser(description="MusicBrainz lookup + Claude comment for an album.")
    ap.add_argument("artist", help="Artist string as it appears in the CSV")
    ap.add_argument("album", help="Album string as it appears in the CSV")
    ap.add_argument("--facts", action="store_true", help="Print MusicBrainz facts only; skip the LLM call")
    args = ap.parse_args()

    result = describe(args.artist, args.album, use_llm=not args.facts)
    print(json.dumps(result["facts"], indent=2, ensure_ascii=False))
    if not args.facts:
        print("\n" + (result["comment"] or f"(no comment: {result['error']})"))


if __name__ == "__main__":
    main()
