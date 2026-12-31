"""The rollback folder of a sync, and "Undo last sync": the trees end up as they were before."""
from __future__ import annotations

import time

import pytest

from blamixfiles.core import engine as E
from blamixfiles.core import rollback as RB
from blamixfiles.core import sync as S
from blamixfiles.core.backends import open_backend
from blamixfiles.core.backends.local import LocalBackend
from blamixfiles.core.syncstate import State
from blamixfiles.models import Site
from servers import PASSWORD, USER, FTPTestServer, SFTPTestServer, WebDAVTestServer
from test_backends import connect
from test_sync import write


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BLAMIXFILES_HOME", str(tmp_path / "home"))


def tree(root, times=True):
    """Everything under root, folders included, without the backup folder."""
    out = {}
    for f in root.rglob("*"):
        rel = f.relative_to(root).as_posix()
        if rel.split("/")[0] == RB.BACKUP_DIR:
            continue
        out[rel] = None if f.is_dir() else (f.read_text(), round(f.stat().st_mtime) if times else 0)
    return out


def fill(L, R):
    old = time.time() - 5000
    write(L / "same.txt", "same", old)
    write(R / "same.txt", "same", old)
    write(L / "changed.txt", "the new version")
    write(R / "changed.txt", "old", old)
    write(L / "added" / "deep" / "new.txt", "n")
    write(R / "stale.txt", "stale", old)
    write(R / "olddir" / "inner" / "a.txt", "a", old)


class Run:
    """Sync L to a folder behind `site`, the way the app does it."""

    def __init__(self, site, L, remote_root, remote):
        self.site, self.L, self.remote_root, self.remote = site, L, remote_root, remote

    def connector(self, _site=None):
        return LocalBackend() if self.site.protocol == "local" else open_backend(self.site)

    def sync(self, state=None, keep_both=False, **opt):
        opt.setdefault("backup", True)
        opt.setdefault("tolerance", 2.0 if self.site.protocol != "ftp" else 60.0)
        o = S.SyncOptions(**opt)
        p = S.compare(S.scan(LocalBackend(), str(self.L), o.excludes), S.scan(self.remote, self.remote_root, o.excludes),
                      str(self.L), self.remote_root, o, state)
        for a in p.actions:
            a.keep_both = keep_both and a.can_keep_both
        engine = E.TransferEngine(self.connector, workers=3)
        try:
            jobs = S.apply(p, self.site, engine, self.remote, LocalBackend())
            assert engine.wait(30) and all(j.status == E.DONE for j in jobs), [j.error for j in jobs]
            out = S.finish(p, jobs, self.site, self.connector, LocalBackend())
        finally:
            engine.shutdown()
        assert not (out.errors or out.rollback_error or out.history_error), out
        return p

    def undo(self):
        return S.undo_last(self.site, str(self.L), self.remote_root, self.remote, LocalBackend())


