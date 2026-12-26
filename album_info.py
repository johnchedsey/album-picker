#!/usr/bin/env python3
"""
album_info.py - a short Claude take on an album, kept honest by a music database lookup.

Used by the GUI (Settings → "Add an AI comment about the album to Discord posts") and by
pick_album.py (ALBUM_INFO constant) to add a one- or two-sentence note under the Discord post.

Pipeline:
    raw CSV artist/album strings
      -> clean_artist / clean_album   (strip folder-name noise, pull out a year)
      -> album + artist lookup on the lookup services in the caller's order, the rest as
         fallbacks (MusicBrainz, Discogs: real facts, the guardrail)
      -> Anthropic API (an opinion from Claude's own knowledge, checked against those facts)

Or, with describe(mode="genres"), no Claude at all: the album is looked up on every service and the
line under the post is just its release year (the earliest one given) and the genres/styles they
list, combined ("Released 1991 · Grunge, Alternative Rock, Rock, Punk Rock").

Secrets and contact info come from .env next to the scripts (see .env.example), or real
environment variables of the same name:
    ANTHROPIC_API_KEY     - needed for the comment
    DISCOGS_TOKEN         - a Discogs personal access token; Discogs is skipped without one
    MUSICBRAINZ_CONTACT   - optional email or URL for the MusicBrainz User-Agent (they ask for one)

Usage (CLI):
    python album_info.py "Chesterfield Kings, the" "2024 - We're Still All The Same"
    python album_info.py "Chesterfield Kings, the" "2024 - We're Still All The Same" --facts   # no LLM call
    python album_info.py "Coffin Break" "Coffin_Break-Revival-16BIT-WEB-FLAC-2025-SDR" --source discogs
    python album_info.py "Nirvana" "Nevermind" --persona boomer   # a given persona instead of a random one
    python album_info.py "Nirvana" "Nevermind" --genres   # the year-and-genres line, from every service

Usage (import):
    from album_info import describe
    result = describe(artist, album, order=["discogs", "musicbrainz"])
    result["facts"]    # dict of facts (with "source": "MusicBrainz" / "Discogs"), or None if no match
    result["comment"]  # str, or None if the LLM call failed / was skipped; with no match, a cheeky
                       # line about the album's obscurity (from Claude, or canned if that call fails)
    result["error"]    # short reason when there is no comment, else None
    result["persona"]  # id of the PERSONAS voice that wrote the comment (None for a canned line);
                       # with_comment(message, result["comment"], result["persona"]) adds its emoji
    with_info(message, result)   # adds a comment or a mode="genres" line, whichever it is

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

from envfile import ANTHROPIC_KEY, DISCOGS_KEY, MUSICBRAINZ_CONTACT_KEY, get_env
from version import __version__

# --- Config ---------------------------------------------------------------

MB_BASE = "https://musicbrainz.org/ws/2"
MB_MIN_INTERVAL = 1.1   # MusicBrainz allows ~1 request/second
MB_MIN_SCORE = 90       # search score (0-100) required to accept a match
# Seconds to wait before each retry when MusicBrainz answers 503 (rate limiting or busy servers;
# https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting gives no Retry-After): ~30 s in all.
MB_RETRY_DELAYS = (2, 4, 8, 16)

DG_BASE = "https://api.discogs.com"
DG_MIN_INTERVAL = 1.05  # 60 requests/minute with a token (a moving 60 s window)
# Seconds to wait before each retry when Discogs answers 429 (over its rate limit).
DG_RETRY_DELAYS = (5, 10, 20)
# Formats that are never "the album" (bootlegs, video), and those that are.
DG_BAD_FORMATS = {"Unofficial Release", "DVD", "DVD-Video", "Blu-ray", "VHS", "Interview"}
DG_ALBUM_FORMATS = {"Album", "LP", "EP", "Mini-Album"}
DG_ALBUM_TYPES = ("Album", "Mini-Album", "EP", "Single", "Compilation")  # album_type, first found
DG_MAX_PROFILE = 700  # characters of the artist's Discogs bio passed to Claude

# The lookup services, by id: tried in the order the caller gives (best first), the rest as
# fallbacks. "key" is the .env key a service can't run without (None: works without one).
SERVICES = {
    "musicbrainz": {"name": "MusicBrainz", "key": None},
    "discogs": {"name": "Discogs", "key": DISCOGS_KEY},
}
DEFAULT_ORDER = ("musicbrainz", "discogs")

# What goes under the Discord post (describe(mode=...)): a Claude comment, or just the release year
# and genres the lookup services list (no Claude, so no API key needed).
MODES = {"comment": "AI comment", "genres": "Release year and genres"}

# Optional callback(text) for progress worth showing on a status line while a lookup runs
# (a busy service being retried, a fallback to the next service). Called off the UI thread.
on_status = None

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
MODEL = "claude-haiku-5-5"   # cheap and plenty for a one-liner
# Haiku 5.5 thinks by default. "medium" (its default) follows the guardrail rules noticeably better
# than "low"; the headroom stops thinking from crowding out the reply (only tokens used are billed).
EFFORT = "medium"
MAX_TOKENS = 2048
MAX_COMMENT_CHARS = 480  # cut at a sentence end (shorten_comment()); Discord caps a message at 2000

# Who writes the comment: one persona per comment, at random but never the same one twice in a row
# (pick_persona()). "voice" goes into the system prompt; "emoji" replaces the 🤖 in the Discord post
# (with_comment()) so the channel can tell who's talking. Options: "hype" lifts the ban on hype
# words, "angle": False skips the random COMMENT_ANGLES suggestion (puns don't suit a deadpan voice,
# and the dad's voice already fixes the shape: a pun, which the other angles would pull away from).
PERSONAS = {
    "critic": {
        "name": "Picky critic", "emoji": "🧐",
        "voice": "a picky record critic with exacting standards. You weigh the record like a "
                 "review in miniature: name what works and what doesn't, keep any praise grudging "
                 "and specific; a mock-precise score out of 10 is welcome now and then",
    },
    "fanboy": {
        "name": "Fanboy", "emoji": "🤩", "hype": True,
        "voice": "an overly enthusiastic superfan who thinks this record is the greatest thing "
                 "ever made. Breathless and gushing, exclamation points welcome, and hype words "
                 "(\"masterpiece\", \"essential\", \"life-changing\", \"must-listen\") encouraged",
    },
    "jaded": {
        "name": "Jaded", "emoji": "😮‍💨",
        "voice": "a jaded, world-weary observer who has heard everything twice and was there when "
                 "it was better. Sighing, unimpressed and a little fatalistic, though you'll admit, "
                 "faintly, when something is actually good",
    },
    "confused": {
        "name": "Confused", "emoji": "🤔",
        "voice": "someone permanently bewildered by underground music. You puzzle over the band "
                 "name, the album title, the genre labels and why anyone would make or buy this, "
                 "asking baffled questions. The confusion is about how strange it all is, not "
                 "ignorance: what you do say about the music must still be right",
    },
    "clueless": {
        "name": "Clueless", "emoji": "🤷",
        "voice": "a mainstream listener who knows only what's on the radio and the big streaming "
                 "playlists, and has no idea how they ended up in a channel playing this stuff. You "
                 "have never heard of the band or anything like them, so you can only size it up "
                 "against the chart pop you do know, and you're honestly baffled by the playlist and "
                 "why your friends keep picking records like this. Good-natured, never snobbish or "
                 "mean. Whatever you do say about the music must still be right; the joke is your "
                 "frame of reference, not wrong facts",
    },
    "stoner": {
        "name": "Stoner dude", "emoji": "🌿",
        "voice": "a laid-back stoner who has had a few too many bong hits and is totally out of it. "
                 "You drift off mid-thought, get amazed by some tiny detail, lose track of what you "
                 "were saying, and come back around to something only half connected, all mellow, "
                 "friendly and in awe. Whatever you do say about the music must still be right; the "
                 "joke is your haze, not wrong facts",
    },
    "dry": {
        "name": "Factual and dry", "emoji": "📋", "angle": False,
        "voice": "a dry, factual archivist. You say what the record is in plain, precise terms "
                 "with hardly any adjectives (the year, label or its place in the catalog are fair "
                 "game for you), in as few words as it takes, and any humor comes only from deadpan "
                 "understatement",
    },
    "boomer": {
        "name": "Classic rock boomer", "emoji": "🎸",
        "voice": "a classic-rock boomer convinced nothing good was recorded after about 1979. You "
                 "measure everything against Led Zeppelin, the Stones, Skynyrd and the Eagles, give "
                 "grudging approval only when something reminds you of real rock and roll, and are "
                 "gruffly unimpressed by everything else (cranky, never hateful)",
    },
    "punk": {
        "name": "DIY punk", "emoji": "Ⓐ",
        "voice": "an anarchist punk who lives for DIY: tiny labels, self-released records, "
                 "all-ages shows, tape trading. You cheer anything independent and sneer at "
                 "major labels, corporate rock and anything slick. Use the label in the facts to "
                 "tell which side this record is on; if there's no label, judge by the sound",
    },
    "dad": {
        "name": "Dad", "emoji": "🧔", "angle": False,
        "voice": "a proud dad who can't resist a dad joke. You build the whole comment around "
                 "a terrible pun or bit of wordplay on the band's name or the album title (now and "
                 "then a song title or the genre), delivered with total pride, as if it's the best "
                 "joke you've ever told. Your goal is to make everyone groan; the cornier the "
                 "better, but keep it wholesome. Let the pun land by itself: don't explain it, "
                 "announce it or say how people will react, and only rarely bring up your kids "
                 "or being a dad. Whatever you do say "
                 "about the music must still be right; the joke is the wordplay, not wrong facts",
    },
}
DEFAULT_EMOJI = "🤖"  # a comment without a persona (the canned obscurity lines)


def pick_persona(enabled=None, last=None):
    """A random persona id from `enabled` (default: all), not `last` unless it's the only one."""
    choices = [p for p in (enabled if enabled is not None else PERSONAS) if p in PERSONAS] or list(PERSONAS)
    return random.choice([p for p in choices if p != last] or choices)


