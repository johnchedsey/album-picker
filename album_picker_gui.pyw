"""
Album Picker GUI - Windows front end for albumfinder.py + pick_album.py.

  * Refresh Library: scans <library>/<Artist>/<Album>/, offers to add albums
    that are not already queued and have not been picked before, and offers to
    remove queued albums whose folders have been deleted.
  * Random Pick!: pops a random album from the queue CSV, logs it to the
    history file, and shows a "Post To Discord" button to post it.

The queue CSV keeps the same format albumfinder.py writes, so pick_album.py
still works against it. Picks are logged to played.csv next to the queue.

Usage: double-click album_picker_gui.pyw (or: pythonw album_picker_gui.pyw)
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
import tkinter as tk
import traceback
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Callable
from tkinter import filedialog, font, messagebox, ttk

import album_info
from album_info import describe as describe_album, search_terms, with_info
from audiolength import AUDIO_EXTS, album_length, format_length
from envfile import ANTHROPIC_KEY, DISCOGS_KEY, WEBHOOK_KEY, get_env, set_env
from version import __version__

APP_DIR = (
    Path(sys.executable).parent if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
CONFIG_PATH = APP_DIR / "album_picker_config.json"
QUEUE_HEADER = ["First_Level_Directory", "Second_Level_Directory", "Created_Date"]
HISTORY_HEADER = ["Artist", "Album", "Created_Date", "Picked_Date", "Status", "Length", "Starred"]
STAR_ON, STAR_OFF = "★", "☆"  # Recent picks Starred column; played.csv stores "1" / ""
DATE_FMT = "%Y-%m-%d %H:%M:%S"  # stored in the CSVs; pick_album.py parses this exact format
MAX_RETRIES = 5
RECENT_COUNT = 25  # default number of Recent picks shown; 0 shows them all
# <Artist>/<Album> folders never scanned (may hold incomplete downloads); lower-case, same list as albumfinder.py.
# Also matched one level up, as <library root>/<Artist>, when the library root itself is e.g. .../Incoming.
EXCLUDED_ALBUMS = {("incoming", "complete"), ("incoming", "downloading")}

# Ratio of the screen's DPI to the classic 96 DPI; set in main() once Tk is up.
SCALE = 1.0


def px(n: float) -> int:
    """Scale a layout size given in 96-DPI pixels to the current display."""
    return round(n * SCALE)


DEFAULT_CONFIG = {
    "library_dir": "",
    "csv_path": str(APP_DIR / "albums.csv"),
    "webhook_url": "",
    "post_to_discord": True,
    "auto_post": False,  # post each pick to Discord as soon as it is made
    "anthropic_api_key": "",  # secret: lives in .env, never in the JSON config
    "album_info": False,  # add album info under each Discord post (album_info_mode says what)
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
    "recent_columns": {},  # Recent picks column widths in screen pixels, by column id
    "recent_starred_only": False,  # Recent picks shows only starred rows (toggled by the ★ heading)
}
ARTIST_MODES = ("artist", "artist_newest")  # pick_mode values that pick a random artist first


# --- Config ---

def load_config() -> dict:
    """Settings come from the JSON config; the webhook URL (a secret) comes from .env."""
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
    config["anthropic_api_key"] = get_env(ANTHROPIC_KEY)
    config["discogs_token"] = get_env(DISCOGS_KEY)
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
    """What album info to add under Discord posts: "comment" or "genres", or None when it's off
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
SECRET_KEYS = {"webhook_url": WEBHOOK_KEY, "anthropic_api_key": ANTHROPIC_KEY, "discogs_token": DISCOGS_KEY}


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


def discord_message(artist: str, album: str, info: dict | None = None, length: str = "") -> str:
    """The Discord post for this album folder. With an album_info.describe() result (info), its
    searched names (cleaned, or as edited in LookupDialog) replace the folder names. length
    ("17:26", "1:02:03") goes in brackets after the album name."""
    names = (display_artist(artist), display_album(album, artist))
    if info:
        names = album_info.message_names(info, *names)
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


# --- Cover art ---

COVER_NAMES = ("cover.jpg", "folder.jpg", "albumart.jpg")
COVER_SIZE = 140  # longest side, in 96-DPI pixels

_gdiplus = None
_gdiplus_lock = threading.Lock()


def _gdiplus_dll():
    """Start GDI+ once and return the DLL (Tk 8.6 can't decode JPEG on its own)."""
    global _gdiplus
    with _gdiplus_lock:
        if _gdiplus is None:
            import ctypes

            class StartupInput(ctypes.Structure):
                _fields_ = [("version", ctypes.c_uint32), ("callback", ctypes.c_void_p),
                            ("no_thread", ctypes.c_int), ("no_codecs", ctypes.c_int)]

            dll = ctypes.windll.gdiplus
            token = ctypes.c_size_t()
            if dll.GdiplusStartup(ctypes.byref(token), ctypes.byref(StartupInput(1, None, 0, 0)), None):
                raise OSError("GDI+ failed to start")
            _gdiplus = dll
    return _gdiplus


def find_cover(album_dir: Path) -> Path | None:
    for name in COVER_NAMES:
        path = album_dir / name
        if path.is_file():
            return path
    return None


def load_cover_ppm(path: Path, max_side: int) -> tuple[bytes, tuple[int, int]]:
    """Decode an image with GDI+, scale it to fit max_side, and return it as PPM data
    along with the original (width, height) in pixels."""
    import ctypes

    class BitmapData(ctypes.Structure):
        _fields_ = [("width", ctypes.c_uint), ("height", ctypes.c_uint), ("stride", ctypes.c_int),
                    ("format", ctypes.c_int), ("scan0", ctypes.c_void_p), ("reserved", ctypes.c_void_p)]

    argb32 = 0x0026200A  # PixelFormat32bppARGB
    gdi = _gdiplus_dll()
    src, dst, graphics = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    try:
        if gdi.GdipCreateBitmapFromFile(ctypes.c_wchar_p(str(path)), ctypes.byref(src)):
            raise OSError(f"Could not decode {path}")
        w, h = ctypes.c_uint(), ctypes.c_uint()
        gdi.GdipGetImageWidth(src, ctypes.byref(w))
        gdi.GdipGetImageHeight(src, ctypes.byref(h))
        if not w.value or not h.value:
            raise OSError(f"Empty image {path}")
        size = (w.value, h.value)
        ratio = max_side / max(w.value, h.value)
        tw, th = max(1, round(w.value * ratio)), max(1, round(h.value * ratio))

        gdi.GdipCreateBitmapFromScan0(tw, th, 0, argb32, None, ctypes.byref(dst))
        gdi.GdipGetImageGraphicsContext(dst, ctypes.byref(graphics))
        gdi.GdipSetInterpolationMode(graphics, 7)  # high-quality bicubic
        gdi.GdipDrawImageRectI(graphics, src, 0, 0, tw, th)

        rect = (ctypes.c_int * 4)(0, 0, tw, th)
        data = BitmapData()
        if gdi.GdipBitmapLockBits(dst, rect, 1, argb32, ctypes.byref(data)):
            raise OSError(f"Could not read pixels of {path}")
        try:
            raw = ctypes.string_at(data.scan0, data.stride * th)
        finally:
            gdi.GdipBitmapUnlockBits(dst, ctypes.byref(data))
    finally:
        if graphics:
            gdi.GdipDeleteGraphics(graphics)
        for image in (dst, src):
            if image:
                gdi.GdipDisposeImage(image)

    # BGRA rows (possibly padded) -> packed RGB.
    rgb = bytearray(tw * th * 3)
    for y in range(th):
        row = raw[y * data.stride: y * data.stride + tw * 4]
        out = y * tw * 3
        rgb[out: out + tw * 3: 3] = row[2::4]
        rgb[out + 1: out + tw * 3: 3] = row[1::4]
        rgb[out + 2: out + tw * 3: 3] = row[0::4]
    return f"P6\n{tw} {th}\n255\n".encode("ascii") + bytes(rgb), size


# --- Dialogs ---

