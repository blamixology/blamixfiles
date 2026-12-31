"""In-process test servers: SFTP (paramiko) and FTP/FTPS (pyftpdlib). No daemons needed."""
from __future__ import annotations

import base64
import datetime
import os
import posixpath
import shutil
import io
import re
import tarfile
import shlex
import time
import socket
import threading
import urllib.parse
from pathlib import Path

import paramiko
from paramiko import SFTPAttributes, SFTPHandle, SFTPServer, SFTPServerInterface
from paramiko.sftp import SFTP_OK

USER, PASSWORD = "tester", "pw"
_HOST_KEY: paramiko.PKey | None = None


def host_key() -> paramiko.PKey:
    global _HOST_KEY
    if _HOST_KEY is None:
        _HOST_KEY = paramiko.RSAKey.generate(2048)
    return _HOST_KEY


# ------------------------------------------------------------------ SFTP
def _pump(a, b) -> None:
    def one(src, dst):
        try:
            while True:
                d = src.recv(65536)
                if not d:
                    break
                dst.sendall(d)
        except Exception:
            pass
        for obj in (src, dst):
            try:
                obj.close()
            except Exception:
                pass
    threading.Thread(target=one, args=(a, b), daemon=True).start()
    threading.Thread(target=one, args=(b, a), daemon=True).start()


class _Handle(SFTPHandle):
    def stat(self):
        try:
            return SFTPAttributes.from_stat(os.fstat(self.readfile.fileno()))
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

    def chattr(self, attr):
        return SFTP_OK


class _StubSFTP(SFTPServerInterface):
    """Serves one folder as '/'. SFTP paths are POSIX on every OS: normalise them with
    posixpath (os.path would turn '/' into '\\' on Windows and escape to the drive root)
    and refuse anything that would still land outside ROOT."""

    ROOT = "/tmp"
    # simulated symbolic links (real path -> target): creating real ones needs a privilege on Windows
    LINKS: dict[str, str] = {}

    def _moved(self, old: str, new: str) -> None:
        """Simulated links move with what is renamed, the link itself or a folder above it."""
        self.LINKS.pop(new, None)
        for key in [k for k in self.LINKS if k == old or k.startswith(old + os.sep)]:
            self.LINKS[new + key[len(old):]] = self.LINKS.pop(key)

    def _attrs(self, st, real):
        a = SFTPAttributes.from_stat(st)
        if real in self.LINKS:
            a.st_mode = 0o120777
        return a

    def _real(self, path: str) -> str:
        rel = self.canonicalize(path).lstrip("/")
        real = os.path.abspath(os.path.join(self.ROOT, *[p for p in rel.split("/") if p]))
        root = os.path.abspath(self.ROOT)
        if os.path.commonpath([real, root]) != root:
            raise PermissionError(13, "outside the test root", path)
        return real

    def canonicalize(self, path):
        return posixpath.normpath("/" + path.lstrip("/")) if path not in (".", "") else "/"

    def list_folder(self, path):
        real = self._real(path)
        try:
            out = []
            for name in os.listdir(real):
                full = os.path.join(real, name)
                attr = self._attrs(os.lstat(full), full)
                attr.filename = name
                out.append(attr)
            return out
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

    def stat(self, path):
        try:
            real = self._real(path)
            if real in self.LINKS:          # follow a simulated link
                real = self._real(posixpath.join(posixpath.dirname(path), self.LINKS[real]))
            return SFTPAttributes.from_stat(os.stat(real))
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

    def lstat(self, path):
        try:
            return self._attrs(os.lstat(self._real(path)), self._real(path))
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

    def open(self, path, flags, attr):
        real = self._real(path)
        try:
            fd = os.open(real, flags | getattr(os, "O_BINARY", 0), 0o644)
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)
        if flags & os.O_WRONLY:
            mode = "ab" if flags & os.O_APPEND else "wb"
        elif flags & os.O_RDWR:
            mode = "a+b" if flags & os.O_APPEND else "r+b"
        else:
            mode = "rb"
        f = os.fdopen(fd, mode)
        h = _Handle(flags)
        h.filename = real
        h.readfile = f
        h.writefile = f
        return h

    def remove(self, path):
        try:
            os.remove(self._real(path))
            self.LINKS.pop(self._real(path), None)
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)
        return SFTP_OK

    def rename(self, oldpath, newpath):
        new = self._real(newpath)
        if os.path.exists(new):          # plain SFTP rename refuses an existing target
            return SFTPServer.convert_errno(17)
        try:
            os.rename(self._real(oldpath), new)
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)
        self._moved(self._real(oldpath), new)
        return SFTP_OK

    def posix_rename(self, oldpath, newpath):
        try:
            os.replace(self._real(oldpath), self._real(newpath))
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)
        self._moved(self._real(oldpath), self._real(newpath))
        return SFTP_OK

    def mkdir(self, path, attr):
        try:
            os.mkdir(self._real(path))
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)
        return SFTP_OK

    def rmdir(self, path):
        try:
            os.rmdir(self._real(path))
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)
        return SFTP_OK

    def chattr(self, path, attr):
        real = self._real(path)
        try:
            if attr._flags & attr.FLAG_PERMISSIONS:
                os.chmod(real, attr.st_mode)
            if attr._flags & attr.FLAG_AMTIME:
                os.utime(real, (attr.st_atime, attr.st_mtime))
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)
        return SFTP_OK

    def readlink(self, path):
        if self._real(path) in self.LINKS:
            return self.LINKS[self._real(path)]
        try:
            return os.readlink(self._real(path))
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

    def symlink(self, target_path, path):
        real = self._real(path)
        if os.path.exists(real):
            return SFTPServer.convert_errno(17)
        open(real, "wb").close()
        self.LINKS[real] = target_path
        return SFTP_OK


