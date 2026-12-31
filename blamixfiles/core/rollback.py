"""The rollback folder of a sync: what a run replaces or deletes is kept on the same side, in
`.blamixfiles-backup/<date-time>/`, and "Undo last sync" puts it back.

What a run did is noted in a small JSON file under `data/` per pair of folders. It is written
before anything is changed (so an interrupted run can be undone too) and completed afterwards."""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from ..paths import data_dir
from .errors import friendly

BACKUP_DIR = ".blamixfiles-backup"
LOCAL, REMOTE = "local", "remote"


def key_for(site, local_root: str, remote_root: str) -> str:
    """Identifies the two folders, however the sync was started (profile, site or URL)."""
    return json.dumps([site.protocol, site.host, site.port, site.username,
                       os.path.normcase(os.path.abspath(local_root)), remote_root.rstrip("/") or "/"])


def _manifest(key: str) -> Path:
    return data_dir() / "sync-undo" / (hashlib.sha256(key.encode()).hexdigest()[:24] + ".json")


def runs(key: str) -> list[dict]:
    """Recorded runs, oldest first."""
    try:
        data = json.loads(_manifest(key).read_text("utf-8"))
        return data["runs"] if data["key"] == key else []
    except (OSError, ValueError, KeyError, TypeError):
        return []


def save(key: str, items: list[dict]) -> None:
    path = _manifest(key)
    if not items:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"key": key, "runs": items}), "utf-8")
    os.replace(tmp, path)


def new_stamp(taken: set[str]) -> str:
    base = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    stamp, n = base, 1
    while stamp in taken:
        n += 1
        stamp = f"{base}-{n}"
    return stamp


def join(b, root: str, rel: str) -> str:
    return b.join(root, *rel.split("/"))


def backup_path(b, root: str, stamp: str, rel: str) -> str:
    return join(b, root, f"{BACKUP_DIR}/{stamp}/{rel}")


def listed(b, path: str):
    """`path` as its folder lists it now, or None (also when the folder is gone)."""
    parent = b.parent(path)
    if b.stat(parent) is None and parent not in ("", "/"):
        return None
    name = b.basename(path)
    return next((e for e in b.list(parent) if e.name == name), None)


def move(b, src: str, dst: str, is_dir: bool = False) -> None:
    """Rename on the same side. A folder the server can't rename is moved file by file."""
    b.makedirs(b.parent(dst))
    try:
        b.rename(src, dst)
        return
    except Exception:
        if not is_dir:
            raise
    b.makedirs(dst)
    for e in b.list(src):
        move(b, e.path, b.join(dst, e.name), e.is_dir and not e.is_link)
    b.rmdir(src)


def preserve(b, path: str, to: str, tick=None) -> bool:
    """Keep what is at `path` as `to`, before it is overwritten. A server that can copy does so,
    leaving the original in place until its replacement is ready; otherwise it is moved.
    False if there was nothing to keep."""
    from .vfs import CopyUnsupported
    there = b.stat(path)
    if there is None or (there.is_dir and not there.is_link):
        return False
    b.makedirs(b.parent(to))
    if b.stat(to) is not None:           # left by an attempt that broke off half way
        b.remove(to)
    if b.is_local:
        if os.path.islink(path):         # downloads write through a link: keep the content
            shutil.copy2(path, to)
        else:
            os.replace(path, to)
        return True
    if b.caps.copy and not there.is_link:
        try:
            b.copy(path, to, tick)
            return True
        except CopyUnsupported:
            pass
    b.rename(path, to)
    return True


def changed(e, sig: list) -> bool:
    size, mtime = sig
    return e.size != size or abs(e.mtime - mtime) > 2.0


def _remove_empty(b, path: str) -> None:
    for e in b.list(path):
        if e.is_dir and not e.is_link:
            _remove_empty(b, e.path)
    if not b.list(path):
        b.rmdir(path)


def tidy(b, root: str, stamp: str) -> None:
    """Remove what is empty of a run's backup folder (and the backup folder itself)."""
    top = join(b, root, BACKUP_DIR)
    if b.stat(top) is None:
        return
    folder = b.join(top, stamp)
    if b.stat(folder) is not None:
        _remove_empty(b, folder)
    if not b.list(top):
        b.rmdir(top)


def drop_old(items: list[dict], keep: int, sides: dict) -> list[dict]:
    """Delete the backups of all but the last `keep` runs. `sides`: name -> (backend, root)."""
    keep = max(1, keep)
    for run in items[:-keep]:
        for b, root in sides.values():
            top = join(b, root, BACKUP_DIR)
            folder = b.join(top, run["stamp"])
            if b.stat(top) is not None and b.stat(folder) is not None:
                b.remove_tree(folder)
    return items[-keep:]


@dataclass
class Undone:
    restored: list[str] = field(default_factory=list)     # put back or taken away again
    kept: list[str] = field(default_factory=list)         # left alone, with the reason
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        text = f"{len(self.restored)} item(s) undone"
        if self.kept:
            text += f", {len(self.kept)} left as they are ({self.kept[0]})"
        if self.errors:
            text += f", {len(self.errors)} failed ({self.errors[0]})"
        return text


def _undo_one(b, root: str, stamp: str, op: dict, out: Undone) -> None:
    what, rel = op["op"], op["rel"]
    path = join(b, root, rel)
    cur = listed(b, path)
    if what in ("replaced", "deleted"):
        old = backup_path(b, root, stamp, rel)
        back = listed(b, old)
        if back is None:
            return                                       # nothing was moved aside (or it is back)
        if cur is not None:
            if what == "deleted":
                out.kept.append(f"{rel}: there is a new one by that name")
                return
            if op.get("sig") and changed(cur, op["sig"]):
                out.kept.append(f"{rel}: changed since the sync")
                return
            if b.is_local and os.path.islink(path) and not os.path.islink(old):
                shutil.copy2(old, path)
                os.remove(old)
                out.restored.append(rel)
                return
            b.remove(path)
        move(b, old, path, back.is_dir and not back.is_link)
    elif what == "created":
        if cur is None:
            return
        if not op.get("sig") or changed(cur, op["sig"]):
            out.kept.append(f"{rel}: changed since the sync")
            return
        b.remove(path)
    elif what == "mkdir":
        if cur is None:
            return
        if b.list(path):
            out.kept.append(f"{rel}: the folder is not empty")
            return
        b.rmdir(path)
    elif what == "rmdir":
        if cur is not None:
            return
        b.makedirs(path)
    elif what == "renamed":
        moved = join(b, root, op["to"])
        if listed(b, moved) is None:
            return
        if cur is not None:
            out.kept.append(f"{op['to']}: {rel} is in use")
            return
        b.rename(moved, path)
    out.restored.append(rel)


def undo(run: dict, sides: dict) -> Undone:
    """Put back what a recorded run did, newest change first. Safe to repeat."""
    out = Undone()
    for op in reversed(run["ops"]):
        b, root = sides[op["side"]]
        try:
            _undo_one(b, root, run["stamp"], op, out)
        except Exception as e:  # noqa: BLE001 (the rest is still undone)
            out.errors.append(f"{op['rel']}: {friendly(e)}")
    for b, root in sides.values():
        try:
            tidy(b, root, run["stamp"])
        except Exception as e:  # noqa: BLE001
            out.errors.append(f"{BACKUP_DIR}: {friendly(e)}")
    return out
