#!/usr/bin/env python3
"""
Album picker — randomly selects an album from albums.csv,
removes it from the file, and posts to Discord and/or Bluesky.

Usage: python3 pick_album.py
"""

import csv
import random
import re
import urllib.request
import urllib.error
import json
import os
import sys
import time
from datetime import datetime

import bluesky
from envfile import BLUESKY_HANDLE_KEY, BLUESKY_PASSWORD_KEY, WEBHOOK_KEY, get_env
from version import __version__

if "--version" in sys.argv[1:]:
    print(f"Album Picker v{__version__}")
    sys.exit(0)

# --- Config ---
CSV_PATH = "albums.csv"  # path to your CSV file
# Where to post: "discord", "bluesky" or both, which then get the same message (kept to Bluesky's 300
# characters). Discord needs DISCORD_WEBHOOK_URL in .env, Bluesky BLUESKY_HANDLE and BLUESKY_APP_PASSWORD.
POST_TO = ("discord",)
WEBHOOK_URL = get_env(WEBHOOK_KEY)  # from .env next to this script, or the environment
BLUESKY_LOGIN = (get_env(BLUESKY_HANDLE_KEY), get_env(BLUESKY_PASSWORD_KEY))
MAX_RETRIES = 5
# "album": any queued album, all equally likely.
# "artist": a random artist (each equally likely), then their oldest queued album by Created_Date.
# "artist_newest": the same, but their newest queued album.
PICK_MODE = "album"
# Options as in the GUI's Settings → "Random pick mode". "artist"/"artist_newest" modes only:
ARTIST_WEIGHT = "equal"     # "equal", "count" (by number of queued albums) or "sqrt" (gentler)
ARTIST_FAVOR_WAIT = False  # favor artists whose oldest queued album has waited longest
# Both modes:
ARTIST_SKIP_RECENT = 0      # skip artists of the last N picks in played.csv beside CSV_PATH (0 = off;
                            # only the GUI writes played.csv, so CLI picks aren't counted)
# Add album info under the post (album_info.py). Same as the GUI's Settings → "Add album info to posts".
ALBUM_INFO = False
# What album info: "comment" (a short Claude comment, checked against a lookup service's facts; needs
# ANTHROPIC_API_KEY in .env) or "genres" (the release year and genres from every lookup service, no AI).
ALBUM_INFO_MODE = "comment"
# Lookup services, best first. For a comment the rest are fallbacks; for "genres" every one is searched
# and their genres combined in this order. "discogs" needs DISCOGS_TOKEN in .env and is skipped without
# it. As in the GUI's Settings → "Look the album up on".
LOOKUP_ORDER = ("musicbrainz", "discogs")
# Personas the comment is written by, one at random per post (album_info.PERSONAS: "critic", "fanboy",
# "jaded", "confused", "clueless", "stoner", "dry", "boomer", "punk", "dad"). As in the GUI's Settings →
# "Comment personas"; the CLI keeps no state, so unlike the GUI it can pick the same persona twice in
# a row.
PERSONAS = ("critic", "fanboy", "jaded", "confused", "clueless", "stoner", "dry", "boomer", "punk",
            "dad")

if not POST_TO or not set(POST_TO) <= {"discord", "bluesky"}:
    print(f'Error: POST_TO must list "discord", "bluesky" or both, not {POST_TO!r}.')
    sys.exit(1)
needed = {"discord": {WEBHOOK_KEY: WEBHOOK_URL},
          "bluesky": dict(zip((BLUESKY_HANDLE_KEY, BLUESKY_PASSWORD_KEY), BLUESKY_LOGIN))}
for service in POST_TO:
    for key, value in needed[service].items():
        if not value:
            print(f"Error: {key} is not set. Add it to .env (see .env.example).")
            sys.exit(1)

# --- Load CSV ---
if not os.path.exists(CSV_PATH):
    print(f"Error: {CSV_PATH} not found.")
    sys.exit(1)

try:
    with open(CSV_PATH, newline='', encoding='utf-8-sig') as f:
        rows = [r for r in csv.reader(f) if r]
except UnicodeDecodeError:
    print(f"Error: {CSV_PATH} is not UTF-8 text. Save it as \"CSV UTF-8\" and try again.")
    sys.exit(1)

header = rows[0] if rows else ["First_Level_Directory", "Second_Level_Directory", "Created_Date"]
data = [r for r in rows[1:] if len(r) >= 3]  # leave out hand-edited rows without artist, album and date

if not data:
    print("No albums left!")
    sys.exit(0)

