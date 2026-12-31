"""Translations: every interface text is marked and translated, and the app comes up in Romanian."""
from __future__ import annotations

import collections
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import i18n as tool  # noqa: E402

from blamixfiles.ui import i18n  # noqa: E402


@pytest.fixture
def romanian(monkeypatch):
    monkeypatch.delenv("BLAMIXFILES_LANG", raising=False)
    yield lambda app=None: i18n.set_language("ro", app)
    i18n.set_language("en")


def test_every_interface_text_is_marked():
    assert tool.unmarked() == []


@pytest.mark.parametrize("code", [c for c in i18n.LANGUAGES if c != "en"])
def test_every_text_is_translated_with_the_same_placeholders(code):
    catalog = tool.catalog(code)
    assert [t for t in tool.texts() if t not in catalog] == []
    marks = lambda s: collections.Counter(re.findall(r"\{[^}]*\}|%s|<[^>]*>", s))  # noqa: E731
    assert [t for t in catalog if marks(t) != marks(catalog[t])] == []


def test_the_scanner_notices_a_bare_text():
    import ast
    tree = ast.parse('a = QLabel("Hello there")\nb = f"{n} items"\nc = tr("Fine")\nd = icon("folder")\n')
    assert sorted(text for _node, text in tool.found(tree)) == ["Hello there", "{} items"]


def test_falls_back_to_english(romanian, monkeypatch):
    assert romanian() == "ro"
    assert i18n.tr("Cancel") == "Anulează" and i18n.tr("Nobody wrote {0}", 1) == "Nobody wrote 1"
    monkeypatch.setitem(i18n._catalog, "{0} left", "au rămas {5}")            # a broken translation
    assert i18n.tr("{0} left", 3) == "3 left"
    assert i18n.set_language("xx") == "en" and i18n.tr("Cancel") == "Cancel"