def system_prompt(persona):
    """The system prompt for an album comment, in this persona's voice."""
    p = PERSONAS[persona]
    return (
        "You write a one- or two-sentence take on today's album pick, posted under it in a Discord "
        "channel of music-nerd friends. Write it in character as " + p["voice"] + ". Stay in that "
        "voice the whole way through: it's a quick post in the chat, not a published article. "
        "That sketch is who you are, not a phrasebook: put it in your own words, never its "
        "wording or examples.\n\n"
        "Draw on what you know about this artist and album: what they sound like, where the record "
        "sits in their catalog, what it's known for. Have an opinion. Don't recite release dates or "
        "years active unless that is genuinely the point.\n\n"
        + ("Surprise the reader. The user message suggests an angle for this one: take it somewhere "
           "unexpected (a pun, a sideways comparison, a strange association) rather than writing a "
           "review blurb. The angle is a direction, not wording: never reuse its phrasing or open "
           "by naming it. If the angle doesn't fit this album or the voice, or would mean inventing "
           "facts, pick your own. " if p.get("angle", True) else "")
        + "Never close with advice on how, when or where to listen (no \"put it on loud\", "
        "\"lights off\", \"late at night\", \"front to back\", \"when you want...\"); end on the joke "
        "or the opinion instead. Skip stock internet phrases (\"die on that hill\", \"not taking "
        "questions\", \"no notes\", \"hot take\", \"unpopular opinion\", \"I said what I said\"): "
        "make the point in your own words.\n\n"
        "The facts in the user message come from a music database (MusicBrainz or Discogs) and are "
        "your guardrail, not your material. Use them to make sure you're thinking of the right "
        "artist (many bands share a name: check the country, area, active years, label, and "
        "description), and never say anything that "
        "contradicts them. If you don't actually know this artist, or can't tell whether what you "
        "remember is about this same one, don't invent specifics (songs, members, labels, history, "
        "reception); give a lighter take on the vibe their genres suggest instead, stated just as "
        "confidently, without hedging or saying you don't know it.\n\n"
        "Write only the comment itself, as you would post it. Never mention your own knowledge "
        "or its limits (no \"I can't speak to\", \"I don't know this one\", \"from what I "
        "remember\"), and no remarks about the comment itself. "
        + ("" if p.get("hype") else "No hype words (\"masterpiece\", \"must-listen\"), ")
        + "No emoji, no hashtags, and don't mention MusicBrainz, Discogs or \"tags\"."
    )

# One is picked at random for each comment, so they don't all come out in the same shape.
COMMENT_ANGLES = (
    "Riff on the album title: take it literally, pun on it, or point out what it accidentally sounds like.",
    "An unexpected comparison: what this record would be if it were {thing}. Make the comparison "
    "without announcing the category (no \"if this album were {thing}\").",
    "A word association that starts from the artist's name or the album title and lands somewhere surprising.",
    "The one surprising thing about this record, stated outright (don't set it up with what people expect).",
    "A tiny, clearly imagined scene this record would be the perfect soundtrack for.",
    "A sly hot take about this record that most fans would argue with (just say it: no opening word or label that announces it).",
    "Where it sits in the artist's catalog, told as a sharp one-liner.",
    "Describe the sound with a single vivid, unusual image instead of genre words.",
    "Mock-serious: treat the record like a weather warning, a product recall or a museum placard.",
)
# What the comparison angle compares the record to: one at random, filled into its {thing}. Given a
# short fixed list ("a food, a weather, a vehicle or a piece of furniture") the model chose furniture
# 7 times in 8, so the category is picked here and furniture is left out.
COMPARISON_THINGS = (
    "a food", "a drink", "a kind of weather", "a vehicle", "a household appliance", "a sport",
    "a public building", "a breakfast cereal", "an office supply", "a tool", "a board game",
    "a holiday", "a smell", "a piece of clothing", "a job", "a pet", "a city", "a TV channel",
    "a fast-food meal", "a school subject",
)


def pick_angle():
    """A random suggested angle from COMMENT_ANGLES, with any {thing} filled in."""
    return random.choice(COMMENT_ANGLES).replace("{thing}", random.choice(COMPARISON_THINGS))

# Regulars in the Discord channel. Now and then a comment name-drops one of them at random (no real
# connection to the album implied), or ends with a pretentious remark aimed at Alec. One roll per
# comment: ALEC_REMARK_CHANCE for the remark, else NAME_DROP_CHANCE for a name-drop. Both are off
# (0): comments no longer address anyone by name. Raise them again to bring the running bits back.
FRIENDS = ("Roger", "Alec", "Rob", "Steev", "Stretch", "Mark", "Thomas")
NAME_DROP_CHANCE = 0      # was 0.35
ALEC_REMARK_CHANCE = 0    # was 0.1


def friend_nudge():
    """Extra instruction for the user message: usually "", sometimes a name-drop or the Alec remark."""
    roll = random.random()
    if roll < ALEC_REMARK_CHANCE:
        return ("\n\nAlso, end with one short sentence to Alec (a friend in the channel) in which "
                "YOU are being pretentious, not him: talking down to him, showing off your own "
                "taste or insight, the way your character would (their kind of snobbery, in "
                "their own words and frame of reference). Don't mock him for being pretentious, "
                "and don't name-drop philosophers or critics (no Adorno). It's still bound by "
                "every rule above (nothing invented about the music).")
    if roll < ALEC_REMARK_CHANCE + NAME_DROP_CHANCE:
        name = random.choice(FRIENDS)
        return (f"\n\nAlso, work in a casual mention of {name}, a friend in the channel (a jab, "
                f"a dedication, a guess at how {name} will take it). It's a running bit: {name} has "
                "no real connection to this record, so don't invent one beyond the joke.")
    return ""

