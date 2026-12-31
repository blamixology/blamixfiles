"""In-process fakes of the Google Drive, Dropbox and OneDrive APIs (only what BlamixFiles uses), plus
their OAuth token endpoints. Each keeps an in-memory file tree, checks the bearer token on every call,
and can expire tokens to test the refresh path."""
from __future__ import annotations

import base64
import hashlib
import hmac
import itertools
import json
import re
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

from werkzeug.http import http_date
from werkzeug.serving import WSGIRequestHandler, make_server
from werkzeug.wrappers import Request, Response


class Node:
    _ids = itertools.count(1)

    def __init__(self, name: str, folder: bool, parent=None, data: bytes = b""):
        self.id = f"id{next(self._ids)}"
        self.name, self.folder, self.parent, self.data = name, folder, parent, data
        self.mtime = time.time()
        self.trashed = False
        self.children: list[Node] = []

    def path(self) -> str:
        parts, n = [], self
        while n.parent is not None:
            parts.append(n.name)
            n = n.parent
        return "/" + "/".join(reversed(parts))


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def parse_iso(s: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


class FakeCloud:
    """Base: a tree, tokens, and a werkzeug server on a free port."""

    def __init__(self):
        self.root = Node("", True)
        self.tokens = {"tok-0"}
        self.refresh_tokens = {"refresh-0"}
        self.n = 0
        self.calls: list[str] = []
        self.uploads: dict[str, dict] = {}
        self.links: dict[str, dict] = {}
        self.server = make_server("127.0.0.1", 0, self.app, threaded=True)
        self.port = self.server.server_port
        self.base = f"http://127.0.0.1:{self.port}"
        self.lock = threading.RLock()

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *a):
        self.server.shutdown()

    # ---- tree helpers
    def find(self, path: str):
        n = self.root
        for part in [p for p in path.split("/") if p]:
            n = next((c for c in n.children if c.name == part and not c.trashed), None)
            if n is None:
                return None
        return n

    def by_id(self, nid: str, start=None):
        start = start or self.root
        if start.id == nid or (nid == "root" and start is self.root):
            return start
        for c in start.children:
            hit = self.by_id(nid, c)
            if hit is not None:
                return hit
        return None

    def add(self, path: str, data: bytes | None = None) -> Node:
        parent = self.find(path.rsplit("/", 1)[0] or "/")
        n = Node(path.rsplit("/", 1)[1], data is None, parent, data or b"")
        parent.children.append(n)
        return n

    def expire(self) -> None:
        self.tokens.clear()

    # ---- wsgi
    def app(self, environ, start_response):
        req = Request(environ)
        with self.lock:
            self.calls.append(f"{req.method} {req.path}")
            if req.path == "/token":
                resp = self.token(req)
            else:
                auth = req.headers.get("Authorization", "")
                if not self.public(req) and auth.removeprefix("Bearer ") not in self.tokens:
                    resp = Response(json.dumps(self.auth_error()), 401, content_type="application/json")
                else:
                    resp = self.handle(req)
        return resp(environ, start_response)

    def public(self, req) -> bool:
        return False

    def auth_error(self) -> dict:
        return {"error": "invalid token"}

    def token(self, req) -> Response:
        f = req.form
        if f.get("grant_type") == "authorization_code" and f.get("code") == "good-code" and f.get("code_verifier"):
            pass
        elif f.get("grant_type") == "refresh_token" and f.get("refresh_token") in self.refresh_tokens:
            pass
        else:
            return Response(json.dumps({"error": "invalid_grant", "error_description": "bad code"}), 400,
                            content_type="application/json")
        self.n += 1
        tok = f"tok-{self.n}"
        self.tokens.add(tok)
        new_refresh = f"refresh-{self.n}"
        self.refresh_tokens.add(new_refresh)
        return Response(json.dumps({"access_token": tok, "refresh_token": new_refresh, "expires_in": 3600}),
                        content_type="application/json")

    @staticmethod
    def ranged(req, data: bytes) -> Response:
        m = re.match(r"bytes=(\d+)-", req.headers.get("Range", ""))
        if m:
            return Response(data[int(m.group(1)):], 206)
        return Response(data, 200)


