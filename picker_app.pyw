"""
Album Picker - the Windows app: an HTML page (ui/) in a pywebview window.

Usage: pythonw picker_app.pyw (needs "pip install -r requirements-gui.txt"), or build AlbumPicker.exe
with build_exe.py. Settings, the queue and the picks log are handled by picker_core.py.

The page (ui/) calls Api's public methods. Each one changes what it has to and
returns a view(): everything the page shows. Questions are asked by the page,
between two calls, never while a call is running.
"""

import base64
import csv
import ctypes
import itertools
import json
import os
import random
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

import album_info
import bluesky
import covers
import duplicates
import picker_core as core
from audiolength import album_length, format_length
from version import __version__

TITLE = f"Album Picker v{__version__}"
WALL = 10  # covers shown under the current pick
KEEP = WALL + 2  # small covers kept: the wall, the current pick, and one to restore after an Undo
COVER_SIDE = 640  # pixels: the current pick's cover, sharp up to 240% display scaling
SMALL_SIDE = 240  # pixels: a wall cover, shown at up to 96 px
DOUBLE_CLICK = 0.5  # seconds; a second pick this soon after one is the same click
MAX_FOUND = 500  # most search results shown
MIN_SIZE = (720, 560)
# Settings the page sends as on/off; save_settings() handles the others one by one.
SWITCHES = ("discord_on", "bluesky_on", "post_to_discord", "auto_post", "album_info", "confirm_lookup",
            "replay_enabled", "artist_favor_wait", "artist_skip_recent")
BUNDLE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))  # ui/ and the icon


def message_box(text: str) -> None:
    """A plain Windows error message, for when there is no page to show it on."""
    ctypes.windll.user32.MessageBoxW(None, text, "Album Picker", 0x10)


