"""The one interface every protocol implements.

The GUI, the transfer engine, the editor and the CLI only talk to `Backend`, so
they never branch on protocol. `caps` says what a backend can do (the UI hides
what isn't supported: chmod on FTP-without-SITE, rename on SCP, …).
"""
from __future__ import annotations

import os
import stat
import io
import posixpath
import stat as statmod
from dataclasses import dataclass, field
from typing import BinaryIO, Callable

ProgressFn = Callable[[int], None]   # called with the number of bytes just moved


class Cancelled(Exception):
    """Raised from a progress callback to abort a transfer."""


class BackendError(Exception):
    """A user-facing error from a backend (message is shown as-is)."""


class CopyUnsupported(BackendError):
    """This server can't copy by itself after all: pass the data through this computer."""


@dataclass
class Entry:
    name: str
    path: str
    is_dir: bool = False
    size: int = 0
    mtime: float = 0.0            # unix time, UTC
    mode: int | None = None       # st_mode when known
    owner: str = ""
    is_link: bool = False
    link_target: str = ""
    storage: str = ""             # object storage: the storage class

    @property
    def perms(self) -> str:
        if self.mode is None:
            return ""
        return statmod.filemode(self.mode)


@dataclass
class Version:
    """One stored version of a file (backends with caps.extra["versions"])."""
    id: str
    mtime: float
    size: int = 0
    latest: bool = False
    deleted: bool = False         # a "delete marker": the file was deleted at this time


@dataclass
class Capabilities:
    resume: bool = True
    rename: bool = True
    chmod: bool = False
    set_mtime: bool = False
    symlinks: bool = False
    atomic_replace: bool = True    # rename over an existing file works
    partial_uploads: bool = False  # a broken upload leaves half a file, so upload to a part name first
    copy: bool = False             # the server can copy a file itself (copy())
    copy_overwrites: bool = False  # ...and may safely copy straight over an existing file
    free_space: bool = False       # free_space() may be able to say how much room there is
    # extra["stream_upload"]: upload() only reads the data front to back, so a server-to-server copy
    # can feed it straight from the download. Without it (size or seek needed) a temp file is used.
    extra: dict = field(default_factory=dict)


def is_junction(path: str) -> bool:
    """A Windows folder junction (or mounted volume): a way into another folder, not a folder of its
    own. Told by the reparse tag, so that cloud folders (also reparse points) don't count."""
    try:
        tag = getattr(os.lstat(path), "st_reparse_tag", 0)
    except OSError:
        return False
    return tag != 0 and tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)


def parse_df(out: str) -> tuple[int, int] | None:
    """(free, total) bytes from `df -Pk`."""
    lines = out.strip().splitlines()
    parts = lines[-1].split() if len(lines) > 1 else []
    for i, p in enumerate(parts):
        if p.endswith("%") and i >= 3 and parts[i - 1].isdigit() and parts[i - 3].isdigit():
            return int(parts[i - 1]) * 1024, int(parts[i - 3]) * 1024
    return None


