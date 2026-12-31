"""Compress, extract and "download as archive", from a file list's menu. Each runs beside the
list's own connection, with its progress and a Stop button under the list."""
from __future__ import annotations

import os
import threading
import time

from PySide6.QtWidgets import QMessageBox

from ..core import archive, remote_archive
from ..core.errors import friendly
from ..core.vfs import Cancelled
from .bridge import on_ui
from .fmt import human_size
from .i18n import tr


def run(pane, doing: str, work, done) -> None:
    """work(tick, report) on its own thread; tick() raises once Stop is pressed, report(text) shows
    how far it is. done(result) on the UI thread when it worked."""
    if pane._deleting is not None:
        pane.message.emit(tr('Something is still running in this list.'), True)
        return
    stop = threading.Event()
    pane._deleting = stop
    pane._delete_bar(True, f"{doing} …")
    shown = [0.0]

    def tick() -> None:
        if stop.is_set():
            raise Cancelled()

    def report(text: str) -> None:
        now = time.monotonic()
        if now - shown[0] > 0.15:
            shown[0] = now
            on_ui(lambda: pane._deleting is stop and pane._delete_bar(True, f"{doing} …  {text}"))

    def finished(result, error: str) -> None:
        pane._deleting = None
        pane._delete_bar(False)
        pane.refresh()
        if stop.is_set() and error:
            pane.message.emit(tr('{0}: stopped, nothing was added', doing), True)
        elif error:
            QMessageBox.warning(pane, tr('Archive'), error)
            pane.message.emit(error, True)
        else:
            done(result)

    def job() -> None:
        try:
            result = work(tick, report)
        except Cancelled:
            on_ui(lambda: finished(None, "stopped"))
        except Exception as e:  # noqa: BLE001
            message = friendly(e)
            on_ui(lambda: finished(None, message))
        else:
            on_ui(lambda: finished(result, ""))
    threading.Thread(target=job, daemon=True, name="archive").start()


def _counter(tick, report, text):
    """A progress callback over bytes."""
    total = [0]

    def add(n: int) -> None:
        tick()
        total[0] += n
        report(text(human_size(total[0])))
    return add


def _on_server(pane, work):
    """work(backend) over a connection of its own."""
    from .tools import own_connection
    b = own_connection(pane)
    try:
        return work(b)
    finally:
        b.close()


def _name_for(pane, entries) -> str:
    if len(entries) == 1:
        e = entries[0]
        return e.name if e.is_dir else os.path.splitext(e.name)[0] or e.name
    return pane.session.backend.basename(pane.path) or "archive"


def compress(pane, entries: list, fmt: str) -> None:
    folder, base = pane.path, _name_for(pane, entries)

    def done(path) -> None:
        pane.message.emit(tr('Created {0}', os.path.basename(path)), False)
    if pane.session.is_local:
        def work(tick, report):
            target = archive.unused(folder, base, archive.FORMATS[fmt])
            archive.compress([e.path for e in entries], target, fmt,
                             _counter(tick, report, lambda n: tr('{0} packed', n)))
            return target
    else:
        if not pane._confirm_prod(tr('Create an archive of {0} item(s) on the server', len(entries))):
            return

        def work(tick, report):
            return _on_server(pane, lambda b: remote_archive.compress(
                b, folder, [e.name for e in entries], base, fmt, tick, lambda n: report(tr('{0} item(s)', n))))
    run(pane, tr('Compressing to {0}{1}', base, archive.FORMATS[fmt]), work, done)


def extract(pane, entry) -> None:
    """Into a new folder next to the archive."""
    def done(path) -> None:
        pane.message.emit(tr('Extracted to {0}', os.path.basename(path)), False)
    if pane.session.is_local:
        def work(tick, report):
            return archive.extract(entry.path, os.path.dirname(entry.path),
                                   _counter(tick, report, lambda n: tr('{0} unpacked', n)))
    else:
        if not pane._confirm_prod(tr('Extract {0} on the server', entry.name)):
            return

        def work(tick, report):
            return _on_server(pane, lambda b: remote_archive.extract(
                b, entry.path, tick, lambda n: report(tr('{0} item(s)', n))))
    run(pane, tr('Extracting {0}', entry.name), work, done)


def extract_from_inside(pane, entries: list) -> None:
    """Some (or all) of what is being looked at inside an archive, to a folder outside it: the
    other list's folder if that is on this computer, else next to the archive."""
    found = archive.split(pane.path)
    if not found:
        return
    path, inner = found
    chosen = [f"{inner}/{e.name}" if inner else e.name for e in entries] or ([inner] if inner else None)
    other = pane.other
    target = os.path.dirname(path)
    if other is not None and other.session.is_local and os.path.isdir(other.path):
        target = other.path

    def work(tick, report):
        return archive.extract(path, target, _counter(tick, report, lambda n: tr('{0} unpacked', n)), chosen)

    def done(dest) -> None:
        pane.message.emit(tr('Extracted to {0}', dest), False)
        if other is not None:
            other.refresh()
    run(pane, tr('Extracting'), work, done)


def download_as_archive(pane, entries: list) -> None:
    other = pane.other
    if other is None or not os.path.isdir(other.path):
        pane.message.emit(tr('Open a folder on this computer in the other list first.'), True)
        return
    folder, base = pane.path, _name_for(pane, entries)
    target = archive.unused(other.path, base, ".tar.gz")

    def work(tick, report):
        count = _counter(tick, report, lambda n: tr('{0} received', n))
        _on_server(pane, lambda b: remote_archive.download(
            b, folder, [e.name for e in entries], target, tick, count))
        return target

    def done(path) -> None:
        pane.message.emit(tr('Downloaded {0}', os.path.basename(path)), False)
        other.refresh()
    run(pane, tr('Downloading {0}', os.path.basename(target)), work, done)
