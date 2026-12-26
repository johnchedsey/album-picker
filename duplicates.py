"""
Find albums that are in the library twice under different folder names (stdlib only).

Folder names can't settle it: two copies of an album are often named quite differently, and two
different albums can share a name ("Heavy Rocks" by Boris, 2011 and 2022). So the names, track
titles and file sizes, which are quick to list, only suggest pairs of folders. The playing times,
read from the headers of just those tracks, then decide. Files are only read, never changed.
"""

import os
import re
import threading
import time
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher
from itertools import combinations
from pathlib import Path

import album_info
import picker_core as core
from audiolength import AUDIO_EXTS, track_length

SAME_LENGTH = 2.5  # seconds two copies of a track may differ by (gaps, encoder padding)
SAME_TOTAL = 0.015  # share of the playing time two whole albums may differ by
MATCHED = 0.8  # share of an album's tracks that must be in the other one
COMMON_TITLE = 6  # a track title in more albums than this ("Intro") says nothing about a pair
MIN_SIZE = 200_000  # bytes; smaller files can have the same size by chance
KINDS = ("exact", "same", "maybe", "part")  # what judge() can find, surest first


class Track:
    def __init__(self, name: str, size: int):
        self.name, self.size = name, size  # name: relative to the album folder
        self.title = ""  # cleaned for comparing, "" if the file name has no title
        self.seconds: float | None = None


class Album:
    def __init__(self, row: list[str], tracks: list[Track]):
        self.row, self.tracks = row, tracks
        candidates = album_info.clean_artist_candidates(row[0])
        title, self.year = album_info.clean_album(row[1], candidates)
        self.artist = name_key(candidates[0])
        self.title = name_key(title)
        self.various = row[0].strip().lower() in album_info.VARIOUS_ARTISTS

    @property
    def seconds(self) -> float | None:
        """The playing time, or None if any track's couldn't be read."""
        lengths = [t.seconds for t in self.tracks]
        return None if None in lengths else sum(lengths)


def name_key(name: str) -> str:
    """A name for comparing: accents, case, punctuation, spaces, "and" and a leading "The" dropped."""
    return album_info._artist_key(name)


def long_path(path: str | Path) -> str:
    """The path in the form Windows accepts beyond 260 characters, which long track names reach."""
    text = os.path.abspath(path)
    if os.name != "nt" or text.startswith("\\\\?\\"):
        return text
    return "\\\\?\\UNC" + text[1:] if text.startswith("\\\\") else "\\\\?\\" + text


# --- Track titles from file names ---

def _shared(texts: list[str]) -> int:
    """Length of the start all the texts share, back to the end of a word."""
    start = os.path.commonprefix(texts)
    while start and start[-1].isalnum():
        start = start[:-1]
    return len(start)


def _drop_number(text: str) -> str:
    """Without the track number at the start: "01 - ", "1-01. ", "a1 "."""
    return re.sub(r"^\W*(?:[a-h]?\d{1,3}(?:[\s.\-)\]]+|$))+", "", text)


def track_titles(names: list[str]) -> list[str]:
    """Titles for comparing, from an album's file names: without what all of them share (artist,
    album, a ripper's tag), the track number and the bit rate. "" for a name with no title."""
    texts = []
    for name in names:
        text = unicodedata.normalize("NFKD", os.path.splitext(os.path.basename(name))[0].lower())
        text = "".join(c for c in text if not unicodedata.combining(c)).replace("_", " ")
        texts.append(_drop_number(re.sub(r"\s*\(\d+\s*kbps\)", "", text)))
    if len(texts) > 1:
        cut = _shared(texts)
        texts = [t[cut:] for t in texts]
        cut = _shared([t[::-1] for t in texts])
        texts = [t[:len(t) - cut] for t in texts]
    titles = []
    for text in texts:
        text = _drop_number(text)
        parts = [p for p in re.split(r"\s+-\s+", text) if re.search(r"[^\W\d]", p)]
        key = re.sub(r"[\W_]+", "", parts[-1]) if parts else ""  # after "Band - " on a compilation
        titles.append("" if re.fullmatch(r"(?:audio)?track\d*", key) else key)
    return titles


