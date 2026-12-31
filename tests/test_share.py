"""Share links, S3 storage classes and object versions."""
from __future__ import annotations

import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import httpx
import pytest

from blamixfiles.core.backends import open_backend
from blamixfiles.core.backends.webdav import WebDAVBackend
from blamixfiles.core.errors import BackendError
from blamixfiles.core.versions import save_version
from blamixfiles.models import Site
from servers import S3TestServer
from test_cloud import cloud  # noqa: F401 (fixture: (backend, fake) for each cloud drive)


@pytest.fixture
def s3(monkeypatch):
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    with S3TestServer() as srv:
        b = open_backend(Site(protocol="s3", host=srv.endpoint, username="AKIATEST", password="secret"))
        b.mkdir("/data")
        yield b
        b.close()


def put(b, path, data):
    b.upload(io.BytesIO(data), path)


def versioning(b, status="Enabled"):
    b.client.put_bucket_versioning(Bucket="data", VersioningConfiguration={"Status": status})


def test_s3_link_opens_the_file_and_expires(s3):
    put(s3, "/data/a b.txt", b"shared")
    url = s3.share_link("/data/a b.txt", 3600)
    assert httpx.get(url).content == b"shared"
    assert "Expires" in url
    assert s3.share_link("/data/a b.txt")                       # default lifetime
    with pytest.raises(BackendError, match="7 days"):
        s3.share_link("/data/a b.txt", 8 * 86400)
    s3.mkdir("/data/dir")
    with pytest.raises(BackendError, match="single files"):
        s3.share_link("/data/dir")
    with pytest.raises(FileNotFoundError):
        s3.share_link("/data/nope")


def test_s3_storage_class(s3):
    s3.site.s3_storage_class = "STANDARD_IA"
    put(s3, "/data/cold.bin", b"x" * 10)
    assert [e.storage for e in s3.list("/data")] == ["STANDARD_IA"]
    assert s3.stat("/data/cold.bin").storage == "STANDARD_IA"
    s3.site.s3_storage_class = ""
    s3.copy("/data/cold.bin", "/data/copy.bin")                 # a copy keeps the class
    s3.rename("/data/cold.bin", "/data/moved.bin")
    assert {e.name: e.storage for e in s3.list("/data")} == {"copy.bin": "STANDARD_IA", "moved.bin": "STANDARD_IA"}


def test_s3_multipart_storage_class(s3, monkeypatch):
    from blamixfiles.core.backends import s3 as mod
    monkeypatch.setattr(mod, "MULTIPART", 6 * 1024 * 1024)
    monkeypatch.setattr(mod, "PART", 5 * 1024 * 1024)
    s3.site.s3_storage_class = "GLACIER_IR"
    put(s3, "/data/big.bin", b"y" * (7 * 1024 * 1024))
    assert s3.stat("/data/big.bin").storage == "GLACIER_IR"


def test_s3_versions_restore_and_deleted_files(s3, tmp_path):
    versioning(s3)
    put(s3, "/data/dir/f.txt", b"one")
    put(s3, "/data/dir/f.txt", b"two two")
    put(s3, "/data/dir/f.txt.bak", b"other")
    new, old = s3.versions("/data/dir/f.txt")
    assert new.latest and not old.latest and (new.size, old.size) == (7, 3)
    target = tmp_path / "old.txt"
    save_version(s3, "/data/dir/f.txt", old.id, str(target))
    assert target.read_bytes() == b"one"
    s3.restore_version("/data/dir/f.txt", old.id)
    assert s3.read_bytes("/data/dir/f.txt") == b"one"
    assert len(s3.versions("/data/dir/f.txt")) == 3             # nothing was removed

    s3.remove("/data/dir/f.txt")
    assert [e.name for e in s3.deleted_files("/data/dir")] == ["f.txt"]
    gone = s3.versions("/data/dir/f.txt")
    assert gone[0].deleted and gone[0].latest
    s3.restore_version("/data/dir/f.txt", next(v for v in gone if not v.deleted).id)
    assert s3.read_bytes("/data/dir/f.txt") == b"one" and s3.deleted_files("/data/dir") == []


