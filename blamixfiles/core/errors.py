"""Turn any backend exception into one short sentence for the user."""
from __future__ import annotations

import errno
import ftplib
import socket
import ssl

from . import ssh
from .vfs import BackendError, Cancelled

# errors after which the connection is gone and should be reopened
CONNECTION_ERRORS = (EOFError, ConnectionError, socket.timeout, TimeoutError, ssl.SSLError,
                     ftplib.error_temp)


def friendly(e: BaseException) -> str:
    if isinstance(e, Cancelled):
        return "Cancelled"
    if isinstance(e, BackendError):
        return str(e)
    if isinstance(e, ftplib.error_perm):
        msg = str(e)
        code, _, text = msg.partition(" ")
        if code == "530":
            return "Login failed: check the username and password."
        if code == "550":
            return f"Not found or not allowed: {text}".rstrip(": ")
        if code == "553":
            return f"The server refused that file name: {text}"
        return msg
    if isinstance(e, ftplib.error_temp):
        return f"Temporary server error: {e}"
    if isinstance(e, ssl.SSLCertVerificationError):
        return f"TLS certificate problem: {e.verify_message or e}"
    if isinstance(e, ssl.SSLError):
        return f"TLS error: {e.reason or e}"
    if isinstance(e, PermissionError):
        return f"Permission denied: {e.filename}" if e.filename else "Permission denied"
    if isinstance(e, FileNotFoundError):
        return f"No such file or folder: {e.filename}" if e.filename else "No such file or folder"
    return ssh.friendly_error(e)


def is_connection_error(e: BaseException) -> bool:
    if isinstance(e, CONNECTION_ERRORS):
        return True
    try:
        import paramiko
        if isinstance(e, paramiko.SSHException) and "not open" in str(e).lower():
            return True
        if isinstance(e, OSError) and "socket is closed" in str(e).lower():
            return True
    except ImportError:
        pass
    return False


# network errors that mean "can't reach it right now" (WSA*: the Windows socket codes)
_NET_ERRNOS = {getattr(errno, n) for base in ("ENETDOWN", "ENETUNREACH", "ENETRESET", "EHOSTDOWN", "EHOSTUNREACH",
                                              "ECONNABORTED", "ECONNRESET", "ECONNREFUSED", "ETIMEDOUT", "EPIPE")
               for n in (base, "WSA" + base) if hasattr(errno, n)}
_NET_CLASSES = {"EndpointConnectionError", "ConnectionClosedError", "ConnectTimeoutError", "ReadTimeoutError",
                "ConnectError", "ReadError", "WriteError", "RemoteProtocolError"}
_NET_TEXTS = ("socket is closed", "server connection dropped", "channel closed", "not open",
              "error reading ssh protocol banner", "failed to connect")


def is_unreachable(e: BaseException | None) -> bool:
    """True when the server can't be reached right now, so waiting for it makes sense. Never for a
    refused login, a permission error, a bad certificate or anything else the server answered."""
    for _ in range(5):                          # backends wrap the network error in their own
        if e is None or isinstance(e, (Cancelled, PermissionError, ftplib.error_perm, ssl.SSLCertVerificationError)):
            return False
        name = type(e).__name__
        if "Auth" in name or "HostKey" in name or name in ("NeedsInput", "LoginCancelled"):
            return False
        if isinstance(e, ftplib.error_temp):
            return str(e)[:3] in ("421", "425", "426")
        if isinstance(e, ssl.SSLError):
            return isinstance(e, (ssl.SSLEOFError, ssl.SSLZeroReturnError))
        if isinstance(e, (EOFError, ConnectionError, TimeoutError, socket.timeout, socket.gaierror)):
            return True
        if name in _NET_CLASSES or name == "NoValidConnectionsError":
            return True
        if isinstance(e, OSError) and e.errno in _NET_ERRNOS:
            return True
        if not isinstance(e, BackendError) and any(t in str(e).lower() for t in _NET_TEXTS):
            return True
        e = e.__cause__ or e.__context__
    return False