class _SSHIface(paramiko.ServerInterface):
    """Password login, sessions (SFTP) and direct-tcpip (so it can act as a jump host)."""

    def __init__(self, root: str = "", links: dict | None = None):
        self.root = root                  # set = the account may run `cp -p` (and nothing else)
        self.commands: list[str] = []
        self.direct: dict[int, socket.socket] = {}
        self.forwarded: list[tuple[str, int]] = []

    def check_channel_direct_tcpip_request(self, chanid, origin, destination):
        try:
            sock = socket.create_connection(destination, timeout=5)
        except OSError:
            return paramiko.OPEN_FAILED_CONNECT_FAILED
        sock.settimeout(None)
        self.direct[chanid] = sock
        self.forwarded.append(destination)
        return paramiko.OPEN_SUCCEEDED

    def get_allowed_auths(self, username):
        return "password"

    def check_auth_password(self, username, password):
        ok = username == USER and password == PASSWORD
        return paramiko.AUTH_SUCCESSFUL if ok else paramiko.AUTH_FAILED

    def _shell(self, channel, line: str) -> bool:
        """A deploy's commands: `exit N` fails with N, anything else succeeds."""
        m = re.match(r"^cd -- (.+) && \{ (.*)\n\}$", line, re.S)
        if not m:
            return False
        self.commands.append(line)
        folder = os.path.join(self.root, *shlex.split(m[1])[0].split("/"))
        code = int(m[2].split()[1]) if m[2].startswith("exit ") else 0 if os.path.exists(folder) else 1

        def run():
            time.sleep(0.02)
            channel.sendall(f"ran in {m[1]}".encode())
            channel.send_exit_status(code)
            channel.close()
        threading.Thread(target=run, daemon=True).start()
        return True

    def check_channel_exec_request(self, channel, command):
        if self.root and self._shell(channel, command.decode("utf-8")):
            return True
        if self.root and self._tar(channel, command.decode("utf-8")):
            return True
        args = shlex.split(command.decode("utf-8"))
        if not self.root or args[:3] != ["cp", "-p", "--"] or len(args) != 5:
            return False
        self.commands.append(command.decode("utf-8"))
        src, dst = (os.path.join(self.root, *a.split("/")) for a in args[3:])

        def run():
            time.sleep(0.02)              # let the "exec accepted" reply go out first
            try:
                shutil.copy2(src, dst)
                channel.send_exit_status(0)
            except OSError:
                channel.send_exit_status(1)
            channel.close()
        threading.Thread(target=run, daemon=True).start()
        return True

    def _tar(self, channel, line: str) -> bool:
        m = re.match(r"^cd -- (.+) && tar (-xf -|-cf - -T -) 2>/dev/null$", line)
        if line != "command -v tar >/dev/null 2>&1" and not m:
            return False
        self.commands.append(line)

        def run():
            time.sleep(0.02)
            code = 0
            try:
                if m:
                    folder = os.path.join(self.root, *shlex.split(m[1])[0].split("/"))
                    if not os.path.isdir(folder):
                        raise OSError("no such folder")
                    stdin = channel.makefile("rb")
                    if m[2] == "-xf -":
                        with tarfile.open(fileobj=stdin, mode="r|") as tar:
                            tar.extractall(folder)
                        stdin.read()
                    else:
                        names = stdin.read().decode("utf-8").splitlines()
                        out = io.BytesIO()
                        with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
                            for name in names:
                                tar.add(os.path.join(folder, name), arcname=name, recursive=False)
                        channel.sendall(out.getvalue())
            except Exception:  # noqa: BLE001
                code = 1
            channel.send_exit_status(code)
            channel.close()
        threading.Thread(target=run, daemon=True).start()
        return True

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


