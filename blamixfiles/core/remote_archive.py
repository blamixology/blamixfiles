"""Compress and extract on an SSH server itself, with its own tar / zip / unzip, and fetch a folder
as one archive. Nothing on the server is overwritten: results are built under a part name."""
from __future__ import annotations

import os
import shlex
import socket
import time
from typing import Callable

from .archive import FORMATS, kind, stem
from .partial import PART_SUFFIX
from .vfs import Backend, BackendError

Tick = Callable[[], None]                 # called often; raises Cancelled to stop
MARK = "BFPID "


def _has(b: Backend, tool: str) -> bool:
    chan = b.command(f"command -v {shlex.quote(tool)} >/dev/null 2>&1")
    try:
        return chan.recv_exit_status() == 0
    finally:
        chan.close()


def _need(b: Backend, tool: str) -> None:
    if not _has(b, tool):
        raise BackendError(f"The server has no “{tool}” command")


def _run(b: Backend, folder: str, command: str, tick: Tick, out=None, lines=None) -> tuple[int, str]:
    """Run `command` in `folder`; returns (exit status, the last lines it said). With `out`, its
    output is the data and only errors are read as text."""
    to_err = " >&2" if out is not None else ""
    # "exec" keeps the shell's process number, so that number is the one to stop
    chan = b.command(f"cd -- {shlex.quote(folder)} && echo {MARK}$${to_err} && exec {command}")
    pid, tail, buf = "", [], b""

    def said(data: bytes) -> None:
        nonlocal buf, pid
        *whole, buf = (buf + data).split(b"\n")
        for raw in whole:
            line = raw.decode("utf-8", "replace").rstrip("\r")
            if not pid and line.startswith(MARK):
                pid = line[len(MARK):].strip()
                continue
            tail.append(line)
            del tail[:-4]
            if lines:
                lines(line)
    try:
        if out is None:
            chan.set_combine_stderr(True)
        chan.settimeout(0.2)
        while True:
            tick()
            while out is not None and chan.recv_stderr_ready():
                said(chan.recv_stderr(32768))
            try:
                data = chan.recv(65536)
            except socket.timeout:
                continue
            if not data:
                break
            if out is None:
                said(data)
            else:
                out.write(data)
        while out is not None and (chan.recv_stderr_ready() or not chan.exit_status_ready()):
            tick()
            if chan.recv_stderr_ready():
                said(chan.recv_stderr(32768))
            else:
                time.sleep(0.02)
        said(b"\n" if buf else b"")
        return chan.recv_exit_status(), "\n".join(tail)
    except BaseException:
        if pid.isdigit() and b.connected:
            try:                       # closing the line alone leaves the program running
                killer = b.command(f"kill {pid}")
                killer.recv_exit_status()
                killer.close()
            except Exception:  # noqa: BLE001
                pass
        raise
    finally:
        chan.close()


def _free(b: Backend, folder: str, name: str, suffix: str = "") -> str:
    n, path = 2, b.join(folder, name + suffix)
    while b.stat(path) is not None:
        path, n = b.join(folder, f"{name} {n}{suffix}"), n + 1
    return path


def _discard(b: Backend, path: str) -> None:
    try:
        if not b.connected:
            return
        found = b.stat(path)
        if found is None:
            return
        if found.is_dir:
            b.remove_tree(path)
        else:
            b.remove(path)
    except Exception:  # noqa: BLE001 (a leftover part is skipped by sync anyway)
        pass


def _quoted(names: list[str]) -> str:
    return " ".join(shlex.quote("./" + n) for n in names)        # "./": a name may start with "-"


def compress(b: Backend, folder: str, names: list[str], out_name: str, fmt: str, tick: Tick,
             progress: Callable[[int], None] | None = None) -> str:
    """Pack `names` (in `folder`) there; returns the new archive's path. progress(count of items)."""
    _need(b, "zip" if fmt == "zip" else "tar")
    target = _free(b, folder, out_name, FORMATS[fmt])
    part = target + PART_SUFFIX
    _discard(b, part)
    tool = "zip -r -y" if fmt == "zip" else "tar -czvf"
    count = 0

    def line(_text: str) -> None:
        nonlocal count
        count += 1
        if progress:
            progress(count)
    try:
        status, tail = _run(b, folder, f"{tool} {shlex.quote(part)} {_quoted(names)}", tick, lines=line)
        # (tar says 1 when a file changed while being read: the archive is still there)
        if status != 0 and not (fmt != "zip" and status == 1):
            raise BackendError(f"Compressing failed: {tail or status}")
        b.rename(part, target)
    except BaseException:
        _discard(b, part)
        raise
    return target


def extract(b: Backend, path: str, tick: Tick, progress: Callable[[int], None] | None = None) -> str:
    """Unpack an archive into a new folder next to it; returns that folder."""
    what = kind(path)
    if what not in ("zip", "tar"):
        raise BackendError("The server can unpack zip and tar files (download 7z files and extract them here)")
    _need(b, "unzip" if what == "zip" else "tar")
    folder, name = b.parent(path), b.basename(path)
    dest = _free(b, folder, stem(name))
    part = dest + PART_SUFFIX
    _discard(b, part)
    b.mkdir(part)
    source = shlex.quote("../" + name)
    command = f"unzip {source}" if what == "zip" else f"tar -xvf {source}"
    count = 0

    def line(_text: str) -> None:
        nonlocal count
        count += 1
        if progress:
            progress(count)
    try:
        status, tail = _run(b, part, command, tick, lines=line)
        if status != 0 and not (what == "zip" and status == 1):      # unzip 1: done, with warnings
            raise BackendError(f"Extracting failed: {tail or status}")
        b.rename(part, dest)
    except BaseException:
        _discard(b, part)
        raise
    return dest


def download(b: Backend, folder: str, names: list[str], local_path: str, tick: Tick,
             progress: Callable[[int], None] | None = None) -> None:
    """Fetch `names` (in the server's `folder`) as one .tar.gz, without a temporary file there."""
    _need(b, "tar")
    if os.path.lexists(local_path):
        raise BackendError(f"{os.path.basename(local_path)} already exists")
    part = local_path + PART_SUFFIX
    try:
        with open(part, "wb") as f:
            class Out:
                def write(self, data):
                    f.write(data)
                    if progress:
                        progress(len(data))
            status, tail = _run(b, folder, f"tar -czf - {_quoted(names)}", tick, out=Out())
        if status not in (0, 1):
            raise BackendError(f"Compressing failed: {tail or status}")
        os.rename(part, local_path)
    except BaseException:
        try:
            os.remove(part)
        except OSError:
            pass
        raise