class Backend:
    """Base class. Paths are strings in the backend's own syntax (POSIX for remotes)."""

    caps = Capabilities()
    name = "backend"
    is_local = False
    read_ahead = True        # SFTP: request the whole file in parallel (off when speed-limited)
    bounded_reads = False    # ...but only a window at a time (the data is read slower than it arrives)

    # ---- lifecycle
    def connect(self) -> None:
        pass

    def close(self) -> None:
        pass

    @property
    def connected(self) -> bool:
        return True

    def home(self) -> str:
        return "/"

    def keepalive(self) -> None:
        """Called every minute while idle (FTP servers drop idle logins with 421)."""

    # ---- path helpers (POSIX by default; LocalBackend overrides)
    def join(self, *parts: str) -> str:
        return posixpath.join(*parts)

    def parent(self, path: str) -> str:
        p = posixpath.dirname(path.rstrip("/")) if path not in ("", "/") else "/"
        return p or "/"

    def basename(self, path: str) -> str:
        return posixpath.basename(path.rstrip("/"))

    def normalize(self, path: str) -> str:
        return posixpath.normpath(path) if path else "/"

    # ---- listing
    def list(self, path: str) -> list[Entry]:
        raise NotImplementedError

    def stat(self, path: str) -> Entry | None:
        """None if the path doesn't exist."""
        parent = self.parent(path)
        name = self.basename(path)
        for e in self.list(parent):
            if e.name == name:
                return e
        return None

    def free_space(self, path: str) -> tuple[int, int] | None:
        """(free, total) bytes where `path` is, or None if the server doesn't say."""
        return None

    # ---- changes
    def mkdir(self, path: str) -> None:
        raise NotImplementedError

    def makedirs(self, path: str) -> None:
        if self.stat(path) is not None:
            return
        parent = self.parent(path)
        if parent != path:
            self.makedirs(parent)
        try:
            self.mkdir(path)
        except Exception:
            # another transfer may have just created it
            st = self.stat(path)
            if st is None or not st.is_dir:
                raise

    def remove(self, path: str) -> None:
        raise NotImplementedError

    def rmdir(self, path: str) -> None:
        raise NotImplementedError

    def remove_tree(self, path: str, progress=None) -> None:
        """Delete a folder and everything in it. progress(path) is called after each removed item
        (files and folders), from this thread; it may raise Cancelled to stop."""
        for e in self.list(path):
            if e.is_dir and not e.is_link:
                self.remove_tree(e.path, progress)
            else:
                self.remove(e.path)
                if progress:
                    progress(e.path)
        self.rmdir(path)
        if progress:
            progress(path)

    def rename(self, src: str, dst: str) -> None:
        raise NotImplementedError

    def chmod(self, path: str, mode: int) -> None:
        raise BackendError("Changing permissions isn't supported here")

    def set_mtime(self, path: str, mtime: float) -> None:
        pass

    def copy(self, src: str, dst: str, tick=None) -> None:
        """Copy one file on the server, no data through this computer (only where caps.copy).
        tick() is called while waiting; it may raise Cancelled."""
        raise CopyUnsupported("This server can't copy files itself")

    def readlink(self, path: str) -> str:
        raise BackendError("Symbolic links aren't supported here")

    def symlink(self, target: str, path: str) -> None:
        """Create a link at `path` pointing to `target` (only where caps.symlinks)."""
        raise BackendError("Symbolic links aren't supported here")

    def replace_link(self, new: str, path: str) -> None:
        """Move the link `new` over the link `path` in one step (where caps.extra["deploy"])."""
        raise BackendError("Switching a link isn't supported here")

    def command(self, line: str):
        """Start a shell command on the server and return its SSH channel (where caps.extra["tar"])."""
        raise BackendError("This server doesn't run commands")

    def share_link(self, path: str, expires: int = 0) -> str:
        """A link that lets anyone who has it read `path`. caps.extra["share"] says how long it can
        live: "required" (always expires), "optional" or "never". `expires` is in seconds from now
        (0 = the default); a lifetime that can't be honoured raises instead of being dropped."""
        raise BackendError("This server can't make share links")

    def versions(self, path: str) -> list[Version]:
        """Stored versions of a file, newest first (where caps.extra["versions"])."""
        raise BackendError("This server doesn't keep file versions")

    def restore_version(self, path: str, version_id: str) -> None:
        """Make an old version the current one again, without destroying any version."""
        raise BackendError("This server doesn't keep file versions")

    def download_version(self, path: str, version_id: str, fp: BinaryIO) -> None:
        raise BackendError("This server doesn't keep file versions")

    def deleted_files(self, path: str) -> list[Entry]:
        """Files in a folder that were deleted but still have old versions."""
        raise BackendError("This server doesn't keep file versions")

    def checksum(self, path: str, algos: tuple[str, ...] = ("sha256", "md5")) -> tuple[str, str] | None:
        """(algo, hex digest) computed on the server, or None if it can't."""
        return None

    # ---- data
    def download(self, path: str, fp: BinaryIO, offset: int = 0,
                 progress: ProgressFn | None = None) -> None:
        raise NotImplementedError

    def upload(self, fp: BinaryIO, path: str, offset: int = 0,
               progress: ProgressFn | None = None) -> None:
        raise NotImplementedError

    def read_bytes(self, path: str) -> bytes:
        buf = io.BytesIO()
        self.download(path, buf)
        return buf.getvalue()

    def write_bytes(self, path: str, data: bytes, atomic: bool = True) -> None:
        """Write a whole file. With `atomic`, write a temp file next to it and rename
        it over the original so a dropped connection never leaves half a file; the
        original permissions are kept where the protocol allows it."""
        if not (atomic and self.caps.rename):
            self.upload(io.BytesIO(data), path)
            return
        old = self.stat(path)
        tmp = self.join(self.parent(path), f".{self.basename(path)}.blamixfiles-tmp")
        self.upload(io.BytesIO(data), tmp)
        try:
            if old is not None and self.caps.chmod and old.mode is not None:
                try:
                    self.chmod(tmp, statmod.S_IMODE(old.mode))
                except Exception:
                    pass
            if old is not None and not self.caps.atomic_replace:
                self.remove(path)
            self.rename(tmp, path)
        except Exception:
            try:
                self.remove(tmp)
            except Exception:
                pass
            raise


def sort_entries(entries: list[Entry]) -> list[Entry]:
    return sorted(entries, key=lambda e: (not e.is_dir, e.name.lower()))