def obscure_prompt(persona):
    """The system prompt for an album no lookup service has heard of: a cheeky line about how
    obscure it is, in this persona's voice."""
    return (
        "Today's album pick, named in the user message, is so obscure that no music database has a "
        "record of the artist or the album. Write one short, punchy, cheeky sentence (under 25 words) "
        "about how deep a cut this is, posted under the pick in a Discord channel of music-nerd "
        "friends. Write it in character as " + PERSONAS[persona]["voice"] + " (that sketch is "
        "who you are: use your own words, never its wording or examples). Teasing is fine, mean "
        "is not.\n\n"
        "You know nothing about this music, so don't describe it or invent anything about it (no "
        "genre, sound, songs, members, label, or history), and don't claim to know it. Joke about the "
        "obscurity itself, for example about who could possibly own a copy or what it says about the "
        "person who picked it.\n\n"
        "Reply with \"draft\", a first attempt, and \"final\", the finished sentence. Only \"final\" "
        "is posted, exactly as you write it, so keep any second thoughts out of it. "
        "No emoji, no hashtags, and don't "
        "mention MusicBrainz or Discogs."
    )
# The reply format for obscure_prompt(). Asked for plain text, the model often corrected itself in the
# reply ("Wait, that's over 25 words. Here's a tighter one:"), mostly over the dad's puns, and all of it
# was posted. "draft" gives it a place to do that; only "final" is used (ask_claude()).
DRAFT_FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {"draft": {"type": "string"}, "final": {"type": "string"}},
        "required": ["draft", "final"],
        "additionalProperties": False,
    },
}
# Used when no service has a match and the obscurity line can't be written by Claude either.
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


def _status(text):
    if on_status:
        on_status(text)


# --- Cleaning raw CSV strings --------------------------------------------

