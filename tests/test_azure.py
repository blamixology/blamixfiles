"""Azure Blob Storage (against a fake that checks every signature) and Google Cloud Storage
(its S3-compatible endpoint, against moto)."""
from __future__ import annotations

import io
import os

import httpx
import pytest

from blamixfiles.core.backends import azure as mod
from blamixfiles.core.backends import make_backend, open_backend
from blamixfiles.core.errors import BackendError
from blamixfiles.core.vfs import Cancelled
from blamixfiles.models import Site
from cloudfakes import FakeAzure
from servers import ProxyTestServer, S3TestServer


def site_for(fake, **kw):
    kw.setdefault("password", fake.KEY)
    return Site(protocol="azure", host=fake.endpoint, username=fake.ACCOUNT, **kw)


@pytest.fixture
def az():
    with FakeAzure() as fake:
        b = open_backend(site_for(fake))
        b.mkdir("/data")
        yield b, fake
        b.close()


def put(b, path, data):
    b.upload(io.BytesIO(data), path)


def get(b, path, offset=0):
    out = io.BytesIO()
    b.download(path, out, offset=offset)
    return out.getvalue()


def names(b, path):
    return {e.name: e for e in b.list(path)}


ODD = "a b+c&d=e%f#g?h ü.txt"


def test_folders_files_and_odd_names(az):
    b, fake = az
    assert list(names(b, "/")) == ["data"]
    b.mkdir("/data/sub")
    moved = []
    b.upload(io.BytesIO(b"hello"), f"/data/sub/{ODD}", progress=moved.append)
    assert sum(moved) == 5
    assert set(names(b, "/data")) == {"sub"} and names(b, "/data")["sub"].is_dir
    listed = names(b, "/data/sub")
    assert list(listed) == [ODD] and listed[ODD].size == 5 and listed[ODD].mtime
    assert get(b, f"/data/sub/{ODD}") == b"hello"
    assert get(b, f"/data/sub/{ODD}", offset=3) == b"lo"
    assert b.stat("/data/sub").is_dir and not b.stat(f"/data/sub/{ODD}").is_dir
    assert b.stat("/data/nope") is None and b.stat("/nope") is None
    put(b, "/data/empty", b"")
    assert b.stat("/data/empty").size == 0
    assert b.checksum(f"/data/sub/{ODD}")[1] == "5d41402abc4b2a76b9719d911017c592"
    with pytest.raises(FileNotFoundError):
        get(b, "/data/nope")
    with pytest.raises(BackendError, match=r"\.\."):
        b.remove("/data/sub/../empty")


def test_listing_follows_pages(az):
    b, fake = az
    for i in range(7):
        put(b, f"/data/{i}", b"x")
    fake.page = 2
    assert len(b.list("/data")) == 7


def test_copy_rename_and_delete(az):
    b, fake = az
    b.mkdir("/data/d")
    put(b, "/data/d/one", b"1")
    put(b, "/data/d/deep/two", b"2")
    b.copy("/data/d/one", "/data/d/copy")
    b.rename("/data/d/copy", "/data/d/moved")
    assert set(names(b, "/data/d")) == {"one", "moved", "deep"}
    b.rename("/data/d/one", "/data/d/one")                      # onto itself must not delete it
    assert get(b, "/data/d/one") == b"1"
    with pytest.raises(BackendError, match="folders"):
        b.rename("/data/d", "/data/e")
    with pytest.raises(BackendError, match="not empty"):
        b.rmdir("/data/d")
    with pytest.raises(BackendError, match="whole container"):
        b.remove_tree("/data")
    with pytest.raises(BackendError, match="isn't empty"):
        b.rmdir("/data")
    b.remove_tree("/data/d")
    assert b.list("/data") == []
    b.rmdir("/data")
    assert b.list("/") == []


def test_slow_copy_is_waited_for(az):
    b, fake = az
    put(b, "/data/one", b"1")
    fake.pending_copies = 2
    ticks = []
    b.copy("/data/one", "/data/two", tick=lambda: ticks.append(1))
    assert ticks and fake.pending_copies == 0


def test_big_upload_resumes_from_its_blocks(az, monkeypatch):
    b, fake = az
    monkeypatch.setattr(mod, "SINGLE", 100_000)
    monkeypatch.setattr(mod, "PART", 100_000)
    monkeypatch.setattr(mod, "MB", 100_000)
    data = os.urandom(450_000)

    def interrupted(path, after):
        # one block at a time: in parallel, which of them arrive before the failure is down to luck
        with monkeypatch.context() as m:
            m.setattr(mod, "PARALLEL", 1)
            fake.fail_after_blocks = after
            with pytest.raises(PermissionError):
                put(b, path, data)
        fake.fail_after_blocks, fake.block_puts = None, []

    interrupted("/data/big", 2)
    assert b.stat("/data/big") is None

    class Progress:
        sent = skipped = 0

        def __call__(self, n):
            self.sent += n

        def skip(self, n):
            self.skipped += n
    p = Progress()
    b.upload(io.BytesIO(data), "/data/big", progress=p)
    assert get(b, "/data/big") == data
    assert len(fake.block_puts) == 3 and (p.sent, p.skipped) == (250_000, 200_000)

    changed = os.urandom(100_000) + data[100_000:]              # only what differs is sent again
    fake.block_puts = []
    interrupted("/data/again", 3)
    put(b, "/data/again", changed)
    assert get(b, "/data/again") == changed and len(fake.block_puts) == 3


