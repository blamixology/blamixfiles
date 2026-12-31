"""Many small files to or from an SSH server as one `tar` stream instead of file by file.

Only for a folder that doesn't exist yet on the receiving side, so nothing can be overwritten.
It is filled under a part name and renamed when complete. Whatever doesn't travel in the stream
(big files, links, anything that went wrong) is handed back to be transferred the normal way.

Downloads never let `tar` write here: the server's stream is only read, and only the names and
sizes that were asked for are taken from it.
"""
from __future__ import annotations

import io
import os
import shlex
import shutil
import socket
import tarfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from .partial import PART_SUFFIX, is_part, part_name
from .vfs import Backend, BackendError, Cancelled

SMALL = 1024 * 1024          # bigger files go on their own (they can resume and show progress)
MIN_FILES = 50               # below this the preparation costs more than it saves
READERS = 8                  # local files opened or created at once: opening is the slow part (virus scanners)


@dataclass
class Left:
    """Something for the normal transfer to deal with."""
    rel: str
    source: str               # local path (upload) or server path (download)
    is_dir: bool = False
    size: int = 0
    mtime: float = 0.0
    is_link: bool = False


class _Channel:
    """File-like ends of an SSH channel that notice a cancel while the line is quiet."""

    def __init__(self, chan, tick):
        self.chan, self.tick = chan, tick
        chan.settimeout(0.5)

    def write(self, data) -> int:
        view = memoryview(data)
        while view:
            self.tick()
            try:
                sent = self.chan.send(view)
            except socket.timeout:
                continue
            if not sent:
                raise BackendError("The server closed the stream")
            view = view[sent:]
        return len(data)

    def read(self, n: int) -> bytes:
        while True:
            self.tick()
            try:
                return self.chan.recv(n)
            except socket.timeout:
                continue

    def status(self) -> int:
        while not self.chan.exit_status_ready():
            self.tick()
            self.chan.status_event.wait(0.1)
        return self.chan.recv_exit_status()


def _read_ahead(files: list[tuple[str, str]]):
    """(rel, data, mtime) for each file in order, read a few at a time. data is None if unreadable."""
    def read(item):
        rel, path = item
        try:
            with open(path, "rb") as f:
                return rel, f.read(), os.fstat(f.fileno()).st_mtime
        except OSError:
            return rel, None, 0.0
    with ThreadPoolExecutor(READERS, thread_name_prefix="tar-read") as pool:
        for i in range(0, len(files), READERS * 2):          # never more than this many in memory
            yield from pool.map(read, files[i:i + READERS * 2])


def _write(path: str, data: bytes, mtime: float) -> None:
    with open(path, "wb") as f:
        f.write(data)
    if mtime:
        os.utime(path, (mtime, mtime))


def has_tar(b: Backend, tick) -> bool:
    try:
        chan = b.command("command -v tar >/dev/null 2>&1")
    except Exception:  # noqa: BLE001 (no shell: nothing to bundle with)
        return False
    try:
        return _Channel(chan, tick).status() == 0
    finally:
        chan.close()


