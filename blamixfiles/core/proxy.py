"""Connecting through a SOCKS5 or HTTP (CONNECT) proxy, per site.

`site.proxy` is "" (none set), "system" (this computer's settings), "socks5://host:port" or
"http://host:port"; the login is in `site.proxy_user` / `site.proxy_password`. Names are
resolved by the proxy. When a proxy is set there is no falling back to a direct connection.

SSH and FTP ask for a ready socket (connect()). The HTTP libraries (httpx, boto3) get the
proxy's address (http_url()); they don't all speak SOCKS, so for that they get a small forwarder
inside this process instead, which only accepts requests carrying its own random password."""
from __future__ import annotations

import base64
import ipaddress
import secrets
import socket
import struct
import threading
import urllib.request
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

from .vfs import BackendError

SYSTEM = "system"
_DEFAULT_PORT = {"socks5": 1080, "http": 8080}


class ProxyError(ConnectionError):
    """The proxy couldn't be reached, or couldn't reach the server (worth retrying)."""


class ProxyRefused(BackendError):
    """The proxy refused the login or the request (retrying won't help)."""


@dataclass(frozen=True)
class Proxy:
    kind: str           # socks5 | http
    host: str
    port: int
    user: str = ""
    password: str = ""

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"


def parse(url: str, user: str = "", password: str = "", system: bool = False) -> Proxy:
    """'socks5://host:1080', 'http://user:pw@host:3128', 'host:3128' (= http)."""
    text = url.strip()
    parts = urlsplit(text if "://" in text else "http://" + text)
    scheme = {"socks5": "socks5", "socks5h": "socks5", "socks": "socks5", "http": "http"}.get(parts.scheme)
    if system and parts.scheme == "https":
        scheme = "http"                 # Windows lists a plain proxy this way
    try:
        port = parts.port
    except ValueError:
        port = -1
    if not scheme or not parts.hostname or port == -1:
        raise BackendError(f"Not a proxy address: '{text}' (use socks5://host:port or http://host:port)")
    return Proxy(scheme, parts.hostname, port or _DEFAULT_PORT[scheme],
                 user or unquote(parts.username or ""), password or unquote(parts.password or ""))


def _loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def for_site(site, host: str) -> Proxy | None:
    """The proxy to reach `host` with, or None to connect directly."""
    setting = (getattr(site, "proxy", "") or "").strip()
    if not setting:
        return None
    user, password = getattr(site, "proxy_user", ""), getattr(site, "proxy_password", "")
    if setting != SYSTEM:
        return parse(setting, user, password)
    if _loopback(host) or urllib.request.proxy_bypass(host):
        return None
    found = urllib.request.getproxies()
    url = next((found[k] for k in ("socks", "https", "all", "http") if found.get(k)), "")
    return parse(url, user, password, system=True) if url else None