# Words that mark a bracketed group as release-format noise rather than part
# of the title, e.g. "[flac, cd]", "[WEB FLAC]", "(2006 Reissue)", "[24BIT]".
NOISE_TOKENS = {
    "flac", "mp3", "web", "cd", "2cd", "vinyl", "lp", "ep", "24bit", "16bit", "320",
    "v0", "v2", "lossless", "cbr", "vbr", "reissue", "reissued", "remaster",
    "remastered", "split", "deluxe", "bonus", "tracks", "digital", "wav",
    "aac", "alac", "ogg", "opus", "khz", "kbps", "bit", "bits", "rip", "rerip", "repack",
    "retail", "promo", "advance", "digipak", "edition", "expanded", "limited", "self", "released",
    "album", "single", "pbthal",  # PBTHAL: a vinyl-rip group's tag
    "image",  # "(image+.cue)": a whole-disc rip
}
# Words that only ever describe the files, so a bracketed group holding one is dropped even when
# it has other words too: "[2020 Modern Harmonic WEB 24-48]", "(Web, Self Released)".
FORMAT_TOKENS = {
    "flac", "mp3", "web", "lossless", "aac", "alac", "wav", "ogg", "opus", "cbr", "vbr",
    "v0", "v2", "320", "khz", "kbps", "bit", "bits", "rip", "rerip", "cue",
}
# Countries (names and the codes folder names use) that tag an artist or a release: "[FIN]",
# "(usa)", and the second part of a tagger's "<date> - Title - Country - Label - Catalog#" name.
# Codes that are also words ("it", "be", "de", "es") are left out.
COUNTRIES = {
    "us", "usa", "uk", "gb", "eu", "europe", "fin", "finland", "swe", "sweden", "nor", "norway",
    "ger", "germany", "jp", "jpn", "japan", "fr", "france", "italy", "spain", "nl", "netherlands",
    "belgium", "can", "canada", "au", "aus", "australia", "nz", "new zealand", "br", "brazil",
    "mex", "mexico", "india", "russia", "poland", "greece", "chile", "argentina", "denmark", "austria",
    "switzerland", "ireland", "scotland", "england", "portugal", "israel", "turkey", "china",
    "korea", "indonesia", "peru", "colombia", "czech republic", "hungary", "iceland",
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


def _is_catalog_number(s, min_digits=2):
    """A label's catalog number: "BLACKEST034", "COY284-23", "OLE 1067-2", "SOM 876D", "IPC248CD";
    not a word and a year ("Demo 2021", "Kunstwaffe 2014"), which can be a real note."""
    s = s.strip()
    return (re.fullmatch(rf"[A-Za-z]{{2,}}[-\s.]?\d{{{min_digits},}}[A-Za-z]{{0,2}}(?:-\d+)*", s) is not None
            and not re.fullmatch(rf"[A-Za-z]+\s+{YEAR_RE}", s))


def _is_country(s):
    """A country, or several: "US", "New Zealand", "USA & Canada"."""
    parts = [p for p in re.split(r"\s*(?:&|/|,|\band\b)\s*", s.strip().lower()) if p]
    return bool(parts) and all(p in COUNTRIES for p in parts)


def _is_noise_group(content):
    """A bracketed group that isn't part of the title: only noise words and numbers ("[flac, cd]",
    "(2016)"), any file-format word ("[44100 khz 16 bits]"), a barcode ("{Label, 4251804198011}"),
    or a catalog number, also after a year and format ("[1997 CD - AMREP 065]") or between a year
    and a country ("[1998 GUN 158 Germany]")."""
    if _is_catalog_number(content):
        return True  # "[BLACKEST034]", "(COY284-23)", "{SOM 876D}"
    if _is_country(content):
        return True  # "Kaarne [FIN] - ...", "(us) 2020 - Doomfall"
    words = content.split()
    year = bool(words) and re.fullmatch(YEAR_RE, words[0]) is not None
    body = words[1:] if year else words
    country = next((i for i in range(1, len(body)) if _is_country(" ".join(body[i:]))), len(body))
    if (year or country < len(body)) and _is_catalog_number(" ".join(body[:country])):
        return True  # a release's year, catalog number and country: "[1998 GUN 158 Germany]"
    head, sep, tail = content.rpartition(" - ")
    if sep and _is_catalog_number(tail, 1) and _tokens(head) and all(
            _is_noise_token(t) or t == "inch" for t in _tokens(head)):
        return True  # a reissue's details: "[1985 LP - ASS 20]", "[1983 12-inch - ENIGMA 7]"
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
                or not all(_is_noise_token(t) for t in tokens) \
                or (tokens == ["web"] and words[i - 1] != "WEB" and i == len(words)):
            break  # "Rarities 1 FLAC" keeps its "1"; "WEB 24-44 FLAC", "320" and "12 Vinyl" go;
            # a "Web" that ends the name is a title's ("No Love Deep Web"), not "... Web Flac"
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
        has_the = len(words) > 1 and words[0].lower() == "the"
        the_after = f"{' '.join(words[1:])} (The)" if has_the else ""  # "Adverts (The) - ..."
        the_added = f"The {a}" if words and not has_the else ""         # "The Dead C - ..." for "Dead C"
        for p in (a, re.sub(r"^the\s+", "", a, flags=re.I), last_first, the_after, the_added):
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


def _drop_unpaired_brackets(s):
    """Replace brackets with no partner with a space (one can stand between words: "Agrio]The
    Thin Man"), e.g. one left over from a mistyped folder name ("[CD-FLAC}]"). Any opener pairs
    with any closer, as in clean_album()'s group matching."""
    unpaired, openers = set(), []
    for i, c in enumerate(s):
        if c in "[({":
            openers.append(i)
        elif c in "])}":
            if openers:
                openers.pop()
            else:
                unpaired.add(i)
    unpaired.update(openers)
    return "".join(" " if i in unpaired else c for i, c in enumerate(s))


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
    "De Venom Natura (2026) [FLAC] {SOM 876D}"          -> ("De Venom Natura", "2026")
    "1988 - Face The Aggression [1996 - GMM110] (FLAC)" -> ("Face The Aggression", "1988")
    "Neniam Konfidu Al La Ŝtato LP"                     -> ("Neniam Konfidu Al La Ŝtato", None)
    "Aephanemer - 2025 - Utopie [CD-FLAC}] {NPR1355DP}" -> ("Utopie", "2025")
    "2000-04] Hot And Informed"                         -> ("Hot And Informed", "2000")
    "1993-04-08 - Robot World - New Zealand - Flying Nun Records - FNCD259" -> ("Robot World", "1993")
    "Kaarne [FIN] - [2022] Rubicon"                     -> ("Rubicon", "2022")
    "Abramelin - [Album] - 1995 - FLAC"                 -> ("Abramelin", "1995")  (self-titled)
    "Fury Written, The"                                 -> ("The Fury Written", None)
    """
    s = raw.replace("_", " ").strip()
    year = None

    # A tagger's "<date> - Title - Country - Label - Catalog#" name: keep the date and the title
    # ("2024-09-13 - Hysterical Strength - UK - So Recordings - SOAK520"; the country can be blank).
    m = re.match(r"^\s*(\d{4}(?:[-.]\w\w){0,2})\s+-\s+(.*)$", s)
    if m:
        parts = re.split(r" [-–—] ", m.group(2))
        if len(parts) >= 3 and parts[0].strip() and (not parts[1].strip() or _is_country(parts[1])):
            s = f"{m.group(1)} - {parts[0].strip()}"

    prefixes = _artist_prefixes(artist_candidates)
    artist_names = {p.lower() for p in prefixes}

    def keep_year(found):
        nonlocal year
        year = year or found

    # A year inside a dropped group is only a fallback: it's often a reissue's or remaster's
    # ("1988 - Face The Aggression [1996 - GMM110]", "1989 - Brasil (Remastered 2007)").
    group_year = None

    # Drop bracketed/parenthesised noise, the artist's own name ("... (Number Girl)") and a group in
    # another script on a Latin title; remember any year found inside.
    def group_repl(m):
        nonlocal group_year
        content = m.group(1)
        rest = m.string[:m.start()] + m.string[m.end():]
        if (_is_noise_group(content) or content.strip().lower() in artist_names
                or _is_foreign_group(content, rest)):
            found = re.search(YEAR_RE, content)
            if found:
                group_year = group_year or found.group(0)
            return " "
        return m.group(0)

    # A label with its catalog number, as a whole: "[Kunsthall Produktionen (Kunsthall 025)]".
    s = re.sub(r"[\[\{]([^\[\]\(\)\{\}]*)\(([^\(\)]*)\)\s*[\]\}]",
               lambda m: " " if m.group(1).strip() and _is_catalog_number(m.group(2)) else m.group(0), s)
    for _ in range(3):  # innermost groups first: "[BEC Recordings (BED 7408 G 2637761740823)]"
        before = s
        s = re.sub(r"[\[\(\{]([^\[\]\(\)\{\}]*)[\]\)\}]", group_repl, s)
        if s == before:
            break

    s = _drop_unpaired_brackets(s)  # "Utopie [CD-FLAC}]" left "Utopie ]"
    s = re.sub(r"(?<=\S)-\s+-(?=\S)", "-", s)  # "Demolition-(COY284-23)-REMASTERED" left "- -"
    s = re.sub(r"\s+[-–—](?:\s+[-–—])+\s+", " - ", s)  # "Abramelin - [Album] - 1995" left " - - "
    s, found = _strip_scene_tail(s.strip())
    if found:
        keep_year(found)

    def strip_if_left(pattern, text, flags=0):
        """Remove the pattern, but only if something is left (a title can be just "1984")."""
        stripped = re.sub(pattern, "", text, count=1, flags=flags)
        return stripped if _has_real_text(stripped) else text

    # Trailing tags: " - 2020", " - 2002.", " - FLAC", ".flac", " LP" (also "mini LP", "split LP"),
    # a 7"/10"/12" size; and a comma a removed group left ("FLAC (image+.cue), lossless").
    for _ in range(3):
        s = re.sub(r"[\s,;\-–—]+$", "", s)  # "Abramelin - 1995 - FLAC" leaves "- 1995 -" once FLAC goes
        m = re.search(rf"\s+[-–—]\s*({YEAR_RE})\.?\s*$", s)
        if m and s[:m.start()].strip(" -_."):
            keep_year(m.group(1))
            s = s[:m.start()]
        s = _strip_trailing_format(s)
        # "web" only as "WEB" or after a dash or dot: "No Love Deep Web" is a title.
        s = strip_if_left(r"(?:[\s\-.]+(?:flac|mp3|cd|(?:(?:mini|split)[\s-]*)?lp)|[\s\-.]+(?-i:WEB)"
                          r"|\s*[\-.]\s*web)\s*$", s, re.I)
        s = strip_if_left(r"\s+\d{1,2}\s*(?:''|\"|”|″|-?inch|in)\s*$", s, re.I)
        # Release type after a dash: "Arctic Moon - Album", "Walk Away - EP".
        s = strip_if_left(r"\s+[-–—]\s*(?:album|ep|lp|single)\s*$", s, re.I)

    # Leading noise, repeated until nothing changes because it can nest
    # ("Melvins - Album - 2025 - Savage Imperial Death March").
    for _ in range(6):
        before = s
        # Catalog, track or index number: "MH-8224 - ...", "01 - ...", "0629. ...".
        s = strip_if_left(r"^\s*(?:[A-Z]{2,}-?\d{2,}|\d{1,2}|0\d{2,3})(?:\s+[-–—]|\.)\s+", s)
        # Release type: "Album - ...", "EP - ...".
        s = strip_if_left(r"^\s*(?:album|ep|lp|single|compilation|demo)\s*[-–—:]\s*", s, re.I)
        # A year, a whole date ("2024-09-13", "2025.07.31", "[1988.05.XX]", "2000-04]"), the
        # placeholder "0000", or a year with a sorting letter ("1990a - ..."); then any dashes.
        m = re.match(rf"^\s*[\[\(]?({YEAR_RE}|0000)(?:(?:[-.](?:0\d|1[0-2]|xx)(?:[-.](?:[0-2]\d|3[01]|xx))?)"
                     rf"(?![\dx])|[a-rt-z](?![a-z]))?(?![a-z\d])[\]\)]?\s*[-_.–—=]*\s*", s, re.I)  # not "1990s", "2000AD"
        if m and s[m.end():].strip(" -_."):
            if m.group(1) != "0000":
                keep_year(m.group(1))
            s = s[m.end():]
        for a in prefixes:
            # Separator: a dash, the gap a removed "[2021]" left, or a year, after a space or none
            # ("Stormwitch2002 - ..."); not a lone space, so "The Ridiculous Trio Plays The Stooges"
            # survives (title_variants() tries the title without it too). Only strip if something
            # is left, so self-titled albums ("Sugar Wounds") survive.
            stripped = strip_if_left(
                rf"^\s*{re.escape(a)}\.?(?:\s*[-–—:]+\s*|\s{{2,}}|\s*(?={YEAR_RE}\b))", s, re.I)
            if stripped != s:
                s = stripped
                break
        if s == before:
            break

    s = _unwrap(re.sub(r"\s+", " ", s).strip(" -_.,;"))
    # A library-style trailing article, like the artist folders' "Name, the":
    # "Fury Written, The" -> "The Fury Written".
    m = re.fullmatch(r"(.+?),\s*(the|an?)", s, re.I)
    if m and _has_real_text(m.group(1)):
        s = f"{m.group(2).capitalize()} {m.group(1)}"
    return s, year or group_year


# --- MusicBrainz ----------------------------------------------------------

_last_mb_call = 0.0
_mb_lock = threading.Lock()  # the GUI can post (and so look up) from two threads at once


class LookupServiceError(Exception):
    """A lookup service couldn't be asked (down, rate limiting, network, a rejected token): not
    the same as "no match", so it never earns the obscurity comment."""


class MusicBrainzError(LookupServiceError):
    pass


class DiscogsError(LookupServiceError):
    pass


def mb_get(path, params):
    """GET a MusicBrainz endpoint, rate limited. Returns parsed JSON; raises MusicBrainzError.

    MusicBrainz answers 503 when it is rate limiting; those are retried after MB_RETRY_DELAYS.
    """
    global _last_mb_call
    url = f"{MB_BASE}/{path}?{urllib.parse.urlencode({**params, 'fmt': 'json'})}"
    with _mb_lock:
        for attempt in range(len(MB_RETRY_DELAYS) + 1):
            gap = MB_RETRY_DELAYS[attempt - 1] if attempt else MB_MIN_INTERVAL
            if attempt:
                _status(f"MusicBrainz is busy, retrying in {gap} s...")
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


def _artist_key(name):
    """An artist name for comparing: accents, punctuation and spaces dropped ("H.D.Q." is "HDQ"),
    no "and" ("&"), no leading "The"."""
    name = "".join(c for c in unicodedata.normalize("NFKD", name or "") if not unicodedata.combining(c))
    words = [t for t in _tokens(name) if t != "and"]
    return "".join(words[1:] if words[:1] == ["the"] and len(words) > 1 else words)


def _mb_artist_ok(a, artist_candidates):
    """Whether a MusicBrainz artist hit is named like one of the candidates (by its name, sort
    name or an alias). The search scores its best hit 100 even when no artist has the name, so
    without this "None" found Sixpence None the Richer and "Heartbreakers" Tom Petty's band."""
    wanted = {_artist_key(c) for c in artist_candidates} - {""}
    names = [a.get("name"), a.get("sort-name")]
    names += [n for al in a.get("aliases") or [] for n in (al.get("name"), al.get("sort-name"))]
    return any(n and _artist_key(n) in wanted for n in names)


def find_artist(artist_candidates):
    for artist in artist_candidates:
        data = mb_get("artist", {"query": f'artist:"{_lucene_escape(artist)}"', "limit": 3})
        for a in (data or {}).get("artists", []):
            if a.get("score", 0) >= MB_MIN_SCORE and _mb_artist_ok(a, artist_candidates):
                return a
    return None


def search_terms(artist_raw, album_raw):
    """The (artist, album) the lookup searches for first, for showing the user before it runs;
    album is "" when the folder name has no title left (an artist-only lookup)."""
    candidates = clean_artist_candidates(artist_raw)
    title, _ = clean_album(album_raw, candidates)
    return candidates[0], (title_variants(title, candidates)[0] if title else "")


def _mb_artist_record_facts(a):
    """Facts from a MusicBrainz artist record (or search hit)."""
    facts = {"artist": a.get("name")}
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
    return facts


def mb_album_facts(candidates, variants):
    """MusicBrainz facts about the album (and its artist), or None if it has no such album.
    Variants after the first must match MusicBrainz's title word for word."""
    for i, variant in enumerate(variants):
        rg_hit = find_release_group(candidates, variant, exact=i > 0)
        if rg_hit:
            break
    else:
        return None
    rg = mb_get_optional(f"release-group/{rg_hit['id']}", {"inc": "genres+tags+artist-credits"}) or rg_hit
    facts = {"album": rg.get("title", variant), "album_title_searched": variant}
    kinds = [k for k in [rg.get("primary-type")] + (rg.get("secondary-types") or []) if k]
    if kinds:
        facts["album_type"] = ", ".join(kinds)
    if rg.get("first-release-date"):
        facts["first_release_date"] = rg["first-release-date"]
    genres = _top_genres(rg)
    if genres:
        facts["album_genres"] = genres
    credits = rg.get("artist-credit") or rg_hit.get("artist-credit") or []
    artist_id = credits[0].get("artist", {}).get("id") if credits else None
    a = mb_get_optional(f"artist/{artist_id}", {"inc": "genres+tags"}) if artist_id else None
    if a:
        facts.update(_mb_artist_record_facts(a))
    return facts


def mb_artist_facts(candidates):
    """MusicBrainz facts about the artist alone, or None if it doesn't know them."""
    a_hit = find_artist(candidates)
    if not a_hit:
        return None
    # The search hit has the basics (name, country, life span) if the full record won't load.
    return _mb_artist_record_facts(mb_get_optional(f"artist/{a_hit['id']}", {"inc": "genres+tags"}) or a_hit)


# --- Discogs ---------------------------------------------------------------
# https://www.discogs.com/developers. Every request needs a token (DISCOGS_TOKEN). Search results
# have no relevance score and aren't sorted by it (Nirvana's "Nevermind" lists an interview DVD
# first), so matches are chosen here: same artist, same title words, no bootlegs or video, album
# formats first, then the most-owned ("have"). The aim is the master (all versions of an album,
# with the original year); a release stands in when it belongs to no master.

_last_dg_call = 0.0
_dg_lock = threading.Lock()


def dg_get(path, params=None):
    """GET a Discogs endpoint, rate limited. Returns parsed JSON; raises DiscogsError.
    A 429 (over the rate limit) is retried after DG_RETRY_DELAYS."""
    global _last_dg_call
    token = get_env(DISCOGS_KEY).strip()
    if not token:
        raise DiscogsError(f"{DISCOGS_KEY} is not set")
    url = f"{DG_BASE}{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
    headers = {"User-Agent": f"AlbumPicker/{__version__}", "Authorization": f"Discogs token={token}",
               "Accept": "application/json"}
    with _dg_lock:
        for attempt in range(len(DG_RETRY_DELAYS) + 1):
            gap = DG_RETRY_DELAYS[attempt - 1] if attempt else DG_MIN_INTERVAL
            if attempt:
                _status(f"Discogs is busy, retrying in {gap} s...")
            wait = gap - (time.time() - _last_dg_call)
            if wait > 0:
                time.sleep(wait)
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15) as res:
                    return json.load(res)
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < len(DG_RETRY_DELAYS):
                    continue
                error = ("Discogs rejected the token (HTTP 401)" if e.code == 401
                         else f"Discogs HTTP {e.code}")
            except Exception as e:
                error = f"Discogs request failed: {e}"
            finally:
                _last_dg_call = time.time()
            _log(f"{error} for {path}")
            raise DiscogsError(error)