# --- Reading the library ---

def _steps(items: list, cancel: threading.Event | None, progress, text: str):
    """The items one by one, stopping when cancelled. progress(text) about once a second.
    One at a time on purpose: reading with several threads was no faster on a hard disk."""
    told = time.monotonic()
    for done, item in enumerate(items):
        core.check_cancel(cancel)
        if progress and time.monotonic() - told >= 1:
            told = time.monotonic()
            progress(f"{text}: {done:,} of {len(items):,} ...")
        yield item


def list_tracks(folder: Path) -> list[Track]:
    """The folder's audio files, subfolders (CD1, CD2) included, in name order. [] if it's gone."""
    base = long_path(folder)
    tracks, pending = [], [""]
    try:
        while pending:
            inside = pending.pop()
            with os.scandir(os.path.join(base, inside)) as entries:
                for entry in entries:
                    name = os.path.join(inside, entry.name)
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name != "__MACOSX":  # macOS zip metadata, not music
                            pending.append(name)
                    elif os.path.splitext(name)[1].lower() in AUDIO_EXTS and not entry.name.startswith("._"):
                        tracks.append(Track(name, entry.stat(follow_symlinks=False).st_size))
    except OSError:
        return []  # deleted meanwhile, or unreadable: nothing to compare
    tracks.sort(key=lambda t: t.name.lower())
    for track, title in zip(tracks, track_titles([t.name for t in tracks])):
        track.title = title
    return tracks


# --- Pairs worth a closer look ---

def alike(a: str, b: str) -> bool:
    return bool(a and b) and (a == b or (min(len(a), len(b)) > 4 and (
        a in b or b in a or SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.8)))


def suggest(albums: list[Album]) -> list[tuple[Album, Album]]:
    """Pairs that could be the same album, by what listing the folders tells."""
    pairs = set()
    by_artist, by_title, by_size = defaultdict(list), defaultdict(set), defaultdict(set)
    for i, album in enumerate(albums):
        by_artist[album.artist].append(i)
        for track in album.tracks:
            if len(track.title) > 2:
                by_title[track.title].add(i)
            if track.size >= MIN_SIZE:
                by_size[track.size].add(i)
    for group in by_artist.values():
        for i, j in combinations(group, 2):
            a, b = albums[i], albums[j]
            unnamed = not any(t.title for t in a.tracks) or not any(t.title for t in b.tracks)
            if alike(a.title, b.title) or (unnamed and len(a.tracks) == len(b.tracks) and not a.various):
                pairs.add((i, j))
    # Track titles or file sizes in common, whatever the folders are called.
    for index, enough in ((by_title, 0.5), (by_size, 0.3)):
        shared = defaultdict(int)
        for group in index.values():
            if len(group) <= COMMON_TITLE:
                for pair in combinations(sorted(group), 2):
                    shared[pair] += 1
        for (i, j), count in shared.items():
            fewest = min(len(albums[i].tracks), len(albums[j].tracks))
            # One title in common is a coincidence, unless it's the same artist's single.
            alone = fewest == 1 and (index is by_size or albums[i].artist == albums[j].artist)
            if count >= max(1 if alone else 2, fewest * enough):
                pairs.add((i, j))
    return [(albums[i], albums[j]) for i, j in sorted(pairs)]


# --- The closer look ---

def _same_length(a: Track, b: Track) -> bool:
    return a.seconds is not None and b.seconds is not None and abs(a.seconds - b.seconds) <= SAME_LENGTH


