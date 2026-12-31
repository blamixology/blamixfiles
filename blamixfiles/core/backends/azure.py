"""Azure Blob Storage, spoken to over its REST API (no SDK).

Mapping to folders is the same as for S3: "/" lists the containers, "/container/a/b" is the
prefix "a/b/". A folder exists when something is stored under it (or an empty "name/" marker,
which "New folder" creates). Site fields: username = storage account name, password = an
account key or a SAS token, host = endpoint (empty = <account>.blob.core.windows.net; for the
Azurite emulator http://127.0.0.1:10000/<account>), s3_storage_class = access tier of uploads.
"""
from __future__ import annotations

import base64
import binascii
import dataclasses
import hashlib
import hmac
import io
import time
import xml.etree.ElementTree as ET
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from email.utils import formatdate, parsedate_to_datetime
from typing import BinaryIO
from urllib.parse import parse_qsl, quote, unquote, urlsplit

import httpx

from .. import proxy
from ..vfs import Backend, BackendError, Capabilities, Entry, ProgressFn, Version
from . import STORAGE_CLASSES

API_VERSION = "2021-08-06"
MB = 1024 * 1024
BLOCK = 256 * 1024
SINGLE = 8 * MB                     # up to this a file is one PUT; bigger ones go up in blocks, and can resume
PART = 8 * MB                       # block size (grows for huge files: a blob holds 50,000 blocks)
MAX_PARTS = 50_000
PARALLEL = 4                        # blocks in flight at once
TRIES = 3                           # for "busy" answers
SHARE_DEFAULT = 24 * 3600
SHARE_MAX = 7 * 24 * 3600


