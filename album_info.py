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
    result["comment"]  # str, or None if the LLM call failed / was skipped; with no match, a cheeky
                       # line about the album's obscurity (from Claude, or canned if that call fails)
    result["error"]    # short reason when there is no comment, else None

Dependencies: Python standard library only (like the rest of the app, so the exe needs nothing extra).
"""

import argparse
import json
import random
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from envfile import ANTHROPIC_KEY, MUSICBRAINZ_CONTACT_KEY, get_env
from version import __version__

# --- Config ---------------------------------------------------------------

MB_BASE = "https://musicbrainz.org/ws/2"
MB_MIN_INTERVAL = 1.1   # MusicBrainz allows ~1 request/second
MB_MIN_SCORE = 90       # search score (0-100) required to accept a match
# Seconds to wait before each retry when MusicBrainz answers 503 (rate limiting or busy servers;
# https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting gives no Retry-After): ~30 s in all.
MB_RETRY_DELAYS = (2, 4, 8, 16)
# Optional callback(seconds) called before each such retry, e.g. to show it on a status line.
on_mb_retry = None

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

# When MusicBrainz has never heard of the artist or album: a cheeky line about how obscure it is.
OBSCURE_PROMPT = (
    "Today's album pick, named in the user message, is so obscure that no music database has a "
    "record of the artist or the album. Write one short, punchy, cheeky sentence (under 25 words) "
    "about how deep a cut this is, "
    "posted under the pick in a Discord channel of music-nerd friends: playful and wry, fond of "
    "the record rather than mean.\n\n"
    "You know nothing about this music, so don't describe it or invent anything about it (no "
    "genre, sound, songs, members, label, or history), and don't claim to know it. Joke about the "
    "obscurity itself, for example about who could possibly own a copy or what it says about the "
    "person who picked it.\n\n"
    "Write only the sentence, as the friend would post it. No emoji, no hashtags, and don't "
    "mention MusicBrainz."
)
# Used when no MusicBrainz match and the obscurity line can't be written by Claude either.
OBSCURE_FALLBACKS = (
    "Not even the internet has heard of this one, which makes you either a visionary or the only customer.",
    "This record is so underground it's basically a fossil.",
    "Somewhere a single used-bin copy just felt a disturbance in the force.",
    "No database, no reviews, no trace: this is either a lost classic or a very elaborate prank.",
    "Hipsters will be pretending they knew about this one for years.",
    "The pressing run on this was apparently you.",
    "Bold pick from the part of the record store that doesn't have a light bulb.",
    "Even the band might need a reminder that this one exists.",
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
    "flac", "mp3", "web", "cd", "2cd", "vinyl", "lp", "ep", "24bit", "16bit", "320",
    "v0", "v2", "lossless", "cbr", "vbr", "reissue", "reissued", "remaster",
    "remastered", "split", "deluxe", "bonus", "tracks", "digital", "wav",
    "aac", "alac", "ogg", "opus", "khz", "kbps", "bit", "bits", "rip", "rerip", "repack",
    "retail", "promo", "advance", "digipak", "edition", "expanded", "limited", "self", "released",
    "album", "single",
}
# Words that only ever describe the files, so a bracketed group holding one is dropped even when
# it has other words too: "[2020 Modern Harmonic WEB 24-48]", "(Web, Self Released)".
FORMAT_TOKENS = {
    "flac", "mp3", "web", "lossless", "aac", "alac", "wav", "ogg", "opus", "cbr", "vbr",
    "v0", "v2", "320", "khz", "kbps", "bit", "bits", "rip", "rerip",
}
# Label words: noise inside brackets ("[BEC Recordings]"), but titles can end in them.
LABEL_TOKENS = {"records", "recordings"}
YEAR_RE = r"(?:19|20)\d{2}"
VARIOUS_ARTISTS = {"various", "various artists", "va", "v.a.", "v/a"}


def clean_artist_candidates(raw):
    """Return plausible artist spellings, best guess first.

    "Bouncing Souls, the" -> ["The Bouncing Souls", "Bouncing Souls, the"]
    "Cruise, Julee"       -> ["Cruise, Julee", "Julee Cruise"]
    "Various"             -> ["Various Artists", "Various"]  (MusicBrainz's name for compilations)
    "Tyrant [3]"          -> ["Tyrant"]  (a number telling same-named artists apart, Discogs style)
    """
    raw = re.sub(r"\s*[\[\(]\s*\d+\s*[\]\)]$", "", raw.strip()) or raw.strip()
    candidates = []
    m = re.match(r"^(.*),\s*(the|a|an)$", raw, re.I)
    if raw.lower() in VARIOUS_ARTISTS:
        candidates.append("Various Artists")
    elif m:
        candidates.append(f"{m.group(2).capitalize()} {m.group(1).strip()}")
    else:
        candidates.append(raw)
        parts = [p.strip() for p in raw.split(",")]
        if len(parts) == 2 and all(parts):
            candidates.append(f"{parts[1]} {parts[0]}")  # "Last, First" -> "First Last"
    if raw not in candidates:
        candidates.append(raw)
    return candidates


def _tokens(text):
    return [t for t in re.split(r"[\W_]+", text.lower()) if t]  # any script, not just a-z


def _is_format_token(t):
    return t in FORMAT_TOKENS or re.fullmatch(r"\d+(?:bits?|khz|kbps)", t) is not None


def _is_noise_token(t):
    return t in NOISE_TOKENS or t.isdigit() or _is_format_token(t)


def _is_noise_group(content):
    """A bracketed group that isn't part of the title: only noise words and numbers ("[flac, cd]",
    "(2016)"), any file-format word ("[44100 khz 16 bits]"), or a barcode ("{Label, 4251804198011}")."""
    if re.fullmatch(r"[A-Za-z]{2,}-?\d{2,}[A-Za-z]?(?:-\d+)?", content.strip()):
        return True  # a catalog number: "[BLACKEST034]", "(COY284-23)"
    if re.fullmatch(rf"[^,]+,\s*{YEAR_RE}", content.strip()):
        return True  # label and year: "(flying nun, 1987)", "[Matador, 1998]"
    tokens = _tokens(content)
    return bool(tokens) and (
        all(_is_noise_token(t) for t in tokens)
        or any(_is_format_token(t) or t in LABEL_TOKENS for t in tokens)
        or any(t.isdigit() and len(t) >= 6 for t in tokens)
    )


def _strip_scene_tail(s):
    """Cut a scene-style release tail: "Denali-The Instinct-CD-FLAC-2003-401" -> ("Denali-The Instinct",
    "2003"). The tail starts at the first tight dash (no spaces) after which every part but the last
    (the release group's tag) is noise, with at least one noise word, so "Long Weekend 1985-88" survives."""
    parts = re.split(r"(?<=\S)-(?=\S)", s)
    for i in range(1, len(parts)):
        tail = parts[i:]
        if any(re.search(r"\s", p) for p in tail):
            continue  # scene tags have no spaces: "Peace 24-44 FLAC" is left to _strip_trailing_format()
        body = [t for p in (tail[:-1] or tail) for t in _tokens(p)]
        if body and all(_is_noise_token(t) for t in body) and not all(t.isdigit() for t in body):
            years = [m.group(0) for p in tail for m in [re.fullmatch(YEAR_RE, p.strip())] if m]
            return "-".join(parts[:i]), (years[0] if years else None)
    return s, None


def _strip_trailing_format(s):
    """Drop trailing words that describe the files ("Expel the Leeches WEB 24"), if one is a format word."""
    words = s.split()
    i = len(words)
    while i > 1:
        tokens = _tokens(words[i - 1])
        lone_number = (len(tokens) == 1 and tokens[0].isdigit() and not _is_format_token(tokens[0])
                       and not (i < len(words) and words[i].lower() in {"vinyl", "lp", "ep", "inch"}))
        if not tokens or lone_number or re.search(r"[\[\]\(\)\{\}]", words[i - 1]) \
                or not all(_is_noise_token(t) for t in tokens):
            break  # "Rarities 1 FLAC" keeps its "1"; "WEB 24-44 FLAC", "320" and "12 Vinyl" go
        i -= 1
    tail = [t for w in words[i:] for t in _tokens(w)]
    return " ".join(words[:i]) if any(_is_format_token(t) for t in tail) else s


def _artist_prefixes(artist_candidates):
    """Artist spellings to strip from the front of a title, longest first ("various artists" before
    "various"), with and without a leading "The" ("Ridiculous Trio - ..." for "Ridiculous Trio, the"),
    and a person's name the other way round ("sudden, nikki. ..." for "Nikki Sudden")."""
    prefixes = []
    for a in artist_candidates:
        a = a.replace("_", " ").strip()  # like the album name ("din_fiv")
        words = a.split()
        last_first = (f"{words[-1]}, {' '.join(words[:-1])}"
                      if 2 <= len(words) <= 3 and "," not in a and words[0].lower() != "the" else "")
        for p in (a, re.sub(r"^the\s+", "", a, flags=re.I), last_first):
            if p and p.lower() not in {x.lower() for x in prefixes}:
                prefixes.append(p)
    return sorted(prefixes, key=len, reverse=True)


def _has_real_text(s):
    """Not just noise like "EP" ("The Scientists EP" by The Scientists) or a year; other numbers
    count ("3-19-98")."""
    return any(not re.fullmatch(YEAR_RE, t) and (t.isdigit() or not _is_noise_token(t))
               for t in _tokens(s))


def _scripts(s):
    """The writing systems of the letters in s: {"LATIN"}, {"CYRILLIC", "LATIN"}, ..."""
    return {unicodedata.name(c, "?").split()[0] for c in s if c.isalpha()}


def _is_foreign_group(content, rest):
    """A bracketed group in another script on an all-Latin title: a comment ("[кое-где норм и ок]")
    or a look-alike letter ("(СD)" with a Cyrillic С). Titles in other scripts keep theirs."""
    return bool(_scripts(content) - {"LATIN"}) and _scripts(rest) == {"LATIN"}


def _unwrap(s):
    """A title that is all one bracketed group: "[Grand Design]" -> "Grand Design"."""
    m = re.fullmatch(r"\s*[\[\(\{]([^\[\]\(\)\{\}]+)[\]\)\}]\s*", s)
    return m.group(1).strip() if m else s


def title_variants(title, artist_candidates):
    """Titles to search for, best first: the cleaned title, then without a leading artist name
    followed by just a space. A folder can be "mclusky Do Dallas", but titles can also start with
    the name ("Crystal Castles II", "Professor Murder Rides the Subway"), so both are tried."""
    variants = [title]
    for a in _artist_prefixes(artist_candidates):
        m = re.match(rf"^{re.escape(a)}\.?\s+(.+)$", title, re.I)
        if m and _has_real_text(m.group(1)):
            variants.append(_unwrap(m.group(1)))
            break
    # "ST" / "s/t" / "self titled" means the album is named after the artist.
    variants = [artist_candidates[0] if re.fullmatch(r"s\W?t|self\W?titled", v, re.I) else v
                for v in variants]
    return list(dict.fromkeys(v for v in variants if v))


def clean_album(raw, artist_candidates):
    """Return (title, year_or_None) from a messy folder-style album string.

    "2004 The Unsustainable Lifestyle"                  -> ("The Unsustainable Lifestyle", "2004")
    "Haunt [2020 #1] Mind Freeze [flac, cd]"            -> ("Mind Freeze", "2020")  (after artist strip)
    "Kestrels - Dream or Don't Dream (2020) [WEB FLAC]" -> ("Dream or Don't Dream", "2020")
    "Melvins - Album - 2025 - Savage Imperial Death March" -> ("Savage Imperial Death March", "2025")
    "Denali-The_Instinct-CD-FLAC-2003-401"              -> ("The Instinct", "2003")
    "[BLACKEST034] Raspberry Bulbs - Privacy (2014)"    -> ("Privacy", "2014")
    "Okkultokrati - La Ilden Lyse - 2020"               -> ("La Ilden Lyse", "2020")
    "Stormwitch2002 - Dance With Witches"               -> ("Dance With Witches", "2002")
    "sudden, nikki.  [2012] playing with fire"          -> ("playing with fire", "2012")  (Nikki Sudden)
    "Spider Sex and Car Wrecks [кое-где норм и ок]"     -> ("Spider Sex and Car Wrecks", None)
    """
    s = raw.replace("_", " ").strip()
    year = None

    prefixes = _artist_prefixes(artist_candidates)
    artist_names = {p.lower() for p in prefixes}

    def keep_year(found):
        nonlocal year
        year = year or found

    # Drop bracketed/parenthesised noise, the artist's own name ("... (Number Girl)") and a group in
    # another script on a Latin title; remember any year found inside.
    def group_repl(m):
        content = m.group(1)
        rest = m.string[:m.start()] + m.string[m.end():]
        if (_is_noise_group(content) or content.strip().lower() in artist_names
                or _is_foreign_group(content, rest)):
            found = re.search(YEAR_RE, content)
            if found:
                keep_year(found.group(0))
            return " "
        return m.group(0)

    for _ in range(3):  # innermost groups first: "[BEC Recordings (BED 7408 G 2637761740823)]"
        before = s
        s = re.sub(r"[\[\(\{]([^\[\]\(\)\{\}]*)[\]\)\}]", group_repl, s)
        if s == before:
            break

    s = re.sub(r"(?<=\S)-\s+-(?=\S)", "-", s)  # "Demolition-(COY284-23)-REMASTERED" left "- -"
    s, found = _strip_scene_tail(s.strip())
    if found:
        keep_year(found)

    def strip_if_left(pattern, text, flags=0):
        """Remove the pattern, but only if something is left (a title can be just "1984")."""
        stripped = re.sub(pattern, "", text, count=1, flags=flags)
        return stripped if _has_real_text(stripped) else text

    # Trailing tags: " - 2020", " - FLAC", a 7"/10"/12" size.
    for _ in range(3):
        m = re.search(rf"\s+[-–—]\s*({YEAR_RE})\s*$", s)
        if m and s[:m.start()].strip(" -_."):
            keep_year(m.group(1))
            s = s[:m.start()]
        s = _strip_trailing_format(s)
        s = strip_if_left(r"[\s\-]+(flac|mp3|web|cd)\s*$", s, re.I)
        s = strip_if_left(r"\s+\d{1,2}\s*(?:''|\"|”|″|-?inch|in)\s*$", s, re.I)

    # Leading noise, repeated until nothing changes because it can nest
    # ("Melvins - Album - 2025 - Savage Imperial Death March").
    for _ in range(6):
        before = s
        # Catalog or track number: "MH-8224 - ...", "01 - ...".
        s = strip_if_left(r"^\s*(?:[A-Z]{2,}-?\d{2,}|\d{1,2})(?:\s+[-–—]|\.)\s+", s)
        # Release type: "Album - ...", "EP - ...".
        s = strip_if_left(r"^\s*(?:album|ep|lp|single|compilation|demo)\s*[-–—:]\s*", s, re.I)
        m = re.match(rf"^\s*[\[\(]?({YEAR_RE})[\]\)]?\s*[-_.–—]?\s*", s)
        if m and s[m.end():].strip(" -_."):
            keep_year(m.group(1))
            s = s[m.end():]
        for a in prefixes:
            # Separator: a dash, the gap a removed "[2021]" left, or a year, after a space or none
            # ("Stormwitch2002 - ..."); not a lone space, so "The Ridiculous Trio Plays The Stooges"
            # survives (title_variants() tries the title without it too). Only strip if something
            # is left, so self-titled albums ("Sugar Wounds") survive.
            stripped = strip_if_left(
                rf"^\s*{re.escape(a)}\.?(?:\s*[-–—:]\s*|\s{{2,}}|\s*(?={YEAR_RE}\b))", s, re.I)
            if stripped != s:
                s = stripped
                break
        if s == before:
            break

    s = _unwrap(re.sub(r"\s+", " ", s).strip(" -_.,;"))
    return s, year


# --- MusicBrainz ----------------------------------------------------------

_last_mb_call = 0.0
_mb_lock = threading.Lock()  # the GUI can post (and so look up) from two threads at once


class MusicBrainzError(Exception):
    """MusicBrainz couldn't be asked (down, rate limiting, network): not the same as "no match"."""


def mb_get(path, params):
    """GET a MusicBrainz endpoint, rate limited. Returns parsed JSON; raises MusicBrainzError.

    MusicBrainz answers 503 when it is rate limiting; those are retried after MB_RETRY_DELAYS.
    """
    global _last_mb_call
    url = f"{MB_BASE}/{path}?{urllib.parse.urlencode({**params, 'fmt': 'json'})}"
    with _mb_lock:
        for attempt in range(len(MB_RETRY_DELAYS) + 1):
            gap = MB_RETRY_DELAYS[attempt - 1] if attempt else MB_MIN_INTERVAL
            if attempt and on_mb_retry:
                on_mb_retry(gap)
            wait = gap - (time.time() - _last_mb_call)
            if wait > 0:
                time.sleep(wait)
            req = urllib.request.Request(
                url, headers={"User-Agent": user_agent(), "Accept": "application/json"}
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as res:
                    return json.load(res)
            except urllib.error.HTTPError as e:
                if e.code == 503 and attempt < len(MB_RETRY_DELAYS):
                    continue
                error = f"MusicBrainz HTTP {e.code}"
            except Exception as e:
                error = f"MusicBrainz request failed: {e}"
            finally:
                _last_mb_call = time.time()
            _log(f"{error} for {path}")
            raise MusicBrainzError(error)


def mb_get_optional(path, params):
    """mb_get() for extra detail the caller can do without: None instead of an error."""
    try:
        return mb_get(path, params)
    except MusicBrainzError:
        return None


def _lucene_escape(s):
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _top_genres(entity, limit=5):
    """Prefer curated 'genres'; fall back to user 'tags'. Sorted by vote count."""
    items = entity.get("genres") or entity.get("tags") or []
    items = sorted(items, key=lambda g: g.get("count", 0), reverse=True)
    return [g["name"] for g in items[:limit]]


def find_release_group(artist_candidates, title, exact=False):
    """The best release group for this title by one of these artists, or None. With exact, its
    title must have the same words (a short guess like "II" mustn't settle for "(II) Remixes")."""
    for artist in artist_candidates:
        q = f'releasegroup:"{_lucene_escape(title)}" AND artist:"{_lucene_escape(artist)}"'
        data = mb_get("release-group", {"query": q, "limit": 5})
        for rg in (data or {}).get("release-groups", []):
            if exact and _tokens(rg.get("title", "")) != _tokens(title):
                continue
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


def search_terms(artist_raw, album_raw):
    """The (artist, album) the lookup searches for first, for showing the user before it runs;
    album is "" when the folder name has no title left (an artist-only lookup)."""
    candidates = clean_artist_candidates(artist_raw)
    title, _ = clean_album(album_raw, candidates)
    return candidates[0], (title_variants(title, candidates)[0] if title else "")


def lookup_facts(artist_raw, album_raw, terms=None):
    """Return a dict of facts from MusicBrainz, or None if nothing matched.

    terms: (artist, album) to search exactly as given, instead of the cleaned folder names and
    their variants; an empty album looks up the artist only.
    Raises MusicBrainzError when a search can't be made, so an outage isn't mistaken for "no match".
    """
    candidates = clean_artist_candidates(artist_raw)
    title, year = clean_album(album_raw, candidates)
    variants = title_variants(title, candidates) if title else []
    if terms:
        artist, title = (t.strip() for t in terms)
        candidates, variants = [artist], ([title] if title else [])

    facts = {}
    artist_id = None

    # 1. Try the specific album.
    rg_hit = None
    for i, variant in enumerate(variants):
        rg_hit = find_release_group(candidates, variant, exact=i > 0)
        if rg_hit:
            title = variant
            break
    if rg_hit:
        rg = mb_get_optional(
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
    a_hit = None
    if not artist_id:
        a_hit = find_artist(candidates)
        artist_id = a_hit["id"] if a_hit else None

    if artist_id:
        # The search hit has the basics (name, country, life span) if the full record won't load.
        a = mb_get_optional(f"artist/{artist_id}", {"inc": "genres+tags"}) or a_hit or {}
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
    return ask_claude(
        SYSTEM_PROMPT, "Facts:\n" + json.dumps(facts, indent=2, ensure_ascii=False), api_key)


def write_obscure_comment(artist_raw, album_raw, api_key=None, terms=None):
    """A cheeky one-liner about an album MusicBrainz doesn't know: from Claude if it can, else a
    canned line, so there's always a comment. Returns (comment, error from Claude or None)."""
    artist, title = (t.strip() for t in terms) if terms else search_terms(artist_raw, album_raw)
    names = {"artist": artist or artist_raw, "album": title or album_raw}
    comment, error = ask_claude(OBSCURE_PROMPT, json.dumps(names, ensure_ascii=False), api_key)
    if comment:
        return comment, None
    _log(f"Obscurity comment failed ({error}); using a canned one")
    return random.choice(OBSCURE_FALLBACKS), error


def ask_claude(system, user, api_key=None):
    """One Claude call with this system prompt and user message. Returns (text or None, error or None)."""
    key = api_key or get_env(ANTHROPIC_KEY)
    if not key:
        return None, f"{ANTHROPIC_KEY} is not set"

    body = {
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "output_config": {"effort": EFFORT},
        "system": system,
        "messages": [{"role": "user", "content": user}],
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

def describe(artist_raw, album_raw, use_llm=True, api_key=None, terms=None):
    """Look up facts and (optionally) generate a comment.

    terms: (artist, album) to search exactly as given (the user edited them); see lookup_facts().

    Returns {"facts": dict | None, "comment": str | None, "error": str | None}.
    If MusicBrainz finds nothing, the comment is a cheeky line about the album's obscurity
    (write_obscure_comment(), never None) and facts stays None. If MusicBrainz can't be reached,
    there is no comment and error says why (it might be a well-known album).
    """
    try:
        facts = lookup_facts(artist_raw, album_raw, terms)
    except MusicBrainzError as e:
        return {"facts": None, "comment": None, "error": str(e)}
    if facts is None:
        if not use_llm:
            return {"facts": None, "comment": None, "error": "no MusicBrainz match"}
        comment, _ = write_obscure_comment(artist_raw, album_raw, api_key, terms)
        return {"facts": None, "comment": comment, "error": None}
    if not use_llm:
        return {"facts": facts, "comment": None, "error": None}
    comment, error = write_comment(facts, api_key)
    return {"facts": facts, "comment": comment, "error": error}


def with_comment(message, comment):
    """The Discord message with the comment underneath as a block quote, prefixed with a robot and
    in quotation marks: > 🤖 "comment" (unchanged if there is none)."""
    lines = [line.strip() for line in comment.splitlines() if line.strip()] if comment else []
    if not lines:
        return message
    lines[0] = '🤖 "' + lines[0].lstrip('"“')  # don't double quotes Claude already added
    lines[-1] = lines[-1].rstrip('"”') + '"'
    quoted = "\n".join("> " + line for line in lines)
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