def _matches(a: list[Track], b: list[Track]) -> tuple[int, int, int]:
    """How many tracks two albums share: (the same playing times in the same order,
    the same title and playing time, the same title)."""
    best = [0] * (len(b) + 1)  # longest common subsequence of the playing times
    for track in a:
        row = [0]
        for j, other in enumerate(b):
            row.append(best[j] + 1 if _same_length(track, other) else max(best[j + 1], row[j]))
        best = row
    both = titles = 0
    left = list(b)
    for track in a:
        named = [t for t in left if track.title and t.title == track.title]
        if named:
            match = next((t for t in named if _same_length(track, t)), None)
            both += match is not None
            titles += 1
            left.remove(match or named[0])
    return best[-1], both, titles


def judge(a: Album, b: Album) -> tuple[str, str] | None:
    """(kind, why) if the two folders may hold the same music, else None. The kinds: "exact" copies,
    "same" music, "maybe", and "part": all of one is on the other, a bigger album with another name."""
    small, big = sorted((a, b), key=lambda album: len(album.tracks))
    fewest, most = len(small.tracks), len(big.tracks)
    sizes_small, sizes_big = (sorted(t.size for t in album.tracks) for album in (small, big))
    if sizes_small == sizes_big and sizes_small[0] >= MIN_SIZE:
        return "exact", "Every track has exactly the same file size."
    named_alike = a.artist == b.artist and alike(a.title, b.title)
    times, both, titles = _matches(small.tracks, big.tracks)
    # Playing times alone prove little for a few tracks, unless the names agree too.
    matched = max(both, times if named_alike or fewest >= 5 else 0)
    if matched >= most * MATCHED:
        return "same", f"{matched} of {most} tracks have the same playing time."
    if matched >= fewest * MATCHED:
        if named_alike:
            return "same", f"{matched} of the {fewest} tracks in the smaller folder are also in the other one ({most} tracks)."
        return "part", f"{matched} of the {fewest} tracks in the smaller folder are also on the bigger album."
    if a.artist == b.artist and a.title == b.title:
        if a.seconds and b.seconds and abs(a.seconds - b.seconds) <= SAME_TOTAL * max(a.seconds, b.seconds):
            return "same", "The same total playing time, split into tracks differently."
    # Another master or a vinyl rip runs a little longer or shorter, and so does a live album.
    if titles >= max(3, most * MATCHED) or (named_alike and titles >= max(2, fewest * MATCHED)):
        return "maybe", "The track titles match, but the playing times don't: maybe another master or a live version."
    if a.artist == b.artist and a.title == b.title and a.year and a.year == b.year:
        return "maybe", "The same name and year, but the tracks differ: maybe an incomplete copy."
    return None


# --- The whole search ---

def find(library: Path, rows: list[list[str]], cancel: threading.Event | None = None,
         progress=None) -> list[tuple[str, str, Album, Album]]:
    """(kind, why, album, album) for each pair of album folders that may hold the same music, the
    surest first; the album with fewer tracks comes first. progress(text) is called now and then."""
    albums = []
    for row in _steps(rows, cancel, progress, "Listing the tracks of every album"):
        tracks = list_tracks(library / row[0] / row[1])
        if tracks:
            albums.append(Album(row, tracks))
    if progress:
        progress("Comparing the albums ...")
    pairs = suggest(albums)
    suggested = list({id(album): album for pair in pairs for album in pair}.values())
    for album in _steps(suggested, cancel, progress, "Reading playing times of similar albums"):
        folder = library / album.row[0] / album.row[1]
        for track in album.tracks:
            core.check_cancel(cancel)
            try:
                track.seconds = track_length(Path(long_path(folder / track.name)))
            except (OSError, ValueError):
                pass  # unreadable: the titles and sizes have to do
    found = []
    for a, b in pairs:
        verdict = judge(a, b)
        if verdict:
            found.append((*verdict, *sorted((a, b), key=lambda album: len(album.tracks))))
    return sorted(found, key=lambda f: (KINDS.index(f[0]), f[2].row[0].lower(), f[2].row[1].lower()))