class AzureBackend(Backend):
    name = "azure"
    caps = Capabilities(copy=True, copy_overwrites=True, resume=False, rename=True, chmod=False, set_mtime=False,
                        symlinks=False, atomic_replace=True, extra={"share": "required", "versions": True})

    def __init__(self, site):
        self.site = site
        self.client: httpx.Client | None = None
        self.account = site.username.strip()
        self.key = b""
        self.sas: list[tuple[str, str]] = []
        self.endpoint = ""

    # ------------------------------------------------------------ connection
    def connect(self) -> None:
        site = self.site
        if not self.account:
            raise BackendError("Enter the storage account name as the user name.")
        secret = (site.password or "").strip()
        if "sig=" in secret:
            self.sas = parse_qsl(secret.split("?", 1)[-1])
            self.caps = dataclasses.replace(self.caps, extra={"versions": True})   # a SAS can't sign links
        else:
            try:
                self.key = base64.b64decode(secret, validate=True)
            except (binascii.Error, ValueError):
                self.key = b""
            if not self.key:
                raise BackendError("Login failed: the password must be an account key or a SAS token.")
        host = site.host.strip() or f"{self.account}.blob.core.windows.net"
        if "://" not in host:
            port = f":{site.port}" if site.port and site.port != 443 else ""
            host = f"https://{host}{port}"
        self.endpoint = host.rstrip("/")
        self.client = httpx.Client(timeout=httpx.Timeout(60, connect=15), verify=site.tls_verify,
                                   proxy=proxy.http_url(site, urlsplit(self.endpoint).hostname or ""),
                                   headers={"User-Agent": "BlamixFiles"})
        try:
            top = site.remote_dir.strip("/").split("/", 1)[0]
            if top:
                self._request("GET", top, path="/" + top,
                              params={"restype": "container", "comp": "list", "maxresults": "1"})
            else:
                self._request("GET", path="/", params={"comp": "list", "maxresults": "1"})
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self.client is not None:
            self.client.close()
            self.client = None

    @property
    def connected(self) -> bool:
        return self.client is not None

    def home(self) -> str:
        return "/" + self.site.remote_dir.strip("/") if self.site.remote_dir.strip("/") else "/"

    # ------------------------------------------------------------ requests
    @staticmethod
    def _split(path: str) -> tuple[str, str]:
        container, _, key = path.strip("/").partition("/")
        return container, key

    def _url(self, container: str, key: str) -> str:
        # HTTP clients resolve "." and "..": such a name would end up addressing another blob
        if any(part in (".", "..") for part in f"{container}/{key}".split("/")):
            raise BackendError('Names containing "." or ".." folders can\'t be used here')
        url = self.endpoint
        if container:
            url += "/" + quote(container, safe="")
            if key:
                url += "/" + quote(key, safe="/")
        return url or "/"

    def _sign(self, request: httpx.Request) -> None:
        """Shared Key: HMAC over the verb, a fixed set of headers, x-ms-* headers and the resource."""
        h = request.headers
        length = h.get("content-length", "")
        standard = [h.get("content-encoding", ""), h.get("content-language", ""), "" if length == "0" else length,
                    h.get("content-md5", ""), h.get("content-type", ""), "", h.get("if-modified-since", ""),
                    h.get("if-match", ""), h.get("if-none-match", ""), h.get("if-unmodified-since", ""),
                    h.get("range", "")]
        ms = "".join(f"{k}:{v.strip()}\n" for k, v in sorted((k.lower(), v) for k, v in h.items())
                     if k.startswith("x-ms-"))
        raw = request.url.raw_path.decode("ascii")
        where, _, query = raw.partition("?")
        resource = f"/{self.account}{where}" + "".join(
            f"\n{k.lower()}:{v}" for k, v in sorted(parse_qsl(query, keep_blank_values=True)))
        text = "\n".join([request.method, *standard]) + "\n" + ms + resource
        h["Authorization"] = f"SharedKey {self.account}:{self._hmac(text)}"

    def _hmac(self, text: str) -> str:
        return base64.b64encode(hmac.new(self.key, text.encode("utf-8"), hashlib.sha256).digest()).decode()

    def _build(self, method: str, container: str, key: str, params: dict | None, headers: dict | None,
               content) -> httpx.Request:
        if self.client is None:
            raise ConnectionError("Not connected")
        query = [*(params or {}).items(), *self.sas]
        h = {"x-ms-version": API_VERSION, "x-ms-date": formatdate(usegmt=True), **(headers or {})}
        if content is None and method in ("PUT", "POST"):
            content = b""
        request = self.client.build_request(method, self._url(container, key), params=query or None,
                                            headers=h, content=content)
        if not self.sas:
            self._sign(request)
        return request

    def _request(self, method: str, container: str = "", key: str = "", *, path: str, params=None,
                 headers=None, content=None, stream: bool = False, ok=(200, 201, 202, 204, 206)):
        """One call. `content` is bytes (retried when the service is busy) or an iterator (sent once)."""
        tries = TRIES if content is None or isinstance(content, bytes) else 1
        for attempt in range(1, tries + 1):
            request = self._build(method, container, key, params, headers, content)
            try:
                r = self.client.send(request, stream=stream)
            except httpx.HTTPError as e:
                raise ConnectionError(str(e) or e.__class__.__name__) from None
            if r.status_code in ok:
                return r
            if r.status_code in (429, 500, 502, 503) and attempt < tries:
                r.close()
                time.sleep(attempt)
                continue
            try:
                r.read()
                raise self._error(r, path)
            finally:
                r.close()

    @staticmethod
    def _error(r: httpx.Response, path: str) -> Exception:
        code = r.headers.get("x-ms-error-code", "")
        if r.status_code == 404:
            return FileNotFoundError(2, "No such file or folder", path)
        if code in ("AuthenticationFailed", "InvalidAuthenticationInfo") or r.status_code == 401:
            return BackendError("Login failed: check the account name and the key (or SAS token).")
        if r.status_code == 403:
            return PermissionError(13, "Access denied", path)
        if code == "BlobArchived":
            return BackendError("This blob is in the Archive tier: rehydrate it in the Azure portal first.")
        if code == "SnapshotsPresent":
            return BackendError("This blob has snapshots, which deleting it would destroy: remove them in the "
                                "Azure portal first.")
        if code == "InvalidBlobOrBlock":
            return BackendError("Azure refused the upload because another program left blocks for this name. "
                                "Rename or delete the existing blob (leftovers expire after 7 days).")
        if code == "ContainerAlreadyExists":
            return BackendError("A container with that name already exists.")
        return BackendError(f"Azure: {code or r.status_code} {r.reason_phrase}".strip())

    # ------------------------------------------------------------ listing
    def _pages(self, container: str, path: str, params: dict):
        params = dict(params, comp="list")
        while True:
            r = self._request("GET", container, path=path, params=params)
            root = ET.fromstring(r.content)
            yield root
            marker = root.findtext("NextMarker")
            if not marker:
                return
            params["marker"] = marker

    @staticmethod
    def _name(node) -> str:
        n = node.find("Name")
        if n is None:
            return ""
        return unquote(n.text or "") if n.get("Encoded") == "true" else (n.text or "")

    @staticmethod
    def _time(text: str | None) -> float:
        return parsedate_to_datetime(text).timestamp() if text else 0.0

    def _blobs(self, container: str, path: str, prefix: str, **extra):
        return self._pages(container, path, {"restype": "container", "prefix": prefix, **extra})

    def list(self, path: str) -> list[Entry]:
        container, key = self._split(path)
        if not container:
            return [Entry(name=self._name(c), path="/" + self._name(c), is_dir=True,
                          mtime=self._time(c.findtext("Properties/Last-Modified")))
                    for root in self._pages("", path, {}) for c in root.iter("Container")]
        prefix = key.rstrip("/") + "/" if key else ""
        out: list[Entry] = []
        for root in self._blobs(container, path, prefix, delimiter="/"):
            for node in root.iter("BlobPrefix"):
                name = self._name(node)[len(prefix):].rstrip("/")
                if name:
                    out.append(Entry(name=name, path=f"/{container}/{prefix}{name}", is_dir=True))
            for node in root.iter("Blob"):
                full = self._name(node)
                name = full[len(prefix):]
                if not name or name.endswith("/"):        # the folder marker itself
                    continue
                out.append(Entry(name=name, path=f"/{container}/{full}",
                                 size=int(node.findtext("Properties/Content-Length") or 0),
                                 mtime=self._time(node.findtext("Properties/Last-Modified")),
                                 storage=node.findtext("Properties/AccessTier") or ""))
        return out

    def _head(self, container: str, key: str, path: str, **params) -> httpx.Headers | None:
        try:
            return self._request("HEAD", container, key, path=path, params=params or None).headers
        except FileNotFoundError:
            return None

    def _has_blobs(self, container: str, path: str, prefix: str) -> bool:
        root = next(self._blobs(container, path, prefix, maxresults="1"))
        return next(root.iter("Blob"), None) is not None

    def stat(self, path: str) -> Entry | None:
        container, key = self._split(path)
        name = self.basename(path)
        if not container:
            return Entry(name="/", path="/", is_dir=True)
        if not key:
            found = self._head(container, "", path, restype="container")
            return None if found is None else Entry(name=container, path="/" + container, is_dir=True)
        h = self._head(container, key, path)
        if h is not None:
            return Entry(name=name, path=path, size=int(h.get("content-length", 0)),
                         mtime=self._time(h.get("last-modified")), storage=h.get("x-ms-access-tier", ""))
        if self._has_blobs(container, path, key.rstrip("/") + "/"):
            return Entry(name=name, path=path, is_dir=True)
        return None

    # ------------------------------------------------------------ changes
    def mkdir(self, path: str) -> None:
        container, key = self._split(path)
        if not key:
            self._request("PUT", container, path=path, params={"restype": "container"})
            return
        self._request("PUT", container, key.rstrip("/") + "/", path=path,
                      headers={"x-ms-blob-type": "BlockBlob", "x-ms-meta-hdi_isfolder": "true"})

    def makedirs(self, path: str) -> None:
        container, key = self._split(path)
        if container and self.stat("/" + container) is None:
            self.mkdir("/" + container)
        if key and self.stat(path) is None:       # parent "folders" don't need to exist
            self.mkdir(path)

    def remove(self, path: str) -> None:
        container, key = self._split(path)
        if not key:
            raise BackendError("Choose a file")
        self._request("DELETE", container, key, path=path)

    def rmdir(self, path: str) -> None:
        container, key = self._split(path)
        if not key:
            # unlike S3, Azure deletes a container with everything in it: only allow a truly empty one
            root = next(self._blobs(container, path, "", maxresults="1",
                                    include="versions,snapshots,uncommittedblobs"))
            if next(root.iter("Blob"), None) is not None:
                raise BackendError("The container isn't empty (old versions and unfinished uploads count too).")
            self._request("DELETE", container, path=path, params={"restype": "container"})
            return
        if self.list(path):
            raise BackendError("Folder is not empty")
        try:
            self._request("DELETE", container, key.rstrip("/") + "/", path=path)
        except FileNotFoundError:
            pass                                  # a folder that never had a marker

    def remove_tree(self, path: str, progress=None) -> None:   # (progress comes per item from the caller)
        container, key = self._split(path)
        if not key:
            raise BackendError("Deleting a whole container isn't allowed from here: empty it first, "
                               "then delete it in the Azure portal.")
        prefix = key.rstrip("/") + "/"
        names = [self._name(n) for root in self._blobs(container, path, prefix) for n in root.iter("Blob")]
        for name in sorted(names, reverse=True):      # children before markers
            try:
                self._request("DELETE", container, name, path=f"/{container}/{name}")
            except FileNotFoundError:
                pass

    def rename(self, src: str, dst: str) -> None:
        if self._split(src) == self._split(dst):
            return                                    # "copy, then delete the source" would delete the file
        st = self.stat(src)
        if st is None:
            raise FileNotFoundError(2, "No such file", src)
        if st.is_dir:
            raise BackendError("Renaming folders isn't supported on Azure (it would copy every blob).")
        self.copy(src, dst)
        self.remove(src)

    def copy(self, src: str, dst: str, tick=None) -> None:
        sc, sk = self._split(src)
        dc, dk = self._split(dst)
        if not dk:
            raise BackendError("Choose a container first: files can't be stored at the top level")
        head = self._head(sc, sk, src)
        if head is None:
            raise FileNotFoundError(2, "No such file", src)
        self._copy_blob(self._url(sc, sk), head.get("x-ms-access-tier", ""), dc, dk, dst, tick)

    def _copy_blob(self, source: str, tier: str, dc: str, dk: str, dst: str, tick=None) -> None:
        if self.sas:
            source += ("&" if "?" in source else "?") + "&".join(f"{k}={quote(v, safe='')}" for k, v in self.sas)
        headers = {"x-ms-copy-source": source}
        if tier:                        # a copy would otherwise get the account's default tier
            headers["x-ms-access-tier"] = tier
        h = self._request("PUT", dc, dk, path=dst, headers=headers).headers
        status, copy_id = h.get("x-ms-copy-status", "success"), h.get("x-ms-copy-id", "")
        delay = 0.2
        while status == "pending":
            try:
                if tick:
                    tick()
            except BaseException:
                try:
                    self._request("PUT", dc, dk, path=dst, params={"comp": "copy", "copyid": copy_id},
                                  headers={"x-ms-copy-action": "abort"})
                except Exception:  # noqa: BLE001
                    pass
                raise
            time.sleep(delay)
            delay = min(2.0, delay * 2)
            h = self._head(dc, dk, dst)
            status = "failed" if h is None else h.get("x-ms-copy-status", "success")
        if status != "success":
            raise BackendError(f"The server couldn't copy the file ({status}).")

    # ------------------------------------------------------------ sharing and versions
    def share_link(self, path: str, expires: int = 0) -> str:
        """A service SAS: a signed, read-only, expiring address for one blob."""
        if not self.key:
            raise BackendError("Links are signed with the account key: a SAS login can't make them")
        container, key = self._split(path)
        st = self.stat(path)
        if st is None:
            raise FileNotFoundError(2, "No such file", path)
        if st.is_dir or not key:
            raise BackendError("Azure can only share single files")
        expires = expires or SHARE_DEFAULT
        if not 0 < expires <= SHARE_MAX:
            raise BackendError("An Azure link can last at most 7 days")
        until = datetime.fromtimestamp(time.time() + expires, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        protocol = "https" if self.endpoint.startswith("https://") else "https,http"
        # permissions, start, expiry, resource, identifier, IP, protocol, version, kind,
        # snapshot, encryption scope, and five response-header overrides
        fields = ["r", "", until, f"/blob/{self.account}/{container}/{key}", "", "", protocol, API_VERSION, "b",
                  "", "", "", "", "", "", ""]
        query = {"sv": API_VERSION, "sp": "r", "se": until, "sr": "b", "spr": protocol,
                 "sig": self._hmac("\n".join(fields))}
        return self._url(container, key) + "?" + "&".join(f"{k}={quote(v, safe='')}" for k, v in query.items())

    def _version_nodes(self, container: str, path: str, prefix: str, **extra):
        for root in self._blobs(container, path, prefix, include="versions", **extra):
            yield from root.iter("Blob")

    def versions(self, path: str) -> list[Version]:
        container, key = self._split(path)
        if not key:
            raise BackendError("Choose a file")
        out = [Version(n.findtext("VersionId"), self._time(n.findtext("Properties/Last-Modified")),
                       int(n.findtext("Properties/Content-Length") or 0),
                       n.findtext("IsCurrentVersion") == "true")
               for n in self._version_nodes(container, path, key)
               if self._name(n) == key and n.findtext("VersionId")]
        out.sort(key=lambda v: (v.latest, v.id), reverse=True)     # ids are timestamps
        return out

    def restore_version(self, path: str, version_id: str) -> None:
        container, key = self._split(path)
        now = self._head(container, key, path)
        # a current blob without a version id would be overwritten for good (versioning is off)
        if now is not None and not now.get("x-ms-version-id"):
            raise BackendError("Versioning isn't switched on for this account, so restoring could overwrite "
                               "the current file for good. Download the old version instead.")
        old = self._head(container, key, path, versionid=version_id)
        if old is None:
            raise FileNotFoundError(2, "No such version", path)
        source = self._url(container, key) + "?versionid=" + quote(version_id, safe="")
        self._copy_blob(source, old.get("x-ms-access-tier", ""), container, key, path)

    def download_version(self, path: str, version_id: str, fp: BinaryIO) -> None:
        self._get(path, fp, params={"versionid": version_id})

    def deleted_files(self, path: str) -> list[Entry]:
        container, key = self._split(path)
        if not container:
            raise BackendError("Open a container first")
        prefix = key.rstrip("/") + "/" if key else ""
        newest: dict[str, float] = {}
        current: set[str] = set()
        for n in self._version_nodes(container, path, prefix, delimiter="/"):
            full = self._name(n)
            if not n.findtext("VersionId") or n.findtext("IsCurrentVersion") == "true":
                current.add(full)
            else:
                newest[full] = max(newest.get(full, 0.0), self._time(n.findtext("Properties/Last-Modified")))
        return [Entry(name=full[len(prefix):], path=f"/{container}/{full}", mtime=mtime)
                for full, mtime in sorted(newest.items())
                if full not in current and full[len(prefix):] and not full.endswith("/")]

    def checksum(self, path, algos=("sha256", "md5")):
        """The blob's stored Content-MD5: there for files uploaded in one piece."""
        if "md5" not in algos:
            return None
        container, key = self._split(path)
        try:
            h = self._head(container, key, path)
            digest = base64.b64decode(h.get("content-md5", "") if h is not None else "", validate=True)
        except Exception:  # noqa: BLE001
            return None
        return ("md5", digest.hex()) if len(digest) == 16 else None

    # ------------------------------------------------------------ data
    def _get(self, path: str, fp: BinaryIO, offset: int = 0, progress: ProgressFn | None = None,
             params: dict | None = None) -> None:
        container, key = self._split(path)
        headers = {"x-ms-range": f"bytes={offset}-"} if offset else None
        r = self._request("GET", container, key, path=path, params=params, headers=headers, stream=True)
        try:
            if offset and r.status_code != 206:
                raise BackendError("The server ignored the request to continue the download")
            for chunk in r.iter_bytes(BLOCK):
                fp.write(chunk)
                if progress:
                    progress(len(chunk))
        except httpx.HTTPError as e:
            raise ConnectionError(str(e) or e.__class__.__name__) from None
        finally:
            r.close()

    def download(self, path: str, fp: BinaryIO, offset: int = 0,
                 progress: ProgressFn | None = None) -> None:
        self._get(path, fp, offset, progress)

    def _tier(self) -> dict:
        chosen = getattr(self.site, "s3_storage_class", "").strip()
        if not chosen:
            return {}
        tiers = STORAGE_CLASSES["azure"]             # the service is particular about the spelling
        return {"x-ms-access-tier": next((t for t in tiers if t.lower() == chosen.lower()), chosen)}

    def upload(self, fp: BinaryIO, path: str, offset: int = 0,
               progress: ProgressFn | None = None) -> None:
        if offset:
            raise BackendError("Azure block blobs can't be appended to")
        container, key = self._split(path)
        if not key:
            raise BackendError("Choose a container first: files can't be stored at the top level")
        start = fp.tell()
        fp.seek(0, 2)
        size = fp.tell() - start
        fp.seek(start)
        if size > SINGLE:
            self._blocks(fp, start, size, container, key, path, progress)
            return
        data = fp.read(size)

        def body():
            for i in range(0, len(data), BLOCK):
                chunk = data[i:i + BLOCK]
                yield chunk
                if progress:
                    progress(len(chunk))      # may raise Cancelled: the request then never completes

        headers = {"x-ms-blob-type": "BlockBlob", "Content-Length": str(len(data)),
                   "Content-MD5": base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode(),
                   **self._tier()}
        self._request("PUT", container, key, path=path, headers=headers, content=body() if data else b"")

    # ---- resumable block upload
    # Azure keeps uncommitted blocks for 7 days. A block's id holds its number and the MD5 of its
    # content (which the service checks on arrival), so the next upload of the same file to the same
    # name can tell which blocks are already there. Nothing is stored locally.
    @staticmethod
    def _part_size(size: int) -> int:
        need = -(-size // MAX_PARTS)
        return max(PART, -(-need // MB) * MB)

    def _uncommitted(self, container: str, key: str, path: str) -> dict[str, int]:
        try:
            r = self._request("GET", container, key, path=path,
                              params={"comp": "blocklist", "blocklisttype": "uncommitted"})
            return {b.findtext("Name"): int(b.findtext("Size") or 0)
                    for b in ET.fromstring(r.content).iter("Block")}
        except (FileNotFoundError, PermissionError, BackendError):
            return {}                                  # nothing there, or not allowed to ask

    def _blocks(self, fp, start, size, container, key, path, progress) -> None:
        part = self._part_size(size)
        there = self._uncommitted(container, key, path)
        skip = getattr(progress, "skip", None)
        ids: list[str] = []

        def send(block_id: str, data: bytes, md5: str) -> int:
            self._request("PUT", container, key, path=path, params={"comp": "block", "blockid": block_id},
                          headers={"Content-MD5": md5}, content=data)
            return len(data)

        pool = ThreadPoolExecutor(max_workers=PARALLEL, thread_name_prefix="azure-block")
        running: set = set()
        try:
            for n in range((size + part - 1) // part):
                fp.seek(start + n * part)
                data = fp.read(min(part, size - n * part))
                digest = hashlib.md5(data, usedforsecurity=False)
                block_id = base64.b64encode(f"{n:05d}-{digest.hexdigest()}".encode()).decode()
                ids.append(block_id)
                if there.get(block_id) == len(data):
                    if skip:
                        skip(len(data))
                    continue
                while len(running) >= PARALLEL:
                    running = self._collect(running, progress)
                running.add(pool.submit(send, block_id, data, base64.b64encode(digest.digest()).decode()))
            while running:
                running = self._collect(running, progress)
        except BaseException:
            pool.shutdown(wait=True, cancel_futures=True)
            raise                                      # what arrived stays: next time continues there
        pool.shutdown(wait=True)
        xml = "".join(f"<Latest>{i}</Latest>" for i in ids)
        self._request("PUT", container, key, path=path, params={"comp": "blocklist"}, headers=self._tier(),
                      content=f'<?xml version="1.0" encoding="utf-8"?><BlockList>{xml}</BlockList>'.encode())

    @staticmethod
    def _collect(running: set, progress) -> set:
        done, rest = wait(running, return_when=FIRST_COMPLETED)
        for f in done:
            length = f.result()
            if progress:
                progress(length)                        # may raise Cancelled (or wait for the speed limit)
        return rest

    def write_bytes(self, path: str, data: bytes, atomic: bool = True) -> None:
        # a PUT replaces the blob in one step: no temp file needed
        self.upload(io.BytesIO(data), path)