class SettingsDialog(tk.Toplevel):
    def __init__(self, parent: tk.Tk, config: dict):
        super().__init__(parent)
        self.title("Settings")
        self.transient(parent)
        self.resizable(True, False)
        self.result = None
        self.rebuild = False  # set when closed with "Rebuild queue…"

        self.library = tk.StringVar(value=config["library_dir"])
        self.csv_path = tk.StringVar(value=config["csv_path"])
        self.webhook = tk.StringVar(value=config["webhook_url"])
        self.post = tk.BooleanVar(value=config["post_to_discord"])
        self.auto_post = tk.BooleanVar(value=config.get("auto_post", False))
        self.api_key = tk.StringVar(value=config.get("anthropic_api_key", ""))
        self.album_info = tk.BooleanVar(value=config.get("album_info", False))
        self.info_mode = tk.StringVar(value=config.get("album_info_mode", "comment"))
        self.confirm_lookup = tk.BooleanVar(value=config.get("confirm_lookup", True))
        self.discogs_token = tk.StringVar(value=config.get("discogs_token", ""))
        self.lookup_order = list(config["lookup_order"])
        self.lookup_on = {s: tk.BooleanVar(value=s not in config["lookup_off"]) for s in self.lookup_order}
        self.persona_on = {p: tk.BooleanVar(value=p not in config["personas_off"]) for p in album_info.PERSONAS}
        self.recent_count = tk.StringVar(value=str(config.get("recent_count", RECENT_COUNT)))
        self.replay = tk.BooleanVar(value=config.get("replay_enabled", False))
        self.history = tk.StringVar()
        self.csv_path.trace_add("write", lambda *_: self.update_history_path())
        self.update_history_path()

        frm = ttk.Frame(self, padding=px(12))
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(1, weight=1)

        ttk.Label(frm, text="Music library folder:").grid(row=0, column=0, sticky="w", pady=px(4))
        ttk.Entry(frm, textvariable=self.library, width=60).grid(row=0, column=1, sticky="ew", padx=px(6))
        ttk.Button(frm, text="Browse...", command=self.browse_library).grid(row=0, column=2)

        ttk.Label(frm, text="Queue CSV file:").grid(row=1, column=0, sticky="w", pady=px(4))
        ttk.Entry(frm, textvariable=self.csv_path, width=60).grid(row=1, column=1, sticky="ew", padx=px(6))
        ttk.Button(frm, text="Browse...", command=self.browse_csv).grid(row=1, column=2)

        # The played log always lives beside the queue CSV, so it is shown but not editable.
        ttk.Label(frm, text="Recent picks log:").grid(row=2, column=0, sticky="w", pady=px(4))
        ttk.Entry(frm, textvariable=self.history, width=60, state="readonly").grid(
            row=2, column=1, sticky="ew", padx=px(6))
        ttk.Button(frm, text="Show in folder", command=lambda: show_in_folder(Path(self.history.get()))).grid(
            row=2, column=2)

        ttk.Label(frm, text="Recent picks to show:").grid(row=3, column=0, sticky="w", pady=px(4))
        count_row = ttk.Frame(frm)
        count_row.grid(row=3, column=1, sticky="w", padx=px(6))
        ttk.Spinbox(count_row, textvariable=self.recent_count, from_=0, to=10000, increment=5, width=8).pack(
            side="left")
        ttk.Label(count_row, text="(0 = show all)", foreground="gray").pack(side="left", padx=px(6))

        ttk.Label(frm, text="Discord webhook URL:").grid(row=4, column=0, sticky="w", pady=px(4))
        ttk.Entry(frm, textvariable=self.webhook, width=60, show="•").grid(row=4, column=1, sticky="ew", padx=px(6))

        self.post_check = ttk.Checkbutton(frm, text="Show “Post To Discord” button", variable=self.post)
        self.post_check.grid(row=5, column=1, sticky="w", pady=px(4), padx=px(6))
        # Unticking auto-post brings the Post To Discord button back (command only fires on a click).
        self.auto_post_check = ttk.Checkbutton(
            frm, text="Automatically post to Discord", variable=self.auto_post,
            command=lambda: self.auto_post.get() or self.post.set(True))
        self.auto_post_check.grid(row=6, column=1, sticky="w", pady=px(4), padx=px(6))

        # Album info under the post (album_info.py): facts from the lookup services, written up by
        # Claude, or just the release year and genres they list.
        ttk.Label(frm, text="Anthropic API key:").grid(row=7, column=0, sticky="w", pady=px(4))
        ttk.Entry(frm, textvariable=self.api_key, width=60, show="•").grid(row=7, column=1, sticky="ew", padx=px(6))
        ttk.Label(frm, text="Discogs token:").grid(row=8, column=0, sticky="w", pady=px(4))
        ttk.Entry(frm, textvariable=self.discogs_token, width=60, show="•").grid(
            row=8, column=1, sticky="ew", padx=px(6))
        comment_box = ttk.Frame(frm)
        comment_box.grid(row=9, column=1, sticky="w", pady=px(4), padx=px(6))
        self.album_info_check = ttk.Checkbutton(
            comment_box, text="Add album info to Discord posts", variable=self.album_info)
        self.album_info_check.pack(anchor="w")
        self.mode_comment_radio = ttk.Radiobutton(
            comment_box, text="AI comment (facts from a music database, written up by Claude; "
                              "needs the Anthropic API key)",
            variable=self.info_mode, value="comment")
        self.mode_comment_radio.pack(anchor="w", padx=(px(22), 0), pady=(px(4), 0))
        self.mode_genres_radio = ttk.Radiobutton(
            comment_box, text="Release year and genres (from every lookup service below, combined; no AI)",
            variable=self.info_mode, value="genres")
        self.mode_genres_radio.pack(anchor="w", padx=(px(22), 0), pady=(px(2), 0))
        self.confirm_lookup_check = ttk.Checkbutton(
            comment_box, text="Confirm the album search (artist and album) before posting",
            variable=self.confirm_lookup)
        self.confirm_lookup_check.pack(anchor="w", padx=(px(22), 0), pady=(px(4), 0))
        # The lookup services, best first: the first that finds the album wins, the rest are fallbacks.
        sources = ttk.Frame(comment_box)
        sources.pack(anchor="w", padx=(px(22), 0), pady=(px(6), 0))
        self.sources_label = ttk.Label(sources)
        self.sources_label.pack(anchor="w")
        self.sources_rows = ttk.Frame(sources)
        self.sources_rows.pack(anchor="w", padx=(px(10), 0))
        self.source_widgets: dict[str, tuple] = {}
        self.build_sources()
        # Who writes the comment: one of the ticked personas at random, never the same twice in a row.
        personas = ttk.Frame(comment_box)
        personas.pack(anchor="w", padx=(px(22), 0), pady=(px(6), 0))
        self.personas_label = ttk.Label(personas, text="Comment personas (one of these writes each "
                                                       "comment, at random, never the same twice in a row):")
        self.personas_label.pack(anchor="w")
        persona_grid = ttk.Frame(personas)
        persona_grid.pack(anchor="w", padx=(px(10), 0))
        self.persona_checks = []
        for i, (persona, info) in enumerate(album_info.PERSONAS.items()):
            check = ttk.Checkbutton(persona_grid, text=info["name"], variable=self.persona_on[persona])
            check.grid(row=i // 4, column=i % 4, sticky="w", padx=(0, px(14)), pady=px(1))
            self.persona_checks.append(check)

        self.webhook.trace_add("write", lambda *_: self.update_discord_options())
        self.album_info.trace_add("write", lambda *_: self.update_discord_options())
        self.info_mode.trace_add("write", lambda *_: self.update_discord_options())
        self.auto_post.trace_add("write", lambda *_: self.update_discord_options())
        self.api_key.trace_add("write", lambda *_: self.update_discord_options())
        self.discogs_token.trace_add("write", lambda *_: self.update_sources())
        self.update_discord_options()

        ttk.Checkbutton(frm, text="Show “Replay” button (a random album you've already played, "
                                  "without changing the queue or the log)",
                        variable=self.replay).grid(row=10, column=1, sticky="w", pady=px(4), padx=px(6))

        # Random Pick! options. In "album" mode the artist weightings don't apply and are greyed out.
        # The two album-count weightings contradict each other, so ticking one greys out the other;
        # the wait option combines with either, and skip-recent works in both modes.
        weight = config.get("artist_weight", "equal")
        mode = config.get("pick_mode")
        self.pick_mode = tk.StringVar(value=mode if mode in ARTIST_MODES else "album")
        self.weight_count = tk.BooleanVar(value=weight == "count")
        self.weight_sqrt = tk.BooleanVar(value=weight == "sqrt")
        self.favor_wait = tk.BooleanVar(value=config.get("artist_favor_wait", False))
        self.skip_recent = tk.BooleanVar(value=config.get("artist_skip_recent", False))
        self.skip_count = tk.StringVar(value=str(config.get("artist_skip_count", 10)))
        artist = ttk.LabelFrame(frm, text="Random pick mode", padding=px(8))
        artist.grid(row=11, column=0, columnspan=3, sticky="ew", pady=(px(10), 0))
        ttk.Radiobutton(artist, text="Any album at random (every queued album has the same chance)",
                        variable=self.pick_mode, value="album",
                        command=self.update_artist_options).pack(anchor="w", pady=px(2))
        ttk.Radiobutton(artist, text="Random artist, then their oldest queued album",
                        variable=self.pick_mode, value="artist",
                        command=self.update_artist_options).pack(anchor="w", pady=px(2))
        ttk.Radiobutton(artist, text="Random artist, then their newest queued album",
                        variable=self.pick_mode, value="artist_newest",
                        command=self.update_artist_options).pack(anchor="w", pady=px(2))
        favor = ttk.Frame(artist)
        favor.pack(anchor="w", padx=(px(22), 0))
        self.artist_note = ttk.Label(favor, foreground="gray", wraplength=px(540), justify="left")
        self.artist_note.pack(anchor="w", pady=(0, px(2)))
        self.weight_count_check = ttk.Checkbutton(
            favor, text="Artists with more albums selected much more frequently (strong mode)",
            variable=self.weight_count, command=self.update_artist_options)
        self.weight_count_check.pack(anchor="w", pady=px(2))
        self.weight_sqrt_check = ttk.Checkbutton(
            favor, text="Artists with more albums selected somewhat more frequently (gentle mode)",
            variable=self.weight_sqrt, command=self.update_artist_options)
        self.weight_sqrt_check.pack(anchor="w", pady=px(2))
        self.weight_note = ttk.Label(favor, foreground="gray")
        self.weight_note.pack(anchor="w", padx=(px(22), 0))
        self.favor_wait_check = ttk.Checkbutton(
            favor, text="Favor artists whose oldest queued album has waited longest",
            variable=self.favor_wait)
        self.favor_wait_check.pack(anchor="w", pady=px(2))
        skip_row = ttk.Frame(artist)
        skip_row.pack(anchor="w", pady=px(2))
        ttk.Checkbutton(skip_row, text="Skip artists picked in the last", variable=self.skip_recent,
                        command=self.update_artist_options).pack(side="left")
        self.skip_spin = ttk.Spinbox(skip_row, textvariable=self.skip_count, from_=1, to=1000, width=6)
        self.skip_spin.pack(side="left", padx=px(4))
        ttk.Label(skip_row, text="picks (everyone is allowed if that skips all)").pack(side="left")
        self.update_artist_options()

        btns = ttk.Frame(frm)
        btns.grid(row=12, column=0, columnspan=3, sticky="ew", pady=(px(10), 0))
        ttk.Button(btns, text="Rebuild queue…", command=self.on_rebuild).pack(side="left")
        ttk.Label(btns, text=f"v{__version__}", foreground="gray").pack(side="left", padx=px(10))
        ttk.Button(btns, text="Save", command=self.on_save).pack(side="right", padx=px(4))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="right")

        self.bind("<Escape>", lambda e: self.destroy())
        self.grab_set()

    def update_discord_options(self):
        """Without a webhook neither Discord option applies; auto-post makes the button redundant.
        Album info needs the webhook; the AI comment also needs an Anthropic API key (without one,
        the year-and-genres mode is chosen instead)."""
        if not self.api_key.get().strip() and self.info_mode.get() == "comment":
            self.info_mode.set("genres")  # re-runs this method through the trace
            return
        if self.webhook.get().strip():
            self.album_info_check.state(["!disabled"])
        elif self.album_info.get():
            self.album_info.set(False)  # re-runs this method through the trace
            return
        else:
            self.album_info_check.state(["disabled"])
        on = self.album_info.get()
        self.mode_comment_radio.state(["!disabled"] if on and self.api_key.get().strip() else ["disabled"])
        self.mode_genres_radio.state(["!disabled"] if on else ["disabled"])
        self.confirm_lookup_check.state(["!disabled"] if on else ["disabled"])
        self.update_sources()
        self.update_personas()
        if not self.webhook.get().strip():
            self.post.set(False)
            self.auto_post.set(False)
            self.post_check.state(["disabled"])
            self.auto_post_check.state(["disabled"])
            return
        self.auto_post_check.state(["!disabled"])
        if self.auto_post.get():
            self.post.set(False)
            self.post_check.state(["disabled"])
        else:
            self.post_check.state(["!disabled"])

    def source_has_key(self, service: str) -> bool:
        """Whether this lookup service can run: Discogs needs the token typed above."""
        return album_info.SERVICES[service]["key"] != DISCOGS_KEY or bool(self.discogs_token.get().strip())

    def build_sources(self):
        """One row per lookup service, in rank order: its number, an on/off box, and ▲/▼ to move it."""
        for child in self.sources_rows.winfo_children():
            child.destroy()
        self.source_widgets = {}
        for rank, service in enumerate(self.lookup_order, 1):
            row = ttk.Frame(self.sources_rows)
            row.pack(anchor="w", pady=px(1))
            ttk.Label(row, text=f"{rank}.", width=3).pack(side="left")
            check = ttk.Checkbutton(row, text=album_info.SERVICES[service]["name"], width=14,
                                    variable=self.lookup_on[service])
            check.pack(side="left")
            up = ttk.Button(row, text="▲", width=3, command=lambda s=service: self.move_source(s, -1))
            up.pack(side="left")
            down = ttk.Button(row, text="▼", width=3, command=lambda s=service: self.move_source(s, 1))
            down.pack(side="left", padx=(px(2), 0))
            note = ttk.Label(row, foreground="gray")
            note.pack(side="left", padx=(px(8), 0))
            self.source_widgets[service] = (check, up, down, note)
        self.update_sources()

    def move_source(self, service: str, step: int):
        i = self.lookup_order.index(service)
        j = i + step
        if 0 <= j < len(self.lookup_order):
            self.lookup_order[i], self.lookup_order[j] = self.lookup_order[j], self.lookup_order[i]
            self.build_sources()

    def update_sources(self):
        """Grey out the service list with the comment off, the ends' ▲/▼, and Discogs without a
        token (it keeps its tick, and is used once a token is added)."""
        if not self.source_widgets:
            return  # called by a trace before build_sources() ran
        on = self.album_info.get()
        self.sources_label.state(["!disabled"] if on else ["disabled"])
        self.sources_label["text"] = (
            "Look the album up on (every one ticked is searched; the year and genres are combined, "
            "in this order):" if self.info_mode.get() == "genres" else
            "Look the album up on, in this order (the first that finds it is used, the rest are fallbacks):")
        last = len(self.lookup_order) - 1
        for i, service in enumerate(self.lookup_order):
            check, up, down, note = self.source_widgets[service]
            has_key = self.source_has_key(service)
            check.state(["!disabled"] if on and has_key else ["disabled"])
            up.state(["!disabled"] if on and i > 0 else ["disabled"])
            down.state(["!disabled"] if on and i < last else ["disabled"])
            note["text"] = "" if has_key else "needs a Discogs token (above)"

    def update_personas(self):
        """Grey out the persona boxes with the comment off (or the year-and-genres mode chosen)."""
        on = self.album_info.get() and self.info_mode.get() == "comment"
        for widget in [self.personas_label] + self.persona_checks:
            widget.state(["!disabled"] if on else ["disabled"])

    def update_artist_options(self):
        """Grey out the artist weightings in album mode, whichever album-count weighting contradicts
        the ticked one, and the unused skip count."""
        if self.weight_count.get() and self.weight_sqrt.get():  # a config can't say both, but be safe
            self.weight_sqrt.set(False)
        artist_mode = self.pick_mode.get() in ARTIST_MODES
        for check, other in ((self.weight_count_check, self.weight_sqrt),
                             (self.weight_sqrt_check, self.weight_count)):
            check.state(["disabled"] if other.get() or not artist_mode else ["!disabled"])
        self.favor_wait_check.state(["!disabled"] if artist_mode else ["disabled"])
        self.artist_note["text"] = ("With nothing ticked, every artist has the same chance." if artist_mode
                                    else "These only apply to the random-artist modes.")
        self.weight_note["text"] = ("Strong and gentle mode can't be combined; untick one to use the other."
                                    if artist_mode and (self.weight_count.get() or self.weight_sqrt.get()) else "")
        self.skip_spin.state(["!disabled"] if self.skip_recent.get() else ["disabled"])

    def update_history_path(self):
        csv_path = self.csv_path.get().strip()
        self.history.set(str(history_path(Path(csv_path))) if csv_path else "")

    def browse_library(self):
        path = filedialog.askdirectory(parent=self, initialdir=self.library.get() or None)
        if path:
            self.library.set(str(Path(path)))

    def browse_csv(self):
        current = Path(self.csv_path.get()) if self.csv_path.get() else APP_DIR / "albums.csv"
        path = filedialog.asksaveasfilename(
            parent=self, initialdir=current.parent, initialfile=current.name,
            defaultextension=".csv", filetypes=[("CSV files", "*.csv")],
            confirmoverwrite=False, title="Choose queue CSV (existing or new)",
        )
        if path:
            self.csv_path.set(str(Path(path)))

    def on_save(self):
        if not Path(self.library.get()).is_dir():
            messagebox.showerror("Settings", "Please choose a valid music library folder.", parent=self)
            return
        if not self.csv_path.get().strip():
            messagebox.showerror("Settings", "Please choose a queue CSV file.", parent=self)
            return
        try:
            recent_count = int(self.recent_count.get().strip())
            if recent_count < 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Settings", "Recent picks to show must be a whole number (0 = all).", parent=self)
            return
        try:
            skip_count = int(self.skip_count.get().strip())
            if skip_count < 1:
                raise ValueError
        except ValueError:
            if self.skip_recent.get():
                messagebox.showerror("Settings", "The number of picks to skip artists from must be "
                                     "a whole number of at least 1.", parent=self)
                return
            skip_count = 10  # option is off; keep a sane value for when it's turned on
        if self.album_info.get() and not any(
                self.lookup_on[s].get() and self.source_has_key(s) for s in self.lookup_order):
            messagebox.showerror("Settings", "Album info needs at least one lookup service turned on "
                                 "(Discogs also needs a token).", parent=self)
            return
        if self.album_info.get() and self.info_mode.get() == "comment" and \
                not any(v.get() for v in self.persona_on.values()):
            messagebox.showerror("Settings", "The AI comment needs at least one persona turned on.",
                                 parent=self)
            return
        self.result = {
            "library_dir": self.library.get().strip(),
            "csv_path": self.csv_path.get().strip(),
            "webhook_url": self.webhook.get().strip(),
            "post_to_discord": self.post.get(),
            "auto_post": self.auto_post.get(),
            "anthropic_api_key": self.api_key.get().strip(),
            "album_info": self.album_info.get(),
            "album_info_mode": self.info_mode.get(),
            "confirm_lookup": self.confirm_lookup.get(),
            "discogs_token": self.discogs_token.get().strip(),
            "lookup_order": list(self.lookup_order),
            "lookup_off": [s for s in self.lookup_order if not self.lookup_on[s].get()],
            "personas_off": [p for p, on in self.persona_on.items() if not on.get()],
            "replay_enabled": self.replay.get(),
            "recent_count": recent_count,
            "pick_mode": self.pick_mode.get(),
            "artist_weight": "count" if self.weight_count.get() else "sqrt" if self.weight_sqrt.get() else "equal",
            "artist_favor_wait": self.favor_wait.get(),
            "artist_skip_recent": self.skip_recent.get(),
            "artist_skip_count": skip_count,
        }
        self.destroy()

    def on_rebuild(self):
        """Save the settings, then have the main window rebuild the queue from a full rescan."""
        self.on_save()
        self.rebuild = self.result is not None


