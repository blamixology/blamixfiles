"""Two-way sync that remembers the last run."""
from __future__ import annotations

import datetime
import os
import shutil
import time

import pytest

from blamixfiles.core import engine as E
from blamixfiles.core import sync as S
from blamixfiles.core.backends import open_backend
from blamixfiles.core.backends.local import LocalBackend
from blamixfiles.core.syncstate import State, path_for
from blamixfiles.models import Site
from servers import PASSWORD, USER, SFTPTestServer
from test_backends import connect
from test_sync import write

SITE = Site(name="other folder", protocol="local")


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setenv("BLAMIXFILES_HOME", str(tmp_path / "home"))
    L, R = tmp_path / "L", tmp_path / "R"
    L.mkdir()
    R.mkdir()
    old = time.time() - 5000
    for rel in ("a.txt", "b.txt", "dir/c.txt", "dir/sub/d.txt"):
        write(L / rel, rel, old)
        write(R / rel, rel, old)
    return L, R


def plan(L, R, name="p", **opt):
    opt.setdefault("direction", "both")
    o = S.SyncOptions(**opt)
    lb = LocalBackend()
    p = S.compare(S.scan(lb, str(L), o.excludes), S.scan(lb, str(R), o.excludes), str(L), str(R), o,
                  State(name, SITE.id, str(L), str(R)))
    if p.to_check:
        S.resolve_checksums(p, lb, lb)
    return p


def run(p):
    """Apply a plan between two local folders and finish it, as the app does."""
    engine = E.TransferEngine(connector=lambda s: LocalBackend(), workers=2)
    try:
        jobs = S.apply(p, SITE, engine, LocalBackend(), LocalBackend())
        assert engine.wait(20)
    finally:
        engine.shutdown()
    out = S.finish(p, jobs, SITE, lambda s: LocalBackend(), LocalBackend())
    assert not out.history_error
    return out


def kinds(p):
    return {(a.kind, a.rel) for a in p.actions}


def files(root):
    return {f.relative_to(root).as_posix(): f.read_text() for f in root.rglob("*") if f.is_file()}


def test_first_run_never_deletes(pair):
    L, R = pair
    (L / "a.txt").unlink()
    write(R / "only-there.txt", "y")
    p = plan(L, R)
    assert kinds(p) == {("download", "a.txt"), ("download", "only-there.txt")}
    run(p)
    assert files(L) == files(R)
    assert plan(L, R).actions == []


def test_delete_on_one_side_propagates(pair):
    L, R = pair
    run(plan(L, R))                              # nothing to do, but it is remembered
    (L / "a.txt").unlink()
    (R / "b.txt").unlink()
    p = plan(L, R)
    assert kinds(p) == {(S.DELETE_REMOTE, "a.txt"), (S.DELETE_LOCAL, "b.txt")}
    out = run(p)
    assert not out.errors and sorted(out.deleted) == ["a.txt", "b.txt"]
    assert files(L) == files(R) and set(files(L)) == {"dir/c.txt", "dir/sub/d.txt"}
    assert plan(L, R).actions == []


def test_change_on_one_side_goes_to_the_other(pair):
    L, R = pair
    run(plan(L, R))
    write(L / "a.txt", "older but edited", time.time() - 9000)     # older than the copy there
    p = plan(L, R)
    assert kinds(p) == {("upload", "a.txt")}
    run(p)
    assert (R / "a.txt").read_text() == "older but edited"
    assert plan(L, R).actions == []


def test_edit_beats_delete(pair):
    L, R = pair
    run(plan(L, R))
    (L / "a.txt").unlink()
    write(R / "a.txt", "edited there")
    p = plan(L, R)
    assert kinds(p) == {("download", "a.txt")}
    run(p)
    assert (L / "a.txt").read_text() == "edited there"


def test_conflict_is_left_alone_until_keep_both(pair):
    L, R = pair
    run(plan(L, R))
    write(L / "a.txt", "mine, longer", time.time() - 100)
    write(R / "a.txt", "theirs")
    p = plan(L, R)
    assert kinds(p) == {(S.CONFLICT, "a.txt")} and not p.has_work()
    run(p)
    assert (L / "a.txt").read_text() == "mine, longer" and (R / "a.txt").read_text() == "theirs"
    p = plan(L, R)
    assert kinds(p) == {(S.CONFLICT, "a.txt")}            # still a conflict next time
    p.actions[0].keep_both = True
    run(p)
    day = datetime.date.today().isoformat()
    for side in (L, R):
        assert (side / "a.txt").read_text() == "theirs"
        assert (side / f"a (conflict {day}).txt").read_text() == "mine, longer"
    assert plan(L, R).actions == []