class SFTPTestServer:
    """with SFTPTestServer(root) as srv: sftp://tester:pw@127.0.0.1:srv.port/"""

    __test__ = False

    def __init__(self, root: Path, port: int = 0, shell: bool = False):
        self.root = str(root)
        self.shell = shell
        self._sock = socket.create_server(("127.0.0.1", port))
        self.port = self._sock.getsockname()[1]
        self._transports: list[paramiko.Transport] = []
        self.links: dict[str, str] = {}
        self.ifaces: list[_SSHIface] = []

    @property
    def forwarded(self) -> list[tuple[str, int]]:
        return [d for i in self.ifaces for d in i.forwarded]

    def __enter__(self):
        threading.Thread(target=self._serve, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._sock.close()
        for t in self._transports:
            t.close()

    def _serve(self):
        root = self.root

        class Stub(_StubSFTP):
            ROOT = root
            LINKS = self.links

        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            t = paramiko.Transport(conn)
            t.add_server_key(host_key())
            t.set_subsystem_handler("sftp", SFTPServer, Stub)
            iface = _SSHIface(root if self.shell else "")
            self.ifaces.append(iface)
            try:
                t.start_server(server=iface)
            except Exception:
                continue
            self._transports.append(t)
            threading.Thread(target=self._accept_channels, args=(t, iface), daemon=True).start()

    @staticmethod
    def _accept_channels(t, iface):
        keep = []        # an unreferenced paramiko Channel closes itself when collected
        while t.is_active():
            ch = t.accept(1)
            if ch is None:
                continue
            keep.append(ch)
            sock = iface.direct.pop(ch.get_id(), None)
            if sock is not None:
                _pump(sock, ch)


# ------------------------------------------------------------------ FTP / FTPS
def self_signed_cert(folder: Path) -> Path:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30)).sign(key, hashes.SHA256()))
    pem = folder / "cert.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                      serialization.NoEncryption())
                    + cert.public_bytes(serialization.Encoding.PEM))
    return pem