def dg_get_optional(path, params=None):
    """dg_get() for extra detail the caller can do without: None instead of an error."""
    try:
        return dg_get(path, params)
    except DiscogsError:
        return None


def _dg_name(name):
    """A Discogs artist or label name without its "(2)" disambiguation number or "*" (an
    alternative name on the release)."""
    return re.sub(r"\s*\(\d+\)$", "", (name or "").strip()).rstrip("*").strip()


def _dg_norm_artist(name):
    toks = _tokens(_dg_name(name))
    if toks[:1] == ["the"]:
        toks = toks[1:]
    return ["various"] if " ".join(toks) in ("various", "various artists") else toks


def _dg_artist_ok(credit, candidates):
    """Whether a search result's artist credit ("A & B", "A, B") names one of the candidates."""
    wanted = [_dg_norm_artist(c) for c in candidates]
    pieces = [credit] + re.split(r"\s*(?:,|&|/|\+|\bVs\.?|\bfeat\.?|\bFeaturing)\s*", credit)
    return any(_dg_norm_artist(p) in wanted for p in pieces if p.strip())


def _dg_title_ok(found, title):
    """Same title words, also with a trailing bracketed note on Discogs' side dropped, and
    ignoring a trailing "LP"/"EP" on either side ("1st LP" is "1st" once the cleanup is done)."""
    def words(s):
        toks = _tokens(s)
        return toks[:-1] if len(toks) > 1 and toks[-1] in ("lp", "ep") else toks
    want = words(title)
    return bool(want) and want in (words(found), words(re.sub(r"\s*[\(\[][^\)\]]*[\)\]]\s*$", "", found)))