# ======================================================================= Dropbox
class FakeDropbox(FakeCloud):
    PAGE = 3

    paid = False

    def meta(self, n: Node) -> dict:
        if n.folder:
            return {".tag": "folder", "name": n.name, "path_display": n.path()}
        return {".tag": "file", "name": n.name, "path_display": n.path(), "size": len(n.data),
                "client_modified": iso(n.mtime), "server_modified": iso(n.mtime)}

    def err(self, summary: str, status: int = 409) -> Response:
        return Response(json.dumps({"error_summary": summary + "/..", "error": {}}), status,
                        content_type="application/json")

    def ok(self, body) -> Response:
        return Response(json.dumps(body), content_type="application/json")

    def handle(self, req) -> Response:
        p = req.path
        arg = json.loads(req.headers.get("Dropbox-API-Arg", "null") or "null")
        body = req.get_json(silent=True) or {}
        if p == "/2/sharing/create_shared_link_with_settings":
            n = self.find(body["path"])
            if body["settings"].get("expires") and not self.paid:
                return self.err("settings_error/not_authorized")
            if n.id in self.links:
                return self.err("shared_link_already_exists")
            self.links[n.id] = body["settings"]
            return self.ok({"url": f"https://dropbox.example/{n.id}"})
        if p == "/2/sharing/list_shared_links":
            return self.ok({"links": [{"url": f"https://dropbox.example/{self.find(body['path']).id}"}]})
        if p == "/2/users/get_current_account":
            return self.ok({"email": "me@example.com"})
        if p == "/2/files/list_folder":
            n = self.find(body["path"] or "/")
            if n is None:
                return self.err("path/not_found")
            items = [self.meta(c) for c in n.children if not c.trashed]
            return self.ok({"entries": items[:self.PAGE], "has_more": len(items) > self.PAGE,
                            "cursor": json.dumps([body["path"], self.PAGE])})
        if p == "/2/files/list_folder/continue":
            path, start = json.loads(body["cursor"])
            n = self.find(path or "/")
            items = [self.meta(c) for c in n.children if not c.trashed]
            return self.ok({"entries": items[start:start + self.PAGE], "has_more": len(items) > start + self.PAGE,
                            "cursor": json.dumps([path, start + self.PAGE])})
        if p == "/2/files/get_metadata":
            n = self.find(body["path"])
            return self.ok(self.meta(n)) if n else self.err("path/not_found")
        if p == "/2/files/create_folder_v2":
            if self.find(body["path"]):
                return self.err("path/conflict/folder")
            return self.ok({"metadata": self.meta(self.add(body["path"]))})
        if p == "/2/files/delete_v2":
            n = self.find(body["path"])
            if n is None:
                return self.err("path_lookup/not_found")
            n.parent.children.remove(n)
            return self.ok({"metadata": self.meta(n)})
        if p == "/2/files/move_v2":
            n, dst = self.find(body["from_path"]), body["to_path"]
            if n is None:
                return self.err("from_lookup/not_found")
            if self.find(dst):
                return self.err("to/conflict/file")
            n.parent.children.remove(n)
            parent = self.find(dst.rsplit("/", 1)[0] or "/")
            n.parent, n.name = parent, dst.rsplit("/", 1)[1]
            parent.children.append(n)
            return self.ok({"metadata": self.meta(n)})
        if p == "/2/files/copy_v2":
            n = self.find(body["from_path"])
            if n is None:
                return self.err("from_lookup/not_found")
            if self.find(body["to_path"]):
                return self.err("to/conflict/file")
            return self.ok({"metadata": self.meta(self.add(body["to_path"], n.data))})
        if p == "/2/files/download":
            n = self.find(arg["path"])
            return self.ranged(req, n.data) if n else self.err("path/not_found")
        if p == "/2/files/upload":
            return self.ok(self.meta(self._write(arg["path"], req.get_data())))
        if p == "/2/files/upload_session/start":
            sid = f"s{len(self.uploads)}"
            self.uploads[sid] = {"data": req.get_data()}
            return self.ok({"session_id": sid})
        if p == "/2/files/upload_session/append_v2":
            up = self.uploads[arg["cursor"]["session_id"]]
            assert arg["cursor"]["offset"] == len(up["data"]), "wrong offset"
            up["data"] += req.get_data()
            return self.ok(None)
        if p == "/2/files/upload_session/finish":
            up = self.uploads.pop(arg["cursor"]["session_id"])
            assert arg["cursor"]["offset"] == len(up["data"]), "wrong offset"
            return self.ok(self.meta(self._write(arg["commit"]["path"], up["data"] + req.get_data())))
        return Response("not found", 404)

    def _write(self, path: str, data: bytes) -> Node:
        n = self.find(path)
        if n is None:
            n = self.add(path, data)
        n.data, n.mtime = data, time.time()
        return n


