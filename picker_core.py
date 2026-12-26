"""
Album Picker core - everything the GUI does that needs no window: settings, the
queue and history CSVs, library scans, picking, and posting to Discord and Bluesky.

Standard library only, and no window code. Nothing here shows a dialog or keeps
state between calls, so any front end can use it.
"""

import calendar
import csv
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import album_info
import bluesky
from audiolength import AUDIO_EXTS
from envfile import (ANTHROPIC_KEY, BLUESKY_HANDLE_KEY, BLUESKY_PASSWORD_KEY, DISCOGS_KEY, WEBHOOK_KEY, get_env,
                     set_env)

APP_DIR = (
    Path(sys.executable).parent if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
CONFIG_PATH = APP_DIR / "album_picker_config.json"
QUEUE_HEADER = ["First_Level_Directory", "Second_Level_Directory", "Created_Date"]
HISTORY_HEADER = ["Artist", "Album", "Created_Date", "Picked_Date", "Status", "Length", "Starred"]
DATE_FMT = "%Y-%m-%d %H:%M:%S"  # stored in the CSVs; pick_album.py parses this exact format
MAX_RETRIES = 5
RECENT_COUNT = 25  # default number of Recent picks shown; 0 shows them all
# <Artist>/<Album> folders never scanned (may hold incomplete downloads); lower-case, same list as albumfinder.py.
# Also matched one level up, as <library root>/<Artist>, when the library root itself is e.g. .../Incoming.
EXCLUDED_ALBUMS = {("incoming", "complete"), ("incoming", "downloading")}

DEFAULT_CONFIG = {
    "library_dir": "",
    "csv_path": str(APP_DIR / "albums.csv"),
    # Where posts go: each service that is on and set up gets the same message (post_targets()).
    "discord_on": True,
    "webhook_url": "",  # secret: lives in .env, never in the JSON config
    "bluesky_on": False,
    "bluesky_handle": "",  # not secret, but lives in .env beside the app password
    "bluesky_app_password": "",  # secret: lives in .env, never in the JSON config
    "post_to_discord": True,  # show the Post button (named when Discord was the only service)
    "auto_post": False,  # post each pick as soon as it is made
    "anthropic_api_key": "",  # secret: lives in .env, never in the JSON config
    "album_info": False,  # add album info under each post (album_info_mode says what)
    # "comment": a Claude comment, checked against a lookup service (needs the Anthropic API key);
    # "genres": the release year and genres from every lookup service (album_info.MODES)
    "album_info_mode": "comment",
    "confirm_lookup": True,  # show the lookup's search terms (editable) before each lookup
    "discogs_token": "",  # secret: lives in .env, never in the JSON config
    # Lookup services for the comment, best first (the rest are fallbacks), and those turned off.
    "lookup_order": list(album_info.DEFAULT_ORDER),
    "lookup_off": [],
    # Comment personas turned off (album_info.PERSONAS), and the last one used, so it isn't
    # picked twice in a row.
    "personas_off": [],
    "last_persona": "",
    "replay_enabled": False,  # show the Replay button (a random album from played.csv)
    "recent_count": RECENT_COUNT,
    # Random Pick! mode: "album" (any queued album), "artist" (random artist, then their oldest album)
    # or "artist_newest" (random artist, then their newest album)
    "pick_mode": "album",
    # Artist-mode options (nothing on = every artist equally likely)
    "artist_weight": "equal",  # "equal", "count" or "sqrt" (by number of queued albums)
    "artist_favor_wait": False,  # favor artists whose oldest queued album has waited longest
    "artist_skip_recent": False,  # leave out artists of the last artist_skip_count picks (all modes)
    "artist_skip_count": 10,
    "window_size": "",  # "WxH" in screen pixels, remembered between runs
    "window_zoomed": False,
    "recent_starred_only": False,  # History shows only starred picks
}
ARTIST_MODES = ("artist", "artist_newest")  # pick_mode values that pick a random artist first


# --- Config ---

def load_config() -> dict:
    """Settings come from the JSON config; the secrets (SECRET_KEYS) come from .env."""
    config = dict(DEFAULT_CONFIG)
    saved = {}
    if CONFIG_PATH.exists():
        try:
            saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # ValueError: not JSON, or not UTF-8
            pass
    if "artist_favour_wait" in saved:  # renamed from the British spelling
        saved.setdefault("artist_favor_wait", saved.pop("artist_favour_wait"))
    config.update(saved)
    # Older configs stored the webhook in the JSON; move it into .env.
    legacy_url = saved.get("webhook_url", "")
    if legacy_url and not get_env(WEBHOOK_KEY):
        set_env(WEBHOOK_KEY, legacy_url)
    # Read every secret from .env before saving: save_config() writes them back to .env, so
    # saving first would blank the keys and overwrite a newer webhook with the legacy one.
    config["webhook_url"] = get_env(WEBHOOK_KEY) or legacy_url
    for key, env_key in SECRET_KEYS.items():
        if key != "webhook_url":
            config[key] = get_env(env_key)
    if "webhook_url" in saved:
        save_config(config)  # drops webhook_url from the JSON
    # Every known service once, in the saved order, new ones (added in a later version) last.
    order = [s for s in config.get("lookup_order") or [] if s in album_info.SERVICES]
    config["lookup_order"] = list(dict.fromkeys(order + list(album_info.DEFAULT_ORDER)))
    config["lookup_off"] = [s for s in config.get("lookup_off") or [] if s in album_info.SERVICES]
    config["personas_off"] = [p for p in config.get("personas_off") or [] if p in album_info.PERSONAS]
    if config.get("album_info_mode") not in album_info.MODES:
        config["album_info_mode"] = "comment"
    return config


def album_info_mode(config: dict) -> str | None:
    """What album info to add under posts: "comment" or "genres", or None when it's off
    (or the comment is chosen but there's no Anthropic API key)."""
    if not config.get("album_info"):
        return None
    mode = config.get("album_info_mode", "comment")
    return None if mode == "comment" and not config.get("anthropic_api_key") else mode


def lookup_order(config: dict) -> list[str]:
    """The lookup services turned on, best first (album_info skips any without their key)."""
    return [s for s in config["lookup_order"] if s not in config["lookup_off"]]


def personas_on(config: dict) -> list[str]:
    """The comment personas turned on (Settings refuses to save with none)."""
    return [p for p in album_info.PERSONAS if p not in config["personas_off"]]


# config key -> .env key
SECRET_KEYS = {"webhook_url": WEBHOOK_KEY, "bluesky_handle": BLUESKY_HANDLE_KEY,
               "bluesky_app_password": BLUESKY_PASSWORD_KEY, "anthropic_api_key": ANTHROPIC_KEY,
               "discogs_token": DISCOGS_KEY}
POST_SERVICES = {"discord": "Discord", "bluesky": "Bluesky"}  # in the order they are posted to


def services_set_up(config: dict) -> list[str]:
    """The services with everything needed to post to them, whether or not they are on."""
    ready = {"discord": config["webhook_url"], "bluesky": config["bluesky_handle"] and config["bluesky_app_password"]}
    return [s for s in POST_SERVICES if ready[s]]


def post_targets(config: dict) -> list[str]:
    """The services a post goes to: those that are on and set up."""
    return [s for s in services_set_up(config) if config[f"{s}_on"]]


def service_text(services) -> str:
    """ "Discord", "Bluesky" or "Discord and Bluesky"."""
    return " and ".join(name for s, name in POST_SERVICES.items() if s in services)


def save_config(config: dict) -> None:
    public = {k: v for k, v in config.items() if k not in SECRET_KEYS}
    CONFIG_PATH.write_text(json.dumps(public, indent=2), encoding="utf-8")
    for key, env_key in SECRET_KEYS.items():
        if config.get(key, "") != get_env(env_key):
            set_env(env_key, config.get(key, ""))


# --- CSV files ---

def history_path(csv_path: Path) -> Path:
    return csv_path.with_name("played.csv")


def show_in_folder(path: Path) -> None:
    """Open File Explorer with the file selected, or just its folder if the file doesn't exist yet."""
    if path.exists():
        subprocess.Popen(["explorer.exe", f"/select,{path}"])
    elif path.parent.is_dir():
        os.startfile(path.parent)


def read_csv(path: Path) -> list[list[str]]:
    """All non-blank rows of a CSV file, header included. A file that isn't UTF-8 (e.g. re-saved
    by a spreadsheet in the Windows code page) raises csv.Error, so callers' handlers catch it."""
    try:
        with path.open(newline="", encoding="utf-8-sig") as f:
            return [r for r in csv.reader(f) if r]
    except UnicodeDecodeError as e:
        raise csv.Error(f"{path.name} is not UTF-8 text (byte {e.start}); "
                        "save it as “CSV UTF-8” and try again") from e


def read_rows(path: Path) -> list[list[str]]:
    """Return data rows (header skipped) as lists, or [] if the file is missing."""
    if not path.exists():
        return []
    return read_csv(path)[1:]


def read_queue(path: Path) -> list[list[str]]:
    """The queue's rows, leaving out any (hand-edited) row without artist, album and date."""
    return [r for r in read_rows(path) if len(r) >= 3]


def write_queue(path: Path, rows: list[list[str]]) -> None:
    # Write to a temp file first so a crash can't leave a half-written queue.
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, quoting=csv.QUOTE_ALL)
        writer.writerow(QUEUE_HEADER)
        writer.writerows(rows)
    tmp.replace(path)


