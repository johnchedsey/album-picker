"""
Artwork stored inside music files: ID3 tags (MP3, and FLAC files that have one),
FLAC pictures, and MP4/M4A covers. Standard library only; files are only read.

embedded_art(folder) returns an image file's bytes (JPEG, PNG or GIF), or None.
"""

import os
from pathlib import Path

TRACKS_TRIED = 3  # tracks looked at per album: if the first few have no art, the rest rarely do
MAX_ART = 32 * 1024 * 1024  # bytes; anything bigger is a damaged size, not a cover
FRONT = 3  # the "front cover" picture type, the same in ID3 and FLAC
_SIGNATURES = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF8")


def embedded_art(folder: Path) -> bytes | None:
    """The first artwork found in the folder's tracks (and its subfolders', e.g. CD1), in name order."""
    tried = 0
    for dirpath, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d != "__MACOSX")
        for name in sorted(files, key=str.lower):
            reader = _READERS.get(os.path.splitext(name)[1].lower())
            if not reader or name.startswith("._"):
                continue
            try:
                with open(os.path.join(dirpath, name), "rb") as f:
                    art = reader(f)
            except (OSError, ValueError, IndexError):
                art = None  # unreadable or damaged: try the next track
            if art:
                return art
            tried += 1
            if tried == TRACKS_TRIED:
                return None
    return None


def _image(data: bytes, search: int = 0) -> bytes | None:
    """data from where an image starts, which must be within its first `search` bytes."""
    starts = [i for i in (data.find(s, 0, search + len(s)) for s in _SIGNATURES) if i >= 0]
    return data[min(starts):] if starts else None


def _best(pictures: list[tuple[int, bytes]]) -> bytes | None:
    """The front cover if one is marked as such, else the first picture."""
    return next((data for kind, data in pictures if kind == FRONT), pictures[0][1] if pictures else None)


# --- ID3v2 (https://id3.org/id3v2.4.0-structure) ---

def _syncsafe(b: bytes) -> int:
    return (b[0] & 127) << 21 | (b[1] & 127) << 14 | (b[2] & 127) << 7 | (b[3] & 127)


def _id3(f) -> bytes | None:
    """The art in the ID3 tag at the start of the file; leaves the file just after the tag."""
    head = f.read(10)
    if len(head) < 10 or head[:3] != b"ID3":
        f.seek(0)
        return None
    version, flags, size = head[3], head[5], _syncsafe(head[6:10])
    tag = f.read(min(size, MAX_ART))
    f.seek(10 + size + (10 if flags & 0x10 else 0))
    if version < 4 and flags & 0x80:  # the whole tag is unsynchronized
        tag = tag.replace(b"\xff\x00", b"\xff")
    if version >= 3 and flags & 0x40 and len(tag) >= 4:  # extended header
        tag = tag[_syncsafe(tag) if version == 4 else int.from_bytes(tag[:4], "big") + 4:]
    return _best(_id3_pictures(tag, version))


def _frame_follows(tag: bytes, at: int) -> bool:
    """Whether a 2.4 frame could end at this offset: padding, the tag's end or another frame comes next."""
    name = tag[at:at + 4]
    return at == len(tag) or name[:1] == b"\0" or (len(name) == 4 and name.isalnum() and name.isupper())


def _id3_pictures(tag: bytes, version: int) -> list[tuple[int, bytes]]:
    pictures = []
    name_len, head_len, wanted = (3, 6, b"PIC") if version == 2 else (4, 10, b"APIC")
    at = 0
    while at + head_len <= len(tag) and tag[at]:
        name = tag[at:at + name_len]
        raw = tag[at + name_len:at + (6 if version == 2 else 8)]
        size = int.from_bytes(raw, "big")
        flags = 0 if version == 2 else tag[at + 9]
        at += head_len
        # 2.4 sizes are syncsafe, but some taggers write plain ones: take the one that fits.
        if version == 4 and (_frame_follows(tag, at + _syncsafe(raw)) or not _frame_follows(tag, at + size)):
            size = _syncsafe(raw)
        if size <= 0 or at + size > len(tag):
            break
        if name == wanted:
            frame = tag[at:at + size]
            if version == 4 and flags & 0x02:
                frame = frame.replace(b"\xff\x00", b"\xff")
            # encoding, MIME type (3 letters in 2.2), picture type, description, image
            kind_at = 4 if version == 2 else frame.find(b"\0", 1) + 1
            image = _image(frame, 1024)
            if image:
                pictures.append((frame[kind_at], image))
        at += size
    return pictures


# --- FLAC (https://www.rfc-editor.org/rfc/rfc9639#name-picture) ---

def _flac(f) -> bytes | None:
    tagged = _id3(f)  # a few FLAC files start with an ID3 tag
    if f.read(4) != b"fLaC":
        return tagged
    pictures = []
    while True:
        head = f.read(4)
        if len(head) < 4:
            break
        size = int.from_bytes(head[1:], "big")
        if head[0] & 127 == 6:
            block = f.read(size)
            at = 8 + int.from_bytes(block[4:8], "big")
            at += 4 + int.from_bytes(block[at:at + 4], "big") + 16
            length = int.from_bytes(block[at:at + 4], "big")
            image = _image(block[at + 4:at + 4 + length])
            if image:
                pictures.append((int.from_bytes(block[:4], "big"), image))
        else:
            f.seek(size, os.SEEK_CUR)
        if head[0] & 128:  # the last block before the audio
            break
    return _best(pictures) or tagged


# --- MP4: moov > udta > meta > ilst > covr > data ---

def _mp4(f) -> bytes | None:
    end = f.seek(0, os.SEEK_END)
    start = 0
    for name in (b"moov", b"udta", b"meta", b"ilst", b"covr", b"data"):
        found = _atom(f, name, start, end)
        if not found:
            return None
        start, end = found
        if name == b"meta":
            start += 4  # version and flags
    if end - start - 8 > MAX_ART:
        return None
    f.seek(start + 8)  # type and locale
    return _image(f.read(end - start - 8))


def _atom(f, name: bytes, at: int, end: int) -> tuple[int, int] | None:
    """(start, end) of the contents of the first atom with this name."""
    while at + 8 <= end:
        f.seek(at)
        head = f.read(16)
        size, body = int.from_bytes(head[:4], "big"), 8
        if size == 1:
            size, body = int.from_bytes(head[8:16], "big"), 16
        elif size == 0:
            size = end - at
        if size < body:
            return None
        if head[4:8] == name:
            return at + body, min(at + size, end)
        at += size
    return None


_READERS = {".mp3": _id3, ".flac": _flac, ".m4a": _mp4, ".m4b": _mp4, ".mp4": _mp4, ".alac": _mp4}
