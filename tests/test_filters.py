"""What sync and watch leave out. The pattern cases follow the examples in git's gitignore page."""
from __future__ import annotations

import time

import pytest

from blamixfiles.core import filters as F
from blamixfiles.core import sync as S
from blamixfiles.core import watch as W
from blamixfiles.core.backends.local import LocalBackend
from blamixfiles.core.syncstate import State
from test_sync import kinds, write


def git(*lines):
    return F.Filter(file_rules=[r for r in (F.parse(x, "", True) for x in lines) if r])


@pytest.mark.parametrize("pattern,out,in_", [
    ("hello.*", ["hello.c", "a/hello.java"], ["ahello.c"]),
    ("/hello.*", ["hello.c"], ["a/hello.java"]),
    ("frotz/", ["frotz/", "a/frotz/"], ["frotz", "a/frotz"]),
    ("doc/frotz/", ["doc/frotz/"], ["a/doc/frotz/"]),
    ("foo/*", ["foo/test.json", "foo/bar/"], ["foo/bar/hello.c"]),
    ("Documentation/*.html", ["Documentation/git.html"],
     ["Documentation/ppc/ppc.html", "tools/perf/Documentation/perf.html"]),
    ("/*.c", ["cat-file.c"], ["mozilla-sha1/sha1.c"]),
    ("**/foo", ["foo", "a/b/foo"], ["foobar"]),
    ("**/foo/bar", ["foo/bar", "a/foo/bar"], ["foo/x/bar"]),
    ("abc/**", ["abc/x", "abc/x/y"], ["abc/", "a/abc/x"]),
    ("a/**/b", ["a/b", "a/x/b", "a/x/y/b"], ["a/xb"]),
    ("file?.[ch]", ["file1.c", "d/fileA.h"], ["file10.c", "file1.o"]),
    ("x[!0-9]", ["xa"], ["x1"]),
    (r"\#file", ["#file"], ["file"]),
    (r"\!important!.txt", ["!important!.txt"], ["important!.txt"]),
    ("# a comment", [], ["# a comment"]),
    ("spaces   ", ["spaces"], ["spaces "]),
])
def test_gitignore_patterns(pattern, out, in_):
    rules = git(pattern)
    for rel in out:
        assert rules.excludes(rel.rstrip("/"), rel.endswith("/")), rel
    for rel in in_:
        assert not rules.excludes(rel.rstrip("/"), rel.endswith("/")), rel


def test_negation_the_last_match_wins():
    rules = git("/*", "!/foo", "/foo/*", "!/foo/bar")            # "exclude everything but foo/bar"
    assert rules.excludes("x", False) and rules.excludes("foo/x", False)
    assert not rules.excludes("foo", True) and not rules.excludes("foo/bar", True)


def test_the_skip_list_still_works_as_before():
    old = ["*.log", "cache/*", "sub/*.tmp", "node_modules", "/top.txt", "!keep.log"]
    rules = F.Filter(old)
    for rel in ("a.log", "d/a.log", "cache/x", "sub/deep/x.tmp", "d/node_modules", "top.txt"):
        assert rules.excludes(rel, False), rel
    for rel in ("keep.log", "d/top.txt", "cache"):
        assert not rules.excludes(rel, False), rel
    assert not F.Filter(["/sub/*.tmp"]).excludes("sub/deep/x.tmp", False)     # "/" asks for git's meaning


def test_sizes_and_ages():
    assert F.parse_size("100M") == 100 * 1024 ** 2 and F.parse_size("1.5kb") == 1536 and F.parse_size("") == 0
    assert F.parse_age("7d") == 7 * 86400 and F.parse_age("2w") == 14 * 86400
    for bad in ("big", "10x", "-1M"):
        with pytest.raises(ValueError):
            F.parse_size(bad)
    with pytest.raises(ValueError):
        F.parse_age("7")
    assert F.parse_size(F.format_size(3 * 1024 ** 3)) == 3 * 1024 ** 3
    assert F.parse_age(F.format_age(36 * 3600)) == 36 * 3600


