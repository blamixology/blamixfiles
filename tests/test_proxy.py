"""Connecting through a SOCKS5 or HTTP proxy. `hidden.test` resolves only inside the proxy."""
from __future__ import annotations

import io
import socket

import httpx
import pytest

from blamixfiles.core import proxy
from blamixfiles.core.backends import open_backend
from blamixfiles.core.errors import BackendError
from blamixfiles.models import Site
from servers import (PASSWORD, USER, FTPTestServer, ProxyTestServer, S3TestServer, SFTPTestServer,
                     WebDAVTestServer)
from test_backends import connect

HIDDEN = ProxyTestServer.HIDDEN


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BLAMIXFILES_HOME", str(tmp_path / "home"))
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture(params=[("socks5", ""), ("socks5", "secret pw"), ("http", ""), ("http", "p@ss:word")],
                ids=["socks5", "socks5-login", "http", "http-login"])
def through(request):
    kind, password = request.param
    user = "me" if password else ""
    with ProxyTestServer(user, password) as srv:
        yield srv, dict(proxy=f"{kind}://127.0.0.1:{srv.port}", proxy_user=user, proxy_password=password)


@pytest.mark.parametrize("proto", ["sftp", "ftp", "ftps", "webdav", "webdavs"])
def test_list_and_transfer_through_the_proxy(through, proto, tmp_path):
    srv, settings = through
    root = tmp_path / "srv"
    root.mkdir()
    (root / "hello.txt").write_text("hello")
    Server = {"sftp": SFTPTestServer, "ftp": FTPTestServer, "ftps": FTPTestServer,
              "webdav": WebDAVTestServer, "webdavs": WebDAVTestServer}[proto]
    kw = {"tls": True, "certdir": tmp_path} if proto in ("ftps", "webdavs") else {}
    with Server(root, **kw) as server:
        site = Site(protocol=proto, host=HIDDEN, port=server.port, username=USER, password=PASSWORD, **settings)
        with pytest.raises(OSError):
            socket.getaddrinfo(HIDDEN, server.port)          # there is no direct way there
        b = connect(site)
        assert "hello.txt" in [e.name for e in b.list("/")]
        out = io.BytesIO()
        b.download("/hello.txt", out)
        assert out.getvalue() == b"hello"
        b.upload(io.BytesIO(b"back"), "/up.txt")
        assert (root / "up.txt").read_bytes() == b"back"
        b.close()
    assert (HIDDEN, server.port) in srv.seen
    if proto.startswith("ftp"):
        assert any(port != server.port for _, port in srv.seen)      # the data connections too


def test_s3_through_the_proxy(through):
    srv, settings = through
    with S3TestServer() as s3:
        # (moto reads a made-up host name as a bucket; a set proxy is used for loopback addresses too)
        site = Site(protocol="s3", host=f"http://127.0.0.1:{s3.port}", username="AKIATEST", password="secret",
                    **settings)
        b = open_backend(site)
        b.mkdir("/bucket")
        b.upload(io.BytesIO(b"data"), "/bucket/a.txt")
        assert [e.name for e in b.list("/bucket")] == ["a.txt"]
        b.close()
    assert ("127.0.0.1", s3.port) in srv.seen


def test_jump_host_is_reached_through_the_proxy(tmp_path, monkeypatch):
    from blamixfiles.core import ssh
    root = tmp_path / "srv"
    root.mkdir()
    with ProxyTestServer() as srv, SFTPTestServer(root) as jump_srv, SFTPTestServer(root) as inner:
        jump = Site(protocol="sftp", host=HIDDEN, port=jump_srv.port, username=USER, password=PASSWORD)
        site = Site(protocol="sftp", host="127.0.0.1", port=inner.port, username=USER, password=PASSWORD,
                    jump_id=jump.id, proxy=f"socks5://127.0.0.1:{srv.port}")
        monkeypatch.setattr(ssh, "_resolve_site", lambda i: jump if i == jump.id else None)
        for _ in range(2):                      # trust each host key in turn
            try:
                open_backend(site).close()
            except ssh.UnknownHostKey as e:
                ssh.trust_host_key(e.host_id, e.key)
        open_backend(site).close()
        assert (HIDDEN, jump_srv.port) in srv.seen and jump.proxy == ""


def test_wrong_login_and_missing_proxy(tmp_path):
    with ProxyTestServer("me", "right") as srv:
        for kind in ("socks5", "http"):
            p = proxy.parse(f"{kind}://127.0.0.1:{srv.port}", "me", "wrong")
            with pytest.raises(proxy.ProxyRefused, match="password"):
                proxy.open_socket(p, HIDDEN, 22)
    free = socket.create_server(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()
    site = Site(protocol="ftp", host="127.0.0.1", port=21, proxy=f"socks5://127.0.0.1:{port}")
    with pytest.raises(ConnectionError, match="proxy"):          # no falling back to a direct connection
        open_backend(site)


def test_the_forwarder_is_only_for_this_program():
    with ProxyTestServer() as srv:
        site = Site(host=HIDDEN, proxy=f"socks5://127.0.0.1:{srv.port}")
        url = proxy.http_url(site, HIDDEN)
        address = url.rsplit("@", 1)[1]
        r = httpx.get("http://example.invalid/", proxy=f"http://{address}")
        assert r.status_code == 407 and srv.seen == []


def test_settings(monkeypatch):
    site = Site(host="h", proxy="system")
    monkeypatch.setattr(proxy.urllib.request, "getproxies", lambda: {"https": "https://corp:3128"})
    monkeypatch.setattr(proxy.urllib.request, "proxy_bypass", lambda host: host.endswith(".lan"))
    assert proxy.for_site(site, "example.com") == proxy.Proxy("http", "corp", 3128)
    assert proxy.for_site(site, "nas.lan") is None and proxy.for_site(site, "127.0.0.1") is None
    assert proxy.for_site(Site(host="h"), "example.com") is None
    assert proxy.parse("socks5://u:p%40ss@h") == proxy.Proxy("socks5", "h", 1080, "u", "p@ss")
    for bad in ("ftp://h:1", "socks4://h:1", "http://", "h:notaport"):
        with pytest.raises(BackendError):
            proxy.parse(bad)
    with pytest.raises(BackendError, match="SMB"):
        open_backend(Site(protocol="smb", host="nas", remote_dir="/share", proxy="socks5://h:1"))
