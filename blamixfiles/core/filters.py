"""What sync and watch leave out: `.gitignore` syntax, plus sizes and ages.

Two sources of patterns, the last match winning:
- `.gitignore` files inside the folder on this computer, read exactly as git reads them;
- the user's own list (the "Skip" box, `--exclude`, `--ignore`), which comes after them, so it
  can add to them or bring something back with `!`. Here, as in earlier versions, a `*` in a
  pattern with a folder in it ("cache/*.bin") also reaches into subfolders, unless the pattern
  starts with "/" or uses "**".

As in git, nothing inside a left-out folder can be brought back: the folder isn't entered.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

from .links import loops

_FLAGS = re.IGNORECASE if os.name == "nt" else 0


@dataclass
class Rule:
    regex: re.Pattern
    negated: bool
    dirs_only: bool
    base: str = ""          # the folder of its .gitignore, "" for the root and the user's list


def _segment(seg: str, loose: bool) -> str:
    """One path segment of a pattern as a regular expression."""
    out, i = [], 0
    while i < len(seg):
        c = seg[i]
        i += 1
        if c == "*":
            out.append(".*" if loose else "[^/]*")
        elif c == "?":
            out.append("." if loose else "[^/]")
        elif c == "\\" and i < len(seg):
            out.append(re.escape(seg[i]))
            i += 1
        elif c == "[":
            j = i + (seg[i:i + 1] in ("!", "^"))
            j = seg.find("]", j + 1)
            if j < 0:
                out.append(re.escape(c))
                continue
            body = seg[i:j]
            negate = body[:1] in ("!", "^")
            body = (body[1:] if negate else body).replace("\\", "\\\\").replace("[", "\\[")
            out.append(f"(?!/)[{'^' if negate else ''}{body}]")
            i = j + 1
        else:
            out.append(re.escape(c))
    return "".join(out)


def parse(pattern: str, base: str = "", from_file: bool = False) -> Rule | None:
    """One pattern line, or None if it says nothing."""
    p = pattern.rstrip("\r\n")
    if from_file:
        while p.endswith(" ") and not p.endswith("\\ "):
            p = p[:-1]
        if p.startswith("#"):
            return None
    else:
        p = p.strip()
    negated = p.startswith("!")
    if negated:
        p = p[1:]
    dirs_only = p.endswith("/")
    p = p.rstrip("/")
    rooted = p.startswith("/")
    p = p.lstrip("/")
    if not p:
        return None
    segments = p.split("/")
    loose = not (from_file or negated or rooted or "**" in p) and len(segments) > 1
    rx = "" if rooted or len(segments) > 1 else "(?:.*/)?"
    for i, seg in enumerate(segments):
        last = i == len(segments) - 1
        if seg == "**":
            rx += ".+" if last else "(?:[^/]+/)*"
        else:
            rx += _segment(seg, loose) + ("" if last else "/")
    try:
        return Rule(re.compile(rx, _FLAGS), negated, dirs_only, base)
    except re.error:
        return None


class Filter:
    def __init__(self, patterns=(), file_rules: list[Rule] | None = None):
        self.rules = list(file_rules or []) + [r for r in map(parse, patterns) if r]
        self.left_out: set[str] = set()      # what the sync scans skipped: never deleted with a folder

    def excludes(self, rel: str, is_dir: bool) -> bool:
        """Is `rel` ("/"-separated, relative to the root) left out?"""
        for r in reversed(self.rules):
            if r.dirs_only and not is_dir:
                continue
            sub = rel
            if r.base:
                if not rel.startswith(r.base + "/"):
                    continue
                sub = rel[len(r.base) + 1:]
            if r.regex.fullmatch(sub):
                return not r.negated
        return False

    @classmethod
    def load(cls, root: str, patterns=()) -> "Filter":
        """The user's patterns plus the .gitignore files found under `root` (not inside
        folders that are left out)."""
        out = cls(patterns)
        own = len(out.rules)
        stack = [""]
        while stack:
            rel = stack.pop()
            path = os.path.join(root, *rel.split("/")) if rel else root
            try:
                with open(os.path.join(path, ".gitignore"), encoding="utf-8-sig", errors="replace") as f:
                    found = [r for r in (parse(line, rel, True) for line in f) if r]
                out.rules[len(out.rules) - own:len(out.rules) - own] = found    # before the user's own
            except OSError:
                pass
            try:
                with os.scandir(path) as it:
                    for d in it:
                        sub = f"{rel}/{d.name}" if rel else d.name
                        if (d.name != ".git" and d.is_dir(follow_symlinks=False) and not loops(d.path)
                                and not out.excludes(sub, True)):
                            stack.append(sub)
            except OSError:
                continue
        return out


_SIZES = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}
_AGES = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_size(text: str) -> int:
    """'100M', '1.5G', '2000' -> bytes; '' -> 0 (no limit)."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?", text.strip().lower())
    if not text.strip():
        return 0
    if not m:
        raise ValueError(f"not a size: {text!r} (use 500K, 100M or 2G)")
    return int(float(m[1]) * _SIZES[m[2]])


def parse_age(text: str) -> float:
    """'7d', '12h', '2w', '30m' -> seconds; '' -> 0 (no limit)."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhdw])", text.strip().lower())
    if not text.strip():
        return 0
    if not m:
        raise ValueError(f"not an age: {text!r} (use 30m, 12h, 7d or 2w)")
    return float(m[1]) * _AGES[m[2]]


def format_size(n: int) -> str:
    for unit in ("t", "g", "m", "k"):
        if n and n % _SIZES[unit] == 0:
            return f"{n // _SIZES[unit]}{unit.upper()}"
    return str(n) if n else ""


def format_age(seconds: float) -> str:
    for unit in ("w", "d", "h", "m", "s"):
        if seconds and seconds % _AGES[unit] == 0:
            return f"{int(seconds // _AGES[unit])}{unit}"
    return f"{seconds:g}s" if seconds else ""
