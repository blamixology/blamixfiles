"""Transfer queue: folders, parallel files, overwrite policies, resume, cancel, reconnect."""
from __future__ import annotations

import os
import threading
import time

import pytest

from blamixfiles.core import engine as E
from blamixfiles.core.backends import open_backend
from blamixfiles.core.backends.local import LocalBackend
from blamixfiles.models import Site
from servers import PASSWORD, USER, FTPTestServer, SFTPTestServer, WebDAVTestServer
from test_backends import connect


@pytest.fixture(params=["sftp", "ftp", "webdav"])
def served(request, tmp_path):
    root = tmp_path / "srv"
    root.mkdir()
    Server = {"sftp": SFTPTestServer, "ftp": FTPTestServer, "webdav": WebDAVTestServer}[request.param]
    with Server(root) as srv:
        site = Site(protocol=request.param, host="127.0.0.1", port=srv.port,
                    username=USER, password=PASSWORD, parallel=3)
        connect(site).close()          # trust the host key once
        yield site, root


def make_tree(base):
    (base / "proj" / "src" / "deep").mkdir(parents=True)
    (base / "proj" / "README.md").write_text("# hi\n")
    (base / "proj" / "src" / "app.py").write_bytes(os.urandom(150_000))
    (base / "proj" / "src" / "deep" / "x.bin").write_bytes(os.urandom(70_000))
    (base / "proj" / "empty").mkdir()


def files(root):
    return {str(p.relative_to(root)).replace("\\", "/"): p.read_bytes()
            for p in root.rglob("*") if p.is_file()}


def test_upload_then_download_folder(served, tmp_path):
    site, root = served
    local = tmp_path / "local"
    local.mkdir()
    make_tree(local)
    eng = E.TransferEngine(lambda s: open_backend(s), workers=3)
    eng.upload(site, str(local / "proj"), "/")
    assert eng.wait(30)
    assert all(j.status == E.DONE for j in eng.jobs), [(j.name, j.error) for j in eng.jobs]
    assert files(root / "proj") == files(local / "proj")
    assert (root / "proj" / "empty").is_dir()

    back = tmp_path / "back"
    back.mkdir()
    b = open_backend(site)
    entry = b.stat("/proj")
    b.close()
    eng.download(site, entry, str(back))
    assert eng.wait(30)
    assert files(back / "proj") == files(local / "proj")
    # timestamps are preserved on download
    src_m = (root / "proj" / "README.md").stat().st_mtime
    assert abs((back / "proj" / "README.md").stat().st_mtime - src_m) < 2
    eng.shutdown()


def test_policies(served, tmp_path):
    site, root = served
    f = tmp_path / "a.txt"
    f.write_text("NEW CONTENT")
    (root / "a.txt").write_text("old")
    eng = E.TransferEngine(lambda s: open_backend(s), workers=1, policy="skip")
    j = eng.upload(site, str(f), "/")
    eng.wait(10)
    assert j.status == E.SKIPPED and (root / "a.txt").read_text() == "old"

    eng.policy = "overwrite"
    j = eng.upload(site, str(f), "/")
    eng.wait(10)
    assert j.status == E.DONE and (root / "a.txt").read_text() == "NEW CONTENT"

    # resume: remote has the first half
    big = tmp_path / "big.bin"
    data = os.urandom(400_000)
    big.write_bytes(data)
    (root / "big.bin").write_bytes(data[:123_456])
    eng.policy = "resume"
    j = eng.upload(site, str(big), "/")
    eng.wait(10)
    resumable = site.protocol not in ("webdav", "webdavs", "scp")   # these re-send the whole file
    assert j.status == E.DONE and j.resumed_from == (123_456 if resumable else 0)
    assert (root / "big.bin").read_bytes() == data

    # "ask" goes through the callback
    asked = []
    eng.policy = "ask"
    eng.ask = lambda job, existing: asked.append(existing.size) or "skip"
    j = eng.upload(site, str(f), "/")
    eng.wait(10)
    assert asked == [len("NEW CONTENT")] and j.status == E.SKIPPED
    eng.shutdown()


