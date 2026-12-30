"""
Album covers for the new window: find an album's cover image (a file in its folder,
else the artwork inside its music files), and scale it to a JPEG small enough to hand to the page. Also keeps the small covers of the latest
picks, so they still show once an album has left the library.

Uses Windows' GDI+ through ctypes, so it needs only the standard library.
Library folders are only ever read; the only files deleted are this module's own.
"""

import ctypes
import hashlib
import os
import re
import tempfile
import threading
from pathlib import Path

from embeddedart import embedded_art

COVER_NAMES = ("cover.jpg", "folder.jpg", "albumart.jpg", "front.jpg",
               "cover.png", "folder.png", "albumart.png", "front.png")

_ARGB32 = 0x0026200A  # PixelFormat32bppARGB
_BICUBIC = 7  # InterpolationModeHighQualityBicubic
_WHITE = 0xFFFFFFFF
_gdiplus = None
_gdiplus_lock = threading.Lock()


class _StartupInput(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("callback", ctypes.c_void_p),
                ("no_thread", ctypes.c_int), ("no_codecs", ctypes.c_int)]


class _Guid(ctypes.Structure):
    _fields_ = [("a", ctypes.c_uint32), ("b", ctypes.c_uint16), ("c", ctypes.c_uint16), ("d", ctypes.c_ubyte * 8)]


# GDI+'s built-in JPEG encoder, {557CF401-1A04-11D3-9A73-0000F81EF32E}
_JPEG = _Guid(0x557CF401, 0x1A04, 0x11D3, (ctypes.c_ubyte * 8)(0x9A, 0x73, 0, 0, 0xF8, 0x1E, 0xF3, 0x2E))


def _gdi():
    """Start GDI+ once and return the DLL."""
    global _gdiplus
    with _gdiplus_lock:
        if _gdiplus is None:
            dll = ctypes.windll.gdiplus
            token = ctypes.c_size_t()
            if dll.GdiplusStartup(ctypes.byref(token), ctypes.byref(_StartupInput(1, None, 0, 0)), None):
                raise OSError("GDI+ failed to start")
            _gdiplus = dll
    return _gdiplus


def _check(status: int, what: str) -> None:
    if status:
        raise OSError(f"GDI+ could not {what} (status {status})")


def find_cover(album_dir: Path) -> Path | None:
    for name in COVER_NAMES:
        path = album_dir / name
        if path.is_file():
            return path
    return None


def album_cover(album_dir: Path, max_side: int) -> tuple[bytes, tuple[int, int]] | None:
    """cover_jpeg() of the album's cover image file, else of the artwork in its music files.
    None if it has neither, or none that can be read."""
    path = find_cover(album_dir)
    if path:
        try:
            return cover_jpeg(path, max_side)
        except OSError:
            pass  # damaged: the music files may still have one
    art = embedded_art(album_dir)
    try:
        return scale_jpeg(art, max_side) if art else None
    except OSError:
        return None


def scale_jpeg(image: bytes, max_side: int) -> tuple[bytes, tuple[int, int]]:
    """cover_jpeg() for an image held in memory (GDI+ reads files)."""
    handle, tmp = tempfile.mkstemp(prefix="albumpicker-", suffix=".img")
    try:
        with os.fdopen(handle, "wb") as f:
            f.write(image)
        return cover_jpeg(Path(tmp), max_side)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def cover_jpeg(path: Path, max_side: int) -> tuple[bytes, tuple[int, int]]:
    """The image as JPEG data that fits max_side (never enlarged), and its original
    (width, height). Raises OSError if it can't be read."""
    gdi = _gdi()
    src, dst, graphics = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    handle, tmp = tempfile.mkstemp(prefix="albumpicker-", suffix=".jpg")
    os.close(handle)
    try:
        _check(gdi.GdipCreateBitmapFromFile(ctypes.c_wchar_p(str(path)), ctypes.byref(src)), f"open {path}")
        w, h = ctypes.c_uint(), ctypes.c_uint()
        gdi.GdipGetImageWidth(src, ctypes.byref(w))
        gdi.GdipGetImageHeight(src, ctypes.byref(h))
        if not w.value or not h.value:
            raise OSError(f"Empty image {path}")
        ratio = min(1.0, max_side / max(w.value, h.value))
        tw, th = max(1, round(w.value * ratio)), max(1, round(h.value * ratio))
        _check(gdi.GdipCreateBitmapFromScan0(tw, th, 0, _ARGB32, None, ctypes.byref(dst)), "make a bitmap")
        _check(gdi.GdipGetImageGraphicsContext(dst, ctypes.byref(graphics)), "draw")
        gdi.GdipGraphicsClear(graphics, ctypes.c_uint32(_WHITE))
        gdi.GdipSetInterpolationMode(graphics, _BICUBIC)
        gdi.GdipSetPixelOffsetMode(graphics, 2)  # high quality: no faint line along the edges
        _check(gdi.GdipDrawImageRectI(graphics, src, 0, 0, tw, th), f"scale {path}")
        _check(gdi.GdipSaveImageToFile(dst, ctypes.c_wchar_p(tmp), ctypes.byref(_JPEG), None), "save a JPEG")
        return Path(tmp).read_bytes(), (w.value, h.value)
    finally:
        if graphics:
            gdi.GdipDeleteGraphics(graphics)
        for image in (dst, src):
            if image:
                gdi.GdipDisposeImage(image)
        try:
            os.unlink(tmp)
        except OSError:
            pass


# --- Saved small covers (the wall of recent picks) ---

# Only files named like this are ever deleted: a 24-digit hash, so no folder name ends up in a file name.
_SAVED = re.compile(r"[0-9a-f]{24}\.jpg(\.tmp)?")


def saved_id(artist: str, album: str, picked: str) -> str:
    """Identifies one pick (a played.csv row); its small cover is <id>.jpg."""
    return hashlib.sha256("\0".join((artist, album, picked)).encode("utf-8", "surrogatepass")).hexdigest()[:24]


def save_small(folder: Path, pick_id: str, data: bytes) -> None:
    folder.mkdir(exist_ok=True)
    tmp = folder / f"{pick_id}.jpg.tmp"
    tmp.write_bytes(data)
    tmp.replace(folder / f"{pick_id}.jpg")


def prune(folder: Path, keep: set[str]) -> None:
    """Delete the small covers of picks not in keep. Leaves subfolders and any other file alone."""
    try:
        with os.scandir(folder) as entries:
            old = [e.path for e in entries if _SAVED.fullmatch(e.name) and e.is_file(follow_symlinks=False)
                   and (e.name.endswith(".tmp") or e.name[:24] not in keep)]
    except OSError:
        return  # no folder yet
    for path in old:
        try:
            os.unlink(path)
        except OSError:
            pass  # in use; the next cleanup gets it
