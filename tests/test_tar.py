"""Folders of many small files sent over SSH as one tar stream."""
from __future__ import annotations

import io
import os
import tarfile

import pytest

from blamixfiles.core import engine as E
from blamixfiles.core import tarstream as T
from blamixfiles.core.backends import open_backend
from blamixfiles.core.partial import is_part
from blamixfiles.models import Site
from servers import PASSWORD, USER, SFTPTestServer
from test_backends import connect


def make_tree(root):
    (root / "sub" / "deeper").mkdir(parents=True)
    (root / "empty").mkdir()
    for i in range(60):
        (root / "sub" / f"f{i:02}.txt").write_text(f"file {i}")
    (root / "sub" / "deeper" / "naïve name.txt").write_text("ü")
    (root / "-dash").write_bytes(b"")
    (root / "big.bin").write_bytes(os.urandom(T.SMALL + 10))
    os.utime(root / "sub" / "f07.txt", (1_600_000_000, 1_600_000_000))


def tree(root):
    return {p.relative_to(root).as_posix(): (None if p.is_dir() else p.read_bytes()) for p in root.rglob("*")}


def run(site, b, direction: str, source: str, target_dir: str, **kw):
    eng = E.TransferEngine(open_backend, workers=2, policy="overwrite", **kw)
    if direction == "upload":
        eng.upload(site, source, target_dir)
    else:
        eng.download(site, b.stat(source), target_dir)
    assert eng.wait(30)
    eng.shutdown()
    return list(eng.jobs)


@pytest.fixture
def ssh_server(tmp_path, request):
    root = tmp_path / "srv"
    root.mkdir()
    with SFTPTestServer(root, shell=getattr(request, "param", True)) as srv:
        site = Site(protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD,
                    tar_small_files=True)
        b = connect(site)
        yield site, b, root, srv
        b.close()


def commands(srv):
    return [c for i in srv.ifaces for c in i.commands]


def test_upload_and_download_as_one_stream(ssh_server, tmp_path):
    site, b, root, srv = ssh_server
    src = tmp_path / "site"
    src.mkdir()
    make_tree(src)
    jobs = run(site, b, "upload", str(src), "/")
    assert not [j.error for j in jobs if j.status != E.DONE]
    assert [j.name for j in jobs] == ["site", "big.bin"]          # only the big file went on its own
    assert any(c.endswith("tar -xf - 2>/dev/null") for c in commands(srv))
    assert tree(root / "site") == tree(src) and not [p for p in root.iterdir() if is_part(p.name)]
    assert (root / "site" / "sub" / "f07.txt").stat().st_mtime == 1_600_000_000

    out = tmp_path / "back"
    out.mkdir()
    jobs = run(site, b, "download", "/site", str(out))
    assert not [j.error for j in jobs if j.status != E.DONE]
    assert len(jobs) == 2 and tree(out / "site") == tree(src)
    assert any("tar -cf - -T -" in c for c in commands(srv))
    assert (out / "site" / "sub" / "f07.txt").stat().st_mtime == 1_600_000_000
    assert os.listdir(out) == ["site"]


def test_an_existing_folder_is_done_file_by_file(ssh_server, tmp_path):
    site, b, root, srv = ssh_server
    src = tmp_path / "site"
    src.mkdir()
    make_tree(src)
    (root / "site" / "sub").mkdir(parents=True)
    (root / "site" / "sub" / "keep.txt").write_text("stays")
    jobs = run(site, b, "upload", str(src), "/")
    assert len(jobs) > 60 and (root / "site" / "sub" / "keep.txt").read_text() == "stays"
    assert not any("tar -xf" in c for c in commands(srv))


@pytest.mark.parametrize("ssh_server", [False], indirect=True)
def test_without_a_shell_it_falls_back(ssh_server, tmp_path):
    site, b, root, _ = ssh_server
    src = tmp_path / "site"
    src.mkdir()
    make_tree(src)
    jobs = run(site, b, "upload", str(src), "/")
    assert not [j.error for j in jobs if j.status != E.DONE] and len(jobs) > 60
    assert tree(root / "site") == tree(src)


def test_off_by_default_and_with_checksums(ssh_server, tmp_path):
    site, b, root, srv = ssh_server
    assert Site().tar_small_files is False
    src = tmp_path / "site"
    src.mkdir()
    make_tree(src)
    run(site, b, "upload", str(src), "/", verify=True)
    assert not commands(srv) or not any("tar" in c for c in commands(srv))


def test_a_cancelled_stream_leaves_nothing(ssh_server, tmp_path):
    site, b, root, _ = ssh_server
    src = tmp_path / "site"
    src.mkdir()
    make_tree(src)
    sent = []

    def cancel_after_some(n):
        sent.append(n)
        if len(sent) > 10:
            raise E.Cancelled()
    with pytest.raises(E.Cancelled):
        T.upload(b, str(src), "/site", True, lambda n: None, cancel_after_some, lambda: None)
    assert os.listdir(root) == []


def test_a_download_takes_only_what_was_asked_for(ssh_server, tmp_path, monkeypatch):
    """A server that answers with other names, links or sizes can't write anything here."""
    site, b, root, _ = ssh_server
    (root / "d").mkdir()
    for i in range(60):
        (root / "d" / f"f{i:02}").write_text("good")
    evil = io.BytesIO()
    with tarfile.open(fileobj=evil, mode="w") as tar:
        for name, data in (("../outside", b"x"), ("/abs", b"x"), ("./f00", b"good"), ("./f01", b"too long")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo("./f02")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(link)

    class Fake:
        def __init__(self):
            self.data = io.BytesIO(evil.getvalue())

        def settimeout(self, t):
            pass

        def send(self, data):
            return len(data)

        def recv(self, n):
            return self.data.read(n)

        def shutdown_write(self):
            pass

        def close(self):
            pass
    monkeypatch.setattr(b, "command", lambda line: Fake())
    monkeypatch.setattr(T, "has_tar", lambda *a: True)
    out = tmp_path / "out"
    out.mkdir()
    left = T.download(b, "/d", str(out / "d"), True, E.safe_local_name, lambda n: None, lambda n: None,
                      lambda: None)
    assert os.listdir(out / "d") == ["f00"] and os.listdir(out) == ["d"]
    assert len(left) == 59 and not (tmp_path / "outside").exists()


def test_scp_reads_output_that_follows_the_exit_status(monkeypatch):
    """OpenSSH may report a command's exit status before its output has all arrived."""
    from blamixfiles.core.backends.scp import SCPBackend

    class Late:
        closed = False

        def __init__(self):
            self.polls, self.data, self.eof_received = 0, b"", 0
            self.status_event = type("E", (), {"wait": lambda s, t: None})()

        def recv_ready(self):
            self.polls += 1
            if self.polls == 4:                       # the output turns up after the status
                self.data, self.eof_received = b"all of it\n", 1
            return bool(self.data)

        def recv(self, n):
            out, self.data = self.data, b""
            return out

        def recv_stderr_ready(self):
            return False

        def exit_status_ready(self):
            return True

        def recv_exit_status(self):
            return 0

        def close(self):
            pass
    b = SCPBackend(Site(protocol="scp"))
    monkeypatch.setattr(b, "_channel", lambda line: Late())
    assert b.run("ls") == (0, "all of it\n", "")