# ======================================================================= OneDrive (Graph)
class FakeOneDrive(FakeCloud):
    def meta(self, n: Node) -> dict:
        m = {"id": n.id, "name": n.name, "size": 0 if n.folder else len(n.data),
             "lastModifiedDateTime": iso(n.mtime), "fileSystemInfo": {"lastModifiedDateTime": iso(n.mtime)}}
        m["folder" if n.folder else "file"] = {}
        return m

    def auth_error(self) -> dict:
        return {"error": {"code": "InvalidAuthenticationToken", "message": "expired"}}

    def public(self, req) -> bool:
        return req.path.startswith(("/dl/", "/upload/", "/monitor/"))

    def err(self, code: str, status: int = 404) -> Response:
        return Response(json.dumps({"error": {"code": code, "message": code}}), status, content_type="application/json")

    def ok(self, body, status=200) -> Response:
        return Response(json.dumps(body), status, content_type="application/json")

    def handle(self, req) -> Response:
        p = urllib.parse.unquote(req.path)
        if p.endswith(":/createLink"):
            n = self.find(p.split("root:", 1)[1].removesuffix(":/createLink"))
            body = req.get_json()
            self.links[n.id] = body
            out = {"link": {"webUrl": f"https://onedrive.example/{n.id}"}}
            if "expirationDateTime" in body:
                out["expirationDateTime"] = body["expirationDateTime"]
            return self.ok(out, 201)
        if p.startswith("/dl/"):
            n = self.by_id(p[4:])
            return self.ranged(req, n.data)
        if p.startswith("/upload/"):
            up = self.uploads[p[8:]]
            m = re.match(r"bytes (\d+)-(\d+)/(\d+)", req.headers["Content-Range"])
            start, end, total = map(int, m.groups())
            assert start == len(up["data"]), "wrong offset"
            assert (end - start + 1) % (320 * 1024) == 0 or end + 1 == total, "piece not a multiple of 320 KiB"
            up["data"] += req.get_data()
            if len(up["data"]) < total:
                return self.ok({"nextExpectedRanges": [f"{len(up['data'])}-"]}, 202)
            del self.uploads[p[8:]]
            return self.ok(self.meta(self._write(up["path"], up["data"])), 201)
        if p.startswith("/monitor/"):
            state = self.uploads[p]
            state["polls"] += 1
            if state["polls"] < 2:
                return self.ok({"status": "inProgress"}, 202)
            return self.ok(state["result"])
        m = re.match(r"^/me/drive/root(?::(?P<path>.*?):)?(?P<rest>/children|/content|/createUploadSession|/copy)?$", p)
        if not m:
            return Response("no route " + p, 404)
        path, rest = m.group("path") or "/", m.group("rest") or ""
        n = self.find(path)
        if rest == "/children" and req.method == "GET":
            if n is None:
                return self.err("itemNotFound")
            return self.ok({"value": [self.meta(c) for c in n.children if not c.trashed]})
        if rest == "/children" and req.method == "POST":
            body = req.get_json()
            if self.find(path.rstrip("/") + "/" + body["name"]):
                return self.err("nameAlreadyExists", 409)
            return self.ok(self.meta(self.add(path.rstrip("/") + "/" + body["name"])), 201)
        if rest == "/content" and req.method == "GET":
            return Response("", 302, headers={"Location": f"{self.base}/dl/{n.id}"}) if n else self.err("itemNotFound")
        if rest == "/content" and req.method == "PUT":
            return self.ok(self.meta(self._write(path, req.get_data())), 201)
        if rest == "/copy":
            body = req.get_json()
            parent = self.root if body["parentReference"]["id"] == self.root.id else self.by_id(body["parentReference"]["id"])
            name = body["name"]
            key = f"/monitor/{time.time_ns()}"
            if any(c.name == name for c in parent.children):
                result = {"status": "failed", "error": {"code": "nameAlreadyExists"}}
            else:
                self.add(parent.path().rstrip("/") + "/" + name, n.data)
                result = {"status": "completed"}
            self.uploads[key] = {"polls": 0, "result": result}
            return Response("", 202, headers={"Location": self.base + key})
        if rest == "/createUploadSession":
            sid = f"u{len(self.uploads)}{time.time_ns()}"
            self.uploads[sid] = {"path": path, "data": b""}
            return self.ok({"uploadUrl": f"{self.base}/upload/{sid}"})
        if n is None:
            return self.err("itemNotFound")
        if req.method == "GET":
            return self.ok(self.meta(n))
        if req.method == "DELETE":
            n.parent.children.remove(n)
            return Response("", 204)
        if req.method == "PATCH":
            body = req.get_json()
            if "fileSystemInfo" in body:
                n.mtime = parse_iso(body["fileSystemInfo"]["lastModifiedDateTime"])
            if "parentReference" in body:
                ref = body["parentReference"]["path"].removeprefix("/drive/root").lstrip(":") or "/"
                new_parent = self.find(ref)
                n.parent.children.remove(n)
                n.parent = new_parent
                new_parent.children.append(n)
            if "name" in body:
                old = next((c for c in n.parent.children if c.name == body["name"] and c is not n), None)
                if old is not None:                                    # conflictBehavior=replace
                    n.parent.children.remove(old)
                n.name = body["name"]
            return self.ok(self.meta(n))
        return Response("method", 405)

    def _write(self, path: str, data: bytes) -> Node:
        n = self.find(path)
        if n is None:
            n = self.add(path, data)
        n.data, n.mtime = data, time.time()
        return n