@pytest.fixture(params=["local", "sftp", "sftp-shell", "ftp", "webdav"])
def setup(request, tmp_path):
    kind = request.param
    L, root = tmp_path / "L", tmp_path / "srv"
    R = root / "www"
    L.mkdir()
    R.mkdir(parents=True)
    fill(L, R)
    if kind == "local":
        yield Run(Site(protocol="local"), L, str(R), LocalBackend()), L, R, kind
        return
    Server = {"sftp": SFTPTestServer, "sftp-shell": SFTPTestServer, "ftp": FTPTestServer,
              "webdav": WebDAVTestServer}[kind]
    with Server(root, **({"shell": True} if kind == "sftp-shell" else {})) as srv:
        site = Site(protocol=kind.split("-")[0], host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
        remote = connect(site)
        yield Run(site, L, "/www", remote), L, R, kind
        remote.close()


def test_mirror_then_undo_restores_the_tree(setup):
    run, L, R, kind = setup
    times = kind != "webdav"                       # a WebDAV server stamps what it copies
    before, local_before = tree(R, times), tree(L)
    run.sync(mirror=True)
    assert (R / "changed.txt").read_text() == "the new version" and not (R / "stale.txt").exists()
    assert not (R / "olddir").exists() and (R / "added" / "deep" / "new.txt").exists()
    kept = next((R / RB.BACKUP_DIR).iterdir())
    assert (kept / "changed.txt").read_text() == "old" and (kept / "stale.txt").read_text() == "stale"
    assert (kept / "olddir" / "inner" / "a.txt").read_text() == "a"
    assert run.sync(mirror=True).actions == []          # the backup folder is not synced or deleted
    out = run.undo()
    assert not out.errors and not out.kept, out
    assert tree(R, times) == before and tree(L) == local_before
    assert not (R / RB.BACKUP_DIR).exists()
    assert run.undo() is None


def test_download_then_undo(setup):
    run, L, R, _kind = setup
    before = tree(L)
    run.sync(direction="download", mirror=True)
    assert (L / "changed.txt").read_text() == "old" and not (L / "added").exists()
    assert not run.undo().errors
    assert tree(L) == before


def test_two_way_with_keep_both_then_undo(tmp_path):
    L, R = tmp_path / "L", tmp_path / "R"
    old = time.time() - 5000
    for rel in ("a.txt", "b.txt", "c.txt"):
        write(L / rel, rel, old)
        write(R / rel, rel, old)
    run = Run(Site(protocol="local"), L, str(R), LocalBackend())

    def state():
        return State("p", run.site.id, str(L), str(R))
    run.sync(state(), direction="both")
    (L / "a.txt").unlink()
    write(L / "b.txt", "mine, longer", time.time() - 100)
    write(R / "b.txt", "theirs")
    write(R / "new.txt", "new")
    before = tree(L), tree(R)
    history = state().items
    run.sync(state(), direction="both", keep_both=True)
    assert not (R / "a.txt").exists() and len(tree(L)) == 4 and tree(L, False) == tree(R, False)
    out = run.undo()
    assert not out.errors and not out.kept, out
    assert (tree(L), tree(R)) == before
    assert state().items == history                 # so the restored files don't look deleted
    p = run.sync(state(), direction="both")
    assert {(x.kind, x.rel) for x in p.actions} == {(S.DELETE_REMOTE, "a.txt"), (S.CONFLICT, "b.txt"),
                                                    (S.DOWNLOAD, "new.txt")}


def test_undo_leaves_what_changed_since(tmp_path):
    L, R = tmp_path / "L", tmp_path / "R"
    fill(L, R)
    run = Run(Site(protocol="local"), L, str(R), LocalBackend())
    run.sync(mirror=True)
    write(R / "changed.txt", "edited on the server afterwards")
    write(R / "stale.txt", "a new file by that name")
    out = run.undo()
    assert (R / "changed.txt").read_text() == "edited on the server afterwards"
    assert (R / "stale.txt").read_text() == "a new file by that name" and len(out.kept) == 2
    assert (R / "olddir" / "inner" / "a.txt").exists()             # the rest is undone
    assert any((R / RB.BACKUP_DIR).rglob("changed.txt"))           # and nothing kept is thrown away


def test_only_the_last_runs_are_kept(tmp_path):
    L, R = tmp_path / "L", tmp_path / "R"
    R.mkdir(parents=True)
    run = Run(Site(protocol="local"), L, str(R), LocalBackend())
    for n in range(1, 5):
        write(L / "f.txt", "x" * n)
        run.sync(backup_keep=2)
    assert len(list((R / RB.BACKUP_DIR).iterdir())) == 2
    assert not run.undo().errors and (R / "f.txt").read_text() == "xxx"
    assert not run.undo().errors and (R / "f.txt").read_text() == "xx"
    assert run.undo() is None


def test_an_interrupted_run_can_be_undone(tmp_path):
    L, R = tmp_path / "L", tmp_path / "R"
    fill(L, R)
    before = tree(R)
    o = S.SyncOptions(backup=True)
    lb = LocalBackend()
    p = S.compare(S.scan(lb, str(L), o.excludes), S.scan(lb, str(R), o.excludes), str(L), str(R), o)
    site = Site(protocol="local")
    engine = E.TransferEngine(lambda s: LocalBackend(), workers=2)
    jobs = S.apply(p, site, engine, lb, lb)
    assert engine.wait(20) and all(j.status == E.DONE for j in jobs)
    engine.shutdown()                                   # and finish() never runs
    out = S.undo_last(site, str(L), str(R), lb, lb)
    assert not out.errors
    after = tree(R)
    assert after["changed.txt"] == before["changed.txt"] and after["stale.txt"] == before["stale.txt"]


def test_cli_backup_and_undo(tmp_path, monkeypatch, capsys):
    from blamixfiles import cli
    L, root = tmp_path / "L", tmp_path / "srv"
    (root / "www").mkdir(parents=True)
    fill(L, root / "www")
    before = tree(root / "www")
    with SFTPTestServer(root) as srv:
        site = Site(protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
        connect(site).close()
        monkeypatch.setattr(cli, "resolve", lambda target: (site.copy(), "/www"))

        def sync(*extra):
            with pytest.raises(SystemExit) as done:
                cli.main(["sync", str(L), "web:/www", *extra])
            return done.value.code, capsys.readouterr().out

        assert sync("--mirror", "--backup", "--yes")[0] == 0
        assert not (root / "www" / "stale.txt").exists()
        code, out = sync("--undo")
        assert code == 0 and "undone" in out and tree(root / "www") == before
