"""Transfer queue: parallel workers, per-site limits, resume, retry, overwrite policy.

Qt-free: the GUI subscribes with `on_change` (called from worker threads; the GUI
marshals it onto the UI thread), the CLI just waits.

Each worker keeps its own connection per site (FTP and SFTP can't run two
transfers on one channel). `connector(site)` makes those connections; the GUI
passes one that opens extra SFTP channels on the already-authenticated SSH
connection, so 2FA sites don't prompt again for every worker.
"""
from __future__ import annotations

import heapq
import itertools
import hashlib
import os
import shutil
import stat as statmod
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

from .errors import friendly, is_connection_error, is_unreachable
from .links import FOLLOW, RECREATE, SKIP, loops, portable, stays_inside
from . import rollback, tarstream
from .checksum import ALGOS
from .partial import is_part, part_name
from .pipe import Pipe
from .ratelimit import TokenBucket
from .vfs import Backend, BackendError, Cancelled, CopyUnsupported, Entry

POLICIES = {
    "ask": "Ask",                      # (GUI only; the CLI treats it as overwrite)
    "overwrite": "Overwrite",
    "newer": "Overwrite if source is newer",
    "resume": "Resume / overwrite if different size",
    "skip": "Skip existing",
}

QUEUED, RUNNING, DONE, FAILED, SKIPPED, CANCELLED = (
    "queued", "running", "done", "failed", "skipped", "cancelled")
FINISHED = (DONE, FAILED, SKIPPED, CANCELLED)

_ids = itertools.count(1)

# an existing file this much older than the source is an older version, not the start of it
# (generous: FTP listings only give minutes)
STALE_AFTER = 90.0
LISTING_GOOD_FOR = 600.0      # how long a folder listing answers "is the file there already?"

_WIN_BAD = set('<>:"|?*')
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_local_name(name: str, windows: bool | None = None) -> str:
    """A file name from the server, made safe to create locally. Names that could
    climb out of the target folder ('..', 'a/b', 'a\\b' on Windows) are refused;
    characters Windows can't store are replaced."""
    windows = (os.name == "nt") if windows is None else windows
    seps = ("/", "\\") if windows else ("/",)
    if not name or name in (".", "..") or "\x00" in name or any(sep in name for sep in seps):
        raise BackendError(f"Refusing unsafe file name from the server: {name!r}")
    if windows:
        name = "".join("_" if c in _WIN_BAD or ord(c) < 32 else c for c in name).rstrip(" .") or "_"
        if name.split(".")[0].upper() in _WIN_RESERVED:
            name = "_" + name
    return name


class _Hashing:
    """Passes writes on, hashing them on the way (for verifying a server-to-server copy)."""

    def __init__(self, fp, hashes: dict):
        self.fp, self.hashes = fp, hashes

    def write(self, data) -> int:
        for h in self.hashes.values():
            h.update(data)
        return self.fp.write(data)


@dataclass
class Job:
    kind: str                     # upload | download
    site: object                  # models.Site
    src: str
    dst: str
    is_dir: bool = False
    size: int = 0
    mtime: float = 0.0
    id: int = field(default_factory=lambda: next(_ids))
    done: int = 0
    status: str = QUEUED
    error: str = ""
    attempts: int = 0
    started: float = 0.0
    finished: float = 0.0
    resumed_from: int = 0
    policy: str = ""              # per-job override ("" = engine policy)
    cancel_flag: bool = False
    key: str = field(default_factory=lambda: uuid.uuid4().hex)   # stable id for the saved queue
    make_parents: bool = False    # create missing parent folders first (sync jobs)
    verified: str = ""            # "sha256"/"md5" when checked, "unsupported", or "" (not checked)
    dst_site: object = None       # relay (server -> server) jobs: where the copy goes
    partial: bool = False         # an earlier attempt may have left a part file to continue
    waiting: bool = False         # queued until the server can be reached again
    order: tuple = ()             # place in the queue (the engine sets it)
    quiet: bool = False           # unattended (folder watch): no "finished" notification
    links: str = ""               # per-job override for symbolic links ("" = engine setting)
    link: bool | None = None      # is the source a link (None = not looked up)
    root: str = ""                # downloads: the local folder a recreated link must stay inside
    seen: Entry | None = None     # the target as listed when its folder was queued…
    seen_at: float = 0.0          # …and when (0 = not known: ask the server)
    backup: str = ""              # sync: keep the target here before replacing it
    preserved: bool = False       # …done (a retry must not keep the half-replaced one instead)

    @property
    def name(self) -> str:
        return os.path.basename(self.src.rstrip("/\\")) or self.src

    @property
    def speed(self) -> float:
        if not self.started:
            return 0.0
        end = self.finished or time.time()
        dt = max(end - self.started, 1e-3)
        return max(0, self.done - self.resumed_from) / dt


Connector = Callable[[object], Backend]
OverwriteAsk = Callable[[Job, Entry], str]   # returns a policy name, "<policy>-all" or "cancel"


class TransferLog:
    """One line per finished file, tab-separated, kept in a plain text file:
    time, status, direction, site, source, destination, bytes, seconds, error.
    Rotated to <name>.1 above 2 MB, so it never grows without bound."""

    MAX_BYTES = 2_000_000

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._file = None             # open while transfers run: reopening per line was slow

    def close(self) -> None:
        with self._lock:
            if self._file is not None:
                self._file.close()
                self._file = None

    def add(self, job: Job) -> None:
        secs = (job.finished or time.time()) - job.started if job.started else 0.0
        fields = [time.strftime("%Y-%m-%d %H:%M:%S"), job.status, job.kind,
                  getattr(job.site, "label", "") or "", job.src, job.dst, str(job.done), f"{secs:.1f}",
                  job.error or ""]
        line = "\t".join(f.replace("\t", " ").replace("\n", " ") for f in fields) + "\n"
        try:
            with self._lock:
                p = os.fspath(self.path)
                if self._file is None:
                    self._file = open(p, "a", encoding="utf-8")   # noqa: SIM115 (closed by close())
                if self._file.tell() > self.MAX_BYTES:
                    self._file.close()
                    self._file = None
                    try:
                        os.replace(p, p + ".1")
                    except OSError:
                        pass                                      # in use elsewhere: rotate later
                    self._file = open(p, "a", encoding="utf-8")   # noqa: SIM115
                self._file.write(line)
                self._file.flush()
        except OSError:
            pass                                       # a log that can't be written never stops a transfer