class NoAudioDialog(tk.Toplevel):
    """List album folders with no audio files so the user can delete them in File Explorer.

    Not modal, so it can stay open while folders are deleted; "Check again" drops the ones that are gone.
    """

    def __init__(self, parent: tk.Tk, library: Path, albums: list[tuple[list[str], str]]):
        super().__init__(parent)
        self.title("Album folders with no audio")
        self.geometry(f"{px(760)}x{px(420)}")
        self.library = library
        self.albums = albums

        frm = ttk.Frame(self, padding=px(12))
        frm.pack(fill="both", expand=True)
        self.message_var = tk.StringVar()
        ttk.Label(frm, textvariable=self.message_var, foreground="gray", wraplength=px(720), justify="left").pack(
            anchor="w", pady=(0, px(4)))

        list_frame = ttk.Frame(frm)
        list_frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(list_frame, columns=("artist", "album", "contents"), show="headings",
                                 selectmode="browse")
        for col, label, width in (("artist", "Artist", 180), ("album", "Album", 320), ("contents", "Contents", 180)):
            self.tree.heading(col, text=label)
            self.tree.column(col, width=px(width), anchor="w")
        self.tree.tag_configure("odd", background="#f0f0f0")
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda e: self.open_folder())
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.update_buttons())

        btns = ttk.Frame(frm)
        btns.pack(fill="x", pady=(px(10), 0))
        self.open_btn = ttk.Button(btns, text="Open folder", command=self.open_folder)
        self.open_btn.pack(side="left")
        ttk.Button(btns, text="Close", command=self.destroy).pack(side="right")
        ttk.Button(btns, text="Check again", command=self.recheck).pack(side="right", padx=px(4))

        self.bind("<Escape>", lambda e: self.destroy())
        self.fill()

    def fill(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for i, ((artist, album, *_), note) in enumerate(self.albums):
            self.tree.insert("", "end", iid=str(i), values=(artist, album, note), tags=("odd",) if i % 2 else ())
        if self.albums:
            self.message_var.set(
                f"{len(self.albums)} album folder(s) contain no audio files. Use Open folder (or double-click) to "
                "check and delete them, then click Check again. Refresh Library removes deleted folders from the queue.")
        else:
            self.message_var.set("Every album folder contains audio files.")
        self.update_buttons()

    def update_buttons(self) -> None:
        self.open_btn.state(["!disabled"] if self.tree.selection() else ["disabled"])

    def selected_path(self) -> Path | None:
        selected = self.tree.selection()
        if not selected:
            return None
        artist, album = self.albums[int(selected[0])][0][:2]
        return self.library / artist / album

    def open_folder(self) -> None:
        path = self.selected_path()
        if not path:
            return
        try:
            os.startfile(path)
        except OSError as e:
            messagebox.showerror("Open folder", f"Could not open {path}:\n{e}", parent=self)

    def recheck(self) -> None:
        self.albums = find_albums_without_audio(self.library, [row for row, _ in self.albums])
        self.fill()


class SyncDialog(tk.Toplevel):
    """Review changes found by a library scan: new albums and deleted albums."""

    def __init__(self, parent: tk.Tk, new: list[list[str]], missing: list[list[str]]):
        super().__init__(parent)
        self.title("Library changes")
        self.transient(parent)
        self.geometry(f"{px(680)}x{px(600 if new and missing else 420)}")
        self.minsize(px(480), px(360 if new and missing else 260))
        self.new = new
        self.missing = missing
        self.result = None  # (to_add, to_skip, to_remove)
        self.new_list = self.missing_list = None

        frm = ttk.Frame(self, padding=px(12))
        frm.pack(fill="both", expand=True)

        # Buttons are packed first so the expanding lists below can never squeeze them out of view.
        btns = ttk.Frame(frm)
        btns.pack(side="bottom", fill="x", pady=(px(10), 0))
        ttk.Button(btns, text="Apply changes", command=self.on_ok).pack(side="right", padx=px(4))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="right")
        actions = []
        if new:
            actions.append("add the selected new albums to the queue")
        if missing:
            actions.append("remove the selected deleted albums from it")
        ttk.Label(btns, text="Apply changes will " + " and ".join(actions) + ".", foreground="gray").pack(
            side="left")

        if new:
            self.new_list = self._section(
                frm, f"New albums ({len(new)})",
                "Selected albums will be added to the queue. Unselected albums are remembered "
                "as already heard, so they won't show up again.",
                [f"{a} — {b}    (added {c[:10]})" for a, b, c in new],
            )
        if missing:
            self.missing_list = self._section(
                frm, f"Deleted from library ({len(missing)})",
                "These queued albums no longer exist in the library folder. "
                "Selected albums will be removed from the queue.",
                [f"{a} — {b}" for a, b, *_ in missing],
            )

        self.bind("<Escape>", lambda e: self.destroy())
        self.grab_set()

    def _section(self, parent, title: str, help_text: str, items: list[str]) -> tk.Listbox:
        box = ttk.LabelFrame(parent, text=title, padding=px(8))
        box.pack(fill="both", expand=True, pady=(0, px(8)))
        ttk.Label(box, text=help_text, wraplength=px(620), justify="left").pack(anchor="w", pady=(0, px(6)))

        bar = ttk.Frame(box)
        bar.pack(side="bottom", fill="x", pady=(px(6), 0))
        list_frame = ttk.Frame(box)
        list_frame.pack(fill="both", expand=True)
        # exportselection=False keeps each list's selection independent of the other.
        listbox = tk.Listbox(list_frame, selectmode="extended", activestyle="none", exportselection=False, height=4)
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=listbox.yview)
        listbox.configure(yscrollcommand=scroll.set)
        listbox.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        for item in items:
            listbox.insert("end", item)
        listbox.selection_set(0, "end")

        ttk.Button(bar, text="Select all", command=lambda: listbox.selection_set(0, "end")).pack(side="left")
        ttk.Button(bar, text="Select none", command=lambda: listbox.selection_clear(0, "end")).pack(side="left", padx=px(4))
        return listbox

    @staticmethod
    def _split(listbox: tk.Listbox | None, rows: list[list[str]]):
        selected = set(listbox.curselection()) if listbox else set()
        return ([r for i, r in enumerate(rows) if i in selected],
                [r for i, r in enumerate(rows) if i not in selected])

    def on_ok(self):
        to_add, to_skip = self._split(self.new_list, self.new)
        to_remove, _ = self._split(self.missing_list, self.missing)
        self.result = (to_add, to_skip, to_remove)
        self.destroy()