def append_history(path: Path, rows: list[list[str]]) -> None:
    new_file = not path.exists()
    if not new_file:
        upgrade_history_header(path)
    rows = [r + [""] * (len(HISTORY_HEADER) - len(r)) for r in rows]
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, quoting=csv.QUOTE_ALL)
        if new_file:
            writer.writerow(HISTORY_HEADER)
        writer.writerows(rows)


def upgrade_history_header(path: Path) -> None:
    """Rewrite an older played.csv (no Length/Starred column) with the current header; old rows keep their fields."""
    header = next(iter(read_csv(path)), None)
    if header is not None and len(header) < len(HISTORY_HEADER):
        write_history(path, read_rows(path))


def write_history(path: Path, rows: list[list[str]]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, quoting=csv.QUOTE_ALL)
        writer.writerow(HISTORY_HEADER)
        writer.writerows(r + [""] * (len(HISTORY_HEADER) - len(r)) for r in rows)
    tmp.replace(path)


def find_history_row(rows: list[list[str]], row: list[str]) -> int | None:
    """Index of the last history line matching row on its first five fields (the Length may differ)."""
    for i in range(len(rows) - 1, -1, -1):
        if rows[i][:5] == row[:5]:
            return i
    return None


def set_history_length(path: Path, row: list[str], length: str) -> None:
    """Fill in the Length of a logged pick once it has been totalled."""
    rows = read_rows(path)
    i = find_history_row(rows, row)
    if i is None:
        return  # undone meanwhile
    rows[i] = rows[i] + [""] * (len(HISTORY_HEADER) - len(rows[i]))
    rows[i][5] = length  # keeps the Starred flag if it was starred meanwhile
    write_history(path, rows)


