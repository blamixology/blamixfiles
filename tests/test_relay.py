"""Server-to-server copies: streamed through memory, limited like other transfers, and verified."""
from __future__ import annotations

import io
import os
import tempfile
import threading
import time

import pytest

from blamixfiles.core import engine as E
from blamixfiles.core import pipe as P
from blamixfiles.core.backends import open_backend
from blamixfiles.core.backends.local import LocalBackend
from blamixfiles.models import Site
from servers import PASSWORD, USER, FTPTestServer, SFTPTestServer, WebDAVTestServer
from test_backends import connect


def relay(connector, src_site, dst_site, src_path: str, dst_dir: str, dst_join=None, **kw):
    b = connector(src_site)
    entry = b.stat(src_path)
    b.close()
    eng = E.TransferEngine(connector, workers=1, policy="overwrite", **kw)
    job = eng.relay(src_site, entry, dst_site, dst_dir, dst_join=dst_join)
    assert eng.wait(60)
    eng.shutdown()
    return job


@pytest.fixture
def no_temp_file(monkeypatch):
    def refuse(*a, **kw):
        raise AssertionError("a temporary file was used")
    monkeypatch.setattr(tempfile, "TemporaryFile", refuse)


def local_pair(tmp_path, data: bytes, dst=LocalBackend):
    """Two "servers" that are folders here (different sites, so the data passes through)."""
    one, two = Site(host="one"), Site(host="two")
    (tmp_path / "out").mkdir()
    (tmp_path / "f.bin").write_bytes(data)
    return (lambda s: dst() if s.id == two.id else LocalBackend()), one, two


def test_large_relay_uses_no_temp_file_and_verifies(tmp_path, no_temp_file):
    block = os.urandom(1024 * 1024)
    connector, one, two = local_pair(tmp_path, block * 200)
    job = relay(connector, one, two, str(tmp_path / "f.bin"), str(tmp_path / "out"), os.path.join, verify=True)
    assert job.status == E.DONE and job.verified == "sha256" and job.done == job.size == 200 * len(block)
    assert (tmp_path / "out" / "f.bin").read_bytes() == block * 200
    assert os.listdir(tmp_path / "out") == ["f.bin"]


class _Lies(LocalBackend):
    def checksum(self, path, algos=("sha256", "md5")):
        return "sha256", "0" * 64


class _UploadBreaks(LocalBackend):
    def upload(self, fp, path, offset=0, progress=None):
        with open(path, "wb") as f:
            f.write(fp.read(1000))
        raise PermissionError(13, "disk says no", path)


@pytest.mark.parametrize("dst,message", [(_Lies, "Checksum mismatch"), (_UploadBreaks, "Permission denied")])
def test_a_bad_relay_leaves_the_old_file(tmp_path, dst, message):
    connector, one, two = local_pair(tmp_path, os.urandom(9 * 1024 * 1024), dst)
    (tmp_path / "out" / "f.bin").write_text("old")
    job = relay(connector, one, two, str(tmp_path / "f.bin"), str(tmp_path / "out"), os.path.join, verify=True)
    assert job.status == E.FAILED and message in job.error
    assert (tmp_path / "out" / "f.bin").read_text() == "old" and os.listdir(tmp_path / "out") == ["f.bin"]


def test_a_broken_download_is_never_uploaded_as_finished(tmp_path, monkeypatch):
    connector, one, two = local_pair(tmp_path, b"x" * 100_000)

    class Breaks(LocalBackend):
        def download(self, path, fp, offset=0, progress=None):
            fp.write(b"x" * 5000)
            raise PermissionError(13, "read failed", path)
    two_connector = connector
    connector = lambda s: Breaks() if s.id == one.id else two_connector(s)       # noqa: E731
    (tmp_path / "out" / "f.bin").write_text("old")
    job = relay(connector, one, two, str(tmp_path / "f.bin"), str(tmp_path / "out"), os.path.join)
    assert job.status == E.FAILED and "Permission denied" in job.error
    assert (tmp_path / "out" / "f.bin").read_text() == "old" and os.listdir(tmp_path / "out") == ["f.bin"]
    assert not [t for t in threading.enumerate() if t.name == "relay-download"]