def test_cancelled_upload_stores_nothing(az):
    b, _ = az

    def stop(n):
        raise Cancelled()
    with pytest.raises(Cancelled):
        b.upload(io.BytesIO(os.urandom(600_000)), "/data/half", progress=stop)
    assert b.stat("/data/half") is None


def test_access_tier(az):
    b, _ = az
    b.site.s3_storage_class = "COOL"                            # the service wants "Cool"
    put(b, "/data/cold", b"x")
    b.site.s3_storage_class = ""
    b.copy("/data/cold", "/data/copy")
    assert {e.name: e.storage for e in b.list("/data")} == {"cold": "Cool", "copy": "Cool"}


def test_share_link(az):
    b, _ = az
    put(b, f"/data/{ODD}", b"shared")
    url = b.share_link(f"/data/{ODD}", 3600)
    assert httpx.get(url).content == b"shared"
    assert httpx.get(url.replace("sp=r", "sp=rw")).status_code == 403
    with pytest.raises(BackendError, match="7 days"):
        b.share_link(f"/data/{ODD}", 8 * 86400)
    b.mkdir("/data/dir")
    with pytest.raises(BackendError, match="single files"):
        b.share_link("/data/dir")


def test_versions_restore_and_deleted_files(az):
    b, fake = az
    fake.versioning = True
    put(b, "/data/f", b"first")
    put(b, "/data/f", b"second")
    put(b, "/data/fx", b"other")
    new, old = b.versions("/data/f")
    assert new.latest and not old.latest and old.size == 5
    out = io.BytesIO()
    b.download_version("/data/f", old.id, out)
    assert out.getvalue() == b"first"
    b.restore_version("/data/f", old.id)
    assert get(b, "/data/f") == b"first" and len(b.versions("/data/f")) == 3
    b.remove("/data/f")
    assert [e.name for e in b.deleted_files("/data")] == ["f"]
    b.restore_version("/data/f", b.versions("/data/f")[0].id)
    assert get(b, "/data/f") == b"first" and b.deleted_files("/data") == []


def test_restore_is_refused_when_it_would_destroy_the_current_file(az):
    b, fake = az
    fake.versioning = True
    put(b, "/data/f", b"first")
    old = b.versions("/data/f")[0]
    fake.versioning = False
    put(b, "/data/f", b"unsaved")
    with pytest.raises(BackendError, match="for good"):
        b.restore_version("/data/f", old.id)
    assert get(b, "/data/f") == b"unsaved"


def test_sas_login(az):
    _, fake = az
    b = open_backend(site_for(fake, password="?" + fake.SAS, remote_dir="data"))
    put(b, "/data/f", b"via sas")
    b.copy("/data/f", "/data/g")
    assert get(b, "/data/g") == b"via sas" and "share" not in b.caps.extra
    with pytest.raises(BackendError, match="account key"):
        b.share_link("/data/f")
    b.close()


def test_wrong_key_and_not_a_key(az):
    _, fake = az
    with pytest.raises(BackendError, match="Login failed"):
        open_backend(site_for(fake, password="d3Jvbmc="))
    with pytest.raises(BackendError, match="account key or a SAS"):
        open_backend(site_for(fake, password="not base64!"))


def test_through_the_proxy(az):
    _, fake = az
    with ProxyTestServer() as srv:
        b = open_backend(site_for(fake, proxy=f"socks5://127.0.0.1:{srv.port}"))
        put(b, "/data/p", b"proxied")
        assert get(b, "/data/p") == b"proxied"
        b.close()
        assert ("127.0.0.1", fake.port) in srv.seen


def test_default_endpoint_and_address():
    b = make_backend(Site(protocol="azure", username="acct", password="d3Jvbmc="))
    assert b.site.address == "azure://acct"
    s, path = Site.from_url("azure://acct@acct.blob.core.windows.net/box/dir")
    assert (s.protocol, s.username, s.auth, path) == ("azure", "acct", "ask", "/box/dir")


# ------------------------------------------------------------------ Google Cloud Storage
@pytest.fixture
def gcs(monkeypatch):
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    with S3TestServer() as srv:
        b = open_backend(Site(protocol="gcs", host=srv.endpoint, username="GOOGTEST", password="secret"))
        b.mkdir("/data")
        yield b
        b.close()


def test_gcs_uses_the_s3_endpoint(gcs):
    put(gcs, "/data/d/f", b"hello")
    gcs.copy("/data/d/f", "/data/d/g")
    assert get(gcs, "/data/d/g") == b"hello"
    assert httpx.get(gcs.share_link("/data/d/f", 60)).content == b"hello"
    gcs.remove_tree("/data/d")
    assert gcs.list("/data") == []
    config = gcs.client.meta.config
    assert config.request_checksum_calculation == "when_required"
    assert "versions" not in gcs.caps.extra
    with pytest.raises(BackendError, match="doesn't keep"):
        gcs.versions("/data/d/f")


def test_gcs_default_endpoint(monkeypatch):
    from blamixfiles.core.backends.s3 import S3Backend
    assert Site(protocol="gcs", username="GOOG").address == "gcs://GOOG@storage.googleapis.com"
    seen = {}

    def client(*a, **kw):
        seen.update(kw)
        raise RuntimeError("stop here")
    import boto3
    monkeypatch.setattr(boto3, "client", client)
    with pytest.raises(RuntimeError):
        make_backend(Site(protocol="gcs", username="GOOG", password="x")).connect()
    assert seen["endpoint_url"] == "https://storage.googleapis.com"
    assert S3Backend.default_host == ""
