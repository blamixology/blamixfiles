"""What the quick preview reads: pictures and PDFs whole (up to a cap), the start of anything that
turns out to be text. Nothing is written to disk."""
from __future__ import annotations

import io
import posixpath
from dataclasses import dataclass

from .textfile import NotText, decode
from .vfs import Cancelled, Entry

IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ico", ".tif", ".tiff"}
TEXT_HEAD = 64 * 1024                 # how much of a text file is shown
DOC_CAP = 20 * 1024 * 1024            # bigger pictures and PDFs aren't fetched
ANY_CAP = 100 * 1024 * 1024           # files bigger than this aren't opened at all


@dataclass
class Preview:
    kind: str                         # "image" | "pdf" | "text" | "none"
    data: bytes = b""                 # image, pdf
    text: str = ""
    note: str = ""                    # why there's nothing, or that there's more
    cut_off: bool = False             # the download was broken off: don't reuse that connection


def kind_of(name: str) -> str:
    ext = posixpath.splitext(name.lower())[1]
    return "image" if ext in IMAGE_TYPES else "pdf" if ext == ".pdf" else "text"


def _head(backend, path: str, limit: int, stopped) -> tuple[bytes, bool]:
    """The first `limit` bytes, and whether the file goes on."""
    buf = io.BytesIO()

    def progress(_n: int) -> None:
        if stopped() or buf.tell() > limit:
            raise Cancelled()
    cut = False
    try:
        backend.download(path, buf, 0, progress)
    except Cancelled:
        if stopped():
            raise
        cut = True
    data = buf.getvalue()
    return data[:limit], cut or len(data) > limit


def _text(data: bytes, more: bool) -> str:
    if more:                          # don't leave half a character at the end
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            data = data[:len(data) & ~1]
        else:
            try:
                data.decode("utf-8")
            except UnicodeDecodeError as e:
                if e.start >= len(data) - 3:
                    data = data[:e.start]
    return decode(data)[0]


def load(backend, entry: Entry, stopped=lambda: False) -> Preview:
    """`stopped()` turning true (another file was picked) raises Cancelled."""
    if entry.is_dir:
        return Preview("none", note="Folder")
    kind = kind_of(entry.name)
    cap = ANY_CAP if kind == "text" else DOC_CAP
    too_big = Preview("none", note=f"Too big to preview (over {cap // (1024 * 1024)} MB): download it instead.")
    if entry.size > cap:
        return too_big
    # (a link's size says nothing about its target: the limit also holds while reading)
    data, more = _head(backend, entry.path, TEXT_HEAD if kind == "text" else cap, stopped)
    if kind != "text":
        if more:
            too_big.cut_off = True
            return too_big
        return Preview(kind, data=data)
    try:
        text = _text(data, more)
    except (NotText, UnicodeError):
        return Preview("none", note="No preview for this kind of file.", cut_off=more)
    note = f"Showing the first {TEXT_HEAD // 1024} KB" if more else ""
    return Preview("text", text=text, note=note, cut_off=more)