def test_answer_for_all_remaining_files_asks_once(served, tmp_path):
    """Several workers hit existing files at the same time: one question, and its "all remaining files"
    answer covers the others (also the ones already waiting); the next batch asks again."""
    import threading
    import time as _t
    site, root = served
    src = tmp_path / "batch"
    src.mkdir()
    for i in range(8):
        (src / f"f{i}.txt").write_text(f"new {i}")
        (root / f"f{i}.txt").write_text("old")
    asked = []
    lock = threading.Lock()

    def ask(job, existing):
        with lock:
            asked.append(job.name)
        _t.sleep(0.3)                                  # the user takes a moment; the other workers wait
        return "overwrite-all"
    eng = E.TransferEngine(lambda s: open_backend(s), workers=4, policy="ask", ask=ask)
    jobs = [eng.upload(site, str(src / f"f{i}.txt"), "/") for i in range(8)]
    assert eng.wait(30)
    assert len(asked) == 1, asked
    assert all(j.status == E.DONE for j in jobs)
    assert all((root / f"f{i}.txt").read_text() == f"new {i}" for i in range(8))
    assert eng.policy == "ask"                        # the queue's own setting didn't change
    _t.sleep(0.2)
    j = eng.upload(site, str(src / "f0.txt"), "/")    # a later batch: asked again
    assert eng.wait(10) and len(asked) == 2 and j.status == E.DONE
    eng.shutdown()


def test_cancel_and_retry(served, tmp_path):
    site, root = served
    big = tmp_path / "huge.bin"
    big.write_bytes(os.urandom(3_000_000))
    started = []

    def on_change(job):
        if job.status == E.RUNNING and not started:   # cancel as soon as it starts
            started.append(job.id)
            eng.cancel(job.id)

    eng = E.TransferEngine(lambda s: open_backend(s), workers=1, on_change=on_change)
    j = eng.upload(site, str(big), "/")
    eng.wait(20)
    assert j.status == E.CANCELLED
    eng.on_change = lambda job: None
    eng.policy = "resume"
    eng.retry(j.id)
    eng.wait(20)
    assert j.status == E.DONE, j.error
    assert (root / "huge.bin").read_bytes() == big.read_bytes()
    eng.shutdown()


def test_login_failure_is_not_retried(served, tmp_path):
    site, _ = served
    bad = site.copy()
    bad.password = "wrong"
    f = tmp_path / "x.txt"
    f.write_text("x")
    eng = E.TransferEngine(lambda s: open_backend(s), workers=1)
    j = eng.upload(bad, str(f), "/")
    eng.wait(20)
    assert j.status == E.FAILED and j.attempts == 1
    assert "failed" in j.error.lower()
    eng.shutdown()


def test_reconnects_after_dropped_connection(served, tmp_path):
    site, root = served
    made = []

    def connector(s):
        b = open_backend(s)
        made.append(b)
        return b

    eng = E.TransferEngine(connector, workers=1)
    for name in ("one.txt", "two.txt"):
        (tmp_path / name).write_text(name)
    j1 = eng.upload(site, str(tmp_path / "one.txt"), "/")
    eng.wait(10)
    made[0].close()                      # the server "hung up"
    j2 = eng.upload(site, str(tmp_path / "two.txt"), "/")
    eng.wait(20)
    assert j1.status == j2.status == E.DONE, j2.error
    assert (root / "two.txt").read_text() == "two.txt"
    eng.shutdown()


def test_local_backend_roundtrip(tmp_path):
    tmp_path = tmp_path / "local"
    tmp_path.mkdir()
    b = LocalBackend()
    p = str(tmp_path / "f.txt")
    b.write_bytes(p, b"hello")
    assert b.read_bytes(p) == b"hello"
    assert b.stat(p).size == 5 and b.stat(str(tmp_path / "nope")) is None
    assert [e.name for e in b.list(str(tmp_path))] == ["f.txt"]


@pytest.mark.parametrize("name,windows,expect", [
    ("report.pdf", False, "report.pdf"),
    ("a\\b.txt", False, "a\\b.txt"),            # a legal (if odd) name on Linux/macOS
    ("what?.txt", True, "what_.txt"),
    ("trailing. ", True, "trailing"),
    ("CON.txt", True, "_CON.txt"),
])
def test_safe_local_name(name, windows, expect):
    assert E.safe_local_name(name, windows=windows) == expect


