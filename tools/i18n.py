#!/usr/bin/env python3
"""Finds the app's interface texts.

    python tools/i18n.py            what is missing from each translation, and any text not marked
    python tools/i18n.py ro --stub  the missing ones as JSON, ready to be filled in

A "text" is a string in blamixfiles/ui that reads like words. It has to be inside tr() or N_();
the few that only look like words are listed in NOT_TEXT.
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "blamixfiles" / "ui"
SKIP_FILES = {"i18n.py", "platform_ui.py"}                      # font names
# calls whose string arguments are names, patterns and the like
SKIP_CALLS = {"setObjectName", "icon", "getattr", "setattr", "hasattr", "get", "startswith", "endswith", "split",
              "replace", "join", "strip", "open", "setProperty", "getenv", "encode", "decode", "compile", "match",
              "search", "sub", "findall", "setStyleSheet", "QColor", "property", "connect", "mkdir",
              "removeprefix", "removesuffix"}
NOT_TEXT = {
    "Primary", "Prod", "Aa", "Ctrl+/", "Midnight", "Light", "Fusion", "Segoe UI Variable Text",   # names, theme keys
    "Cascadia Mono", "Consolas", "Menlo", "DejaVu Sans Mono", "/Applications", "{} TB",
    "{} copy{}", "{} copy {}{}", "{} MB/s", "{} KB/s",                                    # names given to files
    'cd {} && exec "$SHELL" -l', 'tell application "Terminal" to do script "{}"',
    'tell application "Terminal" to activate', "SFTP · FTP · S3 · SMB · Cloud", "BlamixFiles", "FTP", "OK", " KB/s", " MB",
}


def template(node) -> str:
    """The text of a string or f-string, each inserted value as {}."""
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    return node.value


def is_text(s: str) -> bool:
    if s in NOT_TEXT or re.search(r":\s*[\w#-]+;", s) or ";}" in s or "{ " in s:        # style sheets
        return False
    if s.lstrip().startswith(("<path", "<circle", "<rect")) or "</svg" in s:
        return False
    bare = re.sub(r"<[^>]*>|\{[^}]*\}", "", s)                     # without tags and placeholders
    if not re.search(r"[A-Za-z]{2}", bare):
        return False
    if "{}" in s and " " in s:                     # "{} items": words around a value
        return True
    return " " in bare.strip() or bool(re.match(r"^\W*[A-Z][a-z]+\W*$", bare))


def parents(tree) -> dict:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def marked(node, parent) -> bool:
    p = parent.get(node)
    return isinstance(p, ast.Call) and getattr(p.func, "id", "") in ("tr", "N_") and p.args[:1] == [node]


# calls that show their first argument: there even a single word ("none", "SITES") is a text
LABEL_CALLS = {"QLabel", "QPushButton", "QCheckBox", "QRadioButton", "setText", "setTitle", "setToolTip",
               "setPlaceholderText", "setWindowTitle", "setSpecialValueText", "addItem", "setSuffix", "setPrefix",
               "QTreeWidgetItem"}


def shown_words(node, parent) -> bool:
    """A bare word handed straight to something that shows it."""
    s = node.value
    if s in NOT_TEXT or not re.fullmatch(r"\W*[A-Za-z]{2,}\W*", s):
        return False
    child, p = node, parent.get(node)
    while isinstance(p, (ast.IfExp, ast.List)):
        child, p = p, parent.get(p)
    return (isinstance(p, ast.Call) and getattr(p.func, "attr", getattr(p.func, "id", "")) in LABEL_CALLS
            and p.args[:1] == [child])


def found(tree) -> list:
    """(node, text) for every interface text that isn't marked."""
    parent = parents(tree)
    out = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.JoinedStr) or isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        p = parent.get(node)
        if isinstance(p, (ast.JoinedStr, ast.FormattedValue, ast.Expr)) or marked(node, parent):
            continue
        if not (is_text(template(node)) or isinstance(node, ast.Constant) and shown_words(node, parent)):
            continue
        if isinstance(p, ast.Call) and getattr(p.func, "attr", getattr(p.func, "id", "")) in SKIP_CALLS:
            continue
        if isinstance(p, ast.Dict) and node in p.keys or isinstance(p, (ast.Compare, ast.Subscript)):
            continue
        if isinstance(p, ast.keyword) and p.arg in ("objectName", "name"):
            continue
        out.append((node, template(node)))
    return out


def sources():
    for path in sorted(UI.glob("*.py")):
        if path.name not in SKIP_FILES:
            yield path, ast.parse(path.read_text(encoding="utf-8"))


def unmarked() -> list[str]:
    return [f"{path.name}:{node.lineno}: {text!r}" for path, tree in sources() for node, text in found(tree)]


def texts() -> list[str]:
    """Every marked text, in the order of the files."""
    out: dict[str, None] = {}
    for _path, tree in sources():
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") in ("tr", "N_")]
        for call in sorted(calls, key=lambda n: (n.lineno, n.col_offset)):
            if call.args and isinstance(call.args[0], ast.Constant):
                out.setdefault(call.args[0].value)
    return list(out)


def catalog(code: str) -> dict:
    path = ROOT / "blamixfiles" / "assets" / f"lang_{code}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def codes() -> list[str]:
    return [p.stem[5:] for p in (ROOT / "blamixfiles" / "assets").glob("lang_*.json")]


def main(argv: list[str]) -> int:
    loose = unmarked()
    for line in loose:
        print("not marked:", line)
    all_texts, bad = texts(), len(loose)
    for code in [a for a in argv if not a.startswith("-")] or codes():
        missing = [t for t in all_texts if t not in catalog(code)]
        bad += len(missing)
        if "--stub" in argv:
            print(json.dumps({t: "" for t in missing}, ensure_ascii=False, indent=1))
        else:
            print(f"{code}: {len(all_texts) - len(missing)} of {len(all_texts)} translated")
            for t in missing:
                print("  missing:", repr(t))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main(sys.argv[1:]))