def logged_length(path: Path, artist: str, album: str) -> str:
    """The Length played.csv last logged for this album ("hh:mm:ss"), or "" if none."""
    for row in reversed(read_rows(path)):
        if row[:2] == [artist, album] and len(row) > 5 and row[5]:
            return row[5]
    return ""


def set_history_starred(path: Path, row: list[str], starred: bool) -> bool:
    """Star or unstar a logged pick. False if its line is no longer in played.csv."""
    rows = read_rows(path)
    i = find_history_row(rows, row)
    if i is None:
        return False
    rows[i] = rows[i] + [""] * (len(HISTORY_HEADER) - len(rows[i]))
    rows[i][6] = "1" if starred else ""
    write_history(path, rows)
    return True


def remove_history_row(path: Path, row: list[str]) -> None:
    """Drop the last history line for row (used by Undo pick)."""
    rows = read_rows(path)
    i = find_history_row(rows, row)
    if i is None:
        return
    del rows[i]
    write_history(path, rows)


def album_key(row: list[str]) -> tuple[str, str]:
    return (row[0], row[1])


def compute_changes(found, unreadable, queue, history):
    """Compare a library scan with the queue and history.

    Returns (new, missing): albums on disk that are neither queued nor in the
    history (newest first), and queued albums whose folder is gone. Albums under
    an artist folder that couldn't be read are never reported as missing.
    """
    on_disk = {album_key(r) for r in found}
    known = {album_key(r) for r in queue} | {album_key(r) for r in history}
    new = sorted((r for r in found if album_key(r) not in known), key=lambda r: r[2], reverse=True)
    missing = [r for r in queue if album_key(r) not in on_disk and r[0] not in unreadable]
    return new, missing