def data_url(jpeg: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")


def ago(date: str) -> str:
    """ "2024-02-07 07:53 (2 years ago)", without the bracket if the date can't be read."""
    try:
        return f"{core.short_time(date)} ({core.time_since(date)} ago)"
    except ValueError:
        return core.short_time(date)


class Card:
    """An album that is shown or posted. It keeps its own post state, so a post that finishes
    after a newer pick still marks the right album."""

    def __init__(self, card_id: str, artist: str, album: str, created: str,
                 logged: list[str] | None = None, replayed: str = ""):
        self.id, self.artist, self.album, self.created = card_id, artist, album, created
        self.logged = logged  # its played.csv row; None for a replay
        self.replayed = replayed  # a replay's Picked_Date
        self.posting = self.cancelled = False
        self.sent: set[str] = set()  # the services (core.POST_SERVICES) it was posted to
        self.failed: set[str] = set()  # those its last post didn't get to
        self.unsent: dict[str, str] = {}  # service -> message, when a post got to only some of them

    @property
    def name(self) -> str:
        return f"{core.display_artist(self.artist)} — {self.album}"


class Api:
    """What the page may call: the public methods only. pywebview runs every call in its own
    thread, so _lock guards the state, the config and every read-then-write of the files. It is
    never held during a lookup, a post or a read of the music library."""

    def __init__(self):
        self._lock = threading.RLock()
        self._cover_lock = threading.Lock()
        self._window = None
        self._config = core.load_config()
        self._cards: dict[str, Card] = {}  # every album shown or posted this session, by id
        self._shown: Card | None = None
        self._undo = None  # (index in the queue, queue row, card, the card shown before it)
        self._last_pick = 0.0
        self._status = "Ready."
        self._views = itertools.count(1)
        self._replays = itertools.count(1)
        self._keep: set[str] = set()  # picks whose small cover may be on disk
        # (artist, album) -> "17:26", album_info.describe() result, or search terms typed by the user
        self._lengths: dict[tuple[str, str], str] = {}
        self._infos: dict[tuple[str, str], dict] = {}
        self._terms: dict[tuple[str, str], tuple[str, str]] = {}
        self._scan: threading.Event | None = None  # set it to cancel the library scan that is running
        self._closing = threading.Event()  # stops long reads of the library once the window closes
        self._changes = (0, [], [])  # the last scan's (number, new albums, queued albums that are gone)
        self._no_audio: tuple[Path, list] = (Path(), [])  # library folder, [(album row, note)]
        self._duplicates: tuple[Path, list] = (Path(), [])  # library folder, what duplicates.find() found
        album_info.on_status = self._push_status

    # --- What the page shows ---

    @property
    def _queue_path(self) -> Path:
        return Path(self._config["csv_path"])

    @property
    def _history_path(self) -> Path:
        return core.history_path(self._queue_path)

    def _view(self, error: tuple[str, str] | None = None, **extra) -> dict:
        """Everything on the page. seq lets the page drop a view that arrives after a newer one."""
        with self._lock:
            view = {"status": self._status, "card": self._card_view(), "undo": None, "wall": [],
                    "replay": bool(self._config["replay_enabled"]), "queued": "", "scanning": self._scan is not None,
                    "queue_file": self._queue_path.name, "duplicates_kept": len(self._duplicates[1]), **extra}
            if error:
                view["error"] = {"title": error[0], "text": error[1]}
            if self._undo:
                view["undo"] = {"id": self._undo[2].id, "name": self._undo[2].name}
            try:
                view["queued"] = f"{len(core.read_queue(self._queue_path)):,} queued"
                view["wall"] = [self._wall_view(row) for row in self._wall_rows()]
            except (OSError, csv.Error) as e:
                view["queued"] = "Queue unreadable"
                view["status"] = f"Could not read the queue or history: {e}"
            view["post_to"] = core.service_text(core.post_targets(self._config))
            view["seq"] = next(self._views)
            return view

    def _card_view(self) -> dict | None:
        card = self._shown
        if not card:
            return None
        dates = f"Added {ago(card.created)}"
        if card.replayed:
            dates = f"Replay of your pick on {ago(card.replayed)}  ·  {dates}"
        # With auto-post on, the button only appears to post again after a failure or a cancel.
        targets = core.post_targets(self._config)
        left = self._post_left(card)
        wanted = card.failed or card.cancelled if self._config["auto_post"] else self._config["post_to_discord"]
        name = core.service_text
        label = ("Posting" if card.posting else f"Posted to {name(targets)} ✓" if not left
                 else f"Post to {name(left)}" if not card.failed.intersection(left)
                 else f"Retry {name(left)}" if card.sent.intersection(targets) else "Retry Post")
        return {"id": card.id, "artist": core.display_artist(card.artist), "album": card.album, "dates": dates,
                "post": {"show": bool(wanted and targets), "label": label,
                         "busy": card.posting, "enabled": bool(left) and not card.posting}}

    def _played(self) -> list[list[str]]:
        """The picks in played.csv, newest first."""
        return [r for r in reversed(core.read_rows(self._history_path)) if len(r) >= 5 and r[4] == "played"]

    def _wall_rows(self) -> list[list[str]]:
        shown = self._shown.logged[:5] if self._shown and self._shown.logged else None
        return [r for r in self._played()[:WALL + 1] if r[:5] != shown][:WALL]

    def _wall_view(self, row: list[str]) -> dict:
        return {"id": covers.saved_id(row[0], row[1], row[3]), "artist": core.display_artist(row[0]), "album": row[1],
                "picked": core.short_time(row[3]), "starred": len(row) > 6 and row[6] == "1"}

    def _find_row(self, pick_id: str) -> list[str] | None:
        return next((r for r in self._played() if covers.saved_id(r[0], r[1], r[3]) == pick_id), None)

    def _push_status(self, text: str) -> None:
        """Progress during a call; the call's own view follows. json.dumps leaves only ASCII, safe in a script."""
        with self._lock:
            self._status = text
        self._run_js(f"showProgress({json.dumps(text)})")

    def _run_js(self, script: str) -> None:
        try:
            if self._window:
                self._window.run_js(script)
        except Exception:
            pass  # the window is closing; the work itself must still finish

    def start(self) -> dict:
        self._tidy_covers()
        return self._view(first_run=not self._config["library_dir"])

    # --- Picking ---

    def pick(self) -> dict:
        with self._lock:
            if time.monotonic() - self._last_pick < DOUBLE_CLICK:
                return self._view()
            error = self._pick()
            self._last_pick = time.monotonic()
            if error:
                return self._view(error=("Random pick", error))
            self._tidy_covers()
            return self._view(auto_post=self._auto_post())

    def _auto_post(self) -> bool:
        return bool(self._config["auto_post"] and core.post_targets(self._config))

    def _pick(self) -> str:
        """Pick at random by the Settings rules. Returns an error message, or ""."""
        try:
            queue = core.read_queue(self._queue_path)
        except (OSError, csv.Error) as e:
            return f"Could not read {self._queue_path}:\n{e}"
        if not queue:
            return "No albums left in the queue. Use Refresh Library to add some."
        config, skip = self._config, set()
        if config["artist_skip_recent"]:
            try:
                skip = core.recent_artists(core.read_rows(self._history_path), int(config["artist_skip_count"]))
            except (OSError, csv.Error, ValueError):
                pass  # no usable history: don't skip anyone
        if config["pick_mode"] in core.ARTIST_MODES:
            index = core.random_artist_album(queue, config["artist_weight"], bool(config["artist_favor_wait"]), skip,
                                             newest=config["pick_mode"] == "artist_newest")
        else:
            index = core.random_album(queue, skip)
        return self._commit(queue, index)

    def _commit(self, queue: list[list[str]], index: int) -> str:
        """Take queue[index] off the saved queue, log it and show it. Returns an error message, or ""."""
        row = queue.pop(index)
        artist, album, created = row[:3]
        logged = [artist, album, created, datetime.now().strftime(core.DATE_FMT), "played", ""]
        # Log first, so a locked played.csv can't take an album off the queue unlogged.
        try:
            core.append_history(self._history_path, [logged])
        except (OSError, csv.Error) as e:
            return f"Could not log the pick to {self._history_path}:\n{e}\n\nThe queue was not changed."
        try:
            core.write_queue(self._queue_path, queue)
        except OSError as e:
            try:
                core.remove_history_row(self._history_path, logged)
                note = "The queue was not changed."
            except (OSError, csv.Error):
                note = f"The pick is still logged in {self._history_path.name}: remove its line by hand."
            return f"Could not update the queue {self._queue_path}:\n{e}\n\n{note}"
        card = Card(covers.saved_id(artist, album, logged[3]), artist, album, created, logged)
        self._cards[card.id] = card
        self._undo = (index, row, card, self._shown)
        self._shown = card
        self._status = f"Picked {card.name}."
        return ""

    def pick_album(self, artist: str, album: str) -> dict:
        """Pick one queued album, chosen on the Queue page."""
        with self._lock:
            if time.monotonic() - self._last_pick < DOUBLE_CLICK:
                return self._view()
            try:
                queue = core.read_queue(self._queue_path)  # it may have changed since the list was shown
            except (OSError, csv.Error) as e:
                return self._view(error=("Pick", f"Could not read {self._queue_path}:\n{e}"))
            index = next((i for i, r in enumerate(queue) if core.album_key(r) == (artist, album)), None)
            if index is None:
                return self._view(error=("Pick", "That album is no longer in the queue."))
            error = self._commit(queue, index)
            self._last_pick = time.monotonic()
            if error:
                return self._view(error=("Pick", error))
            self._tidy_covers()
            return self._view(picked=True, auto_post=self._auto_post())

    def undo(self, card_id: str) -> dict:
        """Put the last pick back in the queue; card_id is the one the user agreed to."""
        with self._lock:
            if not self._undo or self._undo[2].id != card_id:
                return self._view()
            index, row, card, previous = self._undo
            try:
                queue = core.read_queue(self._queue_path)
                if core.album_key(row) not in {core.album_key(r) for r in queue}:
                    queue.insert(min(index, len(queue)), row)
                    core.write_queue(self._queue_path, queue)
                core.remove_history_row(self._history_path, card.logged)
            except (OSError, csv.Error) as e:
                return self._view(error=("Undo pick", f"Could not update the queue:\n{e}"))
            self._undo = None
            self._shown = previous
            self._status = f"Put {card.name} back in the queue."
            self._tidy_covers()
            return self._view()

    def replay(self) -> dict:
        """Show a random album from played.csv, each one equally likely. Changes no file."""
        with self._lock:
            try:
                rows = self._played()
            except (OSError, csv.Error) as e:
                return self._view(error=("Replay", f"Could not read {self._history_path}:\n{e}"))
            played: dict[tuple[str, str], list[str]] = {}
            for row in rows:
                played.setdefault(core.album_key(row), row)  # an album logged twice: its latest pick
            if not played:
                return self._view(error=("Replay", "Nothing has been played yet. Pick an album first."))
            artist, album, created, picked = random.choice(list(played.values()))[:4]
            card = Card(f"replay-{next(self._replays)}", artist, album, created, replayed=picked)
            self._cards[card.id] = card
            self._shown = card
            self._status = f"Replay: {card.name}."
            return self._view(auto_post=self._auto_post())

    def star(self, pick_id: str, starred: bool) -> dict:
        with self._lock:
            try:
                row = self._find_row(pick_id)
                if row:
                    core.set_history_starred(self._history_path, row, bool(starred))
            except (OSError, csv.Error) as e:
                return self._view(error=("Star", f"Could not update {self._history_path}:\n{e}"))
            return self._view()

    # --- History page ---

    def history(self) -> dict:
        """The History page's rows, newest first, as many as "Recent picks to show" allows (0 = all)."""
        with self._lock:
            starred_only = bool(self._config["recent_starred_only"])
            try:
                rows = self._played()
            except (OSError, csv.Error) as e:
                return {"rows": [], "total": 0, "starred_only": starred_only,
                        "error": f"Could not read {self._history_path}: {e}"}
            limit = self._config["recent_count"]
        if starred_only:
            rows = [r for r in rows if len(r) > 6 and r[6] == "1"]
        shown = rows[:limit] if limit > 0 else rows
        return {"total": len(rows), "starred_only": starred_only, "rows": [
            {"id": covers.saved_id(r[0], r[1], r[3]), "picked": core.short_time(r[3]), "artist": r[0], "album": r[1],
             "length": core.short_length(r[5]) if len(r) > 5 else "", "added": r[2][:10],
             "starred": len(r) > 6 and r[6] == "1"} for r in shown]}

    def show_starred_only(self, on: bool) -> dict:
        with self._lock:
            self._config["recent_starred_only"] = bool(on)
            self._save_config()
        return self.history()

    def _save_config(self) -> None:
        try:
            core.save_config(self._config)
        except OSError:
            pass  # still in effect until the window closes

    # --- Queue page ---

    def search(self, text: str) -> dict:
        """Queued albums whose artist folder name contains text."""
        query = text.strip().casefold()
        queue, error = self._read_queue()
        found = sorted((r for r in queue if query and query in r[0].casefold()),
                       key=lambda r: (r[0].casefold(), r[1].casefold()))
        return {"error": error, "total": len(found), "rows": [self._queue_view(r) for r in found[:MAX_FOUND]]}

    def shortlist(self, kind: str) -> dict:
        """10 queued albums: the oldest or newest by date added, or the smallest or biggest folders."""
        queue, error = self._read_queue()
        if error or kind in ("oldest", "newest"):
            rows = sorted(queue, key=lambda r: r[2], reverse=kind == "newest")[:10]
            return {"error": error, "rows": [self._queue_view(r) for r in rows]}
        library = Path(self._config["library_dir"])
        if not self._config["library_dir"] or not library.is_dir():
            return {"error": "Music library folder not found. Check Settings.", "rows": []}
        sized = []
        for row in queue:
            if self._closing.is_set():
                break
            try:
                sized.append((core.folder_size(library / row[0] / row[1]), row))
            except OSError:
                pass  # folder gone or unreadable; Refresh Library deals with it
        sized.sort(key=lambda pair: pair[0], reverse=kind == "biggest")
        return {"error": "" if sized or not queue else "None of the queued album folders could be read.",
                "rows": [self._queue_view(row, core.format_size(size)) for size, row in sized[:10]]}

    def _read_queue(self) -> tuple[list[list[str]], str]:
        with self._lock:
            try:
                return core.read_queue(self._queue_path), ""
            except (OSError, csv.Error) as e:
                return [], f"Could not read {self._queue_path}: {e}"

    @staticmethod
    def _queue_view(row: list[str], size: str = "") -> dict:
        return {"artist": row[0], "album": row[1], "added": row[2][:10], "size": size}

    def open_queue(self, how: str) -> dict:
        """Open the queue CSV with its default program ("open") or a chosen one ("choose"), or show its folder."""
        path = self._queue_path
        try:
            if how == "folder":
                core.show_in_folder(path)
            elif how == "choose":
                subprocess.Popen(["rundll32.exe", "shell32.dll,OpenAs_RunDLL", str(path)])
            else:
                os.startfile(path)
        except OSError as e:
            return self._view(error=("Open queue", f"Could not open {path}:\n{e}"))
        return self._view()

    # --- Refresh Library ---

    def refresh_library(self) -> dict:
        """Scan the library. The view gets "changes" to review, if there are any, and "no_audio" albums."""
        return self._scan_library("Refresh Library", self._compare_library)

    def rebuild_queue(self) -> dict:
        """Scan the library and write a brand-new queue of every album found. The page has asked first."""
        return self._scan_library("Rebuild queue", self._write_new_queue)

    def find_duplicates(self) -> dict:
        """Look for albums that are in the library twice. The view gets the "duplicates" to inspect."""
        return self._scan_library("Find duplicates", self._keep_duplicates,
                                  lambda *scan: duplicates.find(*scan, progress=self._push_status))

    def _scan_library(self, title: str, finish, check=core.find_albums_without_audio) -> dict:
        """Scan, and check(library, found, cancel) the albums, without holding the lock. Then return
        finish(title, found, unreadable, (library, what check found)), called with the lock held,
        unless the scan failed, was cancelled or found nothing."""
        with self._lock:
            library, queue_path = Path(self._config["library_dir"]), self._queue_path
            if not self._config["library_dir"] or not library.is_dir():
                return self._view(error=(title, "Music library folder not found. Check Settings."))
            if self._scan:
                return self._view()
            cancel = self._scan = threading.Event()
        self._push_view(f"Scanning {library} ...")
        found, unreadable, checked, problem, status = [], set(), [], "", ""
        try:
            found, unreadable = core.scan_library(library, cancel)
            checked = check(library, found, cancel)
        except core.ScanCancelled:
            status = "Scan cancelled. Nothing was changed."
        except OSError as e:
            status, problem = "Scan failed.", f"Scan failed:\n{e}"
        else:
            if not found:  # an unplugged drive must not make every album look deleted
                status = "Scan found no albums."
                problem = "No albums found in the library folder.\nIs the drive connected? Nothing was changed."
        finally:
            with self._lock:
                self._scan = None
        with self._lock:
            if not status and (Path(self._config["library_dir"]), self._queue_path) != (library, queue_path):
                status = "Scan cancelled: the library or queue was changed in Settings."
            if status:
                self._status = status
                return self._view(error=(title, problem) if problem else None)
            return finish(title, found, unreadable, (library, checked))

    def _compare_library(self, title: str, found: list[list[str]], unreadable: set[str], no_audio: tuple) -> dict:
        self._no_audio = no_audio
        try:
            queue = core.read_queue(self._queue_path)
            history = core.read_rows(self._history_path)
        except (OSError, csv.Error) as e:
            self._status = "Could not compare the library with the queue."
            return self._view(error=(title, f"Could not read the queue or history:\n{e}"))
        new, missing = core.compute_changes(found, unreadable, queue, history)
        self._status = f"Scanned {len(found):,} albums in the library."
        if unreadable:
            self._status += f" Couldn't read {len(unreadable)} artist folder(s)."
        self._changes = (self._changes[0] + 1, new, missing)
        changes = {"scan": self._changes[0], "new": [self._queue_view(r) for r in new],
                   "missing": [self._queue_view(r) for r in missing]}
        return self._view(changes=changes, no_audio=self._no_audio_view())

    def _write_new_queue(self, title: str, found: list[list[str]], unreadable: set[str], no_audio: tuple) -> dict:
        self._no_audio = no_audio
        try:
            was = f" (was {len(core.read_queue(self._queue_path)):,})"
        except (OSError, csv.Error):
            was = ""  # replacing an unreadable queue is a good reason to rebuild it
        try:
            core.write_queue(self._queue_path, found)
        except OSError as e:
            self._status = "The queue was not rebuilt."
            return self._view(error=(title, f"Could not write {self._queue_path}:\n{e}"))
        self._status = f"Rebuilt queue: {len(found):,} album(s) from a full library scan."
        text = f"Wrote a new {self._queue_path.name} with {len(found):,} album(s){was}."
        if unreadable:
            text += (f"\n\nCouldn't read {len(unreadable)} artist folder(s), so their albums are not in the queue:\n"
                     + "\n".join(sorted(unreadable)[:10]))
        return self._view(notice={"title": title, "text": text}, no_audio=self._no_audio_view())

    def cancel_scan(self) -> dict:
        with self._lock:
            if self._scan:
                self._scan.set()
                self._status = "Cancelling scan ..."
            return self._view()

    def apply_changes(self, scan: int, add: list[int], remove: list[int]) -> dict:
        """Add and remove the ticked albums, given by their place in the scan's lists. New albums that
        were not ticked are logged as skipped, so they aren't offered again."""
        with self._lock:
            number, new, missing = self._changes
            if scan != number:
                return self._view()
            self._changes = (number + 1, [], [])  # each scan's changes are applied once
            add, remove = set(add), set(remove)
            to_skip = [r for i, r in enumerate(new) if i not in add]
            gone = {core.album_key(r) for i, r in enumerate(missing) if i in remove}
            now = datetime.now().strftime(core.DATE_FMT)
            try:
                # Log the skipped albums first, so a locked played.csv leaves the queue untouched too.
                if to_skip:
                    core.append_history(self._history_path, [[*r[:3], now, "skipped"] for r in to_skip])
                if add or gone:
                    queue = core.read_queue(self._queue_path)  # it may have changed while the question was open
                    core.write_queue(self._queue_path, [r for r in queue if core.album_key(r) not in gone]
                                     + [r for i, r in enumerate(new) if i in add])
            except (OSError, csv.Error) as e:
                return self._view(error=("Refresh Library", f"Could not update the queue:\n{e}"))
            skipped = f", marked {len(to_skip)} as already heard" if to_skip else ""
            self._status = f"Added {len(new) - len(to_skip)}, removed {len(gone)} deleted{skipped} album(s)."
            return self._view()

    def _no_audio_view(self) -> list[dict]:
        return [{"artist": row[0], "album": row[1], "note": note} for row, note in self._no_audio[1]]

    def check_no_audio(self) -> list[dict]:
        """Look again at the album folders that had no audio; those deleted or filled since drop out."""
        library, albums = self._no_audio
        left = core.find_albums_without_audio(library, [row for row, _ in albums])
        with self._lock:
            self._no_audio = (library, left)
            return self._no_audio_view()

    def open_no_audio(self, artist: str, album: str) -> str:
        """Open one of those folders in File Explorer. Returns an error message, or ""."""
        library, albums = self._no_audio
        return self._open_album(library, [row for row, _ in albums], artist, album)

    # --- Duplicates ---

    def _keep_duplicates(self, title: str, found: list[list[str]], unreadable: set[str], result: tuple) -> dict:
        self._duplicates = result
        pairs = len(result[1])
        self._status = f"Compared {len(found):,} albums: {pairs or 'no'} possible duplicate{'s' if pairs != 1 else ''}."
        if unreadable:
            self._status += f" Couldn't read {len(unreadable)} artist folder(s)."
        return self._view(duplicates=self._duplicates_view())

    def _duplicates_view(self) -> list[dict]:
        return [{"kind": kind, "why": why, "albums": [self._copy_view(album) for album in pair]}
                for kind, why, *pair in self._duplicates[1]]

    @staticmethod
    def _copy_view(album: duplicates.Album) -> dict:
        tracks, seconds = album.tracks, album.seconds
        formats = sorted({Path(t.name).suffix[1:].upper() for t in tracks})
        about = [f"{len(tracks)} track{'s' if len(tracks) != 1 else ''}",
                 format_length(seconds) if seconds is not None else "length unknown", ", ".join(formats),
                 core.format_size(sum(t.size for t in tracks)), f"added {album.row[2][:10]}"]
        return {"artist": album.row[0], "album": album.row[1], "about": "  ·  ".join(about),
                "tracks": [{"name": t.name, "length": "" if t.seconds is None else format_length(t.seconds)}
                           for t in tracks]}

    def last_duplicates(self) -> list[dict]:
        """The last search's results, to look at again without another search."""
        with self._lock:
            return self._duplicates_view()

    def check_duplicates(self) -> list[dict]:
        """Compare those pairs again; the ones where a folder was deleted or changed since drop out."""
        library, pairs = self._duplicates
        names = {(core.album_key(a.row), core.album_key(b.row)) for _, _, a, b in pairs}
        rows = {core.album_key(album.row): album.row for _, _, *pair in pairs for album in pair}
        left = [f for f in duplicates.find(library, list(rows.values()), self._closing)
                if {(core.album_key(f[2].row), core.album_key(f[3].row)),
                    (core.album_key(f[3].row), core.album_key(f[2].row))} & names]
        with self._lock:
            if self._duplicates[1] is pairs:  # else a newer search, or another library, replaced them
                self._duplicates = (library, left)
            return self._duplicates_view()

    def open_duplicate(self, artist: str, album: str) -> str:
        """Open one of those album folders in File Explorer. Returns an error message, or ""."""
        library, pairs = self._duplicates
        return self._open_album(library, [copy.row for _, _, *pair in pairs for copy in pair], artist, album)

    @staticmethod
    def _open_album(library: Path, rows: list[list[str]], artist: str, album: str) -> str:
        """Open an album folder, only if it is one of these rows."""
        if not any(core.album_key(row) == (artist, album) for row in rows):
            return "That folder is no longer in the list."
        try:
            os.startfile(library / artist / album)
        except OSError as e:
            return f"Could not open the folder: {e}"
        return ""

    # --- Settings page ---

    def settings(self) -> dict:
        """What the Settings page shows. The webhook, app password and keys are only reported as set or not."""
        with self._lock:
            config = self._config
            keys = ("library_dir", "csv_path", "bluesky_handle", "recent_count", "album_info_mode", "lookup_off",
                    "personas_off", "artist_weight", "artist_skip_count")
            mode = config["pick_mode"]
            return {**{key: config[key] for key in keys}, **{key: bool(config[key]) for key in SWITCHES},
                    "pick_mode": mode if mode in core.ARTIST_MODES else "album",
                    "saved": {key: bool(config[key]) for key in core.SECRET_KEYS},
                    "services": [{"id": s, "name": album_info.SERVICES[s]["name"],
                                  "needs_token": bool(album_info.SERVICES[s]["key"])} for s in config["lookup_order"]],
                    "personas": [{"id": p, "name": info["name"]} for p, info in album_info.PERSONAS.items()],
                    "version": __version__}

    def save_settings(self, values: dict) -> dict:
        """Check and save the Settings page. A webhook, password or key is None to keep it,
        "" to remove it, or a new one."""
        with self._lock:
            config = {**self._config, **{key: bool(values[key]) for key in SWITCHES}}
            for key in core.SECRET_KEYS:
                if values[key] is not None:
                    config[key] = str(values[key]).strip()
            problem = self._read_settings(config, values)
            if problem:
                return self._view(error=("Settings", problem))
            try:
                core.save_config(config)
            except OSError as e:
                self._save_config()  # part of it may have been written: put the old settings back
                return self._view(error=("Settings", f"Could not save the settings:\n{e}"))
            moved = any(config[key] != self._config[key] for key in ("library_dir", "csv_path"))
            if config["csv_path"] != self._config["csv_path"]:
                self._undo = None  # it belongs to the other queue
            self._config = config
            self._status = "Settings saved."
            if moved:
                if self._scan:
                    self._scan.set()
                self._changes = (self._changes[0] + 1, [], [])
                self._duplicates = (Path(), [])
                self._tidy_covers()
            return self._view()

    @staticmethod
    def _read_settings(config: dict, values: dict) -> str:
        """Put the page's other values into config, by the same rules the page greys options out with.
        Returns why they can't be saved, or ""."""
        config["library_dir"], config["csv_path"] = (str(values[k]).strip() for k in ("library_dir", "csv_path"))
        if not config["library_dir"] or not Path(config["library_dir"]).is_dir():
            return "Please choose a valid music library folder."
        if not config["csv_path"]:
            return "Please choose a queue CSV file."
        try:
            config["recent_count"] = int(str(values["recent_count"]).strip())
        except ValueError:
            config["recent_count"] = -1
        if config["recent_count"] < 0:
            return "Recent picks to show must be a whole number (0 = all)."
        try:
            config["artist_skip_count"] = int(str(values["artist_skip_count"]).strip())
        except ValueError:
            config["artist_skip_count"] = 0
        if config["artist_skip_count"] < 1:
            if config["artist_skip_recent"]:
                return "The number of picks to skip artists from must be a whole number of at least 1."
            config["artist_skip_count"] = 10  # the option is off; keep a sane value for when it's turned on
        for key, allowed in (("pick_mode", ("album", *core.ARTIST_MODES)), ("artist_weight", ("equal", "count", "sqrt")),
                             ("album_info_mode", tuple(album_info.MODES))):
            config[key] = values[key] if values[key] in allowed else allowed[0]

        config["bluesky_handle"] = bluesky.clean_handle(config["bluesky_handle"])
        # Checked so that the account's own password isn't saved here by mistake.
        if values["bluesky_app_password"] and not bluesky.APP_PASSWORD.fullmatch(config["bluesky_app_password"]):
            return ("That isn't a Bluesky app password, which looks like 1234-abcd-5678-efgh. Make one in "
                    "Bluesky's settings, under Privacy and security.")
        if not core.services_set_up(config):
            config["post_to_discord"] = config["auto_post"] = config["album_info"] = False
        if config["auto_post"]:
            config["post_to_discord"] = False  # the button only appears when a post fails
        if not config["anthropic_api_key"] and config["album_info_mode"] == "comment":
            config["album_info_mode"] = "genres"
        order = [s for s in values["lookup_order"] if s in album_info.SERVICES]
        config["lookup_order"] = list(dict.fromkeys(order + list(album_info.DEFAULT_ORDER)))
        config["lookup_off"] = [s for s in config["lookup_order"] if s in values["lookup_off"]]
        config["personas_off"] = [p for p in album_info.PERSONAS if p in values["personas_off"]]
        if config["album_info"] and core.post_targets(config):
            if not any(config["discogs_token"] or not album_info.SERVICES[s]["key"] for s in core.lookup_order(config)):
                return "Album info needs at least one lookup service turned on (Discogs also needs a token)."
            if config["album_info_mode"] == "comment" and not core.personas_on(config):
                return "The AI comment needs at least one persona turned on."
        return ""

    def browse(self, what: str, current: str) -> str:
        """Let the user choose the library folder ("library") or an existing queue file. Returns "" if cancelled."""
        from webview import FileDialog

        if what == "library":
            chosen = self._window.create_file_dialog(FileDialog.FOLDER, directory=current)
        else:
            # Not a "save as" box, which would ask whether to replace the queue it is only choosing.
            chosen = self._window.create_file_dialog(FileDialog.OPEN, directory=str(Path(current).parent),
                                                     file_types=("CSV files (*.csv)",))
        return str(Path(chosen[0])) if chosen else ""

    def show_history(self, csv_path: str) -> dict:
        """Show the picks log that goes with this queue file in File Explorer."""
        try:
            core.show_in_folder(core.history_path(Path(csv_path)))
        except (OSError, ValueError) as e:
            return self._view(error=("Settings", f"Could not open the folder:\n{e}"))
        return self._view()

    # --- Covers and length: slow on a slow drive, so each has its own call ---

    def _album_dir(self, artist: str, album: str) -> Path | None:
        library = self._config["library_dir"]
        return Path(library) / artist / album if library else None

    def cover(self, card_id: str) -> dict:
        """The shown album's cover, or {} if it has none. Saves a pick's small one for the wall too."""
        card = self._cards.get(card_id)
        folder = card and self._album_dir(card.artist, card.album)
        if not folder:
            return {}
        found = covers.album_cover(folder, COVER_SIDE)
        if not found:
            return {}
        data, (width, height) = found
        if card.logged:
            try:
                self._save_small(card_id, covers.scale_jpeg(data, SMALL_SIDE)[0])
            except OSError:
                pass  # the wall makes its own when it needs one
        return {"src": data_url(data), "size": f"{width}×{height}"}

    def wall_cover(self, pick_id: str) -> dict:
        """A recent pick's small cover, made from the library if there isn't one yet."""
        with self._lock:
            try:
                row = self._find_row(pick_id) if pick_id in self._keep else None
            except (OSError, csv.Error):
                row = None
        data = row and self._small_cover(pick_id, self._album_dir(row[0], row[1]))
        return {"src": data_url(data)} if data else {}

    def _small_cover(self, pick_id: str, folder: Path | None) -> bytes | None:
        try:
            return (COVERS_DIR / f"{pick_id}.jpg").read_bytes()
        except OSError:
            pass
        found = folder and covers.album_cover(folder, SMALL_SIDE)
        if not found:
            return None
        self._save_small(pick_id, found[0])
        return found[0]

    def _save_small(self, pick_id: str, data: bytes) -> None:
        with self._cover_lock:
            if pick_id in self._keep:  # not undone or pushed off the wall meanwhile
                try:
                    covers.save_small(COVERS_DIR, pick_id, data)
                except OSError:
                    pass  # shown now, just not kept

    def _tidy_covers(self) -> None:
        """Delete the small covers of all but the latest picks. Does nothing if played.csv can't be read."""
        with self._lock:
            try:
                if not self._history_path.exists():
                    return
                keep = {covers.saved_id(r[0], r[1], r[3]) for r in self._played()[:KEEP]}
            except (OSError, csv.Error):
                return
            with self._cover_lock:
                self._keep = keep
                covers.prune(COVERS_DIR, keep)

    def length(self, card_id: str) -> str:
        """The shown album's "42:18 · 11 tracks", also written to a new pick's Length in played.csv."""
        card = self._cards.get(card_id)
        folder = card and self._album_dir(card.artist, card.album)
        if not folder:
            return ""
        seconds, tracks, failed = album_length(folder)
        if not tracks:
            return "Length unknown" + (f" ({failed} unreadable tracks)" if failed else "")
        text = format_length(seconds)
        with self._lock:
            self._lengths[(card.artist, card.album)] = text
            if card.logged and not card.logged[5]:
                try:
                    core.set_history_length(self._history_path, card.logged, core.hms(seconds))
                    card.logged[5] = core.hms(seconds)
                except (OSError, csv.Error):
                    pass  # the pick stays logged, just without a length
        return f"{text}  ·  {tracks} track{'s' if tracks != 1 else ''}" + (f" ({failed} unreadable)" if failed else "")

    # --- Posting ---

    def _post_left(self, card: Card, listed: bool = False) -> list[str]:
        """The services the next post of this album goes to: those that are on and don't have it yet.
        When all have it, none, or every one for a listed pick, which can be posted again."""
        targets = core.post_targets(self._config)
        return [s for s in targets if s not in card.sent] or (targets if listed else [])

    def ask_post(self, card_id: str, listed: bool = False) -> dict:
        """What the page must ask before posting: {"lookup": …} to check the search terms,
        {"confirm": name, "to": services} for a listed pick (the wall or History) with no lookup to check, or
        {} for nothing."""
        with self._lock:
            card = self._post_card(card_id)
            if not card:
                return {}
            left = self._post_left(card, listed)
            mode = core.album_info_mode(self._config)
            if self._written(card, left) or not (mode and self._config["confirm_lookup"]
                                                 and not self._cached_info(card)):
                return {"confirm": card.name, "to": core.service_text(left)} if listed else {}
            key = (card.artist, card.album)
            artist, album = self._terms.get(key) or album_info.search_terms(*key)
            sources = album_info.service_names(core.lookup_order(self._config)) or "the lookup services"
            return {"lookup": {"folder": [card.artist, card.album], "artist": artist, "album": album, "mode": mode,
                               "sources": sources.replace(", then ", " and ") if mode == "genres" else sources}}

    def cancel_post(self, card_id: str) -> dict:
        with self._lock:
            card = self._cards.get(card_id)
            if card and self._post_left(card):
                card.cancelled = True  # with auto-post on, shows the button so it can be posted later
            self._status = "Post cancelled."
            return self._view()

    def post(self, card_id: str, terms: list[str] | None = None, skip: bool = False, listed: bool = False) -> dict:
        """Post an album to every service that is on, or to those an earlier post didn't get to.
        terms: the (artist, album) from the search check; skip: without album info;
        listed: chosen from the wall or History, so it may be one that was already posted."""
        with self._lock:
            card = self._post_card(card_id)
            services = self._post_left(card, listed) if card else []
            if not services or card.posting:
                return self._view()
            messages = self._written(card, services)
            key = (card.artist, card.album)
            search = None
            if terms and not skip and not messages:
                search = (str(terms[0]).strip(), str(terms[1]).strip())
                if not search[0]:
                    return self._view()
                if search == tuple(album_info.search_terms(*key)):
                    search = None  # unchanged: the usual search, with its alternative spellings
                    self._terms.pop(key, None)
                else:
                    self._terms[key] = search
            card.posting = True
            config = dict(self._config)
            again = card.sent.issuperset(services)
        self._push_view(f"Posting to {core.service_text(services)}...")
        results, note = {}, ""  # service -> (success, status string)
        try:
            if not messages:
                messages, note = self._messages(card, services, search, skip)
            for service in services:
                results[service] = core.post(service, config, messages[service])
        finally:
            sent = {s for s, (ok, _) in results.items() if ok}
            with self._lock:
                card.posting = False
                # Posting again starts over, unless it got nowhere: then the earlier post still stands.
                card.sent = sent if again and sent else card.sent | sent
                card.failed = set(services) - sent
                # The rest must get the same message, so keep it as it was written.
                card.unsent = messages if card.failed and (sent or card.unsent) else {}
                statuses = [status for ok, status in results.values() if not ok or len(services) == 1]
                if sent and len(services) > 1:
                    statuses.insert(0, f"Posted to {core.service_text(sent)}")
                self._status = (". ".join(statuses) or "Post failed.") + note
        return self._view()

    @staticmethod
    def _written(card: Card, services: list[str]) -> dict[str, str]:
        """The messages for these services from a post that got to the others; empty if there was none."""
        wanted = set(services)
        return card.unsent if wanted and wanted <= card.failed & card.unsent.keys() else {}

    def _push_view(self, status: str) -> None:
        with self._lock:
            self._status = status
            view = self._view()
        self._run_js(f"render({json.dumps(view)})")

    def _post_card(self, card_id: str) -> Card | None:
        """The card with this id; for a listed pick from an earlier session, a new one."""
        card = self._cards.get(card_id)
        if not card:
            try:
                row = self._find_row(card_id)
            except (OSError, csv.Error):
                row = None
            if row:
                row = row + [""] * (6 - len(row))
                card = self._cards[card_id] = Card(card_id, *row[:3], logged=row)
        return card

    def _cached_info(self, card: Card) -> dict | None:
        """This album's saved lookup, if it was made in the current album info mode."""
        info = self._infos.get((card.artist, card.album))
        return info if info and info.get("mode", "comment") == core.album_info_mode(self._config) else None

    def _messages(self, card: Card, services: list[str], terms: tuple[str, str] | None,
                  skip: bool) -> tuple[dict[str, str], str]:
        """The message for each service, and a note for the status line. A failed lookup never stops the post."""
        artist, album = card.artist, card.album
        with self._lock:
            config = dict(self._config)
            info = self._cached_info(card)
        mode = core.album_info_mode(config)
        if not mode:
            return core.post_messages(artist, album, services), ""
        if skip:
            what = "an album comment" if mode == "comment" else "album info"
            return core.post_messages(artist, album, services), f" (posted without {what})"
        length = self._length_text(artist, album) if mode == "genres" else ""
        if info is None:
            self._push_status("Looking up album info...")
            names = core.post_names(artist, album, {"terms": terms or album_info.search_terms(artist, album)})
            room = max(bluesky.comment_room(names), bluesky.MIN_COMMENT) if "bluesky" in services else None
            try:
                info = album_info.describe(artist, album, api_key=config["anthropic_api_key"], terms=terms,
                                           order=core.lookup_order(config), personas=core.personas_on(config),
                                           last_persona=config["last_persona"], mode=mode, max_chars=room)
            except Exception as e:  # a lookup bug must never cost the post
                info = {"facts": None, "comment": None, "error": str(e), "persona": None, "mode": mode}
            with self._lock:
                if info["comment"]:  # a failed lookup is tried again by Retry Post
                    self._infos[(artist, album)] = info
                if info.get("persona"):
                    self._config["last_persona"] = info["persona"]  # so the next comment differs
                    self._save_config()
            self._push_status(f"Posting to {core.service_text(services)}...")
        messages = core.post_messages(artist, album, services, info, length)
        if not info["comment"]:
            return messages, f" (no {'album comment' if mode == 'comment' else 'album info'}: {info['error']})"
        facts = info["facts"] or {}
        notes = [f"album info from {facts['source']}"] if facts.get("source") else []
        if facts.get("failed"):
            notes.append(f"{facts['failed']} failed")
        if info.get("persona"):
            notes.append(f"comment by {album_info.persona_name(info['persona'])}")
        return messages, f" ({', '.join(notes)})" if notes else ""

    def _length_text(self, artist: str, album: str) -> str:
        """The album's length for the post: as totalled this session, as logged, or from its files."""
        with self._lock:
            known = self._lengths.get((artist, album))
            if known:
                return known
            try:
                logged = core.logged_length(self._history_path, artist, album)
            except (OSError, csv.Error):
                logged = ""
        if logged:
            return core.short_length(logged)
        folder = self._album_dir(artist, album)
        try:
            seconds, tracks, _ = album_length(folder) if folder else (0, 0, 0)
        except OSError:
            return ""
        return format_length(seconds) if tracks else ""

    # --- Window size, kept in screen pixels ---

    def _save_window(self, size: tuple[int, int] | None, zoomed: bool) -> None:
        with self._lock:
            self._config["window_zoomed"] = zoomed
            if size:
                self._config["window_size"] = f"{size[0]}x{size[1]}"
            self._save_config()


COVERS_DIR = core.APP_DIR / "covers"


def open_window(api: Api):
    """Create the window at its last size, and save the size again when it closes."""
    import webview  # here, so a missing pywebview is reported by the caller

    user32 = ctypes.windll.user32
    user32.SetProcessDPIAware()
    scale = user32.GetDpiForSystem() / 96
    try:
        width, height = (round(int(n) / scale) for n in api._config["window_size"].split("x"))
    except ValueError:
        width, height = 1120, 680
    screen = (int(user32.GetSystemMetrics(0) / scale), int(user32.GetSystemMetrics(1) / scale) - 48)  # less the taskbar
    width, height = (min(max(n, low), max(high, low)) for n, low, high in zip((width, height), MIN_SIZE, screen))
    zoomed = bool(api._config["window_zoomed"])
    window = webview.create_window(TITLE, str(BUNDLE / "ui" / "index.html"), js_api=api, width=width, height=height,
                                   min_size=MIN_SIZE, maximized=zoomed, background_color="#FAFAF8")
    state = {"zoomed": zoomed, "minimized": False}
    window.events.maximized += lambda: state.update(zoomed=True, minimized=False)
    window.events.minimized += lambda: state.update(minimized=True)
    window.events.restored += lambda: state.update(zoomed=False, minimized=False)

    def closing():
        api._closing.set()
        api.cancel_scan()
        size = None
        if not state["zoomed"] and not state["minimized"]:  # else keep the last normal size
            size = (round(window.width * scale), round(window.height * scale))
        api._save_window(size, state["zoomed"])

    window.events.closing += closing
    api._window = window
    return window


def main() -> None:
    import webview

    open_window(Api())
    webview.start(gui="edgechromium", icon=str(BUNDLE / "album_picker.ico"))


if __name__ == "__main__":
    try:
        main()
    except Exception:  # pythonw and the exe have no console
        message_box("Album Picker could not start. It needs Microsoft's WebView2 Runtime, "
                    "which comes with Windows 11.\n\n" + traceback.format_exc()[-1200:])
        sys.exit(1)