def read_log(path, last: int = 300) -> list[str]:
    """The last `last` lines of the transfer log (oldest first), or []."""
    try:
        with open(os.fspath(path), encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()[-last:]
    except OSError:
        return []


@dataclass
class _Outage:
    since: float
    pause: float
    next_try: float


class TransferEngine:
    MAX_ATTEMPTS = 3
    PROBE_FIRST = 5.0             # seconds before trying a lost server again; doubles up to PROBE_MAX
    PROBE_MAX = 300.0

    def __init__(self, connector: Connector, workers: int = 3,
                 on_change: Callable[[Job], None] | None = None,
                 policy: str = "overwrite", ask: OverwriteAsk | None = None,
                 preserve_mtime: bool = True, store=None, limit_up: int = 0, limit_down: int = 0,
                 verify: bool = False, log_path=None, wait_online: float = 0, links: str = FOLLOW):
        """store: optional QueueStore (unfinished jobs survive restarts).
        limit_up / limit_down: bytes per second for all transfers together (0 = no limit); a site can
        add its own limits (Site.limit_up_kb / limit_down_kb).
        log_path: a file that gets one line per finished transfer (see TransferLog).
        wait_online: how many seconds to wait for a server that can't be reached before its
        transfers fail (0 = fail after the quick retries)."""
        self.connector = connector
        self.store = store
        self.wait_online = wait_online
        self.links = links
        self._outages: dict[str, _Outage] = {}
        # waiting jobs per site, first in line on top, so picking the next one doesn't walk the queue
        self._ready: dict[str, list[tuple[tuple, int, Job]]] = {}
        self._top = itertools.count()
        self._reorder = False         # jobs were moved or put back: rebuild _ready
        self.verify = verify          # compare checksums after each file (when the server can)
        self.limits = {"upload": TokenBucket(limit_up), "download": TokenBucket(limit_down)}
        self._site_buckets: dict[tuple[str, str], TokenBucket] = {}
        self._ask_lock = threading.Lock()
        self._batch_policy = ""               # an "… for all remaining files" answer (this batch only)
        self.log = TransferLog(log_path) if log_path else None
        self.on_change = on_change or (lambda j: None)
        self.policy = policy
        self.ask = ask
        self.preserve_mtime = preserve_mtime
        self.jobs: list[Job] = []
        self._cv = threading.Condition()
        self._stop = False
        self._paused = False
        self._running_per_site: dict[str, int] = {}
        self._writing: set[tuple[str, str]] = set()      # targets of the running jobs (see _target)
        self._last_emit: dict[int, float] = {}
        self._threads = [threading.Thread(target=self._worker, name=f"transfer-{i}", daemon=True)
                         for i in range(max(1, workers))]
        for t in self._threads:
            t.start()

    # ------------------------------------------------------------ public API
    def upload(self, site, local_path: str, remote_dir: str, remote_join=None) -> Job:
        join = remote_join or (lambda a, b: (a.rstrip("/") + "/" + b) if a != "/" else "/" + b)
        try:
            st = os.stat(local_path)
        except OSError:
            st = os.lstat(local_path)       # a link to nothing can still be recreated
        is_dir = os.path.isdir(local_path)
        name = os.path.basename(local_path.rstrip("/\\"))
        job = Job("upload", site, local_path, join(remote_dir, name), is_dir=is_dir,
                  size=0 if is_dir else st.st_size, mtime=st.st_mtime)
        self._add([job])
        return job

    def download(self, site, entry: Entry, local_dir: str) -> Job:
        job = Job("download", site, entry.path, os.path.join(local_dir, safe_local_name(entry.name)),
                  is_dir=entry.is_dir, size=entry.size, mtime=entry.mtime, link=entry.is_link)
        self._add([job])
        return job

    def relay(self, site, entry: Entry, dst_site, dst_dir: str, dst_join=None, name: str = "",
              policy: str | None = None) -> Job:
        """Copy a file or folder from one server to another (or to another folder on the same one).
        Within one server it copies by itself where it can; otherwise the data passes through
        this computer in a temporary file that is deleted right after."""
        join = dst_join or (lambda a, b: (a.rstrip("/") + "/" + b) if a != "/" else "/" + b)
        job = Job("relay", site, entry.path, join(dst_dir, name or entry.name), is_dir=entry.is_dir,
                  size=entry.size, mtime=entry.mtime, dst_site=dst_site, link=entry.is_link, policy=policy)
        self._add([job])
        return job

    def move(self, job_id: int, where: str) -> None:
        """Reorder a waiting job: where = "top" | "up" | "down" | "bottom"."""
        with self._cv:
            job = next((j for j in self.jobs if j.id == job_id), None)
            if job is None or job.status != QUEUED:
                return
            i = self.jobs.index(job)
            waiting = [k for k, j in enumerate(self.jobs) if j.status == QUEUED]
            pos = waiting.index(i)
            if where == "top":
                target = waiting[0]
            elif where == "bottom":
                target = waiting[-1]
            elif where == "up":
                target = waiting[max(0, pos - 1)]
            else:
                target = waiting[min(len(waiting) - 1, pos + 1)]
            if target == i:
                return
            self.jobs.pop(i)
            self.jobs.insert(target, job)
            self._reorder = True
            self._cv.notify_all()

    def add(self, jobs: list[Job]) -> list[Job]:
        """Queue ready-made jobs (the sync planner builds them with exact source/target paths)."""
        self._add(jobs)
        return jobs

    def cancel(self, job_id: int | None = None) -> None:
        """Cancel one job, or everything that hasn't finished."""
        with self._cv:
            for j in self.jobs:
                if (job_id is None or j.id == job_id) and j.status not in FINISHED:
                    j.cancel_flag = True
                    if j.status == QUEUED:
                        j.status = CANCELLED
                        self._emit(j, force=True)
            self._cv.notify_all()

    def retry(self, job_id: int | None = None) -> None:
        with self._cv:
            for j in self.jobs:
                if (job_id is None or j.id == job_id) and j.status in (FAILED, CANCELLED):
                    j.status, j.error, j.cancel_flag, j.attempts = QUEUED, "", False, 0
                    self._outages.pop(j.site.id, None)     # asked for by hand: try now
                    self._reorder = True
                    self._emit(j, force=True)
            self._cv.notify_all()

    def clear_finished(self) -> list[int]:
        with self._cv:
            gone = [j.id for j in self.jobs if j.status in (DONE, SKIPPED, CANCELLED)]
            self.jobs = [j for j in self.jobs if j.status not in (DONE, SKIPPED, CANCELLED)]
            return gone

    def restore(self, jobs: list[Job], paused: bool = True) -> None:
        """Put back jobs from the saved queue (paused by default, so the user decides)."""
        if not jobs:
            return
        with self._cv:
            self._paused = paused or self._paused
        self._add(jobs)

    def discard_unfinished(self) -> None:
        """Drop everything that hasn't finished (and forget it on disk)."""
        with self._cv:
            for j in self.jobs:
                if j.status not in FINISHED or j.status == FAILED:
                    j.cancel_flag = True
                    if j.status != RUNNING:
                        j.status = CANCELLED
                        self._emit(j, force=True)
            self._cv.notify_all()

    def set_limit(self, direction: str, bytes_per_s: int) -> None:
        self.limits[direction].rate = bytes_per_s

    def set_paused(self, paused: bool) -> None:
        with self._cv:
            self._paused = paused
            self._cv.notify_all()

    @property
    def paused(self) -> bool:
        return self._paused

    def pending(self) -> int:
        with self._cv:
            return sum(1 for j in self.jobs if j.status in (QUEUED, RUNNING))

    def wait(self, timeout: float | None = None) -> bool:
        """Block until the queue is empty (CLI). Returns False on timeout."""
        end = None if timeout is None else time.time() + timeout
        with self._cv:
            while self._busy():
                left = None if end is None else end - time.time()
                if left is not None and left <= 0:
                    return False
                self._cv.wait(0.2 if left is None else min(0.2, left))
        return True

    def shutdown(self) -> None:
        with self._cv:
            self._stop = True
            for j in self.jobs:
                if j.status not in FINISHED:
                    j.cancel_flag = True
            self._cv.notify_all()
        if self.log is not None:
            self.log.close()

    # ------------------------------------------------------------ internals
    def _add(self, jobs: list[Job], after: Job | None = None) -> None:
        with self._cv:
            # an outage nobody is waiting for any more says nothing about new transfers
            busy = {j.site.id for j in self.jobs if j.status in (QUEUED, RUNNING)}
            for sid in {j.site.id for j in jobs} - busy:
                self._outages.pop(sid, None)
            if after is not None and after in self.jobs:
                i = self.jobs.index(after) + 1
                self.jobs[i:i] = jobs
                for n, j in enumerate(jobs):
                    j.order = after.order + (n,)
            else:
                self.jobs.extend(jobs)
                for j in jobs:
                    j.order = (next(self._top),)
            for j in jobs:
                if j.status == QUEUED:
                    heapq.heappush(self._ready.setdefault(j.site.id, []), (j.order, j.id, j))
            if self.store is not None:
                try:
                    self.store.sync_many(jobs)
                except Exception:
                    pass
            for j in jobs:
                self._emit(j, force=True, save=False)
            self._cv.notify_all()

    def _rebuild(self) -> None:
        self._ready = {}
        for i, j in enumerate(self.jobs):
            j.order = (i,)
            if j.status == QUEUED:          # in order already, so each list is a valid heap
                self._ready.setdefault(j.site.id, []).append((j.order, j.id, j))
        self._top = itertools.count(len(self.jobs))
        self._reorder = False

    def _heads(self):
        """The first waiting job of each site."""
        if self._reorder:
            self._rebuild()
        for sid in list(self._ready):
            heap = self._ready[sid]
            while heap and heap[0][2].status != QUEUED:       # started or cancelled meanwhile
                heapq.heappop(heap)
            if heap:
                yield heap[0][2]
            else:
                del self._ready[sid]

    def _busy(self) -> bool:
        return any(self._running_per_site.values()) or next(self._heads(), None) is not None

    def _emit(self, job: Job, force: bool = False, save: bool = True) -> None:
        now = time.monotonic()
        if not force and now - self._last_emit.get(job.id, 0) < 0.1:
            return
        self._last_emit[job.id] = now
        if force and save and self.store is not None:
            try:
                self.store.sync(job)
            except Exception:
                pass
        if force and job.status in FINISHED and not job.is_dir and self.log is not None:
            self.log.add(job)
        try:
            self.on_change(job)
        except Exception:
            pass

    def _site_bucket(self, site, kind: str) -> TokenBucket | None:
        """The site's own limit for this direction (None = the site has none)."""
        kb = int(getattr(site, "limit_up_kb" if kind == "upload" else "limit_down_kb", 0) or 0)
        if kb <= 0:
            return None
        key = (site.id, kind)
        with self._cv:
            bucket = self._site_buckets.get(key)
            if bucket is None:
                bucket = self._site_buckets[key] = TokenBucket(kb * 1024)
            elif bucket.rate != kb * 1024:           # edited in the site dialog while running
                bucket.rate = kb * 1024
        return bucket

    @staticmethod
    def _target(job: Job) -> tuple[str, str]:
        """What a job writes. Two jobs with the same target never run at once: they would share the
        part file and could remove each other's result (e.g. Duplicate pressed twice)."""
        if job.kind == "download":
            return "", os.path.normcase(job.dst)
        return (job.dst_site if job.kind == "relay" else job.site).id, job.dst

    def _next_job(self) -> Job | None:
        best = None
        for j in self._heads():
            if self._target(j) in self._writing:
                continue                       # comes once the other one has finished
            sid = j.site.id
            outage = self._outages.get(sid)
            if outage is not None:             # one transfer at a time tries whether the server is back
                if time.monotonic() < outage.next_try or self._running_per_site.get(sid, 0):
                    continue
            elif self._running_per_site.get(sid, 0) >= max(1, getattr(j.site, "parallel", 3)):
                continue
            if best is None or j.order < best.order:
                best = j
        return best

    def _worker(self) -> None:
        conns: dict[str, Backend] = {}
        try:
            while True:
                with self._cv:
                    while not self._stop and (self._paused or (job := self._next_job()) is None):
                        self._cv.wait(0.5)
                    if self._stop:
                        return
                    job.status = RUNNING
                    target = self._target(job)
                    self._writing.add(target)
                    if job.waiting:
                        job.waiting, job.error = False, ""
                    job.started = job.started or time.time()
                    self._running_per_site[job.site.id] = self._running_per_site.get(job.site.id, 0) + 1
                    self._emit(job, force=True)
                try:
                    self._run(job, conns)
                finally:
                    with self._cv:
                        self._running_per_site[job.site.id] -= 1
                        self._writing.discard(target)
                        if job.status in (DONE, SKIPPED):
                            self._outages.pop(job.site.id, None)
                        if job.status in FINISHED:
                            job.finished = time.time()
                        self._emit(job, force=True)
                        if not self._busy():
                            self._batch_policy = ""      # the batch is done: the next one asks again
                            if self.log is not None:
                                self.log.close()
                        self._cv.notify_all()
        finally:
            for b in conns.values():
                try:
                    b.close()
                except Exception:
                    pass

    def _conn(self, site, conns: dict[str, Backend], role: str = "") -> Backend:
        key = site.id + role                  # a relay inside one server needs a second connection
        b = conns.get(key)
        if b is None or not b.connected:
            if b is not None:
                try:
                    b.close()
                except Exception:
                    pass
            b = self.connector(site)
            conns[key] = b
        return b

    def _run(self, job: Job, conns: dict[str, Backend]) -> None:
        while True:
            job.attempts += 1
            b = None
            try:
                b = self._conn(job.site, conns)
                mode = job.links or self.links
                if mode != FOLLOW and self._link(job, b, conns, mode):
                    if job.status == RUNNING:
                        job.status, job.error = DONE, ""
                    return
                if job.kind == "relay":
                    same = job.dst_site.id == job.site.id
                    if same and (job.dst == job.src or job.dst.startswith(b.join(job.src, "x")[:-1])):
                        if job.is_dir:
                            raise BackendError("Can't copy a folder into itself")
                        if job.dst == job.src:
                            job.status, job.error = SKIPPED, "Source and target are the same"
                            return
                    b2 = b if same else self._conn(job.dst_site, conns, "#dst")
                    if job.is_dir:
                        self._expand_relay(job, b, b2)
                    else:
                        self._relay_file(job, b, b2, lambda: self._conn(job.dst_site, conns, "#dst"))
                elif job.is_dir:
                    self._expand(job, b)
                elif job.kind == "upload":
                    self._upload_file(job, b)
                else:
                    self._download_file(job, b)
                job.error = ""
                # a file is only DONE after its checksum: whoever waits for it must not see it earlier
                if job.status == RUNNING:
                    if self.verify:
                        self._verify(job, b)
                    if job.status == RUNNING:
                        job.status = DONE
                return
            except Cancelled:
                job.status = CANCELLED
                return
            except Exception as e:  # noqa: BLE001 (reported to the user)
                if job.cancel_flag:
                    job.status = CANCELLED
                    return
                # retry only when the connection dropped (never on login or permission errors)
                unreachable = is_unreachable(e)
                lost = unreachable or is_connection_error(e) or (b is not None and not b.connected)
                if lost:
                    conns.pop(job.site.id, None)
                    if job.dst_site is not None:
                        conns.pop(job.dst_site.id + "#dst", None)
                    probing = unreachable and job.site.id in self._outages
                    if job.attempts < self.MAX_ATTEMPTS and not probing:
                        job.error = f"{friendly(e)}; retrying…"
                        self._emit(job, force=True)
                        time.sleep(min(8, 2 ** job.attempts))
                        continue
                if unreachable and self.wait_online > 0:
                    self._wait_for_server(job, friendly(e))
                    return
                self._outages.pop(job.site.id, None)      # it answered: it's reachable
                job.status = FAILED
                job.error = friendly(e)
                return

    def _wait_for_server(self, job: Job, why: str) -> None:
        """Put the job back in the queue until its server answers, or give up after wait_online."""
        sid = job.site.id
        with self._cv:
            now = time.monotonic()
            outage = self._outages.get(sid)
            if outage is None:
                outage = self._outages[sid] = _Outage(now, self.PROBE_FIRST, now + self.PROBE_FIRST)
            elif now >= outage.next_try:          # that was a probe (not a transfer that failed alongside)
                outage.pause = min(outage.pause * 2, self.PROBE_MAX)
                outage.next_try = now + outage.pause
            outage.next_try = min(outage.next_try, outage.since + self.wait_online)
            if now - outage.since < self.wait_online:
                job.status, job.waiting, job.attempts, job.started = QUEUED, True, 0, 0.0
                self._reorder = True
                job.error = f"Waiting for the server: {why}"
                return
            del self._outages[sid]
            message = f"{why} (gave up after waiting {self.wait_online / 60:.0f} min)"
            job.status, job.error = FAILED, message
            for other in self.jobs:
                if other is not job and other.status == QUEUED and other.site.id == sid:
                    other.status, other.waiting, other.error = FAILED, False, message
                    other.finished = time.time()
                    self._emit(other, force=True)

    # ---- symbolic links ("skip" and "recreate"; "follow" needs nothing special)
    def _link(self, job: Job, b: Backend, conns: dict[str, Backend], mode: str) -> bool:
        """True when the job's source is a link and has been dealt with here."""
        if job.kind == "upload":
            job.link = os.path.islink(job.src)
        elif job.link is None:
            entry = b.stat(job.src)
            job.link = bool(entry and entry.is_link)
        if not job.link:
            return False
        if mode == SKIP:
            job.status, job.error = SKIPPED, "Symbolic link: skipped"
            return True
        if job.kind == "upload":
            dst, target = b, portable(os.readlink(job.src))
        else:
            if job.kind == "relay":
                dst = self._conn(job.dst_site, conns, "#dst")
            else:
                from .backends.local import LocalBackend
                dst = LocalBackend()
            if not (b.caps.symlinks and dst.caps.symlinks):
                return False                       # one side has no links: copy what it points to
            target = b.readlink(job.src)
        if not dst.caps.symlinks:
            return False
        if job.kind == "download":
            folder = os.path.dirname(os.path.abspath(job.dst))
            below = os.path.relpath(folder, os.path.abspath(job.root or folder))
            if not stays_inside(target, 0 if below == "." else len(below.split(os.sep))):
                raise BackendError(f"Not creating a link that points outside the downloaded folder: {target}")
        if job.make_parents:
            parent = dst.parent(job.dst)
            if parent not in ("", "/") and dst.stat(parent) is None:
                dst.makedirs(parent)
        there = dst.stat(job.dst)
        if there is not None:
            if there.is_link and portable(dst.readlink(job.dst)) == portable(target):
                return True
            if there.is_dir and not there.is_link:
                raise BackendError("A folder is in the way of the link")
            if self._decide(job, -1, job.mtime, there) is None:
                job.status = SKIPPED
                return True
            self._preserve(job, dst)
            if dst.stat(job.dst) is not None:
                dst.remove(job.dst)
        dst.symlink(target, job.dst)
        return True

    # ---- folders: create the target, then queue the children right after
    def _expand(self, job: Job, b: Backend) -> None:
        children: list[Job] = []
        mode = job.links or self.links
        # one tar stream for a new folder of small files (never with checksums: those go file by file)
        if (job.site.tar_small_files and b.caps.extra.get("tar") and not self.verify
                and self._bundle(job, b, mode)):
            return
        if job.kind == "upload":
            recreate = mode == RECREATE and b.caps.symlinks
            b.makedirs(job.dst)
            there = self._listing(b, job.dst)
            with os.scandir(job.src) as it:
                for d in sorted(it, key=lambda x: (not x.is_dir(), x.name.lower())):
                    if is_part(d.name):
                        continue
                    link = d.is_symlink()
                    if link and mode == SKIP:
                        continue
                    if link and recreate:
                        children.append(Job("upload", job.site, d.path, b.join(job.dst, d.name),
                                            policy=job.policy, links=job.links, link=True))
                        continue
                    try:
                        st = d.stat()
                    except OSError:
                        continue
                    child = Job("upload", job.site, d.path, b.join(job.dst, d.name),
                                is_dir=d.is_dir(), size=0 if d.is_dir() else st.st_size,
                                mtime=st.st_mtime, policy=job.policy, links=job.links)
                    if child.is_dir and loops(d.path):
                        child.status, child.error = SKIPPED, "Link loops back to a folder above it: skipped"
                    if there is not None and not child.is_dir:
                        self._remember(child, d.name, there)
                    children.append(child)
        else:
            os.makedirs(job.dst, exist_ok=True)
            recreate = mode == RECREATE and b.caps.symlinks
            for e in sorted(b.list(job.src), key=lambda x: (not x.is_dir, x.name.lower())):
                if is_part(e.name) or (e.is_link and mode == SKIP):
                    continue
                if e.is_link and e.is_dir and not recreate:
                    continue   # don't follow remote folder links (loops)
                try:
                    local = os.path.join(job.dst, safe_local_name(e.name))
                except BackendError as bad:
                    skipped = Job("download", job.site, e.path, job.dst, status=FAILED, error=str(bad))
                    children.append(skipped)
                    continue
                children.append(Job("download", job.site, e.path, local,
                                    is_dir=e.is_dir and not (e.is_link and recreate), size=e.size,
                                    mtime=e.mtime, policy=job.policy, links=job.links, link=e.is_link,
                                    root=job.root or job.dst))
        job.status = DONE
        if children:
            self._add(children, after=job)

    def _bundle(self, job: Job, b: Backend, mode: str) -> bool:
        def tick() -> None:
            if job.cancel_flag:
                raise Cancelled()

        def set_total(n: int) -> None:
            job.size = n
        job.done = job.resumed_from = 0
        progress = self._progress(job)
        up = job.kind == "upload"
        if up:
            left = tarstream.upload(b, job.src, job.dst, True, set_total, progress, tick)
        else:
            left = tarstream.download(b, job.src, job.dst, self.preserve_mtime, safe_local_name,
                                      set_total, progress, tick)
        if left is None:
            job.done = job.size = 0
            return False
        children = []
        for x in left:
            parts = x.rel.split("/")
            if x.is_link and (mode == SKIP or (not up and x.is_dir and mode != RECREATE)):
                continue
            if up:
                child = Job("upload", job.site, x.source, b.join(job.dst, *parts), is_dir=x.is_dir, size=x.size,
                            mtime=x.mtime, policy=job.policy, links=job.links, link=x.is_link)
                if x.is_dir and mode != RECREATE and loops(x.source):
                    child.status, child.error = SKIPPED, "Link loops back to a folder above it: skipped"
            else:
                child = Job("download", job.site, x.source, os.path.join(job.dst, *parts),
                            is_dir=x.is_dir and not (x.is_link and mode == RECREATE), size=x.size, mtime=x.mtime,
                            policy=job.policy, links=job.links, link=x.is_link, root=job.root or job.dst)
            children.append(child)
        job.done = job.size
        job.status = DONE
        if children:
            self._add(children, after=job)
        return True

    @staticmethod
    def _listing(b: Backend, folder: str) -> tuple[dict[str, Entry], set[str]] | None:
        try:
            entries = b.list(folder)
        except Cancelled:
            raise
        except Exception:  # noqa: BLE001 (each file then asks for itself)
            return None
        return {e.name: e for e in entries}, {e.name.casefold() for e in entries}

    @staticmethod
    def _remember(job: Job, name: str, there: tuple[dict[str, Entry], set[str]]) -> None:
        exact, folded = there
        entry = exact.get(name)
        # not proof of absence: hidden files some servers leave out, and names that differ only
        # in case (the same file on a case-insensitive disk)
        if entry is None and (name.startswith(".") or name.casefold() in folded):
            return
        job.seen, job.seen_at = entry, time.monotonic()

    # ---- server -> server
    def _expand_relay(self, job: Job, src: Backend, dst: Backend) -> None:
        dst.makedirs(job.dst)
        children = []
        mode = job.links or self.links
        recreate = mode == RECREATE and src.caps.symlinks and dst.caps.symlinks
        for e in sorted(src.list(job.src), key=lambda x: (not x.is_dir, x.name.lower())):
            if is_part(e.name) or (e.is_link and mode == SKIP) or (e.is_link and e.is_dir and not recreate):
                continue
            children.append(Job("relay", job.site, e.path, dst.join(job.dst, e.name),
                                is_dir=e.is_dir and not (e.is_link and recreate), size=e.size,
                                mtime=e.mtime, policy=job.policy, dst_site=job.dst_site,
                                links=job.links, link=e.is_link))
        job.status = DONE
        if children:
            self._add(children, after=job)

    def _relay_file(self, job: Job, src: Backend, dst: Backend, connect_dst) -> None:
        """Server to server. Within one server, the server copies by itself where it can. Otherwise
        the download feeds the upload through a pipe in memory, or through a temporary file for
        targets that need to know the size or to seek (see Capabilities.extra)."""
        existing = dst.stat(job.dst)
        if self._decide(job, job.size, job.mtime, existing) is None:
            job.status = SKIPPED
            return
        job.done = job.resumed_from = 0
        if src is dst and src.caps.copy:             # both on one server: let it do the work
            try:
                self._server_copy(job, src, existing)
                return
            except CopyUnsupported:
                try:
                    dst = connect_dst()              # a second connection, to stream between the two
                except Exception:  # noqa: BLE001 (the server may only allow one)
                    pass
                existing = dst.stat(job.dst)
        if existing is not None and existing.is_dir:
            raise BackendError("A folder with that name is in the way")
        linked = existing is not None and existing.is_link
        target = job.dst
        if dst.caps.partial_uploads and dst.caps.rename and not linked:
            target = dst.join(dst.parent(job.dst), part_name(dst.basename(job.dst), job.size, job.mtime))
        hashes = {a: hashlib.new(a) for a in ALGOS} if self.verify else {}
        try:
            if src is not dst and dst.caps.extra.get("stream_upload"):
                self._relay_stream(job, src, dst, target, hashes)
            else:
                self._relay_through_file(job, src, dst, target, hashes)
            if hashes:
                self._check_copy(job, dst, target, {a: h.hexdigest() for a, h in hashes.items()})
            if target != job.dst:
                self._put_in_place(dst, target, job.dst, existing)
        except BaseException:
            if target != job.dst:
                try:
                    dst.remove(target)
                except Exception:  # noqa: BLE001
                    pass
            raise
        if self.preserve_mtime and dst.caps.set_mtime and job.mtime:
            try:
                dst.set_mtime(job.dst, job.mtime)
            except Exception:
                pass
        job.done = job.size
        job.status = DONE

    def _relay_progress(self, job: Job, site, kind: str, done):
        """Progress for one half of a relay: that direction's speed limits, overall and the site's."""
        buckets = [b for b in (self.limits[kind], self._site_bucket(site, kind)) if b is not None]
        moved = [0]

        def cb(n: int) -> None:
            if job.cancel_flag:
                raise Cancelled()
            if self._outages:
                self._outages.pop(job.site.id, None)
            moved[0] += n
            for bucket in buckets:
                bucket.consume(n, lambda: job.cancel_flag)
            if done:
                job.done = min(job.size, done(moved[0])) if job.size else 0
                self._emit(job)
        return cb

    def _limited(self, job: Job) -> bool:
        return bool(self.limits["download"].rate or self._site_bucket(job.site, "download"))

    def _relay_stream(self, job: Job, src: Backend, dst: Backend, target: str, hashes: dict) -> None:
        pipe = Pipe(lambda: job.cancel_flag)
        sink = _Hashing(pipe, hashes)
        down = self._relay_progress(job, job.site, "download", None)
        up = self._relay_progress(job, job.dst_site, "upload", lambda n: n)
        src.read_ahead, src.bounded_reads = not self._limited(job), True

        def download() -> None:
            try:
                src.download(job.src, sink, 0, down)
            except BaseException as e:  # noqa: BLE001 (handed to the upload side)
                pipe.finish(e)
            else:
                pipe.finish()
        reader = threading.Thread(target=download, name="relay-download", daemon=True)
        reader.start()
        try:
            dst.upload(pipe, target, 0, up)
        except BaseException as e:
            pipe.close()
            reader.join()
            if pipe.error is not None:          # the download is what failed
                raise pipe.error from None
            raise e
        finally:
            pipe.close()
            reader.join()
            src.bounded_reads = False
        if pipe.error is not None:
            raise pipe.error

    def _relay_through_file(self, job: Job, src: Backend, dst: Backend, target: str, hashes: dict) -> None:
        import tempfile
        half = job.size
        down = self._relay_progress(job, job.site, "download", lambda n: n // 2)     # the bar covers both
        up = self._relay_progress(job, job.dst_site, "upload", lambda n: (half + n) // 2)
        src.read_ahead = not self._limited(job)
        with tempfile.TemporaryFile(prefix="blamixfiles-relay-") as tmp:
            src.download(job.src, _Hashing(tmp, hashes), 0, down)
            tmp.seek(0)
            dst.upload(tmp, target, 0, up)

    def _check_copy(self, job: Job, b: Backend, path: str, digests: dict[str, str]) -> None:
        """Compare what the target server says it holds with what was sent to it."""
        job.error = "verifying…"
        self._emit(job, force=True)
        result = b.checksum(path, tuple(digests))
        job.error = ""
        if result is None:
            job.verified = "unsupported"
        elif digests.get(result[0]) == result[1].lower():
            job.verified = result[0]
        else:
            job.verified = "mismatch"
            raise BackendError(f"Checksum mismatch ({result[0]}): the copy differs from the original. "
                               "Retry the transfer.")

    def _server_copy(self, job: Job, b: Backend, existing: Entry | None) -> None:
        """Copy within one server. Goes through a part name where a broken or refused copy
        could otherwise leave the target half written or missing."""
        def tick() -> None:
            if job.cancel_flag:
                raise Cancelled()
        if existing is not None and existing.is_dir:
            raise BackendError("A folder with that name is in the way")
        caps = b.caps
        linked = existing is not None and existing.is_link and caps.partial_uploads     # written through, like uploads
        via_part = caps.rename and not linked and (
            caps.partial_uploads or (existing is not None and not caps.copy_overwrites))
        target = job.dst
        if via_part:
            target = b.join(b.parent(job.dst), part_name(b.basename(job.dst), job.size, job.mtime))
            if b.stat(target) is not None:
                b.remove(target)
        removed = False
        try:
            b.copy(job.src, target, tick)
            tick()
            if self.verify:
                original = b.checksum(job.src)
                if original is None:
                    job.verified = "unsupported"
                else:
                    self._check_copy(job, b, target, {original[0]: original[1].lower()})
            if via_part:
                if existing is not None and not caps.atomic_replace:
                    b.remove(job.dst)
                    removed = True
                self._put_in_place(b, target, job.dst, existing)
        except BaseException:
            if via_part and not removed:             # (once the old file is gone, keep the copy)
                try:
                    b.remove(target)
                except Exception:  # noqa: BLE001
                    pass
            raise
        if self.preserve_mtime and caps.set_mtime and job.mtime:
            try:
                b.set_mtime(job.dst, job.mtime)
            except Exception:  # noqa: BLE001
                pass
        job.done = job.size
        job.status = DONE

    # ---- overwrite policy: returns start offset, or None to skip
    def _decide(self, job: Job, src_size: int, src_mtime: float, dst: Entry | None) -> int | None:
        if dst is None:
            return 0
        policy = job.policy or self._batch_policy or self.policy
        if policy == "ask":
            # One question at a time: several workers can hit an existing file at once, and an
            # "all remaining files" answer must cover the ones already waiting to ask.
            with self._ask_lock:
                policy = job.policy or self._batch_policy or self.policy
                if policy == "ask":
                    policy = self.ask(job, dst) if self.ask else "overwrite"
                    if policy.endswith("-all"):          # "overwrite-all" etc. from the dialog
                        policy = policy[:-4]
                        if policy != "cancel":
                            self._batch_policy = policy  # until the queue is empty, then it asks again
            if policy == "cancel":
                raise Cancelled()
        if policy == "skip":
            return None
        if policy == "newer":
            return 0 if src_mtime > dst.mtime + 1 else None
        if policy == "resume":
            if dst.size == src_size:
                return None
            if 0 < dst.size < src_size:
                return dst.size
            return 0
        return 0   # overwrite

    def _progress(self, job: Job):
        bucket = self.limits[job.kind]
        site_bucket = self._site_bucket(job.site, job.kind)

        def cb(n: int) -> None:
            if job.cancel_flag:
                raise Cancelled()
            job.done += n
            if self._outages:
                self._outages.pop(job.site.id, None)      # data is moving: the others may start
            bucket.consume(n, lambda: job.cancel_flag)
            if site_bucket is not None:
                site_bucket.consume(n, lambda: job.cancel_flag)
            self._emit(job)

        def skip(n: int) -> None:
            """Bytes the server already had (a resumed S3/Nextcloud upload): they count
            as done, but not toward the speed or the speed limit."""
            if job.cancel_flag:
                raise Cancelled()
            job.done += n
            job.resumed_from += n
            self._emit(job)
        cb.skip = skip
        return cb

    def _verify(self, job: Job, b: Backend) -> None:
        from .checksum import local_hash
        remote_path, local = (job.dst, job.src) if job.kind == "upload" else (job.src, job.dst)
        job.error = "verifying…"
        self._emit(job, force=True)
        result = b.checksum(remote_path)
        if result is None:
            job.verified, job.error = "unsupported", ""
            return
        algo, remote_h = result
        local_h = local_hash(local, algo, lambda: job.cancel_flag)
        if local_h.lower() == remote_h.lower():
            job.verified, job.error = algo, ""
        else:
            job.verified = "mismatch"
            job.status = FAILED
            job.error = (f"Checksum mismatch ({algo}): the copy differs from the original. "
                         "Retry the transfer.")

    def _upload_file(self, job: Job, b: Backend) -> None:
        st = os.stat(job.src)
        if job.make_parents:
            parent = b.parent(job.dst)
            if parent not in ("", "/") and b.stat(parent) is None:
                b.makedirs(parent)
        job.size, job.mtime = st.st_size, st.st_mtime
        seen, seen_at, job.seen, job.seen_at = job.seen, job.seen_at, None, 0.0
        if (seen_at and time.monotonic() - seen_at < LISTING_GOOD_FOR and not job.partial
                and not (seen is not None and seen.is_link)):
            existing = seen
        else:
            existing = b.stat(job.dst)
        part = ""
        # backends whose uploads are all-or-nothing need no part file; a link is written through
        if b.caps.partial_uploads and b.caps.rename and not (existing is not None and existing.is_link):
            part = b.join(b.parent(job.dst), part_name(b.basename(job.dst), st.st_size, st.st_mtime))
        # (only ask the server for a part file when one can be there: it costs a round trip)
        policy = job.policy or self._batch_policy or self.policy
        have = b.stat(part) if part and (job.partial or policy == "resume") else None
        if have is not None and not have.is_dir and have.size <= st.st_size:
            # a part left by another transfer doesn't answer "may I replace the target?"
            if not job.partial and existing is not None and self._decide(job, st.st_size, st.st_mtime, existing) is None:
                job.status = SKIPPED
                return
            offset = have.size if b.caps.resume else 0
        else:
            offset = self._decide(job, st.st_size, st.st_mtime, existing)
            if offset is None:
                job.status = SKIPPED
                return
            if offset and (not b.caps.resume or st.st_mtime > existing.mtime + STALE_AFTER):
                offset = 0
            if offset and part:            # continue a half file that is under the final name
                try:
                    b.rename(job.dst, part)
                except Exception as e:  # noqa: BLE001
                    if is_connection_error(e):
                        raise
                    part = ""              # no renaming here: append in place
        job.done = job.resumed_from = offset
        job.partial = bool(part)
        if not part:
            self._preserve(job, b)
            self._send(job, b, job.dst, offset)
        else:
            try:
                if not (offset and offset == st.st_size):
                    self._send(job, b, part, offset)
                self._preserve(job, b)
                self._put_in_place(b, part, job.dst, existing)
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                # a dropped connection keeps the part file for the retry. Anything else after a
                # complete or never-started upload: the server won't let us create or rename files
                # here, so write the target directly, as far as that is allowed
                if is_connection_error(e) or not b.connected or 0 < job.done < st.st_size:
                    raise
                job.done = job.resumed_from = 0
                self._preserve(job, b)
                self._send(job, b, job.dst, 0)
                try:
                    b.remove(part)
                except Exception:
                    pass
        job.partial = False
        if self.preserve_mtime and b.caps.set_mtime:
            try:
                b.set_mtime(job.dst, st.st_mtime)
            except Exception:
                pass

    def _preserve(self, job: Job, b: Backend) -> None:
        """Keep the file about to be replaced (a sync with a rollback folder)."""
        if not job.backup or job.preserved:
            return

        def tick() -> None:
            if job.cancel_flag:
                raise Cancelled()
        job.preserved = rollback.preserve(b, job.dst, job.backup, tick)

    def _send(self, job: Job, b: Backend, path: str, offset: int) -> None:
        with open(job.src, "rb") as f:
            f.seek(offset)
            b.upload(f, path, offset, self._progress(job))

    @staticmethod
    def _put_in_place(b: Backend, part: str, dst: str, existing: Entry | None) -> None:
        """Rename a finished part file over the target, keeping the target's permissions."""
        if existing is not None and existing.mode is not None and b.caps.chmod:
            try:
                b.chmod(part, statmod.S_IMODE(existing.mode))
            except Exception:
                pass
        try:
            b.rename(part, dst)
        except Exception as e:  # noqa: BLE001
            # some FTP servers don't rename over an existing file
            if is_connection_error(e) or b.stat(dst) is None or b.stat(part) is None:
                raise
            b.remove(dst)
            b.rename(part, dst)

    def _download_file(self, job: Job, b: Backend) -> None:
        if job.make_parents:
            os.makedirs(os.path.dirname(job.dst), exist_ok=True)
        dst = os.path.realpath(job.dst) if os.path.islink(job.dst) else job.dst     # write through links
        folder = os.path.dirname(dst)

        def part_path() -> str:
            return os.path.join(folder, part_name(os.path.basename(dst), job.size, job.mtime))

        part = part_path()
        if job.partial or os.path.exists(part):
            # continuing: ask what the source looks like now (a saved queue can be days old)
            now = b.stat(job.src)
            if now is not None:
                job.size, job.mtime = now.size, now.mtime
                part = part_path()
        have = os.path.getsize(part) if os.path.isfile(part) else 0
        local = None
        if os.path.exists(dst):
            st = os.stat(dst)
            local = Entry(name=os.path.basename(dst), path=dst, size=st.st_size, mtime=st.st_mtime)
        if 0 < have <= job.size:
            # a part left by another transfer doesn't answer "may I replace the target?"
            if not job.partial and local is not None and self._decide(job, job.size, job.mtime, local) is None:
                job.status = SKIPPED
                return
            offset = have
        else:
            offset = self._decide(job, job.size, job.mtime, local)
            if offset is None:
                job.status = SKIPPED
                return
            if offset and job.mtime > local.mtime + STALE_AFTER:
                offset = 0
            if offset:                     # continue a half file that is under the final name
                os.replace(dst, part)
        job.done = job.resumed_from = offset
        job.partial = True
        if not (offset and offset == job.size):
            # with a download limit, don't let SFTP read the whole file ahead at full speed
            b.read_ahead = self.limits["download"].rate == 0 and not int(getattr(job.site, "limit_down_kb", 0) or 0)
            with open(part, "r+b" if offset else "wb") as f:
                if offset:
                    f.seek(offset)
                    f.truncate()
                b.download(job.src, f, offset, self._progress(job))
                written = f.tell()
            if written < job.size:         # ended early without an error: not complete
                now = b.stat(job.src)
                if now is not None and now.size > written:
                    raise ConnectionError(f"The download stopped after {written} of {now.size} bytes")
        if os.path.isfile(dst):
            try:
                shutil.copymode(dst, part)
            except OSError:
                pass
        if job.backup:
            from .backends.local import LocalBackend
            self._preserve(job, LocalBackend())
        os.replace(part, dst)
        job.partial = False
        if self.preserve_mtime and job.mtime:
            try:
                os.utime(dst, (job.mtime, job.mtime))
            except OSError:
                pass