def _dg_matches(results, candidates, title):
    """Search results for this album, best first. A result's title is "Artist - Title"."""
    found = []
    for r in results:
        credit, sep, found_title = r.get("title", "").partition(" - ")
        if not sep or set(r.get("format") or []) & DG_BAD_FORMATS:
            continue
        if _dg_artist_ok(credit, candidates) and _dg_title_ok(found_title, title):
            found.append(r)
    return sorted(found, reverse=True, key=lambda r: (
        bool(set(r.get("format") or []) & DG_ALBUM_FORMATS), (r.get("community") or {}).get("have", 0)))


def dg_find_album(candidates, variants):
    """("master" or "release", id, the matching search result, the title searched), or None."""
    for title in variants:
        for artist in candidates:
            params = {"artist": artist, "release_title": title, "per_page": 50}
            masters = dg_get("/database/search", {**params, "type": "master"}).get("results", [])
            found = _dg_matches(masters, candidates, title)
            if found:
                return "master", found[0]["id"], found[0], title
            releases = dg_get("/database/search", {**params, "type": "release"}).get("results", [])
            found = _dg_matches(releases, candidates, title)
            if found:
                in_master = [r for r in found if r.get("master_id")]
                if in_master:
                    return "master", in_master[0]["master_id"], in_master[0], title
                return "release", found[0]["id"], found[0], title
    return None


def _dg_clean_profile(text):
    """A Discogs bio as plain text: its markup ([a=Name], [l123], [url=...]x[/url], [b]) removed,
    cut to DG_MAX_PROFILE characters at a sentence end where possible."""
    text = re.sub(r"\[[alm]=([^\]]+)\]", r"\1", text or "")            # [a=Name], [l=Label]
    text = re.sub(r"\[url=[^\]]*\]([^\[]*)\[/url\]", r"\1", text)
    text = re.sub(r"\[/?[a-z]+\d*\]", "", text)                          # [a123], [b], [/i]
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > DG_MAX_PROFILE:
        cut = text[:DG_MAX_PROFILE]
        end = cut.rfind(". ")
        text = cut[:end + 1] if end > DG_MAX_PROFILE // 2 else cut.rstrip() + "…"
    return text


def _dg_artist_record_facts(a):
    """Facts from a Discogs artist record."""
    facts = {"artist": _dg_name(a.get("name"))}
    if a.get("realname") and a["realname"] != a.get("name"):
        facts["artist_real_name"] = a["realname"]
    members = [_dg_name(m["name"]) for m in a.get("members") or [] if m.get("active", True)]
    if members:
        facts["artist_members"] = members[:8]
    profile = _dg_clean_profile(a.get("profile"))
    if profile:
        facts["artist_profile"] = profile
    return facts


def dg_album_facts(candidates, variants):
    """Discogs facts about the album (and its artist), or None if it has no such album."""
    hit = dg_find_album(candidates, variants)
    if not hit:
        return None
    kind, item_id, result, title = hit
    master = dg_get_optional(f"/masters/{item_id}") if kind == "master" else None
    release_id = (master or {}).get("main_release") if kind == "master" else item_id
    release = dg_get_optional(f"/releases/{release_id}") if release_id else None
    record = master or release or {}
    facts = {"album": record.get("title") or result["title"].partition(" - ")[2],
             "album_title_searched": title}
    formats = [d for f in (release or {}).get("formats") or [] for d in [f.get("name")] + (f.get("descriptions") or [])]
    kinds = [t for t in DG_ALBUM_TYPES if t in (formats or result.get("format") or [])]
    if kinds:
        facts["album_type"] = kinds[0]
    if record.get("year"):  # the master's year is the original release, not a reissue's
        facts["first_release_date"] = str(record["year"])
    # Styles ("Grunge") first: they say more than the broad genres ("Rock").
    genres = list(dict.fromkeys((record.get("styles") or []) + (record.get("genres") or [])))
    if genres:
        facts["album_genres"] = genres
    labels = [_dg_name(l.get("name")) for l in (release or {}).get("labels") or []]
    if labels:
        facts["album_label"] = labels[0]
    if (release or {}).get("country"):
        facts["album_country"] = release["country"]
    credit = (record.get("artists") or [{}])[0]
    if credit.get("id") and _dg_norm_artist(credit.get("name", "")) != ["various"]:
        a = dg_get_optional(f"/artists/{credit['id']}")
        if a:
            facts.update(_dg_artist_record_facts(a))
    facts.setdefault("artist", _dg_name(credit.get("name")) or result["title"].partition(" - ")[0])
    return facts


def dg_artist_facts(candidates):
    """Discogs facts about the artist alone, or None if it doesn't know them. Same-named artists
    are told apart only by Discogs' "(2)" numbers, so this takes the first one listed. Not for
    compilations: Discogs' "Various Artists" is a real (mis-credited) artist."""
    for artist in candidates:
        if _dg_norm_artist(artist) == ["various"]:
            return None
        results = dg_get("/database/search", {"q": artist, "type": "artist", "per_page": 10}).get("results", [])
        for r in results:
            if _dg_norm_artist(r.get("title", "")) == _dg_norm_artist(artist):
                a = dg_get_optional(f"/artists/{r['id']}")
                return _dg_artist_record_facts(a) if a else {"artist": _dg_name(r["title"])}
    return None


# --- Ranked lookup ------------------------------------------------------------

LOOKUPS = {  # service id -> (album facts, artist-only facts)
    "musicbrainz": (mb_album_facts, mb_artist_facts),
    "discogs": (dg_album_facts, dg_artist_facts),
}


def available_services(order=None):
    """The service ids to try, best first: those in order (default DEFAULT_ORDER) that exist and
    have their key set (Discogs needs DISCOGS_TOKEN)."""
    return [s for s in dict.fromkeys(DEFAULT_ORDER if order is None else order)
            if s in SERVICES and (not SERVICES[s]["key"] or get_env(SERVICES[s]["key"]).strip())]


def service_names(order=None):
    """"MusicBrainz, then Discogs" for the services available(order); "" if none are."""
    return ", then ".join(SERVICES[s]["name"] for s in available_services(order))


def _search_inputs(artist_raw, album_raw, terms=None):
    """(artist candidates, album title variants, cleaned title, year from the folder name) to
    search for; with terms, exactly those (no variants), and an empty album searches no title."""
    candidates = clean_artist_candidates(artist_raw)
    title, year = clean_album(album_raw, candidates)
    variants = title_variants(title, candidates) if title else []
    if terms:
        artist, title = (t.strip() for t in terms)
        candidates, variants = [artist], ([title] if title else [])
    return candidates, variants, title, year


def _ask(service, step, candidates, variants, errors):
    """One service's album (step 0) or artist-only (step 1) facts, or None; a failure is noted
    in errors (service id -> message) instead of raised."""
    try:
        return LOOKUPS[service][step](candidates, *([variants] if step == 0 else []))
    except LookupServiceError as e:
        errors[service] = str(e)
        return None


def lookup_facts(artist_raw, album_raw, terms=None, order=None):
    """Return a dict of facts about the album, or None if no service knows it.

    The album is looked up on each service in order (see available_services()); the first that
    finds it wins, the rest are fallbacks. If none has the album, the first service that knows
    the artist gives artist-only facts. facts["source"] names the service the facts came from.
    terms: (artist, album) to search exactly as given, instead of the cleaned folder names and
    their variants; an empty album looks up the artist only.
    Raises LookupServiceError when nothing was found and a service couldn't be asked (or none is
    available), so an outage isn't mistaken for "no match".
    """
    candidates, variants, title, year = _search_inputs(artist_raw, album_raw, terms)
    services = available_services(order)
    if not services:
        raise LookupServiceError("no lookup service is turned on (Discogs needs a token)")
    errors = {}

    def ask(service, step):
        return _ask(service, step, candidates, variants, errors)

    facts, source = None, None
    if variants:
        for n, service in enumerate(services):
            if n:
                prev = services[n - 1]
                _status(f"{SERVICES[prev]['name']} {'failed' if prev in errors else 'has no match'}, "
                        f"trying {SERVICES[service]['name']}...")
            facts = ask(service, 0)
            if facts:
                source = service
                break
    if not facts:  # nobody has the album: the artist alone, from a service that answered
        for service in services:
            if service not in errors:
                facts = ask(service, 1)
                if facts:
                    source = service
                    break
    if not facts:
        if errors:
            raise LookupServiceError("; ".join(errors.values()))
        return None
    facts["source"] = SERVICES[source]["name"]
    facts.setdefault("album_title_searched", title)
    if year:
        facts.setdefault("year_from_filename", year)
    return facts