def _scan_local(root: str):
    dirs: list[str] = []
    small: list[tuple[str, str]] = []
    rest: list[str] = []
    total, newest = 0, 0.0
    stack = [""]
    while stack:
        rel = stack.pop()
        with os.scandir(os.path.join(root, rel) if rel else root) as it:
            for d in it:
                if is_part(d.name):
                    continue
                r = f"{rel}/{d.name}" if rel else d.name
                if d.is_symlink():
                    rest.append(r)
                elif d.is_dir():
                    if getattr(d.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:
                        rest.append(r)                 # a junction or other reparse point
                    else:
                        dirs.append(r)
                        stack.append(r)
                elif d.is_file() and d.stat().st_size <= SMALL:
                    small.append((r, d.path))
                    total += d.stat().st_size
                    newest = max(newest, d.stat().st_mtime)
                else:
                    rest.append(r)
    return dirs, small, rest, total, newest


def upload(b: Backend, src: str, dst: str, keep_times: bool, set_total, progress, tick) -> list[Left] | None:
    """Send the folder `src` as the new folder `dst`. None = not done: transfer it file by file."""
    if b.stat(dst) is not None:
        return None
    dirs, small, rest, total, newest = _scan_local(src)
    if len(small) < MIN_FILES or not has_tar(b, tick):
        return None
    parent = b.parent(dst)
    if parent not in ("", "/"):
        b.makedirs(parent)
    staging = b.join(parent, part_name(b.basename(dst), total, newest))
    if b.stat(staging) is not None:                   # left by an attempt that was cut off
        b.remove_tree(staging)
    b.mkdir(staging)
    set_total(total)
    chan = None
    try:
        # "cd" first: if the shell sees other folders than SFTP does, nothing gets written
        chan = b.command(f"cd -- {shlex.quote(staging)} && tar -xf - 2>/dev/null")
        pipe = _Channel(chan, tick)
        now = time.time()
        with tarfile.open(fileobj=pipe, mode="w|", format=tarfile.GNU_FORMAT) as tar:
            for rel in sorted(dirs):
                info = tarfile.TarInfo(rel)
                info.type, info.mode, info.mtime = tarfile.DIRTYPE, 0o755, int(now)
                tar.addfile(info)
            for rel, data, mtime in _read_ahead(small):
                if data is None:
                    rest.append(rel)                   # fails on its own, with its own message
                    continue
                info = tarfile.TarInfo(rel)
                info.size, info.mode, info.mtime = len(data), 0o644, int(mtime if keep_times else now)
                tar.addfile(info, io.BytesIO(data))
                progress(len(data))
        chan.shutdown_write()
        if pipe.status() != 0:
            raise BackendError("tar failed on the server")
        b.rename(staging, dst)
    except BaseException as e:
        if chan is not None:
            chan.close()
        if b.connected:
            try:
                b.remove_tree(staging)
            except Exception:  # noqa: BLE001
                pass
        if isinstance(e, Cancelled) or not isinstance(e, Exception) or not b.connected:
            raise
        return None
    chan.close()
    out = []
    for rel in rest:
        path = os.path.join(src, *rel.split("/"))
        try:
            st = os.stat(path)
        except OSError:
            st = os.lstat(path)
        is_dir = os.path.isdir(path)
        out.append(Left(rel, path, is_dir, 0 if is_dir else st.st_size, st.st_mtime, os.path.islink(path)))
    return out


def _scan_remote(b: Backend, root: str, safe_name, tick):
    dirs: list[str] = []
    small: dict[str, Left] = {}
    rest: list[Left] = []
    folded: set[str] = set()
    stack = [(root, "")]
    while stack:
        path, rel = stack.pop()
        tick()
        for e in b.list(path):
            if is_part(e.name):
                continue
            r = f"{rel}/{e.name}" if rel else e.name
            # names this computer can't hold as they are: let the normal download sort them out
            if safe_name(e.name) != e.name or r.casefold() in folded:
                raise ValueError(r)
            folded.add(r.casefold())
            item = Left(r, e.path, e.is_dir, e.size, e.mtime, e.is_link)
            if e.is_link:
                rest.append(item)
            elif e.is_dir:
                dirs.append(r)
                stack.append((e.path, r))
            elif e.size <= SMALL and "\n" not in r and "\\" not in r:
                small[r] = item
            else:
                rest.append(item)
    return dirs, small, rest


def download(b: Backend, src: str, dst: str, keep_times: bool, safe_name, set_total, progress,
             tick) -> list[Left] | None:
    """Fetch the folder `src` as the new folder `dst`. None = not done: transfer it file by file."""
    if os.path.lexists(dst) or not has_tar(b, tick):
        return None
    try:
        dirs, small, rest = _scan_remote(b, src, safe_name, tick)
    except (ValueError, BackendError):
        return None
    if len(small) < MIN_FILES:
        return None
    total = sum(x.size for x in small.values())
    newest = max(x.mtime for x in small.values())
    parent = os.path.dirname(os.path.abspath(dst))
    staging = os.path.join(parent, part_name(os.path.basename(dst), total, newest))
    if os.path.isdir(staging) and staging.endswith(PART_SUFFIX):
        shutil.rmtree(staging)
    for rel in ["", *sorted(dirs)]:
        os.makedirs(os.path.join(staging, *rel.split("/")), exist_ok=True)
    set_total(total)
    chan = sender = None
    try:
        chan = b.command(f"cd -- {shlex.quote(src)} && tar -cf - -T - 2>/dev/null")
        pipe = _Channel(chan, tick)
        names = "".join(f"./{rel}\n" for rel in small).encode("utf-8", "surrogateescape")

        def send() -> None:          # alongside the reading, or both sides could wait on each other
            try:
                pipe.write(names)
                chan.shutdown_write()
            except Exception:  # noqa: BLE001 (the reading side reports what went wrong)
                pass
        sender = threading.Thread(target=send, name="tar-names", daemon=True)
        sender.start()
        with tarfile.open(fileobj=pipe, mode="r|", errors="surrogateescape", encoding="utf-8") as tar, \
                ThreadPoolExecutor(READERS, thread_name_prefix="tar-write") as pool:
            writing: deque = deque()
            for member in tar:
                name = member.name.removeprefix("./")
                want = small.get(name)
                if want is None or not member.isfile() or member.size != want.size:
                    continue                          # not asked for, or changed: not taken
                data = tar.extractfile(member).read()          # (at most SMALL bytes)
                if len(data) != want.size:
                    raise BackendError("The stream was cut off")
                writing.append(pool.submit(_write, os.path.join(staging, *name.split("/")), data,
                                           want.mtime if keep_times else 0.0))
                del small[name]
                progress(len(data))
                while len(writing) > READERS * 2:
                    writing.popleft().result()
            for job in writing:
                job.result()                          # a full disk must not go unnoticed
        os.rename(staging, dst)
    except BaseException as e:
        if chan is not None:
            chan.close()
        shutil.rmtree(staging, ignore_errors=True)
        if isinstance(e, Cancelled) or not isinstance(e, Exception) or not b.connected:
            raise
        return None
    finally:
        if sender is not None:
            sender.join(5)
    chan.close()
    return rest + list(small.values())
