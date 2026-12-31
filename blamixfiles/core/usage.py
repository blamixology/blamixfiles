"""Where the space in a folder tree goes: every file and folder with its total size.

Qt-free, any backend. Sizes are the files' own lengths (what `du --apparent-size` adds up), links
and Windows junctions are listed but never followed.
"""
from __future__ import annotations

import os
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

from .search import Usage
from .vfs import Backend


@dataclass(eq=False)
class Node:
    name: str
    path: str
    is_dir: bool = False
    is_link: bool = False
    is_junction: bool = False
    size: int = 0                   # a folder: everything below it
    files: int = 0
    unreadable: bool = False        # couldn't be listed: its size is not known
    parent: "Node | None" = field(default=None, repr=False)
    children: list["Node"] = field(default_factory=list, repr=False)

    def largest_first(self) -> list["Node"]:
        return sorted(self.children, key=lambda n: (-n.size, n.name.lower()))

    def detach(self) -> None:
        """Take it (deleted) out of the tree and out of the sums above it."""
        up = self.parent
        if up is None:
            return
        up.children.remove(self)
        while up is not None:
            up.size -= self.size
            up.files -= self.files
            up = up.parent
        self.parent = None


def _junction(path: str) -> bool:
    try:
        return bool(getattr(os.lstat(path), "st_file_attributes", 0) & 0x400)
    except OSError:
        return False


def scan(b: Backend, root: str, should_stop: Callable[[], bool] = lambda: False,
         on_progress: Callable[[Usage], None] | None = None) -> Node:
    """The whole tree under `root`. Stopped early, it returns what was counted so far."""
    top = Node(b.basename(root) or root, root, is_dir=True)
    seen = Usage()
    todo = deque([top])
    folders = [top]
    while todo and not should_stop():
        node = todo.popleft()
        try:
            entries = b.list(node.path)
        except Exception:  # noqa: BLE001 (permission denied etc.: keep going)
            if node is top:
                raise
            node.unreadable = True
            seen.unreadable += 1
            continue
        for e in entries:
            child = Node(e.name, e.path, e.is_dir, e.is_link, parent=node)
            if b.is_local and e.is_dir and not e.is_link and _junction(e.path):
                child.is_link = child.is_junction = True
            node.children.append(child)
            if not child.is_dir:
                if not child.is_link:
                    child.size, child.files = e.size, 1
                    seen.files += 1
                    seen.bytes += e.size
            elif not child.is_link:
                seen.folders += 1
                folders.append(child)
                todo.append(child)
        if on_progress:
            on_progress(seen)
    for node in reversed(folders):                  # found top-down, so added up bottom-up
        node.size = sum(c.size for c in node.children)
        node.files = sum(c.files for c in node.children)
    return top