# --- Library scan (same rules as albumfinder.py) ---

class ScanCancelled(Exception):
    """Raised inside a library scan when the user cancels it."""


def check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise ScanCancelled


def created_time(st) -> float:
    """A folder's creation time: st_birthtime where the OS has one (Windows from Python 3.12,
    macOS). st_ctime is the creation time on older Windows Pythons, deprecated as such from
    3.12, and the last metadata change on Linux. Duplicated in albumfinder.py — keep in sync."""
    return getattr(st, "st_birthtime", None) or st.st_ctime


def scan_library(root: Path, cancel: threading.Event | None = None) -> tuple[list[list[str]], set[str]]:
    """Return (albums found, names of artist folders that couldn't be read)."""
    results = []
    unreadable = set()
    root_name = Path(os.path.abspath(root)).name.lower()
    for artist in sorted((d for d in root.iterdir() if d.is_dir()), key=lambda d: d.name.lower()):
        check_cancel(cancel)
        if (root_name, artist.name.lower()) in EXCLUDED_ALBUMS:
            continue  # library root is the excluded folders' parent, e.g. M:/Incoming
        try:
            albums = sorted((d for d in artist.iterdir() if d.is_dir()), key=lambda d: d.name.lower())
        except OSError:
            unreadable.add(artist.name)
            continue
        for album in albums:
            if (artist.name.lower(), album.name.lower()) in EXCLUDED_ALBUMS:
                continue
            created = datetime.fromtimestamp(created_time(album.stat()))
            results.append([artist.name, album.name, created.strftime(DATE_FMT)])
    return results, unreadable


def folder_size(path: Path) -> int:
    """Total size in bytes of the files under path (scandir reuses directory listings, so this is quick)."""
    total = 0
    pending: list[str | Path] = [path]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
    return total


def audio_check(path: Path) -> str | None:
    """None if the folder holds at least one audio file, else a short note on what it does hold."""
    files = size = 0
    pending: list[str | Path] = [path]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    if os.path.splitext(entry.name)[1].lower() in AUDIO_EXTS and not entry.name.startswith("._"):
                        return None
                    files += 1
                    size += entry.stat(follow_symlinks=False).st_size
    if not files:
        return "Empty folder"
    return f"{files} file{'s' if files != 1 else ''}, {format_size(size)}, no audio"


def find_albums_without_audio(root: Path, albums: list[list[str]],
                              cancel: threading.Event | None = None) -> list[tuple[list[str], str]]:
    """(album row, note) for each album folder that contains no audio files."""
    results = []
    for row in albums:
        check_cancel(cancel)
        try:
            note = audio_check(root / row[0] / row[1])
        except OSError:
            continue  # unreadable or just deleted; not our concern here
        if note:
            results.append((row, note))
    return results


def format_size(size: int) -> str:
    if size >= 1024 ** 3:
        return f"{size / 1024 ** 3:.2f} GB"
    return f"{size / 1024 ** 2:.1f} MB"


# --- Pick helpers (from pick_album.py) ---

def short_time(date_str: str) -> str:
    """Display form of a stored timestamp: drop the seconds (YYYY-MM-DD HH:MM)."""
    return date_str[:16]


def hms(seconds: float) -> str:
    """Seconds -> "hh:mm:ss" (always with hours), as logged in played.csv's Length column."""
    minutes, secs = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{secs:02}"


def short_length(length: str) -> str:
    """Display form of a logged "hh:mm:ss" Length: drop the hours when they're 00 ("00:34:15" -> "34:15"),
    otherwise drop their leading zero ("01:02:03" -> "1:02:03")."""
    if len(length) != 8:
        return length
    if length.startswith("00:"):
        return length[3:]
    return length[1:] if length.startswith("0") else length


def recent_artists(history: list[list[str]], count: int) -> set[str]:
    """Artist folders of the last `count` played picks in played.csv rows (skipped albums don't count)."""
    if count <= 0:
        return set()
    played = [r[0] for r in history if len(r) > 4 and r[4] == "played"]
    return set(played[-count:])


