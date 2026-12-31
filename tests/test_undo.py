"""Undo for renames: it gives old names back and never overwrites anything doing so."""
from __future__ import annotations

import pytest

from blamixfiles.core import undo
from blamixfiles.core.backends.local import LocalBackend
from blamixfiles.core.rename import Item, apply, rename_one
from blamixfiles.core.vfs import BackendError


@pytest.fixture
def work(tmp_path):
    (tmp_path / "work").mkdir()                        # (tmp_path also holds the test's own data)
    return tmp_path / "work"


def names(folder):
    return {p.name: p.read_text() for p in folder.iterdir()}


def pairs(tmp_path, *renames):
    return [(str(tmp_path / old), str(tmp_path / new)) for old, new in renames]


def test_swapped_and_chained_names(work):
    (work / "a").write_text("A")
    (work / "b").write_text("B")
    (work / "c").write_text("C")
    b = LocalBackend()
    assert apply(b, str(work), [Item("a", "b"), Item("b", "a"), Item("c", "d")]) == []
    assert names(work) == {"a": "B", "b": "A", "d": "C"}
    assert undo.undo(b, pairs(work, ("a", "b"), ("b", "a"), ("c", "d"))) == (3, [])
    assert names(work) == {"a": "A", "b": "B", "c": "C"}


def test_taken_or_missing_names_are_left_alone(work):
    (work / "new1").write_text("1")
    (work / "old1").write_text("theirs")           # took the old name since
    (work / "new3").write_text("3")
    done, failed = undo.undo(LocalBackend(), pairs(work, ("old1", "new1"), ("old2", "new2"), ("old3", "new3")))
    assert done == 1 and len(failed) == 2
    assert names(work) == {"new1": "1", "old1": "theirs", "old3": "3"}


def test_a_blocked_name_blocks_what_would_land_on_it(work):
    # b -> c, then a -> b; someone made a new "c": neither step may overwrite anything
    (work / "c").write_text("B")
    (work / "b").write_text("A")
    (work / "d").write_text("x")
    (work / "b0").write_text("theirs")
    done, failed = undo.undo(LocalBackend(), pairs(work, ("b0", "c"), ("c", "b")))
    assert done == 0 and len(failed) == 2
    assert names(work) == {"c": "B", "b": "A", "d": "x", "b0": "theirs"}


def test_case_only_rename(work):
    (work / "Readme").write_text("r")
    assert undo.undo(LocalBackend(), pairs(work, ("README", "Readme"))) == (1, [])
    assert [p.name for p in work.iterdir()] == ["README"]


def test_rename_refuses_an_existing_name(work):
    (work / "a").write_text("A")
    (work / "b").write_text("B")
    (work / "dir").mkdir()
    (work / "dir" / "a").write_text("inner")
    b = LocalBackend()
    for dst in ("b", "dir/a", "dir"):
        with pytest.raises(BackendError, match="already exists"):
            rename_one(b, str(work / "a"), str(work / dst))
    assert (work / "a").read_text() == "A" and (work / "b").read_text() == "B"
    rename_one(b, str(work / "a"), str(work / "A"))              # only the case: allowed
    rename_one(b, str(work / "A"), str(work / "c"))
    assert sorted(p.name for p in work.iterdir()) == ["b", "c", "dir"]


def test_history_keeps_only_real_changes():
    h = undo.History()
    h.push("x", [("a", "a")])
    assert len(h) == 0 and h.pop() is None
    for i in range(undo.LIMIT + 5):
        h.push("x", [(f"o{i}", f"n{i}")])
    assert len(h) == undo.LIMIT and h.pop().pairs == [(f"o{undo.LIMIT + 4}", f"n{undo.LIMIT + 4}")]
