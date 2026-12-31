"""Symbolic links: what a transfer does with them.

"follow" copies what a link points at, "skip" leaves links out, "recreate" makes the same
link on the other side (where that side can; otherwise it follows).
"""
from __future__ import annotations

import os

FOLLOW, SKIP, RECREATE = "follow", "skip", "recreate"
MODES = {FOLLOW: "Copy what they point to", SKIP: "Skip them", RECREATE: "Recreate the link"}


def loops(path: str) -> bool:
    """True when a local folder is a link (or Windows junction) back to a folder above it:
    following it would never end."""
    real = os.path.normcase(os.path.realpath(path))
    parent = os.path.dirname(os.path.abspath(path))
    while True:
        if os.path.normcase(os.path.realpath(parent)) == real:
            return True
        up = os.path.dirname(parent)
        if up == parent:
            return False
        parent = up


def portable(target: str) -> str:
    """A link target read on this computer, written the way servers expect it."""
    if os.name == "nt":
        target = target.removeprefix("\\\\?\\").replace("\\", "/")
    return target


def stays_inside(target: str, depth: int) -> bool:
    """May a link from a server be made on this computer? Only if it can't lead out of the
    downloaded folder: relative, with ".." only at the start and no more of them than the
    link is deep. Otherwise a server could point a link anywhere and have a later download
    write through it."""
    target = target.replace("\\", "/")
    if not target or target.startswith("/") or ":" in target.split("/")[0]:
        return False
    parts = [p for p in target.split("/") if p not in ("", ".")]
    ups = 0
    while ups < len(parts) and parts[ups] == "..":
        ups += 1
    return ".." not in parts[ups:] and ups <= depth