class FTPTestServer:
    """with FTPTestServer(root, tls=True) as srv: ..."""

    __test__ = False

    def __init__(self, root: Path, tls: bool = False, certdir: Path | None = None):
        from pyftpdlib.authorizers import DummyAuthorizer
        from pyftpdlib.handlers import FTPHandler
        from pyftpdlib.servers import FTPServer

        auth = DummyAuthorizer()
        auth.add_user(USER, PASSWORD, str(root), perm="elradfmwMT")
        if tls:
            from pyftpdlib.handlers import TLS_FTPHandler   # needs pyOpenSSL: only import for FTPS

            class H(TLS_FTPHandler):
                pass
            H.certfile = str(self_signed_cert(certdir or Path(root).parent))
            H.tls_control_required = True
            H.tls_data_required = True
        else:
            class H(FTPHandler):
                pass
        H.authorizer = auth
        H.passive_ports = None
        self.server = FTPServer(("127.0.0.1", 0), H)
        self.port = self.server.address[1]

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, kwargs={"timeout": 0.2}, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.close_all()


# ------------------------------------------------------------------ real OpenSSH (for SCP)
class OpenSSHServer:
    """A throwaway sshd on 127.0.0.1 with key login for the current user.
    Needs OpenSSH installed and root (sshd's privilege separation); tests skip otherwise."""

    __test__ = False

    @staticmethod
    def available() -> bool:
        import shutil
        return (shutil.which("sshd") is not None or os.path.exists("/usr/sbin/sshd")) \
            and hasattr(os, "geteuid") and os.geteuid() == 0

    def __init__(self, workdir: Path):
        import getpass
        import subprocess
        self.dir = Path(workdir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.user = getpass.getuser()
        hk = self.dir / "host_ed25519"
        self.client_key = self.dir / "client_ed25519"
        for k in (hk, self.client_key):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(k)], check=True)
        (self.dir / "authorized_keys").write_text((self.dir / "client_ed25519.pub").read_text())
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        cfg = self.dir / "sshd_config"
        cfg.write_text(
            f"Port {self.port}\nListenAddress 127.0.0.1\nHostKey {hk}\n"
            f"AuthorizedKeysFile {self.dir / 'authorized_keys'}\nPasswordAuthentication no\n"
            "PubkeyAuthentication yes\nPermitRootLogin yes\nStrictModes no\nUsePAM no\n"
            f"PidFile {self.dir / 'sshd.pid'}\n"
            "Subsystem sftp internal-sftp\n")
        self._cfg = cfg
        self.proc = None

    def __enter__(self):
        import subprocess
        import time
        os.makedirs("/run/sshd", exist_ok=True)
        sshd = "/usr/sbin/sshd"
        self.proc = subprocess.Popen([sshd, "-D", "-e", "-f", str(self._cfg)],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return self
            except OSError:
                time.sleep(0.1)
        self.proc.kill()
        raise RuntimeError("sshd didn't start: " + self.proc.stderr.read().decode())

    def __exit__(self, *exc):
        if self.proc:
            self.proc.terminate()
            self.proc.wait(5)


# ------------------------------------------------------------------ WebDAV (wsgidav + cheroot)
class WebDAVTestServer:
    """with WebDAVTestServer(root, tls=False) as srv: dav://tester:pw@127.0.0.1:srv.port/"""

    __test__ = False

    def __init__(self, root: Path, tls: bool = False, certdir: Path | None = None, nextcloud: bool = False):
        """nextcloud=True: files live under /remote.php/dav/files/tester/ and the
        chunked-upload API (v2) under /remote.php/dav/uploads/tester/ works."""
        from cheroot import wsgi
        from wsgidav.wsgidav_app import WsgiDAVApp
        self.chunk_puts: list[str] = []          # chunk names the fake Nextcloud received
        mount = f"/remote.php/dav/files/{USER}" if nextcloud else "/"
        config = {
            "host": "127.0.0.1", "port": 0,
            "provider_mapping": {mount: str(root)},
            "simple_dc": {"user_mapping": {"*": {USER: {"password": PASSWORD}}}},
            "http_authenticator": {"accept_basic": True, "accept_digest": False, "default_to_digest": False},
            "verbose": 0, "logging": {"enable": False, "enable_loggers": []},
            "property_manager": True, "lock_storage": True,
        }
        app = WsgiDAVApp(config)
        if nextcloud:
            app = _NextcloudChunks(app, Path(root), Path(root).parent / "nc-uploads", self.chunk_puts)
        self.server = wsgi.Server(("127.0.0.1", 0), app, numthreads=8)
        if tls:
            from cheroot.ssl.builtin import BuiltinSSLAdapter
            pem = self_signed_cert(certdir or Path(root).parent)
            self.server.ssl_adapter = BuiltinSSLAdapter(str(pem), str(pem))
        self.server.prepare()
        self.port = self.server.bind_addr[1]

    def __enter__(self):
        threading.Thread(target=self.server.serve, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.stop()


class _NextcloudChunks:
    """Just enough of Nextcloud's chunked upload v2 (MKCOL / PUT n / PROPFIND / MOVE .file)."""

    def __init__(self, app, files_root: Path, uploads: Path, log: list):
        self.app, self.files_root, self.uploads, self.log = app, files_root, uploads, log
        self.prefix = f"/remote.php/dav/uploads/{USER}/"
        uploads.mkdir(exist_ok=True)

    def __call__(self, env, start_response):
        from urllib.parse import unquote, urlsplit
        path = unquote(env.get("PATH_INFO", ""))
        if not path.startswith(self.prefix):
            return self.app(env, start_response)
        method = env["REQUEST_METHOD"]
        rest = path[len(self.prefix):].strip("/")
        tid, _, name = rest.partition("/")
        folder = self.uploads / tid

        def reply(code, body=b"", ctype="text/plain"):
            start_response(code, [("Content-Type", ctype), ("Content-Length", str(len(body)))])
            return [body]

        if method in ("MKCOL", "PUT", "MOVE") and not env.get("HTTP_DESTINATION"):
            return reply("400 Bad Request", b"v2 needs Destination")
        if method == "MKCOL" and not name:
            if folder.exists():
                return reply("405 Method Not Allowed")
            folder.mkdir()
            return reply("201 Created")
        if not folder.exists():
            return reply("404 Not Found")
        if method == "PUT" and name.isdigit():
            n = int(env.get("CONTENT_LENGTH") or 0)
            (folder / name).write_bytes(env["wsgi.input"].read(n))
            self.log.append(name)
            return reply("201 Created")
        if method == "PROPFIND":
            items = "".join(
                f"<d:response><d:href>{self.prefix}{tid}/{f.name}</d:href><d:propstat><d:prop>"
                f"<d:resourcetype/><d:getcontentlength>{f.stat().st_size}</d:getcontentlength></d:prop>"
                "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
                for f in sorted(folder.iterdir()))
            xml = f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">{items}</d:multistatus>'.encode()
            return reply("207 Multi-Status", xml, "application/xml")
        if method == "MOVE" and name == ".file":
            dest = unquote(urlsplit(env["HTTP_DESTINATION"]).path)
            rel = dest.split(f"/remote.php/dav/files/{USER}/", 1)[1]
            data = b"".join(f.read_bytes() for f in sorted(folder.iterdir(), key=lambda f: int(f.name)))
            if len(data) != int(env.get("HTTP_OC_TOTAL_LENGTH", -1)):
                return reply("400 Bad Request", b"size mismatch")
            target = self.files_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            if env.get("HTTP_X_OC_MTIME"):
                t = int(env["HTTP_X_OC_MTIME"])
                os.utime(target, (t, t))
            shutil.rmtree(folder)
            return reply("201 Created")
        return reply("405 Method Not Allowed")


# ------------------------------------------------------------------ S3 (moto)
class S3TestServer:
    """An in-process S3 API (moto). Site: host="http://127.0.0.1:<port>", any keys."""

    __test__ = False

    def __init__(self):
        from moto.server import ThreadedMotoServer
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.server = ThreadedMotoServer(ip_address="127.0.0.1", port=self.port, verbose=False)
        self.endpoint = f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self.server.start()
        import httpx
        httpx.post(self.endpoint + "/moto-api/reset")      # moto keeps buckets per process
        return self

    def __exit__(self, *exc):
        self.server.stop()


# ------------------------------------------------------------------ SOCKS5 / HTTP proxy
class ProxyTestServer:
    """One port that speaks SOCKS5 and HTTP (CONNECT and plain forwarding). The name `hidden.test`
    exists only here, so a client that reaches it can only have come through the proxy."""

    __test__ = False
    HIDDEN = "hidden.test"

    def __init__(self, user: str = "", password: str = ""):
        self.user, self.password = user, password
        self.seen: list[tuple[str, int]] = []
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]

    def __enter__(self):
        threading.Thread(target=self._serve, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._sock.close()

    def _serve(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    @staticmethod
    def _tunnel(a, b):
        def one(src, dst):
            try:
                while data := src.recv(65536):
                    dst.sendall(data)
            except OSError:
                pass
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass
        other = threading.Thread(target=one, args=(a, b), daemon=True)
        other.start()
        one(b, a)
        other.join(10)
        a.close()
        b.close()

    def _open(self, host: str, port: int) -> socket.socket:
        self.seen.append((host, port))
        return socket.create_connection(("127.0.0.1" if host == self.HIDDEN else host, port), timeout=10)

    @staticmethod
    def _read(conn, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = conn.recv(n - len(data))
            if not chunk:
                raise OSError("closed")
            data += chunk
        return data

    def _handle(self, conn):
        try:
            first = self._read(conn, 1)
            upstream = self._socks(conn) if first == b"\x05" else self._http(conn, first)
            if upstream is not None:
                self._tunnel(conn, upstream)
        except OSError:
            conn.close()

    def _socks(self, conn):
        methods = self._read(conn, self._read(conn, 1)[0])
        want = 2 if self.user else 0
        if want not in methods:
            conn.sendall(b"\x05\xff")
            return conn.close()
        conn.sendall(bytes((5, want)))
        if want:
            user = self._read(conn, self._read(conn, 2)[1])
            password = self._read(conn, self._read(conn, 1)[0])
            ok = (user.decode(), password.decode()) == (self.user, self.password)
            conn.sendall(bytes((1, 0 if ok else 1)))
            if not ok:
                return conn.close()
        kind = self._read(conn, 4)[3]
        host = (self._read(conn, self._read(conn, 1)[0]).decode() if kind == 3
                else socket.inet_ntoa(self._read(conn, 4)))
        port = int.from_bytes(self._read(conn, 2), "big")
        try:
            upstream = self._open(host, port)
        except OSError:
            conn.sendall(b"\x05\x04\x00\x01" + bytes(6))
            return conn.close()
        conn.sendall(b"\x05\x00\x00\x01" + bytes(6))
        return upstream

    def _http(self, conn, data: bytes):
        while not data.endswith(b"\r\n\r\n"):
            data += self._read(conn, 1)
        request, *headers = data[:-4].decode("latin-1").split("\r\n")
        method, target, version = request.split(" ", 2)
        if self.user:
            want = "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
            if not any(h.lower().startswith("proxy-authorization:") and h.split(":", 1)[1].strip() == want
                       for h in headers):
                conn.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
                return conn.close()
        url = urllib.parse.urlsplit("//" + target if method == "CONNECT" else target)
        upstream = self._open(url.hostname, url.port or 80)
        if method == "CONNECT":
            conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        else:
            path = (url.path or "/") + (f"?{url.query}" if url.query else "")
            kept = [h for h in headers if not h.lower().startswith(("proxy-", "connection:"))]
            upstream.sendall("\r\n".join([f"{method} {path} {version}", *kept, "Connection: close", "", ""])
                             .encode("latin-1"))
        return upstream
