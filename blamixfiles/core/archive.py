"""Archives on this computer: zip and tar (.gz, .bz2, .xz) are made and read, 7z is read.

An archive is only ever extracted into a new folder, nothing is overwritten, links inside it are
left out, and names that would lead outside the folder are refused.
"""
from __future__ import annotations

import io
import os
import shutil
import stat
import tarfile
import time
import zipfile
from dataclasses import dataclass
from typing import BinaryIO, Callable

from .partial import PART_SUFFIX
from .vfs import BackendError, Cancelled

SUFFIXES = {".zip": "zip", ".tar": "tar", ".tar.gz": "tar", ".tgz": "tar", ".tar.bz2": "tar",
            ".tbz2": "tar", ".tar.xz": "tar", ".txz": "tar", ".7z": "7z"}
FORMATS = {"zip": ".zip", "tar.gz": ".tar.gz"}          # what can be made
BLOCK = 256 * 1024
Progress = Callable[[int], None]                        # bytes handled; may raise Cancelled


@dataclass
class Member:
    path: str                  # "dir/name", safe to join below a folder
    raw: str                   # the name as stored
    is_dir: bool
    size: int = 0
    mtime: float = 0.0


def kind(name: str) -> str:
    low = name.lower()
    return next((k for suffix, k in SUFFIXES.items() if low.endswith(suffix)), "")


def stem(name: str) -> str:
    low = name.lower()
    for suffix in sorted(SUFFIXES, key=len, reverse=True):
        if low.endswith(suffix) and len(name) > len(suffix):
            return name[:-len(suffix)]
    return name


def split(path: str) -> tuple[str, str] | None:
    """(archive file, "inner/path") when `path` points into an archive, else None."""
    head, inner = path, []
    while head and not os.path.isdir(head):
        if os.path.isfile(head):
            return (head, "/".join(reversed(inner))) if kind(head) else None
        parent, name = os.path.split(head)
        if parent == head:
            break
        head, inner = parent, inner + ([name] if name else [])
    return None


def unused(folder: str, name: str, suffix: str = "") -> str:
    """A path in `folder` for name+suffix that nothing has yet ("name 2.zip" …)."""
    n, path = 2, os.path.join(folder, name + suffix)
    while os.path.lexists(path):
        path, n = os.path.join(folder, f"{name} {n}{suffix}"), n + 1
    return path


