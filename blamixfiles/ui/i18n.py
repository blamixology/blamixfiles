"""The interface in other languages.

English is written in the code; `tr()` looks the text up in `assets/lang_<code>.json` (English →
translation) and falls back to English. Placeholders are positional: tr("{0} of {1}", a, b), so a
translation can put them in another order. `N_()` only marks a text kept in a table at import time,
to be passed to `tr()` when it's shown. `python tools/i18n.py` lists what isn't translated yet.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from PySide6.QtCore import QLocale, QTranslator

FOLDER = Path(__file__).resolve().parent.parent / "assets"
LANGUAGES = {"en": "English", "ro": "Română"}

_catalog: dict[str, str] = {}
_current = "en"
_qt: "_QtButtons | None" = None


def tr(text: str, *args) -> str:
    out = _catalog.get(text, text)
    if not args:
        return out
    try:
        return out.format(*args)
    except (IndexError, KeyError, ValueError):       # a slip in a translation mustn't break anything
        return text.format(*args)


def N_(text: str) -> str:
    return text


def language() -> str:
    return _current


class _QtButtons(QTranslator):
    """Qt's own words (the Yes / No / Cancel buttons of its dialogs): PySide6 ships no Romanian."""

    def translate(self, context, source, disambiguation=None, n=-1):  # noqa: N802
        return _catalog.get(source.replace("&", ""), "") if context == "QPlatformTheme" else ""

    def isEmpty(self):  # noqa: N802
        return False


def set_language(code: str = "", app=None) -> str:
    """"" = the system's language if there is a translation for it. Returns the language in use."""
    global _current, _qt
    code = (os.environ.get("BLAMIXFILES_LANG") or code or QLocale.system().name())[:2].lower()
    if code != "en" and code not in LANGUAGES:
        code = "en"
    catalog = {}
    if code != "en":
        try:
            catalog = json.loads((FOLDER / f"lang_{code}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            code = "en"
    _catalog.clear()
    _catalog.update(catalog)
    _current = code
    if app is not None:
        if _qt is not None:
            app.removeTranslator(_qt)
        _qt = _QtButtons() if _catalog else None
        if _qt is not None:
            app.installTranslator(_qt)
    return code