def test_deleted_folder_goes_once_empty(pair):
    L, R = pair
    run(plan(L, R))
    shutil.rmtree(L / "dir")
    p = plan(L, R)
    assert kinds(p) == {(S.DELETE_REMOTE, r) for r in ("dir", "dir/c.txt", "dir/sub", "dir/sub/d.txt")}
    out = run(p)
    assert not out.errors and not (R / "dir").exists()
    assert plan(L, R).actions == []


def test_deleted_folder_with_new_files_stays(pair):
    L, R = pair
    run(plan(L, R))
    shutil.rmtree(L / "dir")
    write(R / "dir" / "new.txt", "new")
    p = plan(L, R)
    assert (S.MKDIR_LOCAL, "dir") in kinds(p) and ("download", "dir/new.txt") in kinds(p)
    run(p)
    assert files(L) == files(R) and set(files(L)) == {"a.txt", "b.txt", "dir/new.txt"}


def test_files_the_sync_leaves_out_survive_a_folder_delete(pair):
    L, R = pair
    run(plan(L, R))
    write(R / "dir" / ".git" / "HEAD", "ref")             # excluded, so never seen
    shutil.rmtree(L / "dir")
    out = run(plan(L, R))
    assert (R / "dir" / ".git" / "HEAD").exists()
    assert any(e.startswith("dir:") for e in out.errors)


def test_an_empty_side_deletes_nothing(pair):
    L, R = pair
    run(plan(L, R))
    shutil.rmtree(L)
    L.mkdir()                                             # e.g. the wrong or an unmounted drive
    p = plan(L, R)
    assert p.note and not any(a.kind in S.DELETES for a in p.actions)


def test_change_after_compare_keeps_the_file(pair):
    L, R = pair
    run(plan(L, R))
    (L / "a.txt").unlink()
    p = plan(L, R)
    write(R / "a.txt", "written while the sync ran")
    out = run(p)
    assert (R / "a.txt").exists() and "changed since" in out.errors[0]


def test_unticked_delete_is_offered_again(pair):
    L, R = pair
    run(plan(L, R))
    (L / "a.txt").unlink()
    p = plan(L, R)
    p.actions[0].enabled = False
    run(p)
    assert kinds(plan(L, R)) == {(S.DELETE_REMOTE, "a.txt")}


def test_one_way_run_and_other_folders_drop_the_history(pair, tmp_path):
    L, R = pair
    run(plan(L, R))
    other = tmp_path / "other"
    other.mkdir()
    write(other / "x.txt", "x")
    assert State("p", SITE.id, str(other), str(R)).items is None
    assert State("p", SITE.id, str(L), str(R)).items
    run(plan(L, R, direction="upload"))
    assert not path_for("p").exists()


def test_damaged_history_is_no_history(pair):
    L, R = pair
    run(plan(L, R))
    path_for("p").write_bytes(b"not a database")
    (L / "a.txt").unlink()
    p = plan(L, R)
    assert kinds(p) == {("download", "a.txt")}
    run(p)
    assert State("p", SITE.id, str(L), str(R)).items


def test_checksum_mode_knows_which_side_changed(pair):
    L, R = pair
    run(plan(L, R, compare="checksum"))
    stamp = os.stat(L / "a.txt").st_mtime
    write(L / "a.txt", "A.TXT", stamp)                    # same size and time, other content
    p = plan(L, R, compare="checksum")
    assert kinds(p) == {("upload", "a.txt")}


