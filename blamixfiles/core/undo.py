"""Undo for renames and moves (bulk ones too), on any backend. Nothing is stored on disk.

Undoing never overwrites: a file that has taken an old name since is left alone, and said so.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

LIMIT = 50


@dataclass
class Renamed:
    owner: object                       # whatever the caller needs to find the backend again
    pairs: list[tuple[str, str]]        # (old path, new path)


class History:
    def __init__(self):
        self._items: deque[Renamed] = deque(maxlen=LIMIT)

    def push(self, owner, pairs) -> None:
        pairs = [(old, new) for old, new in pairs if old != new]
        if pairs:
            self._items.append(Renamed(owner, pairs))

    def pop(self) -> Renamed | None:
        return self._items.pop() if self._items else None

    def __len__(self) -> int:
        return len(self._items)


def _taken(backend, old: str, new: str) -> bool:
    if old.casefold() != new.casefold():
        return backend.stat(old) is not None      # (also finds another spelling on case-blind disks)
    name = backend.basename(old)                  # only the case changed: look for the exact name
    return any(e.name == name for e in backend.list(backend.parent(old)))


def undo(backend, pairs: list[tuple[str, str]]) -> tuple[int, list[str]]:
    """Give the files their old names back. Returns (how many, why each of the others stayed)."""
    failed: list[str] = []
    todo = []
    for old, new in pairs:
        if backend.stat(new) is None:
            failed.append(f"{backend.basename(new)}: it isn't there any more")
        else:
            todo.append((old, new))
    while True:                     # a name is free if nothing has it, or what has it is moving away too
        leaving = {new for _, new in todo}
        blocked = [(old, new) for old, new in todo if old not in leaving and _taken(backend, old, new)]
        if not blocked:
            break
        for old, new in blocked:
            todo.remove((old, new))
            failed.append(f"{backend.basename(new)}: something else is called {backend.basename(old)} now")
    targets = {old for old, _ in todo}
    staged = []
    for old, new in todo:           # names that swapped places go through a temporary one
        src = new
        if new in targets:
            src = backend.join(backend.parent(new), f".{backend.basename(new)}.blamixfiles-rename")
            try:
                backend.rename(new, src)
            except Exception as e:  # noqa: BLE001
                failed.append(f"{backend.basename(new)}: {e}")
                continue
        staged.append((old, src))
    done = 0
    for old, src in staged:
        try:
            if backend.stat(old) is not None and old.casefold() != src.casefold():
                raise OSError(f"something else is called {backend.basename(old)} now")
            backend.rename(src, old)
            done += 1
        except Exception as e:  # noqa: BLE001
            failed.append(f"{backend.basename(src)}: {e}")
    return done, failed