@pytest.mark.parametrize("name,windows", [
    ("..", False), (".", True), ("../x", False), ("a/b", True), ("..\\..\\evil.exe", True), ("x\x00", False),
])
def test_unsafe_names_refused(name, windows):
    from blamixfiles.core.vfs import BackendError
    with pytest.raises(BackendError):
        E.safe_local_name(name, windows=windows)


def test_malicious_listing_cannot_escape(tmp_path):
    """A hostile server returns '../escape.txt' in a folder listing."""
    from blamixfiles.core.vfs import Backend, Capabilities, Entry

    class Evil(Backend):
        caps = Capabilities()
        connected = True

        def list(self, path):
            return [Entry(name="../escape.txt", path="/d/../escape.txt", size=3),
                    Entry(name="ok.txt", path="/d/ok.txt", size=2)]

        def download(self, path, fp, offset=0, progress=None):
            fp.write(b"hi" if path.endswith("ok.txt") else b"bad")

    dest = tmp_path / "dest"
    dest.mkdir()
    eng = E.TransferEngine(lambda s: Evil(), workers=1)
    site = Site(host="evil")
    eng.download(site, Entry(name="d", path="/d", is_dir=True), str(dest))
    assert eng.wait(10)
    assert (dest / "d" / "ok.txt").read_bytes() == b"hi"
    assert not (tmp_path / "escape.txt").exists() and not (dest / "escape.txt").exists()
    assert any(j.status == E.FAILED and "unsafe" in j.error for j in eng.jobs)
    eng.shutdown()


# ------------------------------------------------------------------ speed limits
def test_token_bucket_limits_rate():
    import time as _t

    from blamixfiles.core.ratelimit import TokenBucket
    b = TokenBucket(200_000)                  # 200 KB/s
    start = _t.monotonic()
    for _ in range(20):
        b.consume(32 * 1024)                  # 640 KB
    took = _t.monotonic() - start
    assert 2.4 < took < 4.5, took             # ~3 s (minus the initial burst allowance)
    b.rate = 0
    start = _t.monotonic()
    b.consume(10_000_000)
    assert _t.monotonic() - start < 0.05      # unlimited again


def test_upload_respects_limit_and_cancel(served, tmp_path):
    import time as _t
    site, root = served
    f = tmp_path / "limited.bin"
    f.write_bytes(os.urandom(400_000))
    eng = E.TransferEngine(lambda s: open_backend(s), workers=1, limit_up=200_000)
    start = _t.monotonic()
    j = eng.upload(site, str(f), "/")
    assert eng.wait(20)
    assert j.status == E.DONE and _t.monotonic() - start > 1.2
    # a very slow limit must not make cancel hang
    eng.set_limit("upload", 1_000)
    j2 = eng.upload(site, str(f), "/")
    _t.sleep(0.5)
    t0 = _t.monotonic()
    eng.cancel(j2.id)
    assert eng.wait(5) and j2.status == E.CANCELLED and _t.monotonic() - t0 < 2
    eng.shutdown()


def test_site_limit_and_transfer_log(served, tmp_path):
    """A site's own limit slows only that site; every finished file is written to the log."""
    import time as _t
    site, root = served
    site.limit_up_kb = 200
    f = tmp_path / "site-limited.bin"
    f.write_bytes(os.urandom(400_000))
    log = tmp_path / "transfers.log"
    eng = E.TransferEngine(lambda s: open_backend(s), workers=1, log_path=log)    # no global limit
    start = _t.monotonic()
    j = eng.upload(site, str(f), "/")
    assert eng.wait(20) and j.status == E.DONE
    assert _t.monotonic() - start > 1.2                       # the site limit applied
    site.limit_up_kb = 0
    f2 = tmp_path / "unlimited.bin"
    f2.write_bytes(os.urandom(1000))
    j2 = eng.upload(site, str(f2), "/")
    assert eng.wait(20) and j2.status == E.DONE
    eng.shutdown()
    lines = E.read_log(log)
    assert len(lines) == 2
    cols = lines[0].split("\t")
    assert cols[1] == "done" and cols[2] == "upload" and cols[4].endswith("site-limited.bin") and cols[6] == "400000"
    assert E.read_log(tmp_path / "missing.log") == []