def random_album(rows: list[list[str]], skip: set[str] | frozenset[str] = frozenset()) -> int:
    """Index of any row at random, leaving out artists in skip unless that would leave none.

    Duplicated in pick_album.py (PICK_MODE = "album") — keep in sync.
    """
    pool = [i for i, r in enumerate(rows) if r[0] not in skip] or list(range(len(rows)))
    return random.choice(pool)


def random_artist_album(rows: list[list[str]], weight: str = "equal", favor_wait: bool = False,
                        skip: set[str] | frozenset[str] = frozenset(), newest: bool = False) -> int:
    """Index of the oldest (or, with newest, the newest) album by Created_Date of a random
    artist; ties broken at random.

    weight: "equal" (every artist the same), "count" (in proportion to queued albums) or
    "sqrt" (square root of queued albums). favor_wait multiplies that by the days the
    artist's oldest queued album has waited. Artists in skip are left out, unless that
    would leave none. Duplicated in pick_album.py (PICK_MODE = "artist" / "artist_newest")
    — keep in sync.
    """
    groups: dict[str, list[int]] = {}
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


def display_artist(name: str) -> str:
    """Folder name -> display name: "Barbarians of California, the" -> "The Barbarians of California"."""
    if name.lower().endswith(", the"):
        return "The " + name[:-5].rstrip()
    return name


def display_album(name: str, artist: str = "") -> str:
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


def post_names(artist: str, album: str, info: dict | None = None) -> tuple[str, str]:
    """The (artist, album) a post names. With an album_info.describe() result (info), its searched
    names (cleaned, or as edited in the search check) replace the folder names."""
    return album_info.message_names(info, display_artist(artist), display_album(album, artist))


def post_messages(artist: str, album: str, services, info: dict | None = None, length: str = "") -> dict[str, str]:
    """The post for this album folder, as each of these services takes it: service -> text. The words
    are the same everywhere, so with Bluesky among them all are kept to its length limit; only the
    formatting differs. length ("17:26", "1:02:03") goes in brackets after the album name."""
    names = post_names(artist, album, info)
    if "bluesky" in services:
        names, info = bluesky.fit(names, info, length)
    make = {"discord": lambda: album_info.with_info(discord_message(names, length), info),
            "bluesky": lambda: bluesky.text(names, info, length)}
    return {s: make[s]() for s in services}


def discord_message(names: tuple[str, str], length: str = "") -> str:
    """The first line of a Discord post."""
    message = "💿 Up Next: **{}** — *{}*".format(*map(discord_escape, names))
    return f"{message} ({length})" if length else message


def discord_escape(text: str) -> str:
    """Backslash Discord's Markdown characters, so "M*A*S*H" can't break the bold or italics.
    Duplicated in pick_album.py — keep in sync."""
    return re.sub(r"([\\*_~`|])", r"\\\1", text)


def time_since(date_str: str) -> str:
    added = datetime.strptime(date_str, DATE_FMT)
    now = datetime.now()
    years = now.year - added.year
    months = now.month - added.month
    days = now.day - added.day
    if days < 0:
        months -= 1
        prev_month = (now.month - 1) or 12
        prev_year = now.year if now.month > 1 else now.year - 1
        days += calendar.monthrange(prev_year, prev_month)[1]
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


def post(service: str, config: dict, message: str) -> tuple[bool, str]:
    """Send a message to one service. Returns (success, status string)."""
    if service == "bluesky":
        return bluesky.post(config["bluesky_handle"], config["bluesky_app_password"], message)
    return post_to_discord(config["webhook_url"], message)


def post_to_discord(webhook_url: str, message: str) -> tuple[bool, str]:
    """Post a message, retrying on HTTP 429. Returns (success, status string)."""
    # Ping no one, whatever a folder name, comment or database text says ("@everyone", "<@123>").
    payload = json.dumps({"content": message, "allowed_mentions": {"parse": []}}).encode("utf-8")
    for _ in range(MAX_RETRIES):
        req = urllib.request.Request(
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "AlbumPickerScript/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as res:
                return True, f"Posted to Discord (status {res.status})"
        except urllib.error.HTTPError as e:
            if e.code != 429:
                return False, f"Discord post failed: {e}"
            try:
                retry_after = float(json.loads(e.read().decode("utf-8")).get("retry_after", 5))
            except Exception:
                retry_after = 5
            time.sleep(retry_after)
        except Exception as e:
            return False, f"Discord post failed: {e}"
    return False, "Failed to post to Discord after maximum retries."