def _safe(raw: str) -> str | None:
    """The member's name as a path below the target folder, or None if it tries to leave it."""
    from .engine import safe_local_name
    parts = [p for p in raw.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts or (len(parts[0]) == 2 and parts[0][1] == ":"):
        return None
    return "/".join(safe_local_name(p) for p in parts)


def _seven(path: str):
    try:
        import py7zr
    except ImportError:
        raise BackendError("Reading 7z files needs the py7zr package (pip install py7zr)") from None
    z = py7zr.SevenZipFile(path, "r")
    if z.needs_password():
        z.close()
        raise BackendError("Password-protected archives aren't supported")
    return z


def _errors(path: str, e: Exception) -> Exception:
    if isinstance(e, (BackendError, Cancelled, OSError)) and not isinstance(e, tarfile.TarError):
        return e
    if "password" in str(e).lower() or "encrypted" in str(e).lower():
        return BackendError("Password-protected archives aren't supported")
    return BackendError(f"Can't read {os.path.basename(path)}: it looks damaged ({e})")


_cache: dict[tuple, list[Member]] = {}


def members(path: str) -> list[Member]:
    st = os.stat(path)
    key = (os.path.abspath(path), st.st_size, st.st_mtime_ns)
    if key not in _cache:
        try:
            found = list(_read_members(path))
        except Exception as e:  # noqa: BLE001 (three libraries, many error types)
            raise _errors(path, e) from None
        if len(_cache) >= 8:
            _cache.clear()
        _cache[key] = found
    return _cache[key]


def _read_members(path: str):
    k = kind(path)
    if k == "zip":
        with zipfile.ZipFile(path) as z:
            for i in z.infolist():
                name = _safe(i.filename)
                if name and not stat.S_ISLNK(i.external_attr >> 16):
                    yield Member(name, i.filename, i.is_dir(), i.file_size, time.mktime((*i.date_time, 0, 0, -1)))
    elif k == "tar":
        with tarfile.open(path) as t:
            for i in t:
                name = _safe(i.name)
                if name and (i.isdir() or i.isfile()):          # links and devices are left out
                    yield Member(name, i.name, i.isdir(), i.size if i.isfile() else 0, float(i.mtime))
    elif k == "7z":
        with _seven(path) as z:
            for i in z.list():
                name = _safe(i.filename)
                if name and not i.is_symlink:
                    yield Member(name, i.filename, i.is_directory, 0 if i.is_directory else i.uncompressed,
                                 i.creationtime.timestamp() if i.creationtime else 0.0)
    else:
        raise BackendError("Not an archive BlamixFiles can read")


def listing(path: str, inner: str) -> list[Member]:
    """What is directly inside the folder `inner` (folders that exist only as part of names too)."""
    prefix = inner + "/" if inner else ""
    out: dict[str, Member] = {}
    for m in members(path):
        if not m.path.startswith(prefix):
            continue
        head, _, below = m.path[len(prefix):].partition("/")
        if below:
            out.setdefault(head, Member(prefix + head, "", True))
        elif head and (not m.is_dir or head not in out):
            out[head] = m
    if inner and not out and not any(m.path == inner and m.is_dir for m in members(path)):
        raise FileNotFoundError(2, "No such folder in the archive", inner)
    return list(out.values())


def find(path: str, inner: str) -> Member | None:
    if not inner:
        return Member("", "", True)
    found = None
    for m in members(path):
        if m.path == inner:
            found = m                        # (a later entry replaces an earlier one)
        elif m.path.startswith(inner + "/"):
            return Member(inner, "", True)
    return found


class _Sink:
    """What py7zr writes one member into."""

    def __init__(self, fp: BinaryIO, progress: Progress | None):
        self.fp, self.progress, self.n = fp, progress, 0

    def write(self, data) -> int:
        self.fp.write(data)
        self.n += len(data)
        if self.progress:
            self.progress(len(data))
        return len(data)

    def read(self, size=None) -> bytes:
        return b""

    def seek(self, offset: int, whence: int = 0) -> int:
        return 0

    def flush(self) -> None:
        pass

    def size(self) -> int:
        return self.n

    def close(self) -> None:
        pass


def _each(path: str, wanted: list[Member], opener, progress: Progress | None) -> None:
    """Write the wanted files out: opener(member) gives a context manager with a file in it."""
    by_raw = {m.raw: m for m in wanted}
    k = kind(path)
    if k == "7z":
        from py7zr.io import Py7zIO, WriterFactory

        Py7zIO.register(_Sink)
        opened: list = []

        class Factory(WriterFactory):
            def create(self, filename: str):
                handle = opener(by_raw[filename])
                opened.append(handle)
                return _Sink(handle.__enter__(), progress)
        try:
            with _seven(path) as z:
                z.extract(targets=[m.raw for m in wanted], factory=Factory())
        finally:
            for handle in opened:
                handle.__exit__(None, None, None)
        return

    def copy(src, m: Member) -> None:
        with opener(m) as out:
            while chunk := src.read(BLOCK):
                out.write(chunk)
                if progress:
                    progress(len(chunk))
    if k == "zip":
        with zipfile.ZipFile(path) as z:
            for m in wanted:
                with z.open(m.raw) as src:
                    copy(src, m)
    else:
        with tarfile.open(path) as t:
            for info in t:                               # one pass: going back in a .gz is very slow
                m = by_raw.get(info.name)
                if m is not None and info.isfile() and info.size == m.size:
                    copy(t.extractfile(info), m)


class _Keep:
    """An already open file as a context manager that doesn't close it."""

    def __init__(self, fp):
        self.fp = fp

    def __enter__(self):
        return self.fp

    def __exit__(self, *exc):
        return False


def read_into(path: str, inner: str, fp: BinaryIO, offset: int = 0, progress: Progress | None = None) -> None:
    m = find(path, inner)
    if m is None or m.is_dir:
        raise FileNotFoundError(2, "No such file in the archive", inner)

    class Skip(io.RawIOBase):
        left = offset

        def write(self, data):
            drop = min(self.left, len(data))
            self.left -= drop
            if len(data) > drop:
                fp.write(data[drop:])
            return len(data)
    target = Skip() if offset else fp
    try:
        _each(path, [m], lambda _m: _Keep(target), progress)
    except Exception as e:  # noqa: BLE001
        raise _errors(path, e) from None


def extract(path: str, folder: str, progress: Progress | None = None, inner: list[str] | None = None) -> str:
    """Unpack into a new folder inside `folder`, and return it. `inner`: only these files and folders."""
    every = members(path)
    if inner is not None:
        every = [m for m in every if any(m.path == i or m.path.startswith(i + "/") for i in inner)]
    # "dir/name" picked inside the archive lands as "name"
    cut = {m.path: m.path for m in every}
    for chosen in inner or []:
        parent = chosen.rpartition("/")[0]
        if parent:
            cut.update({p: p[len(parent) + 1:] for p in cut if p == chosen or p.startswith(chosen + "/")})
    need = sum(m.size for m in every)
    if need > shutil.disk_usage(folder).free:
        raise BackendError(f"Not enough free space: it unpacks to {need / 1024 ** 3:.1f} GB")
    dest = unused(folder, stem(os.path.basename(path)))
    staging = dest + PART_SUFFIX
    shutil.rmtree(staging, ignore_errors=True)
    os.mkdir(staging)
    try:
        def where(m: Member) -> str:
            return os.path.join(staging, *cut[m.path].split("/"))
        for m in every:
            os.makedirs(where(m) if m.is_dir else os.path.dirname(where(m)), exist_ok=True)
        written: dict[str, Member] = {}

        def opener(m: Member):
            target = where(m)
            if os.path.lexists(target):                 # the same name twice, or only the case differs
                target = unused(os.path.dirname(target), os.path.basename(target))
            written[target] = m
            return open(target, "xb")
        _each(path, [m for m in every if not m.is_dir], opener, progress)
        for target, m in written.items():
            if m.mtime > 0:
                try:
                    os.utime(target, (m.mtime, m.mtime))
                except (OSError, OverflowError, ValueError):
                    pass
        os.rename(staging, dest)
    except BaseException as e:
        shutil.rmtree(staging, ignore_errors=True)
        if not isinstance(e, Exception):
            raise
        raise _errors(path, e) from None
    return dest


class _Counting(io.RawIOBase):
    def __init__(self, fp, progress):
        self.fp, self.progress = fp, progress

    def readable(self):
        return True

    def read(self, n=-1):
        data = self.fp.read(n)
        if data and self.progress:
            self.progress(len(data))
        return data


def compress(sources: list[str], target: str, fmt: str = "zip", progress: Progress | None = None) -> None:
    """Pack files and folders into `target`, which must not exist. Links are stored in tar files and
    left out of zips."""
    if os.path.lexists(target):
        raise BackendError(f"{os.path.basename(target)} already exists")
    staging = target + PART_SUFFIX
    skip = {os.path.abspath(staging), os.path.abspath(target)}

    def walk():
        for src in sources:
            src = os.path.abspath(src)
            base = os.path.dirname(src)
            todo = [src]
            while todo:
                p = todo.pop()
                if p in skip:
                    continue
                yield p, os.path.relpath(p, base).replace(os.sep, "/")
                if os.path.isdir(p) and not os.path.islink(p) and not _junction(p):
                    todo.extend(os.path.join(p, n) for n in sorted(os.listdir(p), reverse=True))
    try:
        with open(staging, "wb") as out:
            if fmt == "zip":
                with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as z:
                    for p, name in walk():
                        if os.path.islink(p) or _junction(p):
                            continue
                        if os.path.isdir(p):
                            z.write(p, name)
                            continue
                        info = zipfile.ZipInfo.from_file(p, name, strict_timestamps=False)
                        info.compress_type = zipfile.ZIP_DEFLATED
                        with open(p, "rb") as src, z.open(info, "w", force_zip64=True) as dst:
                            shutil.copyfileobj(_Counting(src, progress), dst, BLOCK)
            else:
                with tarfile.open(fileobj=out, mode="w:gz", format=tarfile.PAX_FORMAT) as t:
                    for p, name in walk():
                        info = t.gettarinfo(p, name)
                        if info is None:
                            continue
                        if info.isfile():
                            with open(p, "rb") as src:
                                t.addfile(info, _Counting(src, progress))
                        else:
                            t.addfile(info)
        os.rename(staging, target)
    except BaseException:
        try:
            os.remove(staging)
        except OSError:
            pass
        raise


def _junction(path: str) -> bool:
    try:
        return bool(getattr(os.lstat(path), "st_file_attributes", 0) & 0x400)
    except OSError:
        return False