def test_transfer_log_rotates_and_survives_bad_path(tmp_path):
    from blamixfiles.core.engine import Job, TransferLog
    job = Job("upload", Site(name="x"), "a\tb", "c\nd", size=1)
    job.status = E.DONE
    lg = TransferLog(tmp_path / "t.log")
    lg.MAX_BYTES = 50
    for _ in range(5):
        lg.add(job)
    assert (tmp_path / "t.log.1").exists() and len((tmp_path / "t.log").read_text().splitlines()) >= 1
    assert all(len(ln.split("\t")) == 9 for ln in E.read_log(tmp_path / "t.log"))   # tabs/newlines in names are flattened
    TransferLog(tmp_path / "no" / "such" / "dir" / "t.log").add(job)                # must not raise


# ------------------------------------------------------------------ saved queue
def test_queue_survives_restart(served, tmp_path):
    from blamixfiles.core.queue_store import QueueStore
    site, root = served
    files = []
    for i in range(3):
        p = tmp_path / f"f{i}.txt"
        p.write_text(f"file {i}")
        files.append(p)
    db = tmp_path / "queue.db"

    # session 1: queue three uploads while paused, then "crash"
    store = QueueStore(db)
    eng = E.TransferEngine(lambda s: open_backend(s), workers=1, store=store)
    eng.set_paused(True)
    for p in files:
        eng.upload(site, str(p), "/")
    eng.shutdown()
    store.close()

    # session 2: they come back, in order, paused; resuming uploads them
    store = QueueStore(db)
    jobs = store.load({site.id: site})
    assert [os.path.basename(j.src) for j in jobs] == ["f0.txt", "f1.txt", "f2.txt"]
    eng = E.TransferEngine(lambda s: open_backend(s), workers=1, store=store)
    eng.restore(jobs)
    assert eng.paused
    eng.set_paused(False)
    assert eng.wait(20)
    assert all(j.status == E.DONE for j in jobs)
    assert sorted(p.name for p in root.iterdir()) == ["f0.txt", "f1.txt", "f2.txt"]
    assert store.load({site.id: site}) == []          # finished jobs are forgotten
    eng.shutdown()


def test_saved_queue_drops_deleted_sites_and_discard(tmp_path):
    from blamixfiles.core.queue_store import QueueStore
    store = QueueStore(tmp_path / "q.db")
    keep, gone = Site(host="a"), Site(host="b")
    for s in (keep, gone):
        store.sync(E.Job("upload", s, "/x", "/y", status=E.QUEUED))
    assert len(store.load({keep.id: keep})) == 1          # 'gone' was deleted from the vault
    assert len(store.load({keep.id: keep, gone.id: gone})) == 1
    eng = E.TransferEngine(lambda s: None, workers=1, store=store)
    eng.restore(store.load({keep.id: keep}))
    eng.discard_unfinished()
    assert store.load({keep.id: keep}) == []
    eng.shutdown()


def test_interrupted_transfer_resumes(tmp_path):
    from blamixfiles.core.queue_store import QueueStore
    store = QueueStore(tmp_path / "q.db")
    s = Site(host="a")
    store.sync(E.Job("upload", s, "/big.iso", "/remote/big.iso", size=10, status=E.RUNNING))
    (job,) = store.load({s.id: s})
    assert job.status == E.QUEUED and job.policy == "resume"


def test_quick_connect_jobs_are_not_saved(tmp_path):
    from blamixfiles.core.queue_store import QueueStore
    saved = Site(host="saved")
    store = QueueStore(tmp_path / "q.db", keep_site=lambda sid: sid == saved.id)
    store.sync(E.Job("upload", Site(host="quick"), "/a", "/b"))
    store.sync(E.Job("upload", saved, "/a", "/b"))
    assert len(store.load({saved.id: saved})) == 1


# ------------------------------------------------------------------ part files
def breaking(connect_backend, method: str, after: int):
    """A connector whose first `method` call ("download" or "upload") fails after `after` bytes."""
    armed = [True]

    def connector(site):
        b = connect_backend(site)
        real = getattr(b, method)

        def wrapped(a, c, offset=0, progress=None):
            if not armed[0]:
                return real(a, c, offset, progress)
            armed[0] = False
            if method == "download":
                c.write(b.read_bytes(a)[:after])
            else:
                real(__import__("io").BytesIO(a.read(after)), c, 0, None)
            progress(after)
            raise PermissionError("broken on purpose")
        setattr(b, method, wrapped)
        return b
    return connector