def test_restore_needs_versioning_and_a_failed_download_keeps_the_file(s3, tmp_path):
    put(s3, "/data/f", b"now")
    with pytest.raises(BackendError, match="Versioning isn't switched on"):
        s3.restore_version("/data/f", "null")
    target = tmp_path / "keep"
    target.write_text("mine")
    with pytest.raises((BackendError, FileNotFoundError)):
        save_version(s3, "/data/f", "no-such-version", str(target))
    assert target.read_text() == "mine" and not (tmp_path / "keep.blamixfiles-part").exists()


def test_cloud_share_links(cloud):  # noqa: F811
    proto, fake, site = cloud
    b = open_backend(site)
    b.upload(io.BytesIO(b"hi"), "/f.txt")
    url = b.share_link("/f.txt")
    assert url.startswith("https://") and len(fake.links) == 1
    how = b.caps.extra["share"]
    if b.name == "gdrive":
        assert how == "never" and list(fake.links.values()) == [{"type": "anyone", "role": "reader"}]
        with pytest.raises(BackendError, match="expires"):
            b.share_link("/f.txt", 3600)
    elif b.name == "dropbox":
        assert b.share_link("/f.txt") == url                    # the existing link is reused
        with pytest.raises(BackendError, match="paid"):
            b.share_link("/f.txt", 3600)                        # never a permanent link instead
    else:
        assert b.share_link("/f.txt", 3600) == url
        assert "expirationDateTime" in next(iter(fake.links.values()))


def test_nextcloud_share_link():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            seen.append((self.path, self.headers["OCS-APIRequest"], {k: v[0] for k, v in form.items()}))
            body = json.dumps({"ocs": {"meta": {}, "data": {"url": "https://cloud.example/s/abc"}}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        root = "/sub/remote.php/dav/files/me"
        b = WebDAVBackend(Site(protocol="webdav", host="127.0.0.1", port=server.server_port, remote_dir=root + "/"))
        assert b.caps.extra["share"] == "optional"
        assert "share" not in WebDAVBackend(Site(protocol="webdav", host="h")).caps.extra
        b.http = httpx.Client()
        assert b.share_link(root + "/docs/a.txt", 7 * 86400) == "https://cloud.example/s/abc"
        path, header, form = seen[0]
        assert path == "/sub/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json" and header == "true"
        assert form["path"] == "/docs/a.txt" and form["shareType"] == "3" and form["permissions"] == "1"
        assert len(form["expireDate"]) == 10
        with pytest.raises(BackendError, match="at least 1 day"):
            b.share_link(root + "/docs/a.txt", 60)
        assert len(seen) == 1
        b.close()
    finally:
        server.shutdown()


def test_cli_share_and_versions(s3, monkeypatch, tmp_path, capsys):
    from blamixfiles import cli
    versioning(s3)
    put(s3, "/data/f.txt", b"v1")
    put(s3, "/data/f.txt", b"v2")
    site = s3.site.copy()
    monkeypatch.setattr(cli, "resolve", lambda t: (site, t.split(":", 1)[1]))

    def run(*argv) -> str:
        with pytest.raises(SystemExit) as done:
            cli.main(list(argv))
        assert done.value.code == 0
        return capsys.readouterr().out

    assert run("share", "x:/data/f.txt", "--expires", "2d").startswith(site.host)
    lines = run("versions", "x:/data/f.txt").splitlines()
    assert len(lines) == 2 and "current" in lines[0]
    old = lines[1].split()[-1]
    run("versions", "x:/data/f.txt", "--get", old, str(tmp_path))
    assert (tmp_path / "f.txt").read_bytes() == b"v1"
    run("versions", "x:/data/f.txt", "--restore", old)
    assert s3.read_bytes("/data/f.txt") == b"v1"
    src = tmp_path / "up.txt"
    src.write_text("up")
    run("put", str(src), "x:/data/", "--storage-class", "standard_ia", "-q")
    assert s3.stat("/data/up.txt").storage == "STANDARD_IA"