# ------------------------------------------------------------------ the two protocols
def _read(sock: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise ProxyError("The proxy closed the connection")
        data += chunk
    return data


def _socks5(sock: socket.socket, p: Proxy, host: str, port: int) -> None:
    sock.sendall(b"\x05\x02\x00\x02" if p.user else b"\x05\x01\x00")
    version, method = _read(sock, 2)
    if version != 5:
        raise ProxyError(f"{p.address} is not a SOCKS5 proxy")
    if method == 2 and p.user:
        user, password = p.user.encode(), p.password.encode()
        if len(user) > 255 or len(password) > 255:
            raise ProxyRefused("The proxy login is too long for SOCKS5")
        sock.sendall(bytes((1, len(user))) + user + bytes((len(password),)) + password)
        if _read(sock, 2)[1] != 0:
            raise ProxyRefused("The proxy refused the user name or password")
    elif method != 0:
        raise ProxyRefused("The proxy needs a login" if not p.user else "The proxy accepts no login we can use")
    try:
        ip = ipaddress.ip_address(host)
        target = (b"\x01" if ip.version == 4 else b"\x04") + ip.packed
    except ValueError:
        name = host.encode("idna")
        target = b"\x03" + bytes((len(name),)) + name
    sock.sendall(b"\x05\x01\x00" + target + struct.pack(">H", port))
    reply = _read(sock, 4)
    if reply[1] != 0:
        why = {1: "general failure", 2: "not allowed by its rules", 3: "network unreachable",
               4: "host unreachable", 5: "connection refused", 6: "timed out"}.get(reply[1], f"error {reply[1]}")
        kind = ProxyRefused if reply[1] == 2 else ProxyError
        raise kind(f"The proxy couldn't connect to {host}:{port}: {why}")
    length = {1: 4, 4: 16}.get(reply[3]) or _read(sock, 1)[0]
    _read(sock, length + 2)


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def _head(sock: socket.socket) -> bytes:
    """An HTTP head, read byte by byte: what follows belongs to the tunnel."""
    data = bytearray()
    while not data.endswith(b"\r\n\r\n"):
        c = sock.recv(1)
        if not c or len(data) > 65536:
            raise ProxyError("The proxy gave no usable answer")
        data += c
    return bytes(data)


def _connect_method(sock: socket.socket, p: Proxy, host: str, port: int) -> None:
    where = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    lines = [f"CONNECT {where} HTTP/1.1", f"Host: {where}"]
    if p.user:
        lines.append("Proxy-Authorization: " + _basic(p.user, p.password))
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
    status = _head(sock).split(b"\r\n", 1)[0].decode("latin-1")
    code = status.split(" ")[1] if status.count(" ") else ""
    if code == "407":
        raise ProxyRefused("The proxy refused the user name or password" if p.user else "The proxy needs a login")
    if code == "403":
        raise ProxyRefused(f"The proxy doesn't allow connections to {where}")
    if not code.startswith("2"):
        raise ProxyError(f"The proxy couldn't connect to {where}: {status}")


def open_socket(p: Proxy, host: str, port: int, timeout: float = 20) -> socket.socket:
    """A socket connected to host:port through the proxy."""
    try:
        sock = socket.create_connection((p.host, p.port), timeout)
    except OSError as e:
        raise ProxyError(f"Can't reach the proxy {p.address}: {e}") from None
    try:
        sock.settimeout(timeout)
        (_socks5 if p.kind == "socks5" else _connect_method)(sock, p, host, int(port))
    except (ProxyError, ProxyRefused):
        sock.close()
        raise
    except OSError as e:
        sock.close()
        raise ProxyError(f"The proxy {p.address} failed: {e}") from None
    return sock


def connect(site, host: str, port: int, timeout: float = 20) -> socket.socket:
    """socket.create_connection, through the site's proxy if it has one."""
    p = for_site(site, host)
    return open_socket(p, host, port, timeout) if p else socket.create_connection((host, port), timeout)


# ------------------------------------------------------------------ for the HTTP libraries
def _pump(a: socket.socket, b: socket.socket) -> None:
    try:
        while data := a.recv(65536):
            b.sendall(data)
    except OSError:
        pass
    finally:
        try:
            b.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class _Forwarder:
    def __init__(self, upstream: Proxy):
        self.upstream = upstream
        self.password = secrets.token_urlsafe(24)
        self.server = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://blamixfiles:{self.password}@127.0.0.1:{self.server.getsockname()[1]}"
        threading.Thread(target=self._serve, daemon=True, name="proxy-forwarder").start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        upstream = None
        try:
            conn.settimeout(30)
            request, *headers = _head(conn)[:-4].decode("latin-1").split("\r\n")
            method, target, version = request.split(" ", 2)
            given = next((h.split(":", 1)[1].strip() for h in headers
                          if h.lower().startswith("proxy-authorization:")), "")
            if not secrets.compare_digest(given, _basic("blamixfiles", self.password)):
                conn.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
                return
            url = urlsplit("//" + target if method == "CONNECT" else target)
            try:
                upstream = open_socket(self.upstream, url.hostname or "", url.port or 80)
            except Exception as e:  # noqa: BLE001 (told to the library, which reports it)
                why = str(e).replace("\r", " ").replace("\n", " ").encode("latin-1", "replace")
                conn.sendall(b"HTTP/1.1 502 " + why + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            if method == "CONNECT":
                conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:                   # plain HTTP: one request per connection keeps the rewriting simple
                path = (url.path or "/") + (f"?{url.query}" if url.query else "")
                kept = [h for h in headers if not h.lower().startswith(("proxy-", "connection:"))]
                upstream.sendall("\r\n".join([f"{method} {path} {version}", *kept, "Connection: close",
                                              "", ""]).encode("latin-1"))
            conn.settimeout(None)
            upstream.settimeout(None)
            sending = threading.Thread(target=_pump, args=(conn, upstream), daemon=True)
            sending.start()
            _pump(upstream, conn)
            sending.join(10)          # closing while it still reads would reset the connection
        except (OSError, ValueError, BackendError):
            pass
        finally:
            for s in (conn, upstream):
                if s is not None:
                    s.close()


_forwarders: dict[Proxy, _Forwarder] = {}
_lock = threading.Lock()


def http_url(site, host: str) -> str | None:
    """The `proxy=` address for an HTTP library to reach `host`, or None when the site sets none
    (the libraries then behave as they always did, environment variables included)."""
    p = for_site(site, host)
    if p is None:
        return None
    if p.kind == "http":
        login = f"{quote(p.user, safe='')}:{quote(p.password, safe='')}@" if p.user else ""
        return f"http://{login}{p.address}"
    with _lock:
        if p not in _forwarders:
            _forwarders[p] = _Forwarder(p)
        return _forwarders[p].url