def parts(folder):
    return [p.name for p in folder.iterdir() if p.name.endswith(".blamixfiles-part")]


@pytest.mark.parametrize("change_source", [False, True])
def test_broken_download_never_takes_the_final_name(served, tmp_path, change_source):
    site, root = served
    data = os.urandom(300_000)
    (root / "f.bin").write_bytes(data)
    b = open_backend(site)
    entry = b.stat("/f.bin")
    b.close()
    out = tmp_path / "out"
    out.mkdir()
    eng = E.TransferEngine(breaking(open_backend, "download", 100_000), workers=1)
    job = eng.download(site, entry, str(out))
    assert eng.wait(30)
    assert job.status == E.FAILED and not (out / "f.bin").exists() and len(parts(out)) == 1
    if change_source:
        data = os.urandom(310_000)
        (root / "f.bin").write_bytes(data)
    eng.retry(job.id)
    assert eng.wait(30)
    assert job.status == E.DONE, job.error
    assert job.resumed_from == (0 if change_source else 100_000)
    assert (out / "f.bin").read_bytes() == data
    assert len(parts(out)) == (1 if change_source else 0)       # the outdated part stays behind
    eng.shutdown()


@pytest.mark.parametrize("change_source", [False, True])
def test_broken_upload_never_takes_the_final_name(served, tmp_path, change_source):
    site, root = served
    if site.protocol == "webdav":
        pytest.skip("WebDAV uploads go straight to the target")
    src = tmp_path / "f.bin"
    data = os.urandom(300_000)
    src.write_bytes(data)
    (root / "f.bin").write_text("the old version")
    eng = E.TransferEngine(breaking(open_backend, "upload", 100_000), workers=1)
    job = eng.upload(site, str(src), "/")
    assert eng.wait(30)
    assert job.status == E.FAILED and (root / "f.bin").read_text() == "the old version"
    assert len(parts(root)) == 1
    if change_source:
        data = os.urandom(310_000)
        src.write_bytes(data)
    eng.retry(job.id)
    assert eng.wait(30)
    assert job.status == E.DONE, job.error
    assert job.resumed_from == (0 if change_source else 100_000)
    assert (root / "f.bin").read_bytes() == data
    eng.shutdown()


def test_resume_starts_over_when_the_source_is_newer_than_the_half_file(served, tmp_path):
    """Half files left under the final name (by 1.2, or another program) are only continued
    when the source hasn't changed since."""
    site, root = served
    src = tmp_path / "f.bin"
    data = os.urandom(200_000)
    src.write_bytes(data)
    (root / "f.bin").write_bytes(os.urandom(50_000))
    os.utime(root / "f.bin", (src.stat().st_mtime - 3600,) * 2)
    eng = E.TransferEngine(lambda s: open_backend(s), workers=1, policy="resume")
    job = eng.upload(site, str(src), "/")
    assert eng.wait(30)
    assert job.status == E.DONE and job.resumed_from == 0
    assert (root / "f.bin").read_bytes() == data
    eng.shutdown()


def test_part_files_are_not_synced():
    from blamixfiles.core.sync import excluded
    assert excluded("a/x.1234abcd.blamixfiles-part", "x.1234abcd.blamixfiles-part", [])


def test_a_leftover_part_does_not_override_skip_existing(served, tmp_path):
    site, root = served
    (root / "f.bin").write_bytes(os.urandom(300_000))
    b = open_backend(site)
    entry = b.stat("/f.bin")
    b.close()
    out = tmp_path / "out"
    out.mkdir()
    eng = E.TransferEngine(breaking(open_backend, "download", 100_000), workers=1, policy="skip")
    eng.download(site, entry, str(out))
    assert eng.wait(30)
    (out / "f.bin").write_text("mine")
    job = eng.download(site, entry, str(out))
    assert eng.wait(30)
    assert job.status == E.SKIPPED and (out / "f.bin").read_text() == "mine"
    eng.shutdown()


