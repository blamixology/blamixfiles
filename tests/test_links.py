"""Symbolic links: follow, skip, recreate, and links that loop."""
from __future__ import annotations

import os

import pytest

from blamixfiles.core import engine as E
from blamixfiles.core import links as L
from blamixfiles.core import sync as S
from blamixfiles.core.backends import open_backend
from blamixfiles.core.backends.local import LocalBackend
from blamixfiles.models import Site
from servers import PASSWORD, USER, SFTPTestServer
from test_backends import connect


def dir_link(link, target):
    """A folder link: a symlink, or a junction on Windows accounts that may not make symlinks."""
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        import _winapi
        _winapi.CreateJunction(str(target), str(link))


def remove_dir_link(link):
    """The link only, never what it points to."""
    (os.rmdir if os.name == "nt" else os.unlink)(link)


def can_symlink(tmp_path) -> bool:
    try:
        os.symlink("x", tmp_path / "probe")
    except OSError:
        return False
    return True


def names(root):
    return sorted(str(p.relative_to(root)).replace("\\", "/") for p in root.rglob("*"))


def test_a_looping_folder_link_uploads_once_and_ends(tmp_path):
    src = tmp_path / "src"
    (src / "a").mkdir(parents=True)
    (src / "a" / "f.txt").write_text("x")
    dir_link(src / "a" / "back", src)
    try:
        out = tmp_path / "out"
        out.mkdir()
        eng = E.TransferEngine(lambda s: LocalBackend(), workers=2)
        eng.upload(Site(host="x"), str(src), str(out))
        assert eng.wait(20)
        assert names(out) == ["src", "src/a", "src/a/f.txt"]
        assert [j.status for j in eng.jobs if j.name == "back"] == [E.SKIPPED]
        eng.shutdown()
        scanned = S.scan(LocalBackend(), str(src), [])      # sync scans end too
        assert len(scanned) <= 3
    finally:
        remove_dir_link(src / "a" / "back")      # left behind, the loop breaks pytest's later temp cleanup


@pytest.mark.parametrize("target,depth,ok", [
    ("releases/5", 0, True), ("../shared", 1, True), ("../../shared", 2, True), ("./a", 0, True),
    ("../x", 0, False), ("../../x", 1, False), ("/etc/passwd", 3, False), ("C:/Windows", 3, False),
    ("a/../../x", 0, False), ("", 1, False), ("..\\..\\x", 1, False)])
def test_which_links_may_be_made_here(target, depth, ok):
    assert L.stays_inside(target, depth) is ok


@pytest.fixture
def linked(tmp_path):
    """An SFTP server with a deploy-like tree: current -> releases/1, a file link and one that escapes."""
    root = tmp_path / "srv"
    (root / "app" / "releases" / "1").mkdir(parents=True)
    (root / "app" / "releases" / "1" / "index.html").write_text("v1")
    with SFTPTestServer(root) as srv:
        site = Site(protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
        b = connect(site)
        b.symlink("releases/1", "/app/current")
        b.symlink("releases/1/index.html", "/app/home.html")
        yield site, b, root
        b.close()


def run_copy(site, b, mode, dst="/copy"):
    b.makedirs(dst)
    eng = E.TransferEngine(lambda s: open_backend(s), workers=2, links=mode)
    eng.relay(site, b.stat("/app"), site, dst)
    assert eng.wait(30)
    assert not [j.error for j in eng.jobs if j.status == E.FAILED]
    eng.shutdown()
    return {e.name: e for e in b.list(dst + "/app")}


def test_recreated_links_survive_an_sftp_copy(linked):
    site, b, _ = linked
    got = run_copy(site, b, "recreate")
    assert got["current"].is_link and b.readlink("/copy/app/current") == "releases/1"
    assert got["home.html"].is_link and b.readlink("/copy/app/home.html") == "releases/1/index.html"
    assert b.read_bytes("/copy/app/releases/1/index.html") == b"v1"
    again = run_copy(site, b, "recreate")                # already right: left as they are
    assert again["current"].is_link


def test_skipped_links_are_left_out(linked):
    site, b, _ = linked
    assert set(run_copy(site, b, "skip")) == {"releases"}


def test_downloaded_links_are_recreated_only_inside_the_folder(linked, tmp_path, monkeypatch):
    site, b, _ = linked
    b.symlink("../../outside", "/app/evil")
    made = []
    monkeypatch.setattr(LocalBackend, "symlink", lambda self, target, path: made.append((target, path)))
    out = tmp_path / "out"
    out.mkdir()
    eng = E.TransferEngine(lambda s: open_backend(s), workers=1, links="recreate")
    eng.download(site, b.stat("/app"), str(out))
    assert eng.wait(30)
    assert sorted((t, os.path.basename(p)) for t, p in made) == [
        ("releases/1", "current"), ("releases/1/index.html", "home.html")]
    bad = [j for j in eng.jobs if j.status == E.FAILED]
    assert [j.name for j in bad] == ["evil"] and "outside" in bad[0].error
    eng.shutdown()


def test_a_local_link_survives_an_upload(linked, tmp_path):
    if not can_symlink(tmp_path):
        pytest.skip("this account may not create symbolic links")
    site, b, _ = linked
    src = tmp_path / "site"
    (src / "releases" / "2").mkdir(parents=True)
    os.symlink(os.path.join("releases", "2"), src / "current", target_is_directory=True)
    eng = E.TransferEngine(lambda s: open_backend(s), workers=1, links="recreate")
    eng.upload(site, str(src), "/")
    assert eng.wait(30) and all(j.status == E.DONE for j in eng.jobs), [j.error for j in eng.jobs]
    assert b.stat("/site/current").is_link and b.readlink("/site/current") == "releases/2"
    eng.shutdown()


def test_sync_plans_links(linked, tmp_path):
    site, b, _ = linked
    local = tmp_path / "local"
    local.mkdir()

    def plan(mode):
        opt = S.SyncOptions(direction="download", mirror=True, links=mode)
        return S.compare(S.scan(LocalBackend(), str(local), []), S.scan(b, "/app", []), str(local), "/app", opt)
    linked_rels = {"current", "home.html"}
    kinds = {a.rel: (a.kind, a.is_dir) for a in plan("recreate").actions}
    assert kinds["current"] == ("download", False) and kinds["home.html"] == ("download", False)
    assert not linked_rels & {a.rel for a in plan("skip").actions}
    assert {a.rel: a.kind for a in plan("follow").actions}["current"] == "mkdir-local"