@pytest.mark.parametrize("limited", ["limit_down_kb", "limit_up_kb"])
def test_relay_respects_the_sites_speed_limit(tmp_path, limited):
    connector, one, two = local_pair(tmp_path, b"x" * 1_500_000)
    setattr(one if limited == "limit_down_kb" else two, limited, 400)
    started = time.monotonic()
    job = relay(connector, one, two, str(tmp_path / "f.bin"), str(tmp_path / "out"), os.path.join)
    assert job.status == E.DONE and time.monotonic() - started > 2.0


def test_pipe_reads_whole_amounts():
    pipe = P.Pipe(limit=10)                          # smaller than what is asked for
    t = threading.Thread(target=lambda: ([pipe.write(b"abc") for _ in range(20)], pipe.finish()))
    t.start()
    assert [len(pipe.read(25)) for _ in range(4)] == [25, 25, 10, 0]
    t.join()


@pytest.mark.parametrize("kind", ["sftp", "ftp", "webdav"])
def test_relay_between_two_servers(tmp_path, kind, monkeypatch):
    server = {"sftp": SFTPTestServer, "ftp": FTPTestServer, "webdav": WebDAVTestServer}[kind]
    temp_files = []
    real = tempfile.TemporaryFile

    def counted(*a, **kw):
        if str(kw.get("prefix", "")).startswith("blamixfiles-relay"):
            temp_files.append(1)
        return real(*a, **kw)
    monkeypatch.setattr(tempfile, "TemporaryFile", counted)
    data = os.urandom(9 * 1024 * 1024 + 123)         # more than the pipe and one read window hold
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "big.bin").write_bytes(data)
    # one test server with two saved sites (two pyftpdlib servers in one process share an event loop)
    with server(tmp_path) as srv:
        sites = [Site(protocol=kind, host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
                 for _ in range(2)]
        connect(sites[0]).close()                    # trust the host key / certificate
        connect(sites[1]).close()
        job = relay(open_backend, sites[0], sites[1], "/a/big.bin", "/b", verify=True)
    assert job.status == E.DONE, job.error
    assert job.verified == "unsupported"             # these test servers can't hash
    assert (tmp_path / "b" / "big.bin").read_bytes() == data and os.listdir(tmp_path / "b") == ["big.bin"]
    assert len(temp_files) == (1 if kind == "webdav" else 0)      # WebDAV needs the size up front


def test_bounded_sftp_download(tmp_path):
    data = os.urandom(9 * 1024 * 1024 + 7)
    (tmp_path / "big.bin").write_bytes(data)
    with SFTPTestServer(tmp_path) as srv:
        b = connect(Site(protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD))
        b.bounded_reads = True
        for offset in (0, 5_000_000):
            out = io.BytesIO()
            b.download("/big.bin", out, offset)
            assert out.getvalue() == data[offset:]
        b.close()


def test_relay_to_dropbox_streams(tmp_path, monkeypatch, no_temp_file):
    import json

    from blamixfiles.core.backends import dropbox as DB
    from cloudfakes import FakeDropbox
    monkeypatch.setattr(DB, "SINGLE_LIMIT", 100_000)
    monkeypatch.setattr(DB, "CHUNK", 64 * 1024)
    data = os.urandom(6 * 1024 * 1024 + 11)
    (tmp_path / "f.bin").write_bytes(data)
    with FakeDropbox() as fake:
        monkeypatch.setenv("BLAMIXFILES_DROPBOX_API", fake.base)
        monkeypatch.setenv("BLAMIXFILES_DROPBOX_CONTENT", fake.base)
        monkeypatch.setenv("BLAMIXFILES_OAUTH_DROPBOX_TOKEN", fake.base + "/token")
        monkeypatch.setenv("BLAMIXFILES_DROPBOX_CLIENT_ID", "test-client")
        monkeypatch.setenv("BLAMIXFILES_DROPBOX_CLIENT_SECRET", "test-secret")
        dbx = Site(protocol="dropbox", oauth_token=json.dumps(
            {"access_token": "tok-0", "refresh_token": "refresh-0", "expires_at": time.time() + 3600}))
        here = Site(host="one")
        job = relay(lambda s: open_backend(s) if s.id == dbx.id else LocalBackend(), here, dbx,
                    str(tmp_path / "f.bin"), "/")
        assert job.status == E.DONE, job.error
        assert fake.find("/f.bin").data == data