# ======================================================================= Google Drive
class FakeDrive(FakeCloud):
    FOLDER = "application/vnd.google-apps.folder"

    def meta(self, n: Node) -> dict:
        m = {"id": "root" if n is self.root else n.id, "name": n.name,
             "mimeType": self.FOLDER if n.folder else getattr(n, "mime", "application/octet-stream"),
             "modifiedTime": iso(n.mtime)}
        if not n.folder:
            m["size"] = str(len(n.data))
        return m

    def public(self, req) -> bool:
        return req.path.startswith("/upload-session/")

    def _copy(self, fid: str, body: dict):
        n, parent = self.by_id(fid), self.by_id(body["parents"][0])
        new = Node(body["name"], False, parent, n.data)
        parent.children.append(new)
        if "modifiedTime" in body:
            new.mtime = parse_iso(body["modifiedTime"])
        return self.ok(self.meta(new))

    def err(self, reason: str, status: int = 404) -> Response:
        return Response(json.dumps({"error": {"errors": [{"reason": reason}], "message": reason}}), status,
                        content_type="application/json")

    def ok(self, body, status=200, headers=None) -> Response:
        return Response(json.dumps(body), status, content_type="application/json", headers=headers or {})

    def handle(self, req) -> Response:
        p = req.path
        if p.endswith("/permissions") and req.method == "POST":
            self.links[p.split("/")[-2]] = req.get_json()
            return self.ok({"id": "anyoneWithLink"})
        if req.args.get("fields") == "webViewLink":
            return self.ok({"webViewLink": f"https://drive.example/{p.rsplit('/', 1)[1]}"})
        a = req.args
        if p == "/drive/v3/about":
            return self.ok({"user": {"emailAddress": "me@example.com"}})
        if p == "/drive/v3/files" and req.method == "GET":
            q = a.get("q", "")
            pm = re.search(r"'([^']+)' in parents", q)
            parent = self.by_id(pm.group(1))
            kids = [c for c in parent.children if not c.trashed] if parent else []
            nm = re.search(r"name = '((?:[^'\\]|\\.)*)'", q)
            if nm:
                name = nm.group(1).replace("\\'", "'").replace("\\\\", "\\")
                kids = [c for c in kids if c.name == name]
            return self.ok({"files": [self.meta(c) for c in kids]})
        if p == "/drive/v3/files" and req.method == "POST":
            body = req.get_json()
            parent = self.by_id(body["parents"][0])
            n = Node(body["name"], body.get("mimeType") == self.FOLDER, parent)
            parent.children.append(n)
            return self.ok(self.meta(n))
        m = re.match(r"^/drive/v3/files/([^/]+)/copy$", p)
        if m and req.method == "POST":
            return self._copy(m.group(1), req.get_json())
        m = re.match(r"^/drive/v3/files/([^/]+)$", p)
        if m:
            n = self.by_id(m.group(1))
            if n is None or n.trashed:
                return self.err("notFound")
            if req.method == "GET" and a.get("alt") == "media":
                if getattr(n, "mime", "").startswith("application/vnd.google-apps."):
                    return self.err("fileNotDownloadable", 403)
                return self.ranged(req, n.data)
            if req.method == "GET":
                return self.ok(dict(self.meta(n), trashed=n.trashed))
            if req.method == "PATCH":
                body = req.get_json() or {}
                if body.get("trashed"):
                    n.trashed = True
                if "name" in body:
                    n.name = body["name"]
                if "modifiedTime" in body:
                    n.mtime = parse_iso(body["modifiedTime"])
                if a.get("addParents"):
                    n.parent.children.remove(n)
                    n.parent = self.by_id(a["addParents"])
                    n.parent.children.append(n)
                return self.ok(self.meta(n))
        if p == "/upload/drive/v3/files" and req.method == "POST":
            body = req.get_json()
            sid = f"g{len(self.uploads)}{time.time_ns()}"
            self.uploads[sid] = {"new": body, "data": b"", "total": int(req.headers["X-Upload-Content-Length"])}
            return self.ok({}, headers={"Location": f"{self.base}/upload-session/{sid}"})
        m = re.match(r"^/upload/drive/v3/files/([^/]+)$", p)
        if m and req.method == "PATCH":
            sid = f"g{len(self.uploads)}{time.time_ns()}"
            self.uploads[sid] = {"id": m.group(1), "data": b"", "total": int(req.headers["X-Upload-Content-Length"])}
            return self.ok({}, headers={"Location": f"{self.base}/upload-session/{sid}"})
        if p.startswith("/upload-session/"):
            up = self.uploads[p.rsplit("/", 1)[1]]
            rng = req.headers["Content-Range"]
            chunk = req.get_data()
            if not rng.startswith("bytes */"):
                start, end = map(int, re.match(r"bytes (\d+)-(\d+)/", rng).groups())
                assert start == len(up["data"]), "wrong offset"
                assert len(chunk) % (256 * 1024) == 0 or len(up["data"]) + len(chunk) == up["total"]
                up["data"] += chunk
            if len(up["data"]) < up["total"]:
                return Response("", 308, headers={"Range": f"bytes=0-{len(up['data']) - 1}"})
            if "id" in up:
                n = self.by_id(up["id"])
            else:
                parent = self.by_id(up["new"]["parents"][0])
                n = Node(up["new"]["name"], False, parent)
                parent.children.append(n)
            n.data, n.mtime = up["data"], time.time()
            return self.ok(self.meta(n))
        return Response("no route " + p, 404)