def plan(L, R, state=None, **opt):
    o = S.SyncOptions(**opt)
    rules = S.make_filter(o, str(L))
    lb = LocalBackend()
    return S.compare(S.scan(lb, str(L), rules), S.scan(lb, str(R), rules), str(L), str(R), o, state, rules)


@pytest.fixture
def sides(tmp_path, monkeypatch):
    monkeypatch.setenv("BLAMIXFILES_HOME", str(tmp_path / "home"))
    L, R = tmp_path / "L", tmp_path / "R"
    L.mkdir()
    R.mkdir()
    return L, R


def test_folder_gitignore_files_are_used_on_both_sides(sides):
    L, R = sides
    write(L / ".gitignore", "*.log\nbuild/\n")
    write(L / "src" / ".gitignore", "!keep.log\nsecret\n")
    for rel in ("app.py", "x.log", "build/out.bin", "src/keep.log", "src/secret", "secret"):
        write(L / rel, rel)
    write(R / "server.log", "s")
    p = plan(L, R, direction="upload", mirror=True, gitignore=True)
    assert {a.rel for a in p.actions} == {".gitignore", "src", "src/.gitignore", "src/keep.log", "app.py", "secret"}
    assert not any(a.kind in S.DELETES for a in p.actions)
    assert ("upload", "x.log") in kinds(plan(L, R, direction="upload"))       # off unless asked for
    # the user's own list comes last and can bring something back
    p = plan(L, R, direction="upload", gitignore=True, excludes=["!x.log"])
    assert ("upload", "x.log") in kinds(p)


def test_mirror_does_not_delete_a_folder_that_holds_ignored_files(sides):
    L, R = sides
    write(L / ".gitignore", ".env\n")
    write(R / "old" / ".env", "password")
    write(R / "old" / "page.html", "x")
    write(R / "gone" / "page.html", "x")
    write(R / "app" / "node_modules" / "m.js", "x")          # on the Skip list
    write(R / "app" / "main.js", "x")
    p = plan(L, R, direction="upload", mirror=True, gitignore=True)
    assert {a.rel for a in p.actions if a.kind == S.DELETE_REMOTE} == {"old/page.html", "app/main.js", "gone"}
    assert "2 folder(s) stay" in p.summary()


def test_size_and_age_rules(sides):
    L, R = sides
    old = time.time() - 30 * 86400
    write(L / "big.bin", "x" * 2000)
    write(L / "recent.txt", "r")
    write(L / "stale.txt", "s", old)
    write(L / "edited.txt", "new version")
    write(R / "edited.txt", "old", old)
    write(R / "archive" / "2019.txt", "a", old)
    p = plan(L, R, direction="upload", mirror=True, max_size=1000, newer=7 * 86400)
    assert kinds(p) == {("upload", "recent.txt"), ("upload", "edited.txt")}    # the old folder stays
    assert p.filtered == {"big.bin", "stale.txt", "archive/2019.txt"} and "left out" in p.summary()
    p = plan(L, R, direction="upload", older=7 * 86400, min_size=1)
    assert ("upload", "stale.txt") in kinds(p) and ("upload", "recent.txt") not in kinds(p)


def test_a_file_that_ages_out_keeps_its_two_way_history(sides):
    L, R = sides
    old = time.time() - 30 * 86400
    write(L / "a.txt", "a", old)
    write(R / "a.txt", "a", old)
    write(L / "b.txt", "b")
    write(R / "b.txt", "b")

    def run(**opt):
        p = plan(L, R, State("p", "s", str(L), str(R)), direction="both", **opt)
        S.remember(p, [], None, None, LocalBackend())
        return p

    run()
    run(newer=86400)                                       # a.txt is out of range here
    write(L / "a.txt", "edited")
    assert kinds(run(newer=86400)) == {("upload", "a.txt")}


def test_watch_uses_gitignore_when_asked(tmp_path):
    write(tmp_path / ".gitignore", "*.log\nout/\n")
    w = W.FolderWatcher(str(tmp_path), lambda r: None, settle=0, gitignore=True, interval=60)
    w.start()
    try:
        write(tmp_path / "a.log", "x")
        write(tmp_path / "out" / "b.txt", "x")
        write(tmp_path / "c.txt", "x")
        assert w.poll(now=0) == ["c.txt"]
    finally:
        w.stop()