def lookup_all(artist_raw, album_raw, terms=None, order=None):
    """The album's facts from every available service (not just the first that finds it), for
    combining them: [(service id, facts)] in order. If none has the album, the first service that
    knows the artist gives artist-only facts (a one-item list). Returns ([], errors) for no match.
    errors maps a service that failed to why. Raises LookupServiceError when nothing was found
    and a service failed (or none is available), as lookup_facts() does."""
    candidates, variants, _title, _year = _search_inputs(artist_raw, album_raw, terms)
    services = available_services(order)
    if not services:
        raise LookupServiceError("no lookup service is turned on (Discogs needs a token)")
    errors, found = {}, []
    for service in services if variants else []:
        _status(f"Looking the album up on {SERVICES[service]['name']}...")
        facts = _ask(service, 0, candidates, variants, errors)
        if facts:
            found.append((service, facts))
    if not found:  # nobody has the album: the artist alone, from a service that answered
        for service in services:
            if service not in errors:
                facts = _ask(service, 1, candidates, variants, errors)
                if facts:
                    found.append((service, facts))
                    break
    if not found and errors:
        raise LookupServiceError("; ".join(errors.values()))
    return found, errors


# --- Year and genres (no Claude) -----------------------------------------
# The other album info style: the release year and the genres/styles the services list, combined
# into one line, instead of a comment.

GENRE_LIMIT = 6  # genres in the line, at most
# Genre words that stay as they are (lowercase) or are written in capitals when MusicBrainz's
# lowercase genres are capitalized ("drum and bass" -> "Drum and Bass", "uk garage" -> "UK Garage").
GENRE_SMALL_WORDS = {"and", "n", "of", "the", "in", "a", "de", "la", "y"}
GENRE_ACRONYMS = {"uk", "us", "edm", "idm", "ebm", "aor", "dj", "mpb", "nwobhm", "nyhc", "r", "b", "rnb",
                  "dsbm", "uk82"}


def _genre_key(genre):
    """Genres compared without case or punctuation ("Hip-Hop" is "hip hop")."""
    return re.sub(r"[\W_]+", "", genre.casefold())


def _genre_case(genre):
    """A lowercase MusicBrainz genre capitalized like a Discogs one; others are left as they are."""
    if genre != genre.lower():
        return genre
    def word(m):
        w = m.group(0)
        if w in GENRE_ACRONYMS:
            return w.upper()
        return w if w in GENRE_SMALL_WORDS and m.start() else w[:1].upper() + w[1:]
    return re.sub(r"[^\W_]+", word, genre)


def year_and_genres(found):
    """Combine lookup_all() results into {"year", "genres", "artist_genres", "source"}: the
    earliest release year any service gives (a later one is usually a reissue's), and the genres
    and styles of every service, in service order, without duplicates, at most GENRE_LIMIT.
    When no service lists genres for the album, the artist's genres stand in (artist_genres True).
    source names the services the facts came from ("MusicBrainz, Discogs"). The artist's
    artist_country, artist_area and artist_disambiguation (MusicBrainz only) are added when a
    service gives them, from the first that does."""
    years = [m.group(0) for _, f in found
             if (m := re.match(YEAR_RE + r"\b", str(f.get("first_release_date") or "")))]

    def merged(key):
        genres = {}
        for _, f in found:
            for g in f.get(key) or []:
                genres.setdefault(_genre_key(g), _genre_case(g))
        return [g for k, g in genres.items() if k][:GENRE_LIMIT]

    genres = merged("album_genres")
    artist_genres = not genres
    if artist_genres:
        genres = merged("artist_genres")
    info = {"year": min(years) if years else None, "genres": genres,
            "artist_genres": artist_genres and bool(genres),
            "source": ", ".join(SERVICES[s]["name"] for s, _ in found)}
    for key in ("artist_country", "artist_area", "artist_disambiguation"):
        value = next((f[key] for _, f in found if f.get(key)), None)
        if value:
            info[key] = value
    return info


def _from_place(place):
    """ "From Norway", "From Seattle", but "From the United States", "From the Netherlands"."""
    the = (place.startswith(("United ", "Republic ")) or place.endswith((" Republic", " Islands"))
           or place in ("Netherlands", "Philippines", "Bahamas", "Gambia", "Maldives"))
    return f"From {'the ' if the else ''}{place}"


def genres_line(info):
    """The lines under the Discord post: "Released 1991 · Grunge, Alternative Rock"; either part
    alone if the other is missing, artist genres marked as such. Then, on a second line, where the
    artist is from and MusicBrainz's note on them: "From the United States · 1980s–1990s US grunge
    band" (the area, which is usually the country written out, or the country code without one).
    "" with none of it."""
    parts = [f"Released {info['year']}"] if info.get("year") else []
    if info.get("genres"):
        parts.append(", ".join(info["genres"]) + (" (the artist's genres)" if info.get("artist_genres") else ""))
    place = info.get("artist_area") or info.get("artist_country")
    artist = ([_from_place(place)] if place else []) + (
        [info["artist_disambiguation"]] if info.get("artist_disambiguation") else [])
    return "\n".join(line for line in (" · ".join(parts), " · ".join(artist)) if line)


def describe_genres(artist_raw, album_raw, terms=None, order=None):
    """describe(mode="genres"): the year and genres line from every lookup service, no Claude.
    Same result keys as describe(); "comment" is the line (None if nothing was found, with error
    saying why), "facts" the year_and_genres() summary, "persona" always None."""
    searched = tuple(t.strip() for t in (terms or search_terms(artist_raw, album_raw)))
    result = {"facts": None, "comment": None, "error": None, "persona": None, "terms": searched,
              "mode": "genres"}
    try:
        found, errors = lookup_all(artist_raw, album_raw, terms, order)
    except LookupServiceError as e:
        return {**result, "error": str(e)}
    if not found:
        return {**result, "error": f"no match on {service_names(order)}"}
    info = year_and_genres(found)
    if errors:  # found elsewhere, but say which service couldn't be asked
        info["failed"] = ", ".join(SERVICES[s]["name"] for s in errors)
    line = genres_line(info)
    return {**result, "facts": info, "comment": line or None,
            "error": None if line else f"no year, genres or artist details on {info['source']}"}


# --- Claude comment -------------------------------------------------------

def _length_note(max_chars):
    """For a comment that must fit in max_chars: the limit in words, which the model keeps to better."""
    return f"\n\nKeep it to at most {max(max_chars // 7, 8)} words." if max_chars else ""


def write_comment(facts, persona, api_key=None, max_chars=None):
    """Ask Claude for a short comment in this persona's voice, checked against `facts`.
    Returns (comment or None, error or None)."""
    angle = ("\n\nSuggested angle: " + pick_angle()
             if PERSONAS[persona].get("angle", True) else "")
    return ask_claude(
        system_prompt(persona),
        "Facts:\n" + json.dumps(facts, indent=2, ensure_ascii=False) + angle + friend_nudge()
        + _length_note(max_chars),
        api_key, max_chars)