# --- Pick an album ---
DATE_FMT = "%Y-%m-%d %H:%M:%S"


def recent_artists(history, count):
    """Artist folders of the last `count` played picks in played.csv rows (skipped albums don't count)."""
    if count <= 0:
        return set()
    played = [r[0] for r in history if len(r) > 4 and r[4] == "played"]
    return set(played[-count:])


def random_album(rows, skip=frozenset()):
    """Index of any row at random, leaving out artists in skip unless that would leave none.

    Duplicated in picker_core.py — keep in sync.
    """
    pool = [i for i, r in enumerate(rows) if r[0] not in skip] or list(range(len(rows)))
    return random.choice(pool)


def random_artist_album(rows, weight="equal", favor_wait=False, skip=frozenset(), newest=False):
    """Index of the oldest (or, with newest, the newest) album by Created_Date of a random
    artist; ties broken at random.

    weight: "equal" (every artist the same), "count" (in proportion to queued albums) or
    "sqrt" (square root of queued albums). favor_wait multiplies that by the days the
    artist's oldest queued album has waited. Artists in skip are left out, unless that
    would leave none. Duplicated in picker_core.py — keep in sync.
    """
    groups = {}
    for i, r in enumerate(rows):
        groups.setdefault(r[0], []).append(i)
    pool = sorted(a for a in groups if a not in skip) or sorted(groups)
    now = datetime.now()
    weights = []
    for artist in pool:
        n = len(groups[artist])
        w = {"count": n, "sqrt": n ** 0.5}.get(weight, 1.0)
        if favor_wait:
            oldest = min(rows[i][2] for i in groups[artist])
            try:
                w *= max((now - datetime.strptime(oldest, DATE_FMT)).total_seconds() / 86400, 0) + 1
            except ValueError:
                pass  # unreadable date: leave the weight as it is
        weights.append(w)
    mine = groups[random.choices(pool, weights)[0]]
    target = (max if newest else min)(rows[i][2] for i in mine)  # DATE_FMT sorts correctly as text
    return random.choice([i for i in mine if rows[i][2] == target])


if PICK_MODE not in ("album", "artist", "artist_newest"):
    print(f'Error: PICK_MODE must be "album", "artist" or "artist_newest", not {PICK_MODE!r}.')
    sys.exit(1)
if ARTIST_WEIGHT not in ("equal", "count", "sqrt"):
    print(f'Error: ARTIST_WEIGHT must be "equal", "count" or "sqrt", not {ARTIST_WEIGHT!r}.')
    sys.exit(1)
skip = set()
history_file = os.path.join(os.path.dirname(CSV_PATH), "played.csv")
if ARTIST_SKIP_RECENT > 0 and os.path.exists(history_file):
    with open(history_file, newline='', encoding='utf-8-sig') as f:
        skip = recent_artists(list(csv.reader(f))[1:], ARTIST_SKIP_RECENT)
if PICK_MODE in ("artist", "artist_newest"):
    idx = random_artist_album(data, ARTIST_WEIGHT, ARTIST_FAVOR_WAIT, skip, newest=PICK_MODE == "artist_newest")
else:
    idx = random_album(data, skip)
picked = data.pop(idx)
artist, album, date = picked[:3]

# --- Display name ("Barbarians of California, the" -> "The Barbarians of California") ---
def display_artist(name):
    """Folder name -> display name: "Barbarians of California, the" -> "The Barbarians of California"."""
    if name.lower().endswith(", the"):
        return "The " + name[:-5].rstrip()
    return name


def display_album(name, artist=None):
    """Folder name -> Discord name: drop "[FLAC]" / "{WEB - FLAC}" tags ("Abbey Road [FLAC]" -> "Abbey Road"),
    and a leading "<Artist> - " that repeats the artist folder ("Yashira - Fail to Be (2020)" -> "Fail to Be (2020)").
    The artist prefix is only dropped when a separator (-, –, —, :) follows it, so a self-titled
    "Yashira (2020)" is kept as-is."""
    name = re.sub(r"\s{2,}", " ", re.sub(r"\[flac\]|\{web\s*-\s*flac\}", "", name, flags=re.IGNORECASE)).strip() or name
    if artist:
        for prefix in {artist, display_artist(artist)}:
            m = re.match(re.escape(prefix) + r"(?:\s*[-–—:]\s+|\s+[-–—]\s*)(.+)$", name, flags=re.IGNORECASE)
            if m and m.group(1).strip():
                return m.group(1).strip()
    return name