@pytest.mark.parametrize("keep_times", [True, False])
def test_over_sftp(tmp_path, monkeypatch, keep_times):
    """A server that keeps the upload's time, and one where uploads get the time they arrived."""
    monkeypatch.setenv("BLAMIXFILES_HOME", str(tmp_path / "home"))
    L, root = tmp_path / "L", tmp_path / "srv"
    (root / "www").mkdir(parents=True)
    write(L / "one.txt", "1", time.time() - 5000)
    write(L / "sub" / "two.txt", "22", time.time() - 5000)
    write(root / "www" / "three.txt", "333", time.time() - 5000)
    with SFTPTestServer(root) as srv:
        site = Site(protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
        remote = connect(site)

        def sync():
            opt = S.SyncOptions(direction="both")
            state = State("web", site.id, str(L), "/www")
            p = S.compare(S.scan(LocalBackend(), str(L), opt.excludes), S.scan(remote, "/www", opt.excludes),
                          str(L), "/www", opt, state)
            engine = E.TransferEngine(lambda s: open_backend(s), workers=2)
            engine.preserve_mtime = keep_times
            try:
                jobs = S.apply(p, site, engine, remote, LocalBackend())
                assert engine.wait(20) and all(j.status == E.DONE for j in jobs)
                out = S.finish(p, jobs, site, engine.connector, LocalBackend())
            finally:
                engine.shutdown()
            assert not out.errors and not out.history_error
            return p

        assert sync().counts() == {"mkdir-remote": 1, "upload": 2, "download": 1}
        assert sync().actions == []
        (L / "one.txt").unlink()
        (root / "www" / "sub" / "two.txt").unlink()
        assert kinds(sync()) == {(S.DELETE_REMOTE, "one.txt"), (S.DELETE_LOCAL, "sub/two.txt")}
        assert files(L) == files(root / "www") == {"three.txt": "333"}
        assert sync().actions == []
        remote.close()


def test_cli_profile(tmp_path, monkeypatch, capsys):
    from blamixfiles import cli
    from blamixfiles.models import open_or_create
    monkeypatch.setenv("BLAMIXFILES_HOME", str(tmp_path / "home"))
    L, root = tmp_path / "L", tmp_path / "srv"
    (root / "www").mkdir(parents=True)
    write(L / "a.txt", "a", time.time() - 5000)
    write(L / "b.txt", "b", time.time() - 5000)
    with SFTPTestServer(root) as srv:
        store = open_or_create(tmp_path / "v.bfv", "pw", create=True)
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port, username=USER,
                    password=PASSWORD)
        connect(site).close()                     # trust the host key
        store.upsert(site)
        store.save_profile(S.SyncProfile("web", site.id, str(L), "/www",
                                         S.SyncOptions(direction="both")).to_dict())
        monkeypatch.setattr(cli, "store", lambda: store)

        def sync(*extra):
            with pytest.raises(SystemExit) as done:
                cli.main(["sync", "web", *extra])
            return done.value.code, capsys.readouterr().out

        assert sync()[0] == 0
        (L / "a.txt").unlink()
        code, out = sync("--dry-run")
        assert code == 0 and "deleted here" in out and (root / "www" / "a.txt").exists()
        assert sync("--yes")[0] == 0
        assert not (root / "www" / "a.txt").exists() and (root / "www" / "b.txt").exists()
        write(L / "b.txt", "mine, longer")
        write(root / "www" / "b.txt", "theirs")
        assert sync()[0] == 0 and (root / "www" / "b.txt").read_text() == "theirs"
        assert sync("--keep-both")[0] == 0
        assert len(files(L)) == 2 and files(L) == files(root / "www")


def test_deleting_a_profile_forgets_it(pair):
    from blamixfiles.models import Store
    L, R = pair
    run(plan(L, R))
    assert path_for("p").exists()
    store = Store.__new__(Store)
    store.sync_profiles, store.save = [], lambda: None
    store.delete_profile("p")
    assert not path_for("p").exists()


def test_checksum_mode_without_server_hashes_still_sends_changes(pair):
    L, R = pair
    run(plan(L, R))
    write(L / "a.txt", "A.TXT")                           # same size, newer
    lb = LocalBackend()
    opt = S.SyncOptions(direction="both", compare="checksum")
    p = S.compare(S.scan(lb, str(L), opt.excludes), S.scan(lb, str(R), opt.excludes), str(L), str(R), opt,
                  State("p", SITE.id, str(L), str(R)))
    nohash = LocalBackend()
    nohash.checksum = lambda *a, **k: None
    S.resolve_checksums(p, lb, nohash)
    assert kinds(p) == {("upload", "a.txt")}
