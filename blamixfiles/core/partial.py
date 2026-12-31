"""Names for unfinished transfers.

A file is written as `<name>.<tag>.blamixfiles-part` next to its target and renamed when it is
complete, so the final name never holds half a file. The tag comes from the source's name, size
and modification time: when the source changes, the name changes too, and the transfer starts
over instead of gluing the old beginning to a new end.
"""
from __future__ import annotations

import hashlib

PART_SUFFIX = ".blamixfiles-part"
MAX_STEM = 150            # keeps the part name under the usual 255 limit


def part_name(name: str, size: int, mtime: float) -> str:
    tag = hashlib.sha1(f"{name}|{size}|{int(mtime)}".encode("utf-8", "surrogateescape")).hexdigest()[:8]
    return f"{name[:MAX_STEM]}.{tag}{PART_SUFFIX}"


def is_part(name: str) -> bool:
    return name.endswith(PART_SUFFIX)