class LookupDialog(tk.Toplevel):
    """Confirm (or edit) the artist and album about to be searched for the album info (mode, as
    album_info.MODES), on the lookup services named in sources ("MusicBrainz, then Discogs").

    result: (artist, album) to search, "skip" to post without album info, or None to cancel the post.
    """

    def __init__(self, parent: tk.Tk, artist_raw: str, album_raw: str, artist: str, album: str,
                 sources: str, mode: str = "comment"):
        super().__init__(parent)
        self.title("Look up album info")
        self.transient(parent)
        self.resizable(True, False)
        self.result = None
        self.artist = tk.StringVar(value=artist)
        self.album = tk.StringVar(value=album)

        frm = ttk.Frame(self, padding=px(12))
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(1, weight=1)
        what = "the AI comment" if mode == "comment" else "its release year and genres"
        ttk.Label(frm, text=f"Before posting, the album is looked up on {sources} for {what}. "
                            "Check the search terms, or fix them if the folder name fooled the cleanup.",
                  wraplength=px(460), justify="left").grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(frm, text="Folder:", foreground="gray").grid(row=1, column=0, sticky="nw", pady=(px(10), 0))
        ttk.Label(frm, text=f"{artist_raw}\n{album_raw}", foreground="gray", wraplength=px(400),
                  justify="left").grid(row=1, column=1, sticky="w", padx=px(6), pady=(px(10), 0))
        ttk.Label(frm, text="Artist:").grid(row=2, column=0, sticky="w", pady=(px(10), px(4)))
        artist_entry = ttk.Entry(frm, textvariable=self.artist, width=50)
        artist_entry.grid(row=2, column=1, sticky="ew", padx=px(6), pady=(px(10), px(4)))
        ttk.Label(frm, text="Album:").grid(row=3, column=0, sticky="w", pady=px(4))
        ttk.Entry(frm, textvariable=self.album, width=50).grid(row=3, column=1, sticky="ew", padx=px(6))
        ttk.Label(frm, text="Leave Album empty to look up the artist only.", foreground="gray").grid(
            row=4, column=1, sticky="w", padx=px(6))

        btns = ttk.Frame(frm)
        btns.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(px(12), 0))
        self.search_btn = ttk.Button(btns, text="Search", command=self.on_search, default="active")
        self.search_btn.pack(side="right", padx=(px(4), 0))
        ttk.Button(btns, text="Post without comment" if mode == "comment" else "Post without album info",
                   command=self.on_skip).pack(side="right", padx=px(4))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="right")
        self.artist.trace_add("write", lambda *_: self.search_btn.state(
            ["!disabled"] if self.artist.get().strip() else ["disabled"]))

        self.bind("<Return>", lambda e: self.on_search())
        self.bind("<Escape>", lambda e: self.destroy())
        artist_entry.focus_set()
        artist_entry.select_range(0, "end")
        self.grab_set()

    def on_search(self):
        if self.artist.get().strip():  # the artist is always needed
            self.result = (self.artist.get().strip(), self.album.get().strip())
            self.destroy()

    def on_skip(self):
        self.result = "skip"
        self.destroy()


class PickListMixin:
    """Select/double-click handling for a dialog with self.tree, self.select_btn and self.matches."""

    # Provided by the dialog class (and tk.Toplevel); declared here for the type checker.
    tree: ttk.Treeview
    select_btn: ttk.Button
    matches: list[list[str]]
    result: list[str] | None
    destroy: Callable[[], None]

    def update_select_button(self) -> None:
        self.select_btn.state(["!disabled"] if self.tree.selection() else ["disabled"])

    def on_double_click(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if iid:
            self.tree.selection_set(iid)
            self.on_select()

    def on_select(self) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        self.result = self.matches[int(selected[0])]
        self.destroy()


class ShortlistDialog(PickListMixin, tk.Toplevel):
    """Show a short ranked list of queued albums; pick one with Select or a double-click.

    rows are queue rows; extra is an optional (column label, values) shown as a last column.
    """

    def __init__(self, parent: tk.Tk, title: str, rows: list[list[str]], extra: tuple[str, list[str]] | None = None):
        super().__init__(parent)
        self.title(title)
        self.transient(parent)
        self.geometry(f"{px(720)}x{px(400)}")
        self.matches = rows
        self.result = None  # the chosen queue row

        frm = ttk.Frame(self, padding=px(12))
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="Select an album and click Select (or double-click it).", foreground="gray").pack(
            anchor="w", pady=(0, px(4)))

        columns = [("artist", "Artist", 180), ("album", "Album", 280), ("added", "Date Added", 110)]
        if extra:
            columns.append(("extra", extra[0], 90))
        list_frame = ttk.Frame(frm)
        list_frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(list_frame, columns=[c[0] for c in columns], show="headings", selectmode="browse")
        for col, label, width in columns:
            self.tree.heading(col, text=label)
            self.tree.column(col, width=px(width), anchor="e" if col == "extra" else "w", stretch=col != "extra")
        self.tree.tag_configure("odd", background="#f0f0f0")
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        for i, (artist, album, created, *_) in enumerate(rows):
            values = (artist, album, created[:10]) + ((extra[1][i],) if extra else ())
            self.tree.insert("", "end", iid=str(i), values=values, tags=("odd",) if i % 2 else ())
        self.tree.bind("<Double-1>", self.on_double_click)
        self.tree.bind("<Return>", lambda e: self.on_select())
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.update_select_button())

        btns = ttk.Frame(frm)
        btns.pack(fill="x", pady=(px(10), 0))
        self.select_btn = ttk.Button(btns, text="Select", command=self.on_select)
        self.select_btn.pack(side="right", padx=px(4))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="right")
        self.update_select_button()

        self.bind("<Escape>", lambda e: self.destroy())
        self.tree.focus_set()
        self.grab_set()


class ManualPickDialog(PickListMixin, tk.Toplevel):
    """Search queued albums by artist folder name; pick one with Select or a double-click."""

    def __init__(self, parent: tk.Tk, queue: list[list[str]]):
        super().__init__(parent)
        self.title("Search for album")
        self.transient(parent)
        self.geometry(f"{px(640)}x{px(460)}")
        self.queue = queue
        self.matches: list[list[str]] = []
        self.result = None  # the chosen queue row

        frm = ttk.Frame(self, padding=px(12))
        frm.pack(fill="both", expand=True)

        bar = ttk.Frame(frm)
        bar.pack(fill="x")
        ttk.Label(bar, text="Artist folder:").pack(side="left")
        self.query = tk.StringVar()
        entry = ttk.Entry(bar, textvariable=self.query)
        entry.pack(side="left", fill="x", expand=True, padx=px(6))
        entry.bind("<Return>", lambda e: self.search())
        ttk.Button(bar, text="Search", command=self.search).pack(side="left")
        self.query.trace_add("write", lambda *_: self.on_query_changed())

        self.message_var = tk.StringVar(value="Type at least 3 letters to see matches, then select an album and click "
                                              "Select (or double-click it).")
        ttk.Label(frm, textvariable=self.message_var, foreground="gray").pack(anchor="w", pady=(px(8), px(4)))

        list_frame = ttk.Frame(frm)
        list_frame.pack(fill="both", expand=True)
        # "browse" allows exactly one selected row at a time.
        self.tree = ttk.Treeview(list_frame, columns=("artist", "album", "added"), show="headings",
                                 selectmode="browse")
        for col, label, width in (("artist", "Artist", 180), ("album", "Album", 280), ("added", "Date Added", 110)):
            self.tree.heading(col, text=label)
            self.tree.column(col, width=px(width), anchor="w")
        self.tree.tag_configure("odd", background="#f0f0f0")
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", self.on_double_click)
        self.tree.bind("<Return>", lambda e: self.on_select())
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.update_select_button())

        btns = ttk.Frame(frm)
        btns.pack(fill="x", pady=(px(10), 0))
        self.select_btn = ttk.Button(btns, text="Select", command=self.on_select)
        self.select_btn.pack(side="right", padx=px(4))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="right")
        self.update_select_button()

        self.bind("<Escape>", lambda e: self.destroy())
        entry.focus_set()
        self.grab_set()

    def on_query_changed(self) -> None:
        """Search as you type once the query has 3+ characters; Enter/Search still work for shorter ones."""
        if len(self.query.get().strip()) >= 3:
            self.search()
        else:
            self.matches = []
            self.tree.delete(*self.tree.get_children())
            self.update_select_button()
            self.message_var.set("Type at least 3 letters to see matches.")

    def search(self) -> None:
        query = self.query.get().strip().casefold()
        self.tree.delete(*self.tree.get_children())
        self.update_select_button()
        if not query:
            self.matches = []
            self.message_var.set("Enter part of an artist folder name to search.")
            return
        self.matches = sorted((r for r in self.queue if query in r[0].casefold()),
                              key=lambda r: (r[0].casefold(), r[1].casefold()))
        if not self.matches:
            self.message_var.set(f"No search results for “{self.query.get().strip()}”.")
            return
        for i, (artist, album, created, *_) in enumerate(self.matches):
            self.tree.insert("", "end", iid=str(i), values=(artist, album, created[:10]),
                             tags=("odd",) if i % 2 else ())
        self.message_var.set(f"{len(self.matches)} album(s) found. Select one and click Select, "
                             "or double-click it.")