def test_upload_where_the_server_refuses_renames(served, tmp_path):
    site, root = served
    if site.protocol == "webdav":
        pytest.skip("WebDAV uploads go straight to the target")

    def connector(s):
        b = open_backend(s)

        def refuse(src, dst):
            raise PermissionError("renaming is not allowed")
        b.rename = refuse
        return b
    src = tmp_path / "f.bin"
    src.write_bytes(os.urandom(100_000))
    eng = E.TransferEngine(connector, workers=1)
    job = eng.upload(site, str(src), "/")
    assert eng.wait(30)
    assert job.status == E.DONE, job.error
    assert (root / "f.bin").read_bytes() == src.read_bytes() and not parts(root)
    eng.shutdown()


# ------------------------------------------------------------------ waiting for the server
def test_queue_waits_for_a_server_that_went_away(tmp_path, monkeypatch):
    """The server stops in the middle of the queue and comes back after the quick retries are
    used up: everything arrives, nothing fails."""
    import time as _t
    monkeypatch.setattr(E.TransferEngine, "PROBE_FIRST", 0.5)
    monkeypatch.setattr(E.TransferEngine, "PROBE_MAX", 2.0)
    root, src = tmp_path / "srv", tmp_path / "src"
    root.mkdir()
    src.mkdir()
    for i in range(6):
        (src / f"f{i}.bin").write_bytes(os.urandom(200_000))
    seen_waiting = []
    with SFTPTestServer(root) as srv:
        site = Site(protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD,
                    parallel=2)
        connect(site).close()
        eng = E.TransferEngine(lambda s: open_backend(s), workers=2, wait_online=120, limit_up=300_000,
                               on_change=lambda j: j.waiting and seen_waiting.append(j.error))
        jobs = [eng.upload(site, str(src / f"f{i}.bin"), "/") for i in range(6)]
        _t.sleep(1.5)                                   # some are through, some are not
    assert any(j.status != E.DONE for j in jobs)
    end = _t.time() + 60                        # the quick retries come first (slow on Windows)
    while not seen_waiting and _t.time() < end:
        _t.sleep(0.2)
    _t.sleep(3)                                 # a few probes against the closed port
    assert not any(j.status == E.FAILED for j in jobs), [j.error for j in jobs]
    with SFTPTestServer(root, port=site.port):
        eng.set_limit("upload", 0)
        assert eng.wait(60), [(j.status, j.error) for j in jobs]
        assert all(j.status == E.DONE for j in jobs), [j.error for j in jobs]
        assert files(root) == files(src)
        assert seen_waiting and seen_waiting[0].startswith("Waiting for the server")
        eng.shutdown()


def refusing(exc):
    def connector(site):
        raise exc
    return connector


def test_gives_up_after_the_waiting_time(tmp_path, monkeypatch):
    monkeypatch.setattr(E.TransferEngine, "PROBE_FIRST", 0.2)
    monkeypatch.setattr(E.TransferEngine, "MAX_ATTEMPTS", 1)
    (tmp_path / "a").write_text("a")
    eng = E.TransferEngine(refusing(ConnectionRefusedError("refused")), workers=2, wait_online=1.5)
    jobs = [eng.upload(Site(host="x"), str(tmp_path / "a"), "/") for _ in range(3)]
    assert eng.wait(20)
    assert all(j.status == E.FAILED and "gave up" in j.error for j in jobs), [j.error for j in jobs]
    eng.shutdown()


@pytest.mark.parametrize("error", [PermissionError(13, "no"), __import__("ftplib").error_perm("530 bad login"),
                                   __import__("ftplib").error_temp("452 disk full")])
def test_only_network_errors_are_waited_for(tmp_path, monkeypatch, error):
    monkeypatch.setattr(E.TransferEngine, "MAX_ATTEMPTS", 1)
    (tmp_path / "a").write_text("a")
    eng = E.TransferEngine(refusing(error), workers=1, wait_online=600)
    job = eng.upload(Site(host="x"), str(tmp_path / "a"), "/")
    assert eng.wait(10) and job.status == E.FAILED and not job.waiting
    eng.shutdown()


def test_network_errors_wrapped_by_a_backend_are_recognised():
    from blamixfiles.core.errors import is_unreachable
    from blamixfiles.core.vfs import BackendError

    def wrapped(inner):
        try:
            try:
                raise inner
            except Exception:
                raise BackendError("Could not connect") from None
        except BackendError as e:
            return e
    assert is_unreachable(wrapped(ConnectionResetError()))
    assert is_unreachable(wrapped(ValueError("Failed to connect to 'nas:445'")))
    assert not is_unreachable(wrapped(PermissionError()))
    assert not is_unreachable(BackendError("Folder not found"))


