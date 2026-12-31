"""The local filesystem, behind the same interface as the remotes."""
from __future__ import annotations

import os
import shutil
import stat as statmod
import string
import sys
from pathlib import Path
from typing import BinaryIO

from .. import archive
from ..vfs import BackendError, Backend, Capabilities, Entry, ProgressFn, is_junction

CHUNK = 256 * 1024
IS_WIN = sys.platform == "win32"


def _drives() -> list[Entry]:
    out = []
    for letter in string.ascii_uppercase:
        root = f"{letter}:\\"
        if os.path.exists(root):
            out.append(Entry(name=root, path=root, is_dir=True))
    return out


class LocalBackend(Backend):
    name = "local"
    is_local = True
    caps = Capabilities(free_space=True, extra={"stream_upload": True}, copy=True, resume=True, rename=True, chmod=not IS_WIN, set_mtime=True,
                        symlinks=True, atomic_replace=True, partial_uploads=True)

    def home(self) -> str:
        return str(Path.home())

    # "" is the drive list on Windows ("This PC")
    def join(self, *parts: str) -> str:
        return os.path.join(*parts)

    def parent(self, path: str) -> str:
        if not path:
            return ""
        p = Path(path)
        if p.parent == p:                       # a root: C:\ or /
            return "" if IS_WIN else str(p)
        return str(p.parent)

    def basename(self, path: str) -> str:
        return Path(path).name or path

    def normalize(self, path: str) -> str:
        if not path:
            return "" if IS_WIN else "/"
        path = os.path.expanduser(path)
        return os.path.normpath(os.path.abspath(path))

    def _entry(self, path: str, name: str | None = None) -> Entry:
        st = os.lstat(path)
        is_link = statmod.S_ISLNK(st.st_mode)
        target = ""
        if is_link:
            try:
                target = os.readlink(path)
                st = os.stat(path)
            except OSError:
                pass
        return Entry(name=name or os.path.basename(path), path=path,
                     is_dir=statmod.S_ISDIR(st.st_mode), size=st.st_size, mtime=st.st_mtime,
                     mode=st.st_mode, is_link=is_link, link_target=target)

    # A path into an archive ("…/backup.zip/logs") can be listed, looked at and read: nothing else.
    @staticmethod
    def _inside(path: str, member: "archive.Member") -> Entry:
        return Entry(name=os.path.basename(path), path=path, is_dir=member.is_dir, size=member.size,
                     mtime=member.mtime)

    def list(self, path: str) -> list[Entry]:
        if IS_WIN and not path:
            return _drives()
        if not os.path.isdir(path) and (found := archive.split(path)):
            return [self._inside(os.path.join(path, m.path.rpartition("/")[2]), m)
                    for m in archive.listing(*found)]
        out = []
        with os.scandir(path) as it:
            for d in it:
                try:
                    out.append(self._entry(d.path, d.name))
                except OSError:
                    continue
        return out

    def stat(self, path: str) -> Entry | None:
        try:
            return self._entry(path)
        except (FileNotFoundError, NotADirectoryError):
            found = archive.split(path)
            member = archive.find(*found) if found and found[1] else None
            return None if member is None else self._inside(path, member)

    def free_space(self, path: str) -> tuple[int, int] | None:
        try:
            u = shutil.disk_usage(path)
        except OSError:
            return None
        return u.free, u.total

    def mkdir(self, path: str) -> None:
        os.mkdir(path)

    def makedirs(self, path: str) -> None:
        os.makedirs(path, exist_ok=True)

    def remove(self, path: str) -> None:
        os.remove(path)

    def rmdir(self, path: str) -> None:
        os.rmdir(path)

    def remove_tree(self, path: str, progress=None) -> None:   # (one call: progress comes per item from the caller)
        if is_junction(path):
            os.rmdir(path)                  # the junction itself; what it points to stays
        else:
            shutil.rmtree(path)

    def copy(self, src: str, dst: str, tick=None) -> None:
        with open(src, "rb") as a, open(dst, "wb") as b:
            while chunk := a.read(1024 * 1024):
                if tick:
                    tick()
                b.write(chunk)
        shutil.copystat(src, dst)

    def readlink(self, path: str) -> str:
        return os.readlink(path)

    def symlink(self, target: str, path: str) -> None:
        if IS_WIN:
            target = target.replace("/", "\\")
        is_dir = os.path.isdir(os.path.join(os.path.dirname(path), target))
        try:
            os.symlink(target, path, target_is_directory=is_dir)
        except OSError as e:
            if getattr(e, "winerror", None) == 1314:
                raise BackendError("Windows doesn't allow this account to create links "
                                   "(turn on Developer Mode, or choose another link setting)") from None
            raise

    def rename(self, src: str, dst: str) -> None:
        os.replace(src, dst)

    def chmod(self, path: str, mode: int) -> None:
        os.chmod(path, mode)

    def set_mtime(self, path: str, mtime: float) -> None:
        os.utime(path, (mtime, mtime))

    def checksum(self, path, algos=("sha256", "md5")):
        from ..checksum import local_hash
        return algos[0], local_hash(path, algos[0])

    def download(self, path: str, fp: BinaryIO, offset: int = 0,
                 progress: ProgressFn | None = None) -> None:
        if not os.path.exists(path) and (found := archive.split(path)):
            archive.read_into(*found, fp, offset, progress)
            return
        with open(path, "rb") as f:
            f.seek(offset)
            while chunk := f.read(CHUNK):
                fp.write(chunk)
                if progress:
                    progress(len(chunk))

    def upload(self, fp: BinaryIO, path: str, offset: int = 0,
               progress: ProgressFn | None = None) -> None:
        with open(path, "r+b" if offset else "wb") as f:
            if offset:
                f.seek(offset)
                f.truncate()
            while chunk := fp.read(CHUNK):
                f.write(chunk)
                if progress:
                    progress(len(chunk))