# --- Main window ---

class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.config = load_config()
        root.title(f"Album Picker v{__version__}")
        root.minsize(px(480), px(480))
        self.restore_window_size()
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        # Status bar is packed first so the expanding main frame can't squeeze it out.
        status_bar = ttk.Frame(root, relief="sunken")
        status_bar.pack(side="bottom", fill="x")
        self.status_var = tk.StringVar(value="Ready.")
        ttk.Label(status_bar, textvariable=self.status_var, anchor="w", padding=(px(8), px(2))).pack(
            side="left", fill="x", expand=True)

        frm = ttk.Frame(root, padding=px(16))
        frm.pack(fill="both", expand=True)

        # Now playing card
        card = ttk.LabelFrame(frm, text="Up next", padding=px(12))
        card.pack(fill="x")
        self.artist_var = tk.StringVar(value="—")
        self.album_var = tk.StringVar(value="Press “Random Pick!” to choose")
        self.added_var = tk.StringVar(value="")
        self.length_var = tk.StringVar(value="")
        self.length_request = 0
        # (artist, album) -> "17:26" for albums totalled this session, for the genres post: the
        # folder may be moved out of the library between the pick and the post.
        self.known_lengths: dict[tuple[str, str], str] = {}
        # Cover art, flush right, with its pixel dimensions below; empty (zero-size) when the album has none.
        cover_box = ttk.Frame(card)
        cover_box.pack(side="right", anchor="ne", padx=(px(12), 0))
        self.cover_label = ttk.Label(cover_box)
        self.cover_label.pack()
        self.cover_size_var = tk.StringVar(value="")
        ttk.Label(cover_box, textvariable=self.cover_size_var, foreground="gray").pack()
        self.cover_image = None  # keep a reference so Tk doesn't drop the image
        self.cover_request = 0
        text = ttk.Frame(card)
        text.pack(side="left", fill="x", expand=True, anchor="n")
        ttk.Label(text, textvariable=self.artist_var, font=("Segoe UI", 18, "bold")).pack(anchor="w")
        ttk.Label(text, textvariable=self.album_var, font=("Segoe UI", 14, "italic")).pack(anchor="w")
        ttk.Label(text, textvariable=self.added_var, foreground="gray").pack(anchor="w", pady=(px(4), 0))
        ttk.Label(text, textvariable=self.length_var, foreground="gray").pack(anchor="w")
        # Shown after a pick (if Discord posting is on); becomes "Retry Post" if the post fails.
        # With auto-post on it only appears once a post has failed.
        self.post_row = ttk.Frame(text)
        self.post_btn = ttk.Button(self.post_row, text="Post To Discord", command=self.post_current)
        self.post_btn.pack(side="left", ipadx=px(4))
        # Spinner right of the button while a post (and its album info lookup) runs; see set_posting().
        size, line = px(18), px(2)
        self.spinner = tk.Canvas(self.post_row, width=size, height=size, highlightthickness=0, bd=0)
        self.spinner_arc = self.spinner.create_arc(
            line, line, size - line, size - line, start=90, extent=270,
            style="arc", width=line, outline="#0078d4")
        self.spinner_job = None
        self.post_message = None  # Discord message for the current pick
        self.post_request = 0
        self.post_failed = False  # a post of the current pick has failed
        self.album_info_cache: dict[tuple[str, str], dict] = {}  # (artist, album) -> describe() result
        # (artist, album) -> the lookup search terms the user typed in LookupDialog, so a
        # Retry Post shows them again
        self.lookup_terms: dict[tuple[str, str], tuple[str, str]] = {}
        # A busy service can make a lookup wait ~30 s, and a miss falls back to the next service;
        # say so on the status line (called off the UI thread).
        album_info.on_status = lambda text: self.root.after(0, self.set_status, text)
        self.posted = False  # the current pick has been posted
        self.shown = None  # (artist, album, created, replayed) on the Up next card; see show_pick()

        # Buttons
        btns = ttk.Frame(frm)
        btns.pack(fill="x", pady=px(12))
        self.pick_btn = ttk.Button(btns, text="🎲  Random Pick!", command=self.pick)
        self.pick_btn.pack(side="left", ipadx=px(8), ipady=px(6))
        # Replay (if on in Settings): a random album from played.csv; packed before Manual Selection.
        self.replay_btn = ttk.Button(btns, text="🔁  Replay", command=self.replay)
        # Manual Selection: search the queue, or choose from one of the shortlists.
        self.manual_btn = ttk.Menubutton(btns, text="🔍  Manual Selection")
        self.manual_btn.pack(side="left", padx=(px(8), 0), ipadx=px(8), ipady=px(6))
        menu = tk.Menu(self.manual_btn, tearoff=False)
        menu.add_command(label="Search for album", command=self.manual_pick)
        menu.add_separator()
        for label, kind in (("10 oldest Date Added", "oldest"), ("10 newest Date Added", "newest"),
                            ("10 smallest folders", "smallest"), ("10 biggest folders", "biggest")):
            menu.add_command(label=label, command=lambda k=kind: self.shortlist_pick(k))
        self.manual_btn["menu"] = menu
        # Small, just right of Manual Selection: puts the last pick back in the queue.
        self.undo_btn = ttk.Button(btns, text="↶ Undo pick", command=self.undo_pick)
        self.undo_btn.pack(side="left", padx=(px(8), 0))
        self.undo_btn.state(["disabled"])
        self.update_replay_button()
        # (queue index, queue row, played.csv row, card state before it) of the pick Undo would revert
        self.last_pick = None
        ttk.Button(btns, text="⚙  Settings", command=self.open_settings).pack(side="right", ipady=px(6))
        # Right-hand buttons pack right to left: Settings, then Refresh Library.
        self.update_btn = ttk.Button(btns, text="🔄  Refresh Library", command=self.update_from_library)
        self.update_btn.pack(side="right", padx=(0, px(8)), ipadx=px(8), ipady=px(6))
        self.scan_cancel = None  # threading.Event while a library scan is running

        # Queue count, then the queue CSV's file name as a link: click opens it with the
        # default program, right-click offers "Open with…" and "Show in folder".
        queue_line = ttk.Frame(frm)
        queue_line.pack(anchor="w")
        self.queue_var = tk.StringVar()
        ttk.Label(queue_line, textvariable=self.queue_var).pack(side="left")
        link_font = font.nametofont("TkDefaultFont").copy()
        link_font.configure(underline=True)
        self.queue_link = ttk.Label(queue_line, foreground="#0066cc", cursor="hand2", font=link_font)
        self.queue_link.bind("<Button-1>", lambda e: self.open_queue_file())
        self.queue_link.bind("<Button-3>", self.show_queue_link_menu)
        self.queue_link_menu = tk.Menu(root, tearoff=False)
        self.queue_link_menu.add_command(label="Open", command=self.open_queue_file)
        self.queue_link_menu.add_command(label="Open with…", command=lambda: self.open_queue_file(choose=True))
        self.queue_link_menu.add_command(label="Show in folder", command=self.show_queue_file)

        # Recent picks
        self.recent_frame = recent = ttk.LabelFrame(frm, text="Recent picks", padding=px(6))
        recent.pack(fill="both", expand=True, pady=(px(8), 0))
        self.tree = ttk.Treeview(recent, columns=("date", "artist", "album", "length", "added", "star"),
                                 show="headings", height=8)
        saved_widths = self.config.get("recent_columns") or {}
        for col, label, width in (("date", "Selected On", 130), ("artist", "Artist", 170),
                                  ("album", "Album", 230), ("length", "Length", 80),
                                  ("added", "Date Added", 110), ("star", STAR_ON, 40)):
            anchor = "center" if col == "star" else "e" if col in ("length", "added") else "w"
            self.tree.heading(col, text=label, anchor=anchor)
            saved = saved_widths.get(col)
            width = saved if isinstance(saved, int) and saved >= px(30) else px(width)
            self.tree.column(col, width=width, anchor=anchor, stretch=col != "star")
        # Clicking the ★ heading toggles showing only starred picks.
        self.tree.heading("star", command=self.toggle_starred_filter)
        self.recent_rows: dict[str, list[str]] = {}  # tree item -> its played.csv row (first five fields)
        self.tree.tag_configure("odd", background="#f0f0f0")
        # The scrollbar is packed first so the wide, expanding tree can't squeeze it out.
        scroll = ttk.Scrollbar(recent, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Home>", lambda e: self.select_recent(0))
        self.tree.bind("<End>", lambda e: self.select_recent(-1))
        self.tree.bind("<Prior>", lambda e: self.tree.yview_scroll(-1, "pages"))
        self.tree.bind("<Next>", lambda e: self.tree.yview_scroll(1, "pages"))
        self.tree.bind("<Button-1>", self.click_recent)
        self.tree.bind("<space>", lambda e: self.toggle_star(self.tree.focus()))
        self.tree.bind("<Button-3>", self.show_recent_menu)
        self.recent_menu = tk.Menu(root, tearoff=False)
        self.recent_menu.add_command(label="Post to Discord…", command=self.post_recent)

        self.refresh()
        if not self.config["library_dir"]:
            root.after(100, self.open_settings)

    # Window size
    def restore_window_size(self) -> None:
        default_w, default_h = px(960), px(600)
        try:
            w, h = (int(n) for n in self.config.get("window_size", "").split("x"))
        except ValueError:
            w, h = default_w, default_h
        # Never open bigger than the screen (e.g. size saved on a larger monitor).
        w = min(max(w, px(480)), self.root.winfo_screenwidth())
        h = min(max(h, px(480)), self.root.winfo_screenheight())
        self.root.geometry(f"{w}x{h}")
        if self.config.get("window_zoomed"):
            self.root.state("zoomed")

    def on_close(self) -> None:
        zoomed = self.root.state() == "zoomed"
        self.config["window_zoomed"] = zoomed
        if not zoomed:  # a maximized size isn't useful to restore; keep the last normal size
            self.config["window_size"] = f"{self.root.winfo_width()}x{self.root.winfo_height()}"
        self.config["recent_columns"] = {col: self.tree.column(col, "width") for col in self.tree["columns"]}
        try:
            save_config(self.config)
        except OSError:
            pass
        self.root.destroy()

    # Paths
    @property
    def csv_path(self) -> Path:
        return Path(self.config["csv_path"])

    @property
    def history_path(self) -> Path:
        return history_path(self.csv_path)

    def show_queue_link_menu(self, event: tk.Event) -> None:
        try:
            self.queue_link_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.queue_link_menu.grab_release()

    def open_queue_file(self, choose: bool = False) -> None:
        path = self.csv_path
        try:
            if choose:  # Windows' "How do you want to open this file?" dialog
                subprocess.Popen(["rundll32.exe", "shell32.dll,OpenAs_RunDLL", str(path)])
            else:
                os.startfile(path)
        except OSError as e:
            messagebox.showerror("Open queue", f"Could not open {path}:\n{e}")

    def show_queue_file(self) -> None:
        show_in_folder(self.csv_path)

    def set_status(self, text: str) -> None:
        self.status_var.set(text)

    def refresh(self) -> None:
        try:
            queue = read_queue(self.csv_path)
            history = read_rows(self.history_path)
        except (OSError, csv.Error) as e:
            self.queue_var.set(f"Could not read queue: {e}")
            self.queue_link.pack_forget()
            return
        self.queue_var.set(f"{len(queue)} albums left in the queue  •  ")
        self.queue_link.configure(text=self.csv_path.name)
        self.queue_link.pack(side="left")
        self.tree.delete(*self.tree.get_children())
        self.recent_rows.clear()
        played = [h for h in history if len(h) >= 5 and h[4] == "played"]
        starred_only = self.config.get("recent_starred_only", False)
        if starred_only:
            played = [h for h in played if len(h) > 6 and h[6] == "1"]
        self.recent_frame.configure(text="Recent picks — starred only (click ★ to show all)" if starred_only
                                    else "Recent picks")
        self.tree.heading("star", text=f"[{STAR_ON}]" if starred_only else STAR_ON)
        count = self.config.get("recent_count", RECENT_COUNT)
        recent = reversed(played[-count:] if count > 0 else played)
        for i, row in enumerate(recent):
            artist, album, created, picked = row[:4]
            length = row[5] if len(row) > 5 else ""  # picks logged before v0.7.0 have no Length
            star = STAR_ON if len(row) > 6 and row[6] == "1" else STAR_OFF
            item = self.tree.insert("", "end", values=(short_time(picked), artist, album, short_length(length),
                                                       created[:10], star),
                                    tags=("odd",) if i % 2 else ())
            self.recent_rows[item] = row[:5]

    def toggle_starred_filter(self) -> None:
        """Show only starred Recent picks, or all of them again (remembered in the config)."""
        self.config["recent_starred_only"] = not self.config.get("recent_starred_only", False)
        try:
            save_config(self.config)
        except OSError:
            pass
        self.refresh()

    def click_recent(self, event: tk.Event) -> None:
        """A click on a row's star toggles it; clicks elsewhere just select as usual."""
        if self.tree.identify_region(event.x, event.y) != "cell":
            return
        if self.tree.column(self.tree.identify_column(event.x), "id") == "star":
            self.toggle_star(self.tree.identify_row(event.y))

    def toggle_star(self, item: str) -> str:
        """Star or unstar a Recent picks row, saving it to played.csv's Starred column."""
        row = self.recent_rows.get(item)
        if not row:
            return "break"
        starred = self.tree.set(item, "star") != STAR_ON
        try:
            found = set_history_starred(self.history_path, row, starred)
        except (OSError, csv.Error) as e:
            messagebox.showerror("Star", f"Could not update {self.history_path}:\n{e}")
            return "break"
        if found:
            self.tree.set(item, "star", STAR_ON if starred else STAR_OFF)
        else:
            self.refresh()  # played.csv changed under us; show what it holds now
        return "break"

    def select_recent(self, index: int) -> str:
        """Select and scroll to the first (0) or last (-1) Recent picks row."""
        items = self.tree.get_children()
        if items:
            item = items[index]
            self.tree.selection_set(item)
            self.tree.focus(item)
            self.tree.see(item)
        return "break"

    def show_recent_menu(self, event: tk.Event) -> None:
        item = self.tree.identify_row(event.y)
        if not item:
            return
        self.tree.selection_set(item)
        self.tree.focus(item)
        state = "normal" if self.config["webhook_url"] else "disabled"
        self.recent_menu.entryconfigure(0, state=state)
        try:
            self.recent_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.recent_menu.grab_release()

    def post_recent(self) -> None:
        """Post the selected Recent picks row to Discord (e.g. one that was never posted)."""
        selection = self.tree.selection()
        url = self.config["webhook_url"]
        row = self.recent_rows.get(selection[0]) if selection else None
        if not row or not url:
            return
        # From played.csv, not the tree's values: Tk turns number-like text into ints ("007" -> 7).
        artist, album = row[:2]
        name = f"{display_artist(artist)} — {album}"
        # The lookup dialog has its own Cancel, so it stands in for the yes/no question.
        if not self.lookup_needs_confirm(artist, album) and \
                not messagebox.askyesno("Post to Discord", f"Post {name} to Discord?"):
            return
        choice = self.confirm_album_info(artist, album)
        if choice is None:
            return
        terms, skip = choice
        self.set_status("Posting to Discord...")

        def worker():
            full, note = self.add_album_info(artist, album, terms, skip)
            ok, status = post_to_discord(url, full)
            self.root.after(0, self.set_status, status + note)

        threading.Thread(target=worker, daemon=True).start()

    # Settings
    def open_settings(self) -> None:
        dlg = SettingsDialog(self.root, self.config)
        self.root.wait_window(dlg)
        if dlg.result:
            self.config.update(dlg.result)  # keep keys the dialog doesn't edit (e.g. window size)
            save_config(self.config)
            self.refresh()
            self.update_post_button()
            self.update_replay_button()
            self.set_status("Settings saved.")
            if dlg.rebuild:
                self.rebuild_queue()

    # Pick
    def pick(self) -> None:
        """Random Pick!: any queued album, or a random artist's oldest ("artist" mode) or
        newest ("artist_newest" mode) album."""
        queue = self.read_queue_for_pick("Random Pick")
        if not queue:
            return
        skip: set[str] = set()
        if self.config.get("artist_skip_recent"):
            try:
                skip = recent_artists(read_rows(self.history_path), int(self.config.get("artist_skip_count", 10)))
            except (OSError, csv.Error, ValueError):
                pass  # no usable history: don't skip anyone
        mode = self.config.get("pick_mode")
        if mode in ARTIST_MODES:
            index = random_artist_album(queue, self.config.get("artist_weight", "equal"),
                                        bool(self.config.get("artist_favor_wait")), skip,
                                        newest=mode == "artist_newest")
        else:
            index = random_album(queue, skip)
        self.commit_pick(queue, index)

    def update_replay_button(self) -> None:
        """Show the Replay button (just right of Undo pick) only when it is turned on in Settings."""
        if self.config.get("replay_enabled"):
            self.replay_btn.pack(side="left", padx=(px(8), 0), ipadx=px(8), ipady=px(6), after=self.undo_btn)
        else:
            self.replay_btn.pack_forget()

    def replay(self) -> None:
        """Replay: show a random album from played.csv, every played album equally likely.

        Read-only: the queue, played.csv, Recent picks and Undo pick are all left alone.
        It can be posted to Discord like any pick.
        """
        try:
            history = read_rows(self.history_path)
        except (OSError, csv.Error) as e:
            messagebox.showerror("Replay", f"Could not read {self.history_path}:\n{e}")
            return
        played: dict[tuple[str, str], list[str]] = {}
        for row in history:
            if len(row) >= 5 and row[4] == "played":
                played[album_key(row)] = row  # an album logged twice counts once (latest pick)
        if not played:
            messagebox.showinfo("Replay", "Nothing has been played yet.\nPick an album first.")
            return
        artist, album, created, picked = random.choice(list(played.values()))[:4]
        self.show_pick(artist, album, created, replayed=picked)
        self.set_status(f"Replay: {display_artist(artist)} — {album}.")
        if self.config.get("auto_post") and self.config["webhook_url"]:
            self.post_current()

    def read_queue_for_pick(self, title: str) -> list[list[str]] | None:
        """The queue rows, or None (after telling the user) if it can't be read or is empty."""
        try:
            queue = read_queue(self.csv_path)
        except (OSError, csv.Error) as e:
            messagebox.showerror(title, f"Could not read {self.csv_path}:\n{e}")
            return None
        if not queue:
            messagebox.showinfo(title, "No albums left in the queue!\nUse “Refresh Library” to add some.")
            return None
        return queue

    def pick_chosen(self, title: str, dlg: "ShortlistDialog | ManualPickDialog") -> None:
        """Wait for a pick dialog, then pick the album it returned (if it is still queued)."""
        self.root.wait_window(dlg)
        if not dlg.result:
            return
        key = album_key(dlg.result)
        try:
            queue = read_queue(self.csv_path)  # re-read in case it changed while the dialog was open
        except (OSError, csv.Error) as e:
            messagebox.showerror(title, f"Could not read {self.csv_path}:\n{e}")
            return
        index = next((i for i, r in enumerate(queue) if album_key(r) == key), None)
        if index is None:
            messagebox.showerror(title, "That album is no longer in the queue.")
            self.refresh()
            return
        self.commit_pick(queue, index)

    def manual_pick(self) -> None:
        queue = self.read_queue_for_pick("Search for album")
        if queue:
            self.pick_chosen("Search for album", ManualPickDialog(self.root, queue))

    def shortlist_pick(self, kind: str) -> None:
        """Offer the 10 oldest/newest queued albums by Date Added, or the 10 smallest/biggest folders."""
        titles = {"oldest": "10 oldest Date Added", "newest": "10 newest Date Added",
                  "smallest": "10 smallest folders", "biggest": "10 biggest folders"}
        title = titles[kind]
        queue = self.read_queue_for_pick(title)
        if not queue:
            return
        if kind in ("oldest", "newest"):
            rows = sorted(queue, key=lambda r: r[2], reverse=kind == "newest")[:10]
            self.pick_chosen(title, ShortlistDialog(self.root, title, rows))
            return

        library = Path(self.config["library_dir"])
        if not library.is_dir():
            messagebox.showerror(title, "Music library folder not found. Check Settings.")
            return
        self.manual_btn.state(["disabled"])
        self.set_status(f"Measuring {len(queue)} album folders ...")

        def worker():
            sized = []
            for row in queue:
                try:
                    sized.append((folder_size(library / row[0] / row[1]), row))
                except OSError:
                    pass  # folder gone or unreadable; Refresh Library will deal with it
            self.root.after(0, finish, sized)

        def finish(sized):
            self.manual_btn.state(["!disabled"])
            self.set_status(f"Measured {len(sized)} album folders.")
            if not sized:
                messagebox.showerror(title, "None of the queued album folders could be read.")
                return
            sized.sort(key=lambda pair: pair[0], reverse=kind == "biggest")
            top = sized[:10]
            dlg = ShortlistDialog(self.root, title, [row for _, row in top],
                                  extra=("Size", [format_size(size) for size, _ in top]))
            self.pick_chosen(title, dlg)

        threading.Thread(target=worker, daemon=True).start()

    def commit_pick(self, queue: list[list[str]], index: int) -> None:
        """Remove queue[index] from the saved queue, log it, and show it with a Post To Discord button."""
        row = queue.pop(index)
        artist, album, created = row[:3]
        # Length is filled in by show_length() once the tracks are totalled (off the UI thread).
        logged = [artist, album, created, datetime.now().strftime(DATE_FMT), "played", ""]
        # Log first: if played.csv is locked (open in Excel, say), the queue is left as it was,
        # rather than the album leaving the queue without being logged.
        try:
            append_history(self.history_path, [logged])
        except (OSError, csv.Error) as e:
            messagebox.showerror("Pick", f"Could not log the pick to {self.history_path}:\n{e}\n\n"
                                         "The queue was not changed.")
            return
        try:
            write_queue(self.csv_path, queue)
        except OSError as e:
            try:
                remove_history_row(self.history_path, logged)
                note = "The queue was not changed."
            except (OSError, csv.Error):
                note = f"The pick is still logged in {self.history_path.name}: remove its line by hand."
            messagebox.showerror("Pick", f"Could not update the queue {self.csv_path}:\n{e}\n\n{note}")
            return
        # Undo puts the previous pick back on the card, so an unposted one can still be posted.
        previous = (self.shown, self.posted, self.post_failed) if self.shown else None
        self.last_pick = (index, row, logged, previous)
        self.undo_btn.state(["!disabled"])

        self.show_pick(artist, album, created, log_row=logged)
        self.refresh()
        self.set_status(f"Picked {display_artist(artist)} — {album}.")
        if self.config.get("auto_post") and self.config["webhook_url"]:
            self.post_current()

    def show_pick(self, artist: str, album: str, created: str, replayed: str = "",
                  posted: bool = False, failed: bool = False, log_row: list[str] | None = None) -> None:
        """Show an album on the Up next card, with its Post To Discord button in the given state.

        replayed: for a Replay, the Picked_Date of the played.csv row it came from.
        log_row: the played.csv row of a pick just made, whose Length is filled in once totalled.
        """
        self.shown = (artist, album, created, replayed)
        self.artist_var.set(display_artist(artist))
        self.album_var.set(album)
        try:
            added = f"Added {short_time(created)} ({time_since(created)} ago)"
        except ValueError:
            added = f"Added {short_time(created)}"
        if replayed:
            try:
                added = f"🔁 Replay of your pick on {short_time(replayed)} ({time_since(replayed)} ago)  •  {added}"
            except ValueError:
                added = f"🔁 Replay of your pick on {short_time(replayed)}  •  {added}"
        self.added_var.set(added)
        self.show_cover(artist, album)
        self.show_length(artist, album, log_row)

        self.post_message = discord_message(artist, album)
        self.post_request += 1  # ignore results of a post still running for the previous pick
        self.post_failed = failed
        self.posted = posted
        self.set_posting(False)
        if posted:
            self.post_btn.configure(text="Posted to Discord ✓")
            self.post_btn.state(["disabled"])
        else:
            self.post_btn.configure(text="Retry Post" if failed else "Post To Discord")
            self.post_btn.state(["!disabled"])
        self.update_post_button()

    def undo_pick(self) -> None:
        """Put the last pick back where it was in the queue and drop its played.csv entry."""
        if not self.last_pick:
            return
        index, row, logged, previous = self.last_pick
        name = f"{display_artist(row[0])} — {row[1]}"
        if not messagebox.askyesno("Undo pick", f"Put {name} back in the queue?"):
            return
        try:
            queue = read_queue(self.csv_path)  # re-read in case it changed since the pick
            if album_key(row) not in {album_key(r) for r in queue}:
                queue.insert(min(index, len(queue)), row)
                write_queue(self.csv_path, queue)
            remove_history_row(self.history_path, logged)
        except (OSError, csv.Error) as e:
            messagebox.showerror("Undo pick", f"Could not update the queue:\n{e}")
            return
        self.last_pick = None
        self.undo_btn.state(["disabled"])
        self.refresh()
        self.set_status(f"Put {name} back in the queue.")
        if previous:
            shown, posted, failed = previous
            self.show_pick(*shown, posted=posted, failed=failed)
            return

        self.shown = None
        self.posted = False
        self.artist_var.set("—")
        self.album_var.set("Press “Random Pick!” to choose")
        self.added_var.set("")
        self.length_request += 1  # ignore a length still being totalled
        self.length_var.set("")
        self.cover_request += 1  # ignore a cover still loading
        self.cover_image = None
        self.cover_label.configure(image="")
        self.cover_size_var.set("")
        self.post_message = None
        self.post_request += 1  # ignore a post still running
        self.post_failed = False
        self.set_posting(False)
        self.update_post_button()

    def update_post_button(self) -> None:
        """Show the Post To Discord button once something is picked and posting is on.

        With auto-post on, the button only appears (as Retry Post) after the automatic post fails.
        """
        if self.config.get("auto_post"):
            wanted = self.post_failed
        else:
            wanted = self.config["post_to_discord"]
        if self.post_message and self.config["webhook_url"] and wanted:
            self.post_row.pack(anchor="w", pady=(px(8), 0))
        else:
            self.post_row.pack_forget()

    def set_posting(self, on: bool) -> None:
        """Show (spinning) or hide the spinner right of the Post To Discord button."""
        if self.spinner_job:
            self.root.after_cancel(self.spinner_job)
            self.spinner_job = None
        if not on:
            self.spinner.pack_forget()
            return
        background = ttk.Style().lookup("TFrame", "background") or self.root.cget("background")
        self.spinner.configure(background=background)
        self.spinner.pack(side="left", padx=(px(8), 0))

        def spin(angle):
            self.spinner.itemconfigure(self.spinner_arc, start=angle)
            self.spinner_job = self.root.after(40, spin, (angle - 15) % 360)  # clockwise

        spin(90)

    def post_current(self) -> None:
        """Post the current pick to Discord off the UI thread; on failure the button becomes Retry Post."""
        if not self.post_message:
            return
        url = self.config["webhook_url"]
        if not url:
            messagebox.showerror("Post To Discord", "No Discord webhook URL is set. Add one in Settings.")
            return
        artist, album = self.shown[:2]
        choice = self.confirm_album_info(artist, album)
        if choice is None:
            # Cancelled. With auto-post on the button is hidden, so show it to post later.
            if self.config.get("auto_post") and not self.posted:
                self.post_failed = True
                self.update_post_button()
            return
        terms, skip = choice
        request = self.post_request
        self.post_btn.configure(text="Posting to Discord")
        self.post_btn.state(["disabled"])
        self.set_posting(True)
        self.set_status("Posting to Discord...")

        def worker():
            full, note = self.add_album_info(artist, album, terms, skip)
            ok, status = post_to_discord(url, full)
            self.root.after(0, done, ok, status + note)

        def done(ok, status):
            self.set_status(status)
            if request != self.post_request:
                return  # a new album was picked meanwhile (show_pick() already reset the button)
            self.set_posting(False)
            if ok:
                self.posted = True
                self.post_btn.configure(text="Posted to Discord ✓")
            else:
                self.post_failed = True
                self.post_btn.configure(text="Retry Post")
                self.post_btn.state(["!disabled"])
                self.update_post_button()

        threading.Thread(target=worker, daemon=True).start()

    def lookup_needs_confirm(self, artist: str, album: str) -> bool:
        """Whether posting this album will show LookupDialog: the comment is on, the confirm
        setting is on, and there's no saved comment (which would mean nothing is looked up)."""
        return bool(album_info_mode(self.config) and self.config.get("confirm_lookup", True)
                    and not self.cached_album_info(artist, album))

    def confirm_album_info(self, artist: str, album: str) -> tuple[tuple[str, str] | None, bool] | None:
        """On the UI thread, before a post: let the user check (or edit) the lookup's search terms.

        Returns None to cancel the post, else (terms, skip) for add_album_info(): terms are the
        user's edited (artist, album), or None to search the cleaned folder names as usual (with
        their variants); skip posts without a comment.
        """
        if not self.lookup_needs_confirm(artist, album):
            return None, False
        default = search_terms(artist, album)
        shown = self.lookup_terms.get((artist, album), default)
        mode = album_info_mode(self.config)
        order = lookup_order(self.config)
        sources = ((album_info.service_names(order).replace(", then ", " and ") if mode == "genres"
                    else album_info.service_names(order)) or "the lookup services")
        dlg = LookupDialog(self.root, artist, album, *shown, sources, mode)
        self.root.wait_window(dlg)
        if dlg.result is None:
            self.set_status("Post cancelled.")
            return None
        if dlg.result == "skip":
            return None, True
        if dlg.result == default:  # unchanged: the usual search, alternative spellings included
            self.lookup_terms.pop((artist, album), None)
            return None, False
        self.lookup_terms[(artist, album)] = dlg.result
        return dlg.result, False

    def add_album_info(self, artist: str, album: str,
                       terms: tuple[str, str] | None = None, skip: bool = False) -> tuple[str, str]:
        """Off the UI thread: the Discord message for this album with the album comment added, if
        that is on, and a note for the status line when no comment could be added. Never stops the
        post itself. With a lookup, the message names the album as it was searched (cleaned, or as
        edited in LookupDialog), not by its folder names. terms and skip come from confirm_album_info()."""
        mode = album_info_mode(self.config)
        if not mode:
            return discord_message(artist, album), ""
        what = "an album comment" if mode == "comment" else "album info"
        if skip:
            return discord_message(artist, album), f" (posted without {what})"
        # The year-and-genres post also gives the album's length, totalled from its files.
        length = self.album_length_text(artist, album) if mode == "genres" else ""
        cached = self.cached_album_info(artist, album)
        if cached is None:
            self.root.after(0, self.set_status, "Looking up album info...")
            try:
                result = describe_album(artist, album, api_key=self.config.get("anthropic_api_key", ""),
                                        terms=terms, order=lookup_order(self.config),
                                        personas=personas_on(self.config),
                                        last_persona=self.config.get("last_persona"), mode=mode)
            except Exception as e:  # a lookup bug must never cost the post
                result = {"facts": None, "comment": None, "error": str(e), "persona": None, "mode": mode}
            if result.get("persona"):
                self.root.after(0, self.remember_persona, result["persona"])
            self.root.after(0, self.set_status, "Posting to Discord...")
            # Keep comments (a no-match album always gets one) and year/genre lines, so Retry Post
            # doesn't ask again; retry errors such as every lookup service being down.
            if result["comment"]:
                self.album_info_cache[(artist, album)] = result
            cached = result
        message = discord_message(artist, album, cached, length)
        if cached["comment"]:
            persona = cached.get("persona")
            facts = cached["facts"] or {}
            notes = [f"album info from {facts['source']}"] if facts.get("source") else []
            if facts.get("failed"):
                notes.append(f"{facts['failed']} failed")
            if persona:
                notes.append(f"comment by {album_info.persona_name(persona)}")
            note = f" ({', '.join(notes)})" if notes else ""
            return with_info(message, cached), note
        return message, f" (no {'album comment' if mode == 'comment' else 'album info'}: {cached['error']})"

    def album_length_text(self, artist: str, album: str) -> str:
        """Off the UI thread: the album's total length ("17:26"), or "" if unknown. Uses the length
        already totalled for the Up next card or logged in played.csv before reading the files,
        since the folder may have been moved out of the library since the pick."""
        known = self.known_lengths.get((artist, album))
        if known:
            return known
        try:
            logged = logged_length(self.history_path, artist, album)
        except (OSError, csv.Error):
            logged = ""
        if logged:
            return short_length(logged)
        if not self.config["library_dir"]:
            return ""
        try:
            seconds, tracks, _ = album_length(Path(self.config["library_dir"]) / artist / album)
        except OSError:
            return ""
        return format_length(seconds) if tracks else ""

    def cached_album_info(self, artist: str, album: str) -> dict | None:
        """The saved describe() result for this album, if it was made in the current album info
        mode (one from before a change in Settings doesn't count)."""
        cached = self.album_info_cache.get((artist, album))
        return cached if cached and cached.get("mode", "comment") == album_info_mode(self.config) else None

    def remember_persona(self, persona: str) -> None:
        """On the UI thread: save the persona that wrote the last comment, so the next one differs."""
        self.config["last_persona"] = persona
        save_config(self.config)

    def show_cover(self, artist: str, album: str) -> None:
        """Clear the cover, then load the album's cover image (if any) off the UI thread."""
        self.cover_request += 1
        request = self.cover_request
        self.cover_image = None
        self.cover_label.configure(image="")
        self.cover_size_var.set("")
        if sys.platform != "win32" or not self.config["library_dir"]:
            return
        album_dir = Path(self.config["library_dir"]) / artist / album

        def worker():
            try:
                cover = find_cover(album_dir)
                loaded = load_cover_ppm(cover, px(COVER_SIZE)) if cover else None
            except OSError:
                loaded = None
            if loaded:
                self.root.after(0, self.set_cover, request, *loaded)

        threading.Thread(target=worker, daemon=True).start()

    def set_cover(self, request: int, data: bytes, size: tuple[int, int]) -> None:
        if request != self.cover_request:
            return  # a newer pick has replaced this one
        try:
            self.cover_image = tk.PhotoImage(data=data, format="ppm")
        except tk.TclError:
            return
        self.cover_label.configure(image=self.cover_image)
        self.cover_size_var.set(f"{size[0]}x{size[1]}")

    def show_length(self, artist: str, album: str, log_row: list[str] | None = None) -> None:
        """Total up the album's track lengths (read from file headers) off the UI thread.

        With log_row, the total is also written to that pick's Length in played.csv.
        """
        self.length_request += 1
        request = self.length_request
        if not self.config["library_dir"]:
            self.length_var.set("")
            return
        album_dir = Path(self.config["library_dir"]) / artist / album
        history = self.history_path
        self.length_var.set("Length: …")

        def worker():
            seconds, tracks, failed = album_length(album_dir)
            if tracks:
                self.known_lengths[(artist, album)] = format_length(seconds)
                text = f"Length: {format_length(seconds)}  •  {tracks} track{'s' if tracks != 1 else ''}"
                if failed:
                    text += f" ({failed} unreadable)"
            else:
                text = "Length: unknown" + (f" ({failed} unreadable tracks)" if failed else "")
            self.root.after(0, self.set_length, request, text,
                            log_row, history, hms(seconds) if tracks else "")

        threading.Thread(target=worker, daemon=True).start()

    def set_length(self, request: int, text: str, log_row: list[str] | None = None,
                   history: Path | None = None, length: str = "") -> None:
        # Log the length even if a newer pick is shown by now; it still belongs to that pick.
        if log_row and history and length:
            try:
                set_history_length(history, log_row, length)
                self.refresh()
            except (OSError, csv.Error):
                pass  # the pick stays logged, just without a length
        if request == self.length_request:  # ignore results for an earlier pick
            self.length_var.set(text)

    # Update
    def scan_in_background(self, title: str, on_done) -> None:
        """Scan the library off the UI thread, then call on_done(found, unreadable) unless it failed."""
        library = Path(self.config["library_dir"])
        if not library.is_dir():
            messagebox.showerror(title, "Music library folder not found. Check Settings.")
            return
        if self.scan_cancel is not None:
            messagebox.showinfo(title, "A library scan is already running. Cancel it or wait for it to finish.")
            return
        cancel = self.scan_cancel = threading.Event()
        # While scanning, the Refresh Library button becomes the way to cancel.
        self.update_btn.configure(text="✖  Cancel scan", command=self.cancel_scan)
        self.set_status(f"Scanning {library} ...")

        def worker():
            cancelled = False
            try:
                found, unreadable = scan_library(library, cancel)
                no_audio = find_albums_without_audio(library, found, cancel)
                error = None
            except ScanCancelled:
                found, unreadable, no_audio, error, cancelled = [], set(), [], None, True
            except OSError as e:
                found, unreadable, no_audio, error = [], set(), [], e
            self.root.after(0, finish, found, unreadable, no_audio, error, cancelled)

        def finish(found, unreadable, no_audio, error, cancelled):
            self.scan_cancel = None
            self.update_btn.configure(text="🔄  Refresh Library", command=self.update_from_library)
            self.update_btn.state(["!disabled"])
            if cancelled:
                self.set_status("Scan cancelled. Nothing was changed.")
            elif error:
                self.set_status("Scan failed.")
                messagebox.showerror(title, f"Scan failed:\n{error}")
            elif not found:
                # Guard against an unplugged drive / unmounted share making every album look deleted.
                self.set_status("Scan found no albums.")
                messagebox.showerror(title, "No albums found in the library folder.\n"
                                            "Is the drive connected? Nothing was changed.")
            else:
                on_done(found, unreadable)
                if no_audio:
                    self.show_no_audio(library, no_audio)

        threading.Thread(target=worker, daemon=True).start()

    def cancel_scan(self) -> None:
        if self.scan_cancel is not None:
            self.scan_cancel.set()
            self.update_btn.state(["disabled"])  # re-enabled once the worker stops
            self.set_status("Cancelling scan ...")

    def show_no_audio(self, library: Path, albums: list[tuple[list[str], str]]) -> None:
        """Show (or refill) the list of album folders that have no audio files."""
        dlg = getattr(self, "no_audio_dialog", None)
        if dlg is not None and dlg.winfo_exists():
            dlg.library, dlg.albums = library, albums
            dlg.fill()
            dlg.lift()
        else:
            self.no_audio_dialog = NoAudioDialog(self.root, library, albums)

    def update_from_library(self) -> None:
        self.scan_in_background("Update", self.finish_update)

    def finish_update(self, found: list[list[str]], unreadable: set[str]) -> None:
        try:
            queue = read_queue(self.csv_path)
            history = read_rows(self.history_path)
        except (OSError, csv.Error) as e:
            messagebox.showerror("Update", f"Could not read queue/history:\n{e}")
            return

        new, missing = compute_changes(found, unreadable, queue, history)
        status = f"Scanned {len(found)} album(s) in library."
        if unreadable:
            status += f" Couldn't read {len(unreadable)} artist folder(s)."
        self.set_status(status)
        if not new and not missing:
            messagebox.showinfo("Update", "The queue is already in sync with the library.")
            return

        dlg = SyncDialog(self.root, new, missing)
        self.root.wait_window(dlg)
        if not dlg.result:
            return
        to_add, to_skip, to_remove = dlg.result

        now = datetime.now().strftime(DATE_FMT)
        remove_keys = {album_key(r) for r in to_remove}
        try:
            # Log the skipped albums first, so a locked played.csv leaves the queue untouched too.
            if to_skip:
                append_history(self.history_path, [[a, b, c, now, "skipped"] for a, b, c in to_skip])
            if to_add or to_remove:
                queue = read_queue(self.csv_path)  # re-read in case it changed while the dialog was open
                queue = [r for r in queue if album_key(r) not in remove_keys] + to_add
                write_queue(self.csv_path, queue)
        except (OSError, csv.Error) as e:
            messagebox.showerror("Update", f"Could not update the queue:\n{e}")
            return
        self.refresh()
        parts = [f"Added {len(to_add)}", f"removed {len(to_remove)} deleted"]
        if to_skip:
            parts.append(f"marked {len(to_skip)} as already heard")
        self.set_status(", ".join(parts) + " album(s).")

    def rebuild_queue(self) -> None:
        """Rescan the whole library and write a brand-new queue CSV (like re-running albumfinder.py)."""
        if not messagebox.askokcancel(
            "Rebuild queue",
            f"Rescan all of {self.config['library_dir']} and write a new {self.csv_path.name} "
            "listing every album found?\n\nThe current queue is replaced. played.csv is not changed.",
            icon="warning",
        ):
            return
        try:
            self.rebuild_old_count = len(read_queue(self.csv_path))
        except (OSError, csv.Error):
            self.rebuild_old_count = None
        self.scan_in_background("Rebuild queue", self.finish_rebuild)

    def finish_rebuild(self, found: list[list[str]], unreadable: set[str]) -> None:
        try:
            write_queue(self.csv_path, found)
        except OSError as e:
            messagebox.showerror("Rebuild queue", f"Could not write {self.csv_path}:\n{e}")
            return
        self.refresh()
        self.set_status(f"Rebuilt queue: {len(found)} album(s) from a full library scan.")
        message = f"Wrote a new {self.csv_path.name} with {len(found)} album(s)"
        if self.rebuild_old_count is not None:
            message += f" (was {self.rebuild_old_count})"
        message += "."
        if unreadable:
            message += (f"\n\nCouldn't read {len(unreadable)} artist folder(s), so their albums are not "
                        "in the queue:\n" + "\n".join(sorted(unreadable)[:10]))
        messagebox.showinfo("Rebuild queue", message)

def enable_high_dpi() -> None:
    """Tell Windows we render at native resolution, so it doesn't bitmap-stretch (blur) the window."""
    if sys.platform != "win32":
        return
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # system DPI aware (Windows 8.1+)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


def apply_style(root: tk.Tk) -> None:
    global SCALE
    SCALE = root.winfo_fpixels("1i") / 96

    # Fonts are in points, so Tk scales them with the DPI automatically.
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkCaptionFont"):
        font.nametofont(name).configure(family="Segoe UI", size=10)
    font.nametofont("TkHeadingFont").configure(weight="bold")

    style = ttk.Style(root)
    try:
        style.theme_use("vista")
    except tk.TclError:
        pass
    # Row height is in pixels and doesn't scale on its own.
    style.configure("Treeview", rowheight=px(26))
    style.configure("Treeview.Heading", padding=(px(4), px(4)))


def main() -> None:
    enable_high_dpi()
    root = tk.Tk()
    # In a PyInstaller build the icon is unpacked to sys._MEIPASS, not next to the exe.
    icon = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "album_picker.ico"
    try:
        root.iconbitmap(default=str(icon))  # default= also applies to dialogs
    except tk.TclError:
        pass
    apply_style(root)
    # pythonw and the exe have no console, so an unexpected error would otherwise vanish.
    root.report_callback_exception = lambda *exc: show_unexpected_error(*exc)
    try:
        App(root)
    except Exception:
        show_unexpected_error(*sys.exc_info())
        root.destroy()
        return
    root.mainloop()


def show_unexpected_error(exc_type, exc, tb) -> None:
    """Show an error nothing else caught, with the end of its traceback for reporting."""
    lines = "".join(traceback.format_exception(exc_type, exc, tb)).rstrip().splitlines()
    messagebox.showerror("Album Picker: unexpected error", "\n".join(lines[-12:]))  # ends "Type: message"


if __name__ == "__main__":
    main()