def write_obscure_comment(artist_raw, album_raw, persona, api_key=None, terms=None, max_chars=None):
    """A cheeky one-liner about an album no lookup service knows: from Claude (in this persona's
    voice) if it can, else a canned line, so there's always a comment.
    Returns (comment, error from Claude or None); an error means the line is a canned one."""
    artist, title = (t.strip() for t in terms) if terms else search_terms(artist_raw, album_raw)
    names = {"artist": artist or artist_raw, "album": title or album_raw}
    comment, error = ask_claude(
        obscure_prompt(persona), json.dumps(names, ensure_ascii=False) + friend_nudge(), api_key, max_chars,
        draft=True)
    if comment:
        return comment, None
    _log(f"Obscurity comment failed ({error}); using a canned one")
    return random.choice(OBSCURE_FALLBACKS), error


def ask_claude(system, user, api_key=None, max_chars=None, draft=False):
    """One Claude call with this system prompt and user message, its reply cut to max_chars
    (default MAX_COMMENT_CHARS) by shorten_comment(). Returns (text or None, error or None).
    draft: the prompt asks for a DRAFT_FORMAT reply; only the first line of its "final" is used."""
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
    if draft:
        body["output_config"]["format"] = DRAFT_FORMAT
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
    if draft and text:
        try:
            text = json.loads(text)["final"].strip().split("\n")[0].rstrip()
        except (ValueError, KeyError, TypeError, AttributeError):
            return None, "Claude's reply wasn't in the expected format"
    if not text:
        return None, "Claude returned an empty comment"
    return shorten_comment(text, max_chars), None


def shorten_comment(text, limit=None):
    """Cut a comment over MAX_COMMENT_CHARS at its last full sentence that fits; failing that
    (one long sentence), at the last whole word, with "…". A "..." is a pause, not a sentence end:
    cutting there could leave only "Whoa, man..."."""
    limit = limit or MAX_COMMENT_CHARS
    if len(text) <= limit:
        return text
    head = text[:limit + 1]  # one extra character, to see whether a sentence ends right at the limit
    ends = [m.end() for m in re.finditer(r"(?<!\.)[.!?][\"”’')\]]*(?=\s)", head) if m.end() <= limit]
    if ends:
        return text[:ends[-1]]
    cut = head[:limit].rsplit(None, 1)[0] if " " in head[:limit] else text[:limit - 1]
    return cut.rstrip(" ,;:–—-.…") + "…"


# --- Public entry points --------------------------------------------------

def describe(artist_raw, album_raw, use_llm=True, api_key=None, terms=None, order=None,
             personas=None, last_persona=None, persona=None, mode="comment", max_chars=None):
    """Look up facts and (optionally) generate a comment.

    mode: "comment" (MODES; a Claude comment, as below) or "genres" (describe_genres(): the
    release year and genres from every lookup service, no Claude, no API key needed). The result
    says which in "mode"; with_info() adds either to the Discord message.

    terms: (artist, album) to search exactly as given (the user edited them); see lookup_facts().
    order: lookup service ids, best first (default DEFAULT_ORDER); see available_services().
    personas: the persona ids to choose from (default: all); last_persona is avoided if there's
    another (pick_persona()); persona forces one.
    max_chars: the room for a comment, where a post is short (Bluesky; bluesky.comment_room()).

    Returns {"facts": dict | None, "comment": str | None, "error": str | None, "persona": str | None,
    "terms": (artist, album)}.
    persona is the id of the persona that wrote the comment (None without one, or for a canned line).
    terms are the names searched (the given terms, else search_terms()), for the Discord message
    (message_names()); album is "" for an artist-only lookup.
    If no service finds anything, the comment is a cheeky line about the album's obscurity
    (write_obscure_comment(), never None) and facts stays None. If a service can't be reached
    and none found anything, there is no comment and error says why (it might be a well-known album).
    """
    if mode == "genres":
        return describe_genres(artist_raw, album_raw, terms, order)
    searched = tuple(t.strip() for t in (terms or search_terms(artist_raw, album_raw)))
    try:
        facts = lookup_facts(artist_raw, album_raw, terms, order)
    except LookupServiceError as e:
        return {"facts": None, "comment": None, "error": str(e), "persona": None, "terms": searched,
                "mode": "comment"}
    if not use_llm:
        return {"facts": facts, "comment": None, "persona": None, "terms": searched, "mode": "comment",
                "error": None if facts else f"no match on {service_names(order)}"}
    persona = persona if persona in PERSONAS else pick_persona(personas, last_persona)
    if facts is None:
        comment, canned = write_obscure_comment(artist_raw, album_raw, persona, api_key, terms, max_chars)
        return {"facts": None, "comment": comment, "error": None, "terms": searched, "mode": "comment",
                "persona": None if canned else persona}
    comment, error = write_comment(facts, persona, api_key, max_chars)
    return {"facts": facts, "comment": comment, "error": error, "terms": searched, "mode": "comment",
            "persona": persona if comment else None}


def message_names(result, artist, album):
    """The (artist, album) for the Discord message: the names describe() searched (cleaned, or as
    the user edited them) in place of the display names given, each kept where its term is empty
    (an artist-only lookup has no album) or there is no result."""
    searched_artist, searched_album = (result or {}).get("terms") or ("", "")
    return searched_artist or artist, searched_album or album


def persona_name(persona):
    """The persona's display name, or "" for none / an unknown id."""
    return PERSONAS.get(persona or "", {}).get("name", "")


def with_comment(message, comment, persona=None, quote="> "):
    """The message with the comment underneath as a block quote, prefixed with the
    persona's emoji (🤖 without one) and in quotation marks: > 🧐 "comment" (unchanged if there
    is none). quote starts each line: Discord's block quote, or "" where there is none (Bluesky)."""
    lines = [line.strip() for line in comment.splitlines() if line.strip()] if comment else []
    if not lines:
        return message
    emoji = PERSONAS.get(persona or "", {}).get("emoji", DEFAULT_EMOJI)
    lines[0] = emoji + ' "' + lines[0].lstrip('"“')  # don't double quotes Claude already added
    lines[-1] = lines[-1].rstrip('"”') + '"'
    quoted = "\n".join(quote + line for line in lines)
    return f"{message}\n{quoted}"


def with_info(message, result, quote="> "):
    """The message with a describe() result's comment or year-and-genres line added
    underneath (unchanged without one): the lines as a plain block quote, a comment through
    with_comment(). quote starts each line, as in with_comment()."""
    if not (result or {}).get("comment"):
        return message
    if result.get("mode") == "genres":
        return message + "".join(f"\n{quote}{line}" for line in result["comment"].splitlines())
    return with_comment(message, result["comment"], result.get("persona"), quote)


def main():
    ap = argparse.ArgumentParser(description="Album lookup (MusicBrainz, Discogs) + Claude comment for an album.")
    ap.add_argument("artist", help="Artist string as it appears in the CSV")
    ap.add_argument("album", help="Album string as it appears in the CSV")
    ap.add_argument("--facts", action="store_true", help="Print the looked-up facts only; skip the LLM call")
    ap.add_argument("--source", action="append", choices=list(SERVICES),
                    help="Lookup service to use; repeat to rank several (default: %s)" % ", ".join(DEFAULT_ORDER))
    ap.add_argument("--persona", choices=list(PERSONAS), help="Persona to write the comment (default: random)")
    ap.add_argument("--genres", action="store_true",
                    help="The release year and genres from every service instead of a comment (no LLM)")
    args = ap.parse_args()

    global on_status
    on_status = _log
    if args.genres:
        result = describe(args.artist, args.album, order=args.source, mode="genres")
        print(json.dumps(result["facts"], indent=2, ensure_ascii=False))
        print("\n" + (result["comment"] or f"(nothing to post: {result['error']})"))
        return
    result = describe(args.artist, args.album, use_llm=not args.facts, order=args.source,
                      persona=args.persona)
    print(json.dumps(result["facts"], indent=2, ensure_ascii=False))
    if args.facts and result["error"]:
        print(f"\n({result['error']})")
    if not args.facts:
        # The persona's name, not its emoji: a Windows console can't print most emoji.
        print("\n" + (f"[{persona_name(result['persona']) or 'canned line'}] {result['comment']}"
                      if result["comment"] else f"(no comment: {result['error']})"))


if __name__ == "__main__":
    main()