# ------------------------------------------------------------------ large queues
def test_queue_order_with_folders_moves_and_retries(tmp_path):
    """Folder contents run right after their folder; moving and retrying still work."""
    src = tmp_path / "src"
    (src / "d").mkdir(parents=True)
    for n in ("a", "b"):
        (src / "d" / n).write_text(n)
    (src / "z").write_text("z")
    (tmp_path / "out").mkdir()
    ran = []
    eng = E.TransferEngine(lambda s: LocalBackend(), workers=1,
                           on_change=lambda j: j.status == E.RUNNING and j.name not in ran and ran.append(j.name))
    eng.set_paused(True)
    site = Site(host="x", parallel=1)
    out = str(tmp_path / "out")
    eng.upload(site, str(src / "d"), out)
    z = eng.upload(site, str(src / "z"), out)
    eng.set_paused(False)
    assert eng.wait(20)
    assert ran == ["d", "a", "b", "z"]

    ran.clear()
    eng.set_paused(True)
    jobs = [eng.upload(site, str(src / "d" / "a"), out), eng.upload(site, str(src / "z"), out)]
    eng.move(jobs[1].id, "top")
    eng.cancel(jobs[0].id)
    eng.retry(jobs[0].id)
    eng.retry(z.id)                                    # done: stays done
    eng.set_paused(False)
    assert eng.wait(20)
    assert ran == ["z", "a"] and all(j.status == E.DONE for j in eng.jobs)
    eng.shutdown()


def test_folder_upload_lists_once_and_still_sees_existing_files(tmp_path):
    src = tmp_path / "src" / "d"
    src.mkdir(parents=True)
    out = tmp_path / "out"
    (out / "d").mkdir(parents=True)
    for n in ("old", "new", "Case"):
        (src / n).write_text("mine")
    (out / "d" / "old").write_text("theirs")
    (out / "d" / "case").write_text("theirs")
    asked = []

    class Counting(LocalBackend):
        def stat(self, path):
            asked.append(os.path.basename(path))
            return super().stat(path)
    eng = E.TransferEngine(lambda s: Counting(), workers=1, policy="skip")
    eng.upload(Site(host="x"), str(src), str(out))
    assert eng.wait(20)
    assert "old" not in asked and "new" not in asked     # answered by the listing
    assert "Case" in asked                               # differs only in case: the server decides
    assert (out / "d" / "old").read_text() == "theirs" and (out / "d" / "new").read_text() == "mine"
    eng.shutdown()


def test_sftp_stat_says_when_something_is_a_link():
    import stat as st

    from paramiko import SFTPAttributes

    from blamixfiles.core.backends.sftp import SFTPBackend

    def attrs(mode):
        a = SFTPAttributes()
        a.st_mode, a.st_size, a.st_mtime = mode, 5, 0
        return a

    class Fake:
        def lstat(self, p):
            return attrs(st.S_IFLNK | 0o777) if p == "/link" else attrs(st.S_IFREG | 0o644)

        def stat(self, p):
            return attrs(st.S_IFREG | 0o644)
    b = SFTPBackend(Site(host="x"))
    b.sftp = Fake()
    assert b.stat("/link").is_link and not b.stat("/plain").is_link


def test_jobs_with_the_same_target_never_run_together(tmp_path):
    """Duplicate pressed twice queues two copies to one name: run together they could leave none."""
    import collections

    running, worst = collections.Counter(), collections.Counter()
    lock = threading.Lock()

    class Watched(E.TransferEngine):
        def _run(self, job, conns):
            with lock:
                running[job.dst] += 1
                worst[job.dst] = max(worst[job.dst], running[job.dst])
                worst["all"] = max(worst["all"], sum(running.values()))
            time.sleep(0.2)
            with lock:
                running[job.dst] -= 1
            job.status = E.DONE

    site = Site(name="s", parallel=4)
    eng = Watched(lambda s: None, workers=4)
    try:
        eng._add([E.Job("relay", site, "/a", dst, dst_site=site) for dst in ("/x", "/x", "/x", "/y")])
        assert eng.wait(20)
    finally:
        eng.shutdown()
    assert worst["/x"] == 1 and all(j.status == E.DONE for j in eng.jobs)
