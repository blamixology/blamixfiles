"""Copies within one server are done by the server: no file data passes through this computer."""
from __future__ import annotations

import io
import json
import os
import time

import pytest

from blamixfiles.core import engine as E
from blamixfiles.core.backends import open_backend
from blamixfiles.core.backends.local import LocalBackend
from blamixfiles.models import Site
from cloudfakes import FakeDrive, FakeDropbox, FakeOneDrive
from servers import PASSWORD, USER, SFTPTestServer, WebDAVTestServer
from test_backends import connect

DATA = os.urandom(200_000)


def engine(moved: list):
    """An engine whose connections note every download and upload."""
    def connector(site):
        b = open_backend(site)
        for name in ("download", "upload"):
            real = getattr(b, name)

            def spy(*a, _real=real, _name=name, **kw):
                moved.append(_name)
                return _real(*a, **kw)
            setattr(b, name, spy)
        return b
    return E.TransferEngine(connector, workers=2, policy="overwrite")


def run(site, b, root: str):
    """Put a folder on the server, copy it next to itself twice; returns what went through here."""
    src, out = root + "/src", root + "/out"
    for folder in (src, src + "/sub", out):
        b.mkdir(folder)
    b.upload(io.BytesIO(DATA), src + "/big.bin")
    b.upload(io.BytesIO(b"one"), src + "/sub/a.txt")
    moved: list = []
    eng = engine(moved)
    for _ in range(2):                                   # the second time over existing files
        eng.relay(site, b.stat(src), site, out)
        assert eng.wait(30)
        assert not [j.error for j in eng.jobs if j.status != E.DONE]
    eng.shutdown()
    assert b.read_bytes(out + "/src/big.bin") == DATA and b.read_bytes(out + "/src/sub/a.txt") == b"one"
    assert sorted(e.name for e in b.list(out + "/src")) == ["big.bin", "sub"]     # no part files left
    assert [e.name for e in b.list(out + "/src/sub")] == ["a.txt"]
    return moved


def test_sftp_with_a_shell_copies_there(tmp_path):
    with SFTPTestServer(tmp_path, shell=True) as srv:
        site = Site(protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
        b = connect(site)
        assert run(site, b, "") == []
        assert sum(len(i.commands) for i in srv.ifaces) == 4
        b.close()


def test_sftp_without_a_shell_falls_back(tmp_path):
    with SFTPTestServer(tmp_path) as srv:
        site = Site(protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
        b = connect(site)
        assert sorted(run(site, b, "")) == ["download"] * 4 + ["upload"] * 4
        b.close()


def test_webdav_copies_there(tmp_path):
    with WebDAVTestServer(tmp_path) as srv:
        site = Site(protocol="webdav", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
        b = connect(site)
        assert run(site, b, "") == []
        b.close()


@pytest.mark.parametrize("limit", [5 * 1024 ** 3, 100_000], ids=["one call", "in parts"])
def test_s3_copies_there(monkeypatch, limit):
    pytest.importorskip("boto3")
    pytest.importorskip("moto")
    from blamixfiles.core.backends import s3
    from servers import S3TestServer
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setattr(s3, "COPY_LIMIT", limit)
    with S3TestServer() as srv:
        site = Site(protocol="s3", host=srv.endpoint, username="AKIATEST", password="secret")
        b = open_backend(site)
        b.mkdir("/bucket")
        assert run(site, b, "/bucket") == []
        b.close()


@pytest.mark.parametrize("fake_class", [FakeDrive, FakeDropbox, FakeOneDrive])
def test_cloud_drives_copy_there(monkeypatch, fake_class):
    proto = {FakeDrive: "gdrive", FakeDropbox: "dropbox", FakeOneDrive: "onedrive"}[fake_class]
    with fake_class() as fake:
        key = proto.upper()
        monkeypatch.setenv(f"BLAMIXFILES_{key}_API", fake.base)
        monkeypatch.setenv("BLAMIXFILES_DROPBOX_CONTENT", fake.base)
        monkeypatch.setenv(f"BLAMIXFILES_OAUTH_{key}_TOKEN", fake.base + "/token")
        monkeypatch.setenv(f"BLAMIXFILES_{key}_CLIENT_ID", "test-client")
        monkeypatch.setenv(f"BLAMIXFILES_{key}_CLIENT_SECRET", "test-secret")
        site = Site(name=proto, protocol=proto, oauth_token=json.dumps(
            {"access_token": "tok-0", "refresh_token": "refresh-0", "expires_at": time.time() + 3600}))
        b = open_backend(site)
        assert run(site, b, "") == []
        b.close()


def test_local_copy_and_guards(tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f.txt").write_text("x")
    site, b = Site(host="x"), LocalBackend()
    eng = E.TransferEngine(lambda s: LocalBackend(), workers=1)
    folder = b.stat(str(tmp_path / "d"))
    eng.relay(site, folder, site, str(tmp_path / "d"), dst_join=os.path.join)        # into itself
    eng.relay(site, b.stat(str(tmp_path / "d" / "f.txt")), site, str(tmp_path / "d"), dst_join=os.path.join)
    eng.relay(site, folder, site, str(tmp_path), dst_join=os.path.join, name="d copy", policy="skip")
    assert eng.wait(20)
    jobs = list(eng.jobs)
    assert jobs[0].status == E.FAILED and "itself" in jobs[0].error
    assert jobs[1].status == E.SKIPPED
    assert (tmp_path / "d copy" / "f.txt").read_text() == "x" and (tmp_path / "d" / "f.txt").read_text() == "x"
    eng.shutdown()