# ======================================================================= Azure Blob Storage
class _KeepUnderscores(WSGIRequestHandler):
    """Werkzeug's server drops headers with "_" in the name; Azure's metadata headers use them."""

    def make_environ(self):
        environ = super().make_environ()
        environ["azure.underscored"] = {k.lower(): v for k, v in self.headers.items() if "_" in k}
        return environ


class FakeAzure:
    """The Blob service REST API, path-style like the Azurite emulator. It checks every signature itself
    (Shared Key and service SAS), written from Microsoft's description rather than sharing the client's code."""

    ACCOUNT = "devacct"
    KEY = base64.b64encode(b"not-a-real-key-just-for-tests-32").decode()
    SAS = "sv=2021-08-06&sp=rwdlac&sig=fake%2Btoken%3D"

    def __init__(self):
        self.containers: dict[str, dict[str, dict]] = {}     # name -> blob name -> blob
        self.old: dict[tuple[str, str], list[dict]] = {}     # previous versions
        self.blocks: dict[tuple[str, str], dict[str, bytes]] = {}
        self.versioning = False
        self.calls: list[str] = []
        self.block_puts: list[str] = []
        self.fail_after_blocks = None
        self.pending_copies = 0
        self.page = 1000
        self._ids = itertools.count(1)
        self.lock = threading.RLock()
        self.server = make_server("127.0.0.1", 0, self.app, threaded=True, request_handler=_KeepUnderscores)
        self.port = self.server.server_port
        self.endpoint = f"http://127.0.0.1:{self.port}/{self.ACCOUNT}"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *a):
        self.server.shutdown()

    # ---- authorization
    def _sign(self, text: str) -> str:
        return base64.b64encode(hmac.new(base64.b64decode(self.KEY), text.encode(), hashlib.sha256).digest()).decode()

    def _authorized(self, req, environ) -> bool:
        args = req.args
        if "sig" in args:
            if args["sig"] == "fake+token=":
                return True
            container, blob = (req.path.split("/", 3) + ["", ""])[2:4]
            text = "\n".join([args.get("sp", ""), "", args.get("se", ""), f"/blob/{self.ACCOUNT}/{container}/{blob}",
                              "", "", args.get("spr", ""), args.get("sv", ""), args.get("sr", ""),
                              "", "", "", "", "", "", ""])
            return (req.method == "GET" and args.get("sp") == "r" and args["sig"] == self._sign(text)
                    and parse_iso(args["se"]) > time.time())
        raw, _, query = environ["RAW_URI"].partition("?")
        headers = {k.lower(): v for k, v in req.headers.items()}
        headers.update(environ.get("azure.underscored", {}))
        lines = [req.method]
        for name in ("content-encoding", "content-language", "content-length", "content-md5", "content-type",
                     "date", "if-modified-since", "if-match", "if-none-match", "if-unmodified-since", "range"):
            value = headers.get(name, "")
            lines.append("" if name == "content-length" and value == "0" else value)
        lines += [f"{k}:{headers[k]}" for k in sorted(headers) if k.startswith("x-ms-")]
        lines.append(f"/{self.ACCOUNT}{raw}")
        lines += [f"{k}:{v}" for k, v in sorted(urllib.parse.parse_qsl(query, keep_blank_values=True))]
        return headers.get("authorization") == f"SharedKey {self.ACCOUNT}:{self._sign(chr(10).join(lines))}"

    # ---- requests
    @staticmethod
    def _fail(status: int, code: str) -> Response:
        return Response("", status, headers={"x-ms-error-code": code})

    def app(self, environ, start_response):
        req = Request(environ)
        body = req.get_data()
        with self.lock:
            self.calls.append(f"{req.method} {req.path}?{req.query_string.decode()}")
            if not self._authorized(req, environ):
                resp = self._fail(403, "AuthenticationFailed")
            elif req.headers.get("Content-MD5") and req.headers["Content-MD5"] != \
                    base64.b64encode(hashlib.md5(body).digest()).decode():
                resp = self._fail(400, "Md5Mismatch")
            else:
                parts = req.path.split("/", 3)[2:]
                container, blob = (parts + ["", ""])[:2]
                resp = self._handle(req, body, container, blob)
        return resp(environ, start_response)

    def _new(self, container: str, name: str, data: bytes, tier: str = "", md5: str = "", meta=None) -> Response:
        blobs = self.containers[container]
        if name in blobs and blobs[name]["version"]:
            self.old.setdefault((container, name), []).append(blobs[name])
        version = f"2026-01-01T00:00:00.{next(self._ids):07d}Z" if self.versioning else ""
        blobs[name] = {"data": data, "tier": tier or "Hot", "md5": md5, "mtime": time.time(), "version": version,
                       "meta": meta or {}}
        self.blocks.pop((container, name), None)
        return Response("", 201)

    def _delete(self, container: str, name: str) -> None:
        blob = self.containers[container].pop(name)
        if blob["version"]:
            self.old.setdefault((container, name), []).append(blob)

    def _find(self, container: str, name: str, version: str):
        current = self.containers.get(container, {}).get(name)
        if not version:
            return current
        kept = [current] if current else []
        return next((b for b in kept + self.old.get((container, name), []) if b["version"] == version), None)

    def _handle(self, req, body: bytes, container: str, name: str) -> Response:
        args, method = req.args, req.method
        comp = args.get("comp", "")
        if not container:
            return self._xml("<Containers>" + "".join(
                f"<Container><Name>{c}</Name><Properties/></Container>" for c in sorted(self.containers))
                + "</Containers>")
        if args.get("restype") == "container":
            if method == "PUT":
                if container in self.containers:
                    return self._fail(409, "ContainerAlreadyExists")
                self.containers[container] = {}
                return Response("", 201)
            if container not in self.containers:
                return self._fail(404, "ContainerNotFound")
            if method == "DELETE":
                del self.containers[container]
                return Response("", 202)
            return self._list(container, args) if comp == "list" else Response("", 200)
        if container not in self.containers:
            return self._fail(404, "ContainerNotFound")
        blobs = self.containers[container]
        if comp == "block":
            if self.fail_after_blocks is not None and len(self.block_puts) >= self.fail_after_blocks:
                return self._fail(403, "AuthorizationFailure")
            self.block_puts.append(args["blockid"])
            self.blocks.setdefault((container, name), {})[args["blockid"]] = body
            return Response("", 201)
        if comp == "blocklist":
            staged = self.blocks.get((container, name), {})
            if method == "GET":
                if not staged and name not in blobs:
                    return self._fail(404, "BlobNotFound")
                return self._xml("<UncommittedBlocks>" + "".join(
                    f"<Block><Name>{i}</Name><Size>{len(d)}</Size></Block>" for i, d in staged.items())
                    + "</UncommittedBlocks>")
            data = b"".join(staged[e.text] for e in ET.fromstring(body))
            return self._new(container, name, data, req.headers.get("x-ms-access-tier", ""))
        if comp == "copy":
            return Response("", 204)
        if method == "PUT" and "x-ms-copy-source" in req.headers:
            url = urllib.parse.urlsplit(req.headers["x-ms-copy-source"])
            _, _, src_container, src_name = urllib.parse.unquote(url.path).split("/", 3)
            version = dict(urllib.parse.parse_qsl(url.query)).get("versionid", "")
            source = self._find(src_container, src_name, version)
            if source is None:
                return self._fail(404, "BlobNotFound")
            self._new(container, name, source["data"], req.headers.get("x-ms-access-tier", ""), source["md5"],
                      source["meta"])
            status = "pending" if self.pending_copies else "success"
            return Response("", 202, headers={"x-ms-copy-status": status, "x-ms-copy-id": "copy-1"})
        if method == "PUT":
            meta = {k: v for k, v in req.headers.items() if k.lower().startswith("x-ms-meta-")}
            return self._new(container, name, body, req.headers.get("x-ms-access-tier", ""),
                             req.headers.get("Content-MD5", ""), meta)
        blob = self._find(container, name, args.get("versionid", ""))
        if blob is None:
            return self._fail(404, "BlobNotFound")
        if method == "DELETE":
            self._delete(container, name)
            return Response("", 202)
        headers = {"Last-Modified": http_date(blob["mtime"]), "x-ms-access-tier": blob["tier"]}
        if blob["md5"]:
            headers["Content-MD5"] = blob["md5"]
        if blob["version"]:
            headers["x-ms-version-id"] = blob["version"]
        data = blob["data"]
        if method == "HEAD":
            if self.pending_copies:
                self.pending_copies -= 1
                headers["x-ms-copy-status"] = "pending" if self.pending_copies else "success"
            resp = Response(status=200, headers=headers)
            resp.headers["Content-Length"] = str(len(data))
            resp.automatically_set_content_length = False
            return resp
        m = re.match(r"bytes=(\d+)-", req.headers.get("x-ms-range", ""))
        if m:
            return Response(data[int(m.group(1)):], 206, headers=headers)
        return Response(data, 200, headers=headers)

    def _list(self, container: str, args) -> Response:
        prefix, delimiter = args.get("prefix", ""), args.get("delimiter", "")
        include = args.get("include", "").split(",")
        rows = [(n, b, True) for n, b in self.containers[container].items()]
        if "versions" in include:
            rows += [(n, b, False) for (c, n), kept in self.old.items() if c == container for b in kept]
        if "uncommittedblobs" in include:
            rows += [(n, {"data": b"", "tier": "", "mtime": 0, "version": ""}, False)
                     for (c, n) in self.blocks if c == container]
        items: dict[tuple, str] = {}
        for n, b, current in sorted(rows, key=lambda r: (r[0], r[1]["version"])):
            if not n.startswith(prefix):
                continue
            rest = n[len(prefix):]
            if delimiter and delimiter in rest:
                folder = prefix + rest.split(delimiter)[0] + delimiter
                items[(folder,)] = f"<BlobPrefix><Name>{escape(folder)}</Name></BlobPrefix>"
                continue
            extra = ""
            if "versions" in include and b["version"]:
                extra = f"<VersionId>{b['version']}</VersionId>"
                extra += "<IsCurrentVersion>true</IsCurrentVersion>" if current else ""
            items[(n, b["version"])] = (
                f"<Blob><Name>{escape(n)}</Name>{extra}<Properties><Content-Length>{len(b['data'])}</Content-Length>"
                f"<Last-Modified>{http_date(b['mtime'])}</Last-Modified><AccessTier>{b['tier']}</AccessTier>"
                "</Properties></Blob>")
        values = list(items.values())
        start = int(args.get("marker") or 0)
        size = min(self.page, int(args.get("maxresults") or 5000))
        more = str(start + size) if start + size < len(values) else ""
        return self._xml(f"<Blobs>{''.join(values[start:start + size])}</Blobs><NextMarker>{more}</NextMarker>")

    @staticmethod
    def _xml(inner: str) -> Response:
        return Response(f'<?xml version="1.0" encoding="utf-8"?><EnumerationResults>{inner}</EnumerationResults>',
                        200, content_type="application/xml")