def discord_escape(text):
    """Backslash Discord's Markdown characters, so "M*A*S*H" can't break the bold or italics.
    Duplicated in picker_core.py — keep in sync."""
    return re.sub(r"([\\*_~`|])", r"\\\1", text)


# --- Calculate time since added ---
def time_since(date_str):
    added = datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S")
    now = datetime.now()
    years = now.year - added.year
    months = now.month - added.month
    days = now.day - added.day
    if days < 0:
        months -= 1
        from calendar import monthrange
        prev_month = (now.month - 1) or 12
        prev_year = now.year if now.month > 1 else now.year - 1
        days += monthrange(prev_year, prev_month)[1]
    if months < 0:
        years -= 1
        months += 12
    parts = []
    if years:
        parts.append(f"{years} year{'s' if years != 1 else ''}")
    if months:
        parts.append(f"{months} month{'s' if months != 1 else ''}")
    if days or not parts:
        parts.append(f"{days} day{'s' if days != 1 else ''}")
    return ", ".join(parts)

try:
    elapsed = f"{date} ({time_since(date)} ago)"
except ValueError:
    elapsed = date  # not in DATE_FMT (hand-edited)

print(f"\n💿 Selected: {display_artist(artist)} — {album}")
print(f"   Added: {elapsed}\n")


def save_queue():
    """Write the queue without the pick. A temp file first, so a crash can't leave half a queue."""
    tmp = CSV_PATH + ".tmp"
    with open(tmp, 'w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f, quoting=csv.QUOTE_ALL)
        writer.writerow(header)
        writer.writerows(data)
    os.replace(tmp, CSV_PATH)
    print(f"{len(data)} albums remaining in queue.")


# --- The message ---
names = (display_artist(artist), display_album(album, artist))
info = None
if ALBUM_INFO:
    import album_info
    from album_info import describe
    print("Looking up album info...")
    album_info.on_status = lambda text: print(f"   {text}")
    room = None
    if "bluesky" in POST_TO:
        room = bluesky.comment_room(album_info.message_names({"terms": album_info.search_terms(artist, album)}, *names))
        room = max(room, bluesky.MIN_COMMENT)
    info = describe(artist, album, order=LOOKUP_ORDER, personas=PERSONAS, mode=ALBUM_INFO_MODE, max_chars=room)
    # Name the album as it was searched (cleaned folder names), not by its folder names.
    names = album_info.message_names(info, *names)
if "bluesky" in POST_TO:
    names, info = bluesky.fit(names, info)  # before either message is made, so both say the same
if ALBUM_INFO:
    if info["comment"]:
        label = "Album info" if info.get("mode") == "genres" else album_info.persona_name(info["persona"]) or "Comment"
        print(f"   {label}: {info['comment']}\n")
    else:
        print(f"No album info: {info['error']}")


# --- Posting (with retry on 429) ---
def post_to_discord():
    """Returns whether the post went out."""
    message = "💿 Up Next: **{}** — *{}*".format(*map(discord_escape, names))
    if info:
        message = album_info.with_info(message, info)
    # Ping no one, whatever a folder name, comment or database text says ("@everyone", "<@123>").
    payload = json.dumps({"content": message, "allowed_mentions": {"parse": []}}).encode("utf-8")
    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(
            WEBHOOK_URL,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "AlbumPickerScript/1.0"
            },
            method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as res:
                print(f"Posted to Discord (status {res.status})")
                return True
        except urllib.error.HTTPError as e:
            if e.code != 429:
                print(f"Discord post failed: {e}")
                return False
            try:
                error_body = json.loads(e.read().decode("utf-8"))
                retry_after = float(error_body.get("retry_after", 5))
            except Exception:
                retry_after = 5
            print(f"Rate limited by Discord. Retrying in {retry_after:.1f}s (attempt {attempt}/{MAX_RETRIES})...")
            time.sleep(retry_after)
        except Exception as e:
            print(f"Discord post failed: {e}")
            return False
    print("Failed to post to Discord after maximum retries.")
    return False


def post_to_bluesky():
    """Returns whether the post went out."""
    ok, status = bluesky.post(*BLUESKY_LOGIN, bluesky.text(names, info))
    print(status)
    return ok


# The queue is saved only once a post went out: if none did, the album stays queued, so a scheduled
# run that hits an outage loses nothing. The exit code is 1 if any post failed.
send = {"discord": post_to_discord, "bluesky": post_to_bluesky}
results = [send[service]() for service in dict.fromkeys(POST_TO)]
if not any(results):
    print(f"{display_artist(artist)} — {album} was left in the queue.")
    sys.exit(1)
save_queue()
if not all(results):
    sys.exit(1)
