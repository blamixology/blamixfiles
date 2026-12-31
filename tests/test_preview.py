"""What the quick preview reads (and what it refuses to)."""
from __future__ import annotations

import pytest

from blamixfiles.core import preview as P
from blamixfiles.core.backends.local import LocalBackend
from blamixfiles.core.vfs import Cancelled, Entry


class Chunks:
    """A backend that serves `size` bytes in pieces and counts what was actually asked for."""

    def __init__(self, data: bytes):
        self.data, self.sent = data, 0

    def download(self, path, fp, offset=0, progress=None):
        for i in range(0, len(self.data), 4096):
            chunk = self.data[i:i + 4096]
            fp.write(chunk)
            self.sent += len(chunk)
            progress(len(chunk))


def entry(name, size, **kw):
    return Entry(name=name, path="/" + name, size=size, **kw)


def test_text_shows_only_the_start():
    data = ("é" * 100_000).encode()                       # 200 KB, a character cut at the limit
    b = Chunks(b"x" + data)
    r = P.load(b, entry("big.log", len(data) + 1))
    assert r.kind == "text" and r.cut_off and "64 KB" in r.note
    assert r.text == "x" + "é" * ((P.TEXT_HEAD - 1) // 2)
    assert b.sent < P.TEXT_HEAD + 8192                    # stopped early
    r = P.load(Chunks(b"a\r\nb\n"), entry("small", 5))
    assert (r.text, r.note, r.cut_off) == ("a\nb\n", "", False)


@pytest.mark.parametrize("name", ["huge.txt", "huge.png", "huge.pdf", "huge.iso"])
def test_a_huge_file_is_not_fetched(name):
    b = Chunks(b"x")
    r = P.load(b, entry(name, 2 * 1024 ** 3))
    assert r.kind == "none" and "Too big" in r.note and b.sent == 0


def test_the_limit_holds_when_the_listed_size_lies(monkeypatch):
    monkeypatch.setattr(P, "DOC_CAP", 10_000)
    b = Chunks(b"x" * 1_000_000)
    r = P.load(b, entry("link.png", 12, is_link=True))
    assert r.kind == "none" and r.cut_off and b.sent < 20_000


def test_binary_and_folders():
    assert P.load(Chunks(b"MZ\0\0\1"), entry("a.exe", 5)).kind == "none"
    assert P.load(Chunks(b""), entry("d", 0, is_dir=True)).note == "Folder"


def test_picking_another_file_stops_the_read(tmp_path):
    (tmp_path / "f.txt").write_bytes(b"x" * 100)
    with pytest.raises(Cancelled):
        P.load(LocalBackend(), Entry("f.txt", str(tmp_path / "f.txt"), size=100), stopped=lambda: True)
