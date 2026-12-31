"""Queue benchmark: upload many small files and show where the time goes.

    python tests/bench_queue.py                      # 20,000 files of 1 KB to the in-process SFTP server
    python tests/bench_queue.py --server none -n 100000     # no network at all: the engine's own cost
    python tests/bench_queue.py --policy skip        # a second run over files that are already there

Like the app, the run keeps the saved queue (SQLite) and the transfer log in a temporary folder.
Times are wall-clock sums over all worker threads, so with 4 workers they can exceed the total.
Not collected by pytest.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import threading
import time
from collections import defaultdict
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

from blamixfiles.core import engine as E  # noqa: E402
from blamixfiles.core.backends import open_backend  # noqa: E402
from blamixfiles.core.queue_store import QueueStore  # noqa: E402
from blamixfiles.core.vfs import Backend, Capabilities, Entry  # noqa: E402
from blamixfiles.models import Site  # noqa: E402

spent: dict[str, float] = defaultdict(float)
calls: dict[str, int] = defaultdict(int)
_lock = threading.Lock()


def timed(label: str, fn):
    def wrapper(*a, **k):
        t = time.perf_counter()
        try:
            return fn(*a, **k)
        finally:
            d = time.perf_counter() - t
            with _lock:
                spent[label] += d
                calls[label] += 1
    return wrapper


class NullBackend(Backend):
    """A server that takes no time: what is left is the engine."""
    caps = Capabilities(set_mtime=True, partial_uploads=True)

    def __init__(self, latency: float = 0.0):
        self.files: dict[str, int] = {}
        if latency:                                # every request takes one round trip
            for name in ("stat", "list", "upload", "rename", "set_mtime", "makedirs"):
                real = getattr(self, name)
                setattr(self, name, lambda *a, _f=real, **k: time.sleep(latency) or _f(*a, **k))

    def stat(self, path):
        size = self.files.get(path)
        return None if size is None else Entry(self.basename(path), path, size=size)

    def list(self, path):
        return [Entry(self.basename(p), p, size=s) for p, s in list(self.files.items()) if self.parent(p) == path]

    def makedirs(self, path):
        pass

    def upload(self, fp, path, offset=0, progress=None):
        self.files[path] = len(fp.read())

    def rename(self, src, dst):
        self.files[dst] = self.files.pop(src)

    def set_mtime(self, path, mtime):
        pass


def run(args, work: Path, site: Site, connector) -> None:
    src = work / "src"
    store = QueueStore(work / "queue.db")
    E.TransferEngine._next_job = timed("engine: pick the next job", E.TransferEngine._next_job)
    E.TransferLog.add = timed("engine: transfer log", E.TransferLog.add)
    E.TransferEngine._decide = timed("engine: overwrite policy", E.TransferEngine._decide)
    store.sync = timed("engine: saved queue (SQLite)", store.sync)

    def connect(s):
        b = connector(s)
        if getattr(b, "_timed", False):            # the no-op server is one object for all workers
            return b
        b._timed = True
        for name in ("stat", "list", "upload", "rename", "set_mtime", "makedirs"):
            setattr(b, name, timed(f"server: {name}", getattr(b, name)))
        return b

    eng = E.TransferEngine(connect, workers=args.workers, policy=args.policy, store=store,
                           log_path=work / "transfers.log")
    started = time.perf_counter()
    eng.upload(site, str(src), "/")
    if not eng.wait(args.timeout):
        print(f"stopped after {args.timeout} s")
    total = time.perf_counter() - started
    files = [j for j in eng.jobs if not j.is_dir]
    failed = [j for j in files if j.status == E.FAILED]
    finished = sum(j.status in (E.DONE, E.SKIPPED) for j in files)
    eng.shutdown()
    print(f"\n{finished} of {args.files} files in {total:.1f} s = {finished / total:.0f} files/s "
          f"({args.server}, {args.workers} workers, {args.policy})")
    if failed:
        print(f"{len(failed)} failed, e.g. {failed[0].error}")
    print(f"{'phase':32} {'seconds':>9} {'calls':>9} {'ms each':>9}")
    for label, secs in sorted(spent.items(), key=lambda kv: -kv[1]):
        print(f"{label:32} {secs:9.2f} {calls[label]:9} {secs / calls[label] * 1000:9.3f}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-n", "--files", type=int, default=20_000)
    ap.add_argument("--size", type=int, default=1024)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--server", choices=["sftp", "none"], default="sftp")
    ap.add_argument("--policy", choices=["overwrite", "skip", "newer"], default="overwrite")
    ap.add_argument("--latency", type=float, default=0, metavar="MS",
                    help="with --server none: simulated round trip per request")
    ap.add_argument("--timeout", type=float, default=900)
    args = ap.parse_args()

    work = Path(tempfile.mkdtemp(prefix="blamixfiles-bench-"))
    os.environ["BLAMIXFILES_HOME"] = str(work / "data")   # never touch the real known_hosts
    try:
        src, root = work / "src", work / "srv"
        src.mkdir()
        root.mkdir()
        payload = os.urandom(args.size)
        for i in range(args.files):
            (src / f"f{i:06}.bin").write_bytes(payload)
        if args.policy != "overwrite":             # the files are there already
            shutil.copytree(src, root / "src")
        if args.server == "none":
            null = NullBackend(args.latency / 1000)
            if args.policy != "overwrite":
                null.files = {f"/src/f{i:06}.bin": args.size for i in range(args.files)}
            run(args, work, Site(protocol="sftp", host="none", parallel=args.workers), lambda s: null)
        else:
            from servers import PASSWORD, USER, SFTPTestServer
            from test_backends import connect
            with SFTPTestServer(root) as srv:
                site = Site(protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD,
                            parallel=args.workers)
                connect(site).close()              # trust the host key once
                run(args, work, site, open_backend)
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
