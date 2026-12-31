"""A file browser pane (local or remote): path bar, filter, sortable list,
drag & drop, context menu. All I/O runs on the pane's Session thread."""
from __future__ import annotations

import json
import os
import sys
import threading
import time

from PySide6.QtCore import QFile, QMimeData, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDrag, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QDialog, QHBoxLayout, QHeaderView,
                               QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox, QSplitter,
                               QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from ..core.backends import STORAGE_CLASSES
from ..core import archive, undo
from ..core.rename import rename_one
from ..core.undo import History
from ..core.vfs import BackendError, Cancelled, Entry
from .bridge import on_ui
from . import archive_actions
from . import share as share_ui
from .fmt import human_size, human_time
from .folder_tree import FolderTree
from .session import Session
from .theme import C, icon
from .i18n import N_, tr

MIME = "application/x-blamixfiles-entries"
COLS = [N_('Name'), N_('Size'), N_('Modified'), N_('Permissions'), N_('Owner')]
NAME_MIN = 180


class _Item(QTreeWidgetItem):
    def __init__(self, e: Entry):
        super().__init__([e.name + ("/" if e.is_dir else ""), "" if e.is_dir else human_size(e.size),
                          human_time(e.mtime), e.perms or e.storage, e.owner])
        self.entry = e
        self.setIcon(0, icon("folder" if e.is_dir else "file", C["accent"] if e.is_dir else C["muted"], 16))
        self.setTextAlignment(1, Qt.AlignRight | Qt.AlignVCenter)
        if e.is_link:
            self.setToolTip(0, f"{e.name} → {e.link_target}")
        if e.name.startswith("."):
            self.setForeground(0, QColor(C["muted"]))   # dotfiles: dimmed (an unset brush reads as black)

    def __lt__(self, other: "_Item") -> bool:  # folders first, then by column
        tw = self.treeWidget()
        col = tw.sortColumn() if tw else 0
        asc = (tw.header().sortIndicatorOrder() == Qt.AscendingOrder) if tw else True
        a, b = self.entry, other.entry
        if a.is_dir != b.is_dir:
            return a.is_dir if asc else b.is_dir
        if col == 1:
            return a.size < b.size
        if col == 2:
            return a.mtime < b.mtime
        if col == 3:
            return (a.perms or a.storage) < (b.perms or b.storage)
        if col == 4:
            return a.owner < b.owner
        return a.name.lower() < b.name.lower()


class LazyRemoteFiles(QMimeData):
    """Drag data for server files. Inside the app the drop uses our own format (a normal
    queued transfer). Explorer/Finder ask for file URLs only when you drop there; that's
    when the files are downloaded to a temporary folder they can copy from."""

    LIMIT = 500 * 1024 * 1024

    def __init__(self, pane: "FilePane", entries: list[Entry]):
        super().__init__()
        self.pane = pane
        self.entries = entries
        self._paths: list[str] | None = None

    def formats(self):  # noqa: D401
        return super().formats() + ["text/uri-list"]

    def hasFormat(self, fmt):  # noqa: N802
        return fmt == "text/uri-list" or super().hasFormat(fmt)

    def retrieveData(self, fmt, kind):  # noqa: N802
        if fmt != "text/uri-list":
            return super().retrieveData(fmt, kind)
        if self._paths is None:
            self._paths = self.pane.download_for_drag(self.entries, self.LIMIT) or []
        return [QUrl.fromLocalFile(p) for p in self._paths]


class FileTree(QTreeWidget):
    dropped = Signal(object, str)          # payload dict, target dir ("" = current)

    def __init__(self, pane: "FilePane"):
        super().__init__()
        self.pane = pane
        self.setObjectName("Files")
        self.setColumnCount(len(COLS))
        self.setHeaderLabels([tr(c) for c in COLS])
        self.setRootIsDecorated(False)
        self.setUniformRowHeights(True)
        self.setSortingEnabled(True)
        self.sortByColumn(0, Qt.AscendingOrder)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        h = self.header()
        h.setStretchLastSection(False)
        h.setSectionResizeMode(0, QHeaderView.Stretch)
        for i, w in ((1, 80), (2, 110), (3, 92), (4, 90)):
            h.setSectionResizeMode(i, QHeaderView.Interactive)
            self.setColumnWidth(i, w)
        self._widths = {i: self.columnWidth(i) for i in range(1, len(COLS))}

    # ---- drag out
    def resizeEvent(self, e):  # noqa: N802
        """In a narrow list the name matters most: Owner, Permissions, then Modified make way for it."""
        super().resizeEvent(e)
        widths = getattr(self, "_widths", None)
        if widths is None:
            return
        room = self.viewport().width() - NAME_MIN - widths[1]        # (Size always stays)
        for i in range(2, len(COLS)):
            if not self.isColumnHidden(i):
                widths[i] = self.columnWidth(i) or widths[i]
            room -= widths[i]
            if self.isColumnHidden(i) != (room < 0):
                self.setColumnHidden(i, room < 0)
                if room >= 0:
                    self.setColumnWidth(i, widths[i])

    def startDrag(self, actions):  # noqa: N802
        entries = self.pane.selected()
        if not entries:
            return
        payload = json.dumps({"pane": id(self.pane), "paths": [e.path for e in entries]}).encode()
        if self.pane.session.is_local:   # local files can also go to Explorer/Finder
            md = QMimeData()
            md.setUrls([QUrl.fromLocalFile(e.path) for e in entries])
        else:                            # server files: downloaded only if dropped outside the app
            md = LazyRemoteFiles(self.pane, entries)
        md.setData(MIME, payload)
        drag = QDrag(self)
        drag.setMimeData(md)
        drag.exec(Qt.CopyAction)

    # ---- drop in
    def _accepts(self, md) -> bool:
        if md.hasFormat(MIME):
            payload = json.loads(bytes(md.data(MIME)).decode())
            return payload["pane"] != id(self.pane)
        return md.hasUrls() and not self.pane.session.is_local

    def dragEnterEvent(self, e):  # noqa: N802
        if self._accepts(e.mimeData()):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragMoveEvent(self, e):  # noqa: N802
        if self._accepts(e.mimeData()):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dropEvent(self, e):  # noqa: N802
        md = e.mimeData()
        if not self._accepts(md):
            return e.ignore()
        item = self.itemAt(e.position().toPoint())
        target = item.entry.path if isinstance(item, _Item) and item.entry.is_dir else ""
        if md.hasFormat(MIME):
            payload = json.loads(bytes(md.data(MIME)).decode())
        else:
            payload = {"pane": None, "paths": [u.toLocalFile() for u in md.urls() if u.isLocalFile()]}
        e.acceptProposedAction()
        self.dropped.emit(payload, target)


TRASH = N_('Recycle Bin') if sys.platform == "win32" else N_('Trash')


def move_to_trash(path: str) -> None:
    """Into this computer's Recycle Bin / Trash. Never falls back to deleting for good."""
    result = QFile.moveToTrash(path)
    if not (result[0] if isinstance(result, tuple) else result):
        raise BackendError(tr("Couldn't move it to the {0} (some drives have none). Shift+Delete deletes it for good.", tr(TRASH)))


class FilePane(QWidget):
    transfer = Signal(object, object, str)     # entries (list[Entry]), source pane, target dir on the other side
    upload_paths = Signal(object, str)         # local paths from the OS, target dir here
    edit = Signal(object, object)              # Entry, this pane
    edit_external = Signal(object, object)     # Entry, this pane: open in another program
    message = Signal(str, bool)
    preview_toggle = Signal(object)            # this pane: Space was pressed
    looked_at = Signal(object)                 # this pane: the selection in it changed

    def __init__(self, session: Session, title: str, start_dir: str = "", parent=None):
        super().__init__(parent)
        self.session = session
        self.path = ""
        self.entries: list[Entry] = []
        self.other: FilePane | None = None
        self._pending_select: str = ""
        self.history = History()               # renames to undo; a tab shares one between its two lists
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        bar = QWidget(objectName="Toolbar")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(8, 6, 8, 6)
        bl.setSpacing(4)
        self.title = QLabel(title, objectName="H2")
        self.title.setStyleSheet("font-size:10pt;")
        bl.addWidget(self.title)

        def tb(name, tip, slot):
            b = QToolButton()
            b.setIcon(icon(name))
            b.setToolTip(tip)
            b.clicked.connect(slot)
            bl.addWidget(b)
            return b
        tb("up", tr('Parent folder (Backspace)'), self.go_up)
        tb("home", tr('Home folder'), self.go_home)
        tb("refresh", tr('Refresh (F5)'), self.refresh)
        tb("file", tr('New file'), self.new_file)
        tb("folder-plus", tr('New folder'), self.new_folder)
        self.bookmarks = None              # set by the window (ui.palette.Bookmarks)
        self.bm_btn = QToolButton()
        self.bm_btn.setIcon(icon("star"))
        self.bm_btn.setToolTip(tr('Bookmarks'))
        self.bm_btn.setPopupMode(QToolButton.InstantPopup)
        self.bm_menu = QMenu(self)
        self.bm_menu.aboutToShow.connect(self._fill_bookmarks)
        self.bm_btn.setMenu(self.bm_menu)
        bl.addWidget(self.bm_btn)
        self.path_edit = QLineEdit()
        self.path_edit.returnPressed.connect(lambda: self.open_dir(self.path_edit.text().strip()))
        bl.addWidget(self.path_edit, 1)
        self.filter = QLineEdit(placeholderText=tr('Filter'))
        self.filter.setFixedWidth(130)
        self.filter.textChanged.connect(self._apply_filter)
        bl.addWidget(self.filter)
        lay.addWidget(bar)

        self.tree = FileTree(self)
        self.tree.setAccessibleName(tr('{0} files', title))
        self.tree.itemActivated.connect(self._activated)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.tree.dropped.connect(self._dropped)
        self.folders = FolderTree(self)
        self.folders.setAccessibleName(tr('{0} folder tree', title))
        self.folders.navigate.connect(lambda p: p != self.path and self.open_dir(p))
        self.split = QSplitter(Qt.Vertical)
        self.split.addWidget(self.folders)
        self.split.addWidget(self.tree)
        self.split.setStretchFactor(0, 1)
        self.split.setStretchFactor(1, 2)
        self.split.setSizes([180, 400])
        lay.addWidget(self.split, 1)
        self.status = QLabel("", objectName="Hint")
        self.status.setContentsMargins(10, 4, 10, 4)
        srow = QHBoxLayout()
        srow.setContentsMargins(0, 0, 6, 0)
        srow.addWidget(self.status, 1)
        self.stop_btn = QToolButton(toolTip=tr("Stop (when deleting: what's already gone stays gone)"))
        self.stop_btn.setText(tr('Stop'))
        self.stop_btn.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.stop_btn.clicked.connect(lambda: self._deleting is not None and self._deleting.set())
        self.stop_btn.hide()
        srow.addWidget(self.stop_btn)
        lay.addLayout(srow)
        self._deleting = None                  # threading.Event while a delete runs

        for key, fn in ((Qt.Key_Backspace, self.go_up), (Qt.Key_F5, self.refresh),
                        (Qt.Key_Delete, self.delete_selected), (Qt.Key_F2, self.rename_selected),
                        (QKeySequence("Shift+Delete"), lambda: self.delete_selected(permanent=True)),
                        (QKeySequence("Ctrl+Z"), self.undo_rename),
                        (Qt.Key_Space, lambda: self.preview_toggle.emit(self)),
                        (Qt.Key_F4, self._edit_selected),
                        (QKeySequence("Shift+F4"), self._edit_external_selected),
                        (QKeySequence("Ctrl+Shift+F"), self.search)):
            sc = QShortcut(QKeySequence(key), self.tree)
            sc.setContext(Qt.WidgetShortcut)
            sc.activated.connect(fn)
        self._start_dir = start_dir
        self.tree.itemSelectionChanged.connect(lambda: self.looked_at.emit(self))
        self.tree.itemClicked.connect(lambda *_: self.looked_at.emit(self))

    # ------------------------------------------------------------ bookmarks
    @property
    def bookmark_key(self) -> str:
        return "" if self.session.site is None else self.session.site.id

    def _fill_bookmarks(self) -> None:
        m = self.bm_menu
        m.clear()
        if self.bookmarks is None:
            return
        here = self.path
        marks = self.bookmarks.for_site(self.bookmark_key)
        if here and not any(b["path"] == here for b in marks):
            m.addAction(icon("plus"), tr('Bookmark {0}', here),
                        lambda: self.bookmarks.add(self.bookmark_key, here, self.session.backend.basename(here) or here))
        if marks:
            m.addSeparator()
            for b in marks:
                m.addAction(icon("folder"), b["path"], lambda p=b["path"]: self.open_dir(p))
            m.addSeparator()
            rm = m.addMenu(icon("trash"), tr('Remove bookmark'))
            for b in marks:
                rm.addAction(b["path"], lambda p=b["path"]: self.bookmarks.remove(self.bookmark_key, p))
        elif not here:
            m.addAction(tr('No bookmarks yet')).setEnabled(False)

    def set_tree_visible(self, visible: bool) -> None:
        self.folders.setVisible(visible)
        if visible and self.path:
            self.folders.show_path(self.path, self.entries)

    # ------------------------------------------------------------ navigation
    def start(self) -> None:
        start = self._start_dir
        self.status.setText(tr('Connecting …') if not self.session.is_local else "")

        def first(b):
            return b.normalize(start) if start and self.session.is_local else (start or b.home())
        self.session.run(first, self.open_dir, self._error)

    def open_dir(self, path: str, select: str = "") -> None:
        if self.session.is_local and path:
            path = os.path.expanduser(path)
        self._pending_select = select
        self.status.setText(tr('Loading …'))

        def load(b):
            p = b.normalize(path) if self.session.is_local else (path or "/")
            return p, b.list(p)
        self.session.run(load, self._loaded, self._error)

    def _loaded(self, result) -> None:
        path, entries = result
        self.path = path
        self.entries = entries
        self.path_edit.setText(path)
        if self.folders.isVisible() or not self.isVisible():
            try:
                self.folders.show_path(path, entries)
            except Exception:
                pass
        site = self.session.site
        self.tree.headerItem().setText(3, tr('Storage class') if site is not None and site.protocol in STORAGE_CLASSES
                                       else tr(COLS[3]))
        self.tree.setSortingEnabled(False)
        self.tree.clear()
        items = [_Item(e) for e in entries]
        self.tree.addTopLevelItems(items)
        self.tree.setSortingEnabled(True)
        self._apply_filter(self.filter.text())
        n_dirs = sum(1 for e in entries if e.is_dir)
        total = sum(e.size for e in entries if not e.is_dir)
        self.status.setText(tr('{0} files, {1} folders, {2}', len(entries) - n_dirs, n_dirs, human_size(total)))
        if self._pending_select:
            for it in items:
                if it.entry.name == self._pending_select:
                    self.tree.setCurrentItem(it)
                    break
        elif items:
            self.tree.setCurrentItem(self.tree.topLevelItem(0))

    def _error(self, msg: str) -> None:
        self.status.setText(msg)
        self.message.emit(msg, True)

    def refresh(self) -> None:
        cur = self.tree.currentItem()
        self.open_dir(self.path, cur.entry.name if isinstance(cur, _Item) else "")

    def go_up(self) -> None:
        b = self.session.backend
        if b is None or not self.path:
            return
        parent = b.parent(self.path)
        if parent != self.path:
            self.open_dir(parent, b.basename(self.path))

    def go_home(self) -> None:
        self.session.run(lambda b: b.home(), self.open_dir, self._error)

    def _apply_filter(self, text: str) -> None:
        t = text.lower().strip()
        for i in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(i)
            it.setHidden(bool(t) and t not in it.entry.name.lower())

    # ------------------------------------------------------------ selection
    def _archive_menu(self, m, sel) -> None:
        if len(sel) == 1 and sel[0].is_dir:
            m.addAction(icon("folder-open"), tr('Open'), lambda: self.open_dir(sel[0].path))
        if len(sel) == 1:
            m.addAction(icon("eye"), tr('Preview (Space)'), lambda: self.preview_toggle.emit(self))
        if sel:
            m.addAction(icon("download"), tr('Extract selected'),
                        lambda: archive_actions.extract_from_inside(self, sel))
        m.addAction(icon("download"), tr('Extract everything here'),
                    lambda: archive_actions.extract_from_inside(self, []))

    def _compress_menu(self, m, sel, b) -> None:
        local = self.session.is_local
        if not local and not (b is not None and b.caps.extra.get("tar")):
            return
        m.addSeparator()
        sub = m.addMenu(icon("import"), tr('Compress') if local else tr('Compress on the server'))
        for fmt, suffix in archive.FORMATS.items():
            sub.addAction(tr('to {0}', suffix), lambda fmt=fmt: archive_actions.compress(self, sel, fmt))
        one = sel[0] if len(sel) == 1 and not sel[0].is_dir else None
        if one is not None and archive.kind(one.name) and (local or archive.kind(one.name) != "7z"):
            m.addAction(icon("folder-open"), tr('Extract here'), lambda: archive_actions.extract(self, one))
            if local:
                m.addAction(icon("search"), tr('Look inside'), lambda: self.open_dir(one.path))
        if not local:
            m.addAction(icon("download"), tr('Download as archive…'),
                        lambda: archive_actions.download_as_archive(self, sel))

    def focused_entry(self) -> Entry | None:
        """The selected item the cursor is on (else the first selected one)."""
        cur, picked = self.tree.currentItem(), self.tree.selectedItems()
        item = cur if cur in picked else next(iter(picked), None)
        return item.entry if isinstance(item, _Item) else None

    def selected(self) -> list[Entry]:
        return [it.entry for it in self.tree.selectedItems() if isinstance(it, _Item)]

    def _activated(self, item, _col) -> None:
        if not isinstance(item, _Item):
            return
        if item.entry.is_dir:
            self.open_dir(item.entry.path)
        elif self.session.is_local and archive.kind(item.entry.name) and os.path.isfile(item.entry.path):
            self.open_dir(item.entry.path)             # look inside, as if it were a folder
        elif self.in_archive():
            self.preview_toggle.emit(self)             # nothing there to edit
        else:
            self.edit.emit(item.entry, self)

    def _edit_external_selected(self) -> None:
        if self._read_only():
            return
        for e in [e for e in self.selected() if not e.is_dir][:5]:
            self.edit_external.emit(e, self)

    # ------------------------------------------------------------ inside an archive
    def in_archive(self) -> bool:
        return self.session.is_local and bool(self.path) and not os.path.isdir(self.path) \
            and archive.split(self.path) is not None

    def _read_only(self) -> bool:
        """Say why nothing can be changed here, and whether that's so."""
        if self.in_archive():
            self.message.emit(tr('This is inside an archive: it can only be read. Extract it first.'), True)
            return True
        return False

    def _edit_selected(self) -> None:
        if self._read_only():
            return
        files = [e for e in self.selected() if not e.is_dir]
        for e in files[:5]:
            self.edit.emit(e, self)

    # ------------------------------------------------------------ transfers
    def send_selected(self) -> None:
        entries = self.selected()
        if entries and self.other:
            self.transfer.emit(entries, self, "")

    def _dropped(self, payload: dict, target: str) -> None:
        if payload.get("pane") is None:            # from Explorer/Finder
            self.upload_paths.emit(payload["paths"], target or self.path)
            return
        src = self.other
        if src is None or id(src) != payload["pane"]:
            return
        wanted = set(payload["paths"])
        entries = [e for e in src.entries if e.path in wanted]
        if entries:
            src.transfer.emit(entries, src, target or self.path)

    # ------------------------------------------------------------ file operations
    def _confirm_prod(self, what: str) -> bool:
        site = self.session.site
        if site is not None and site.production:
            return QMessageBox.warning(
                self, tr('Production server'),
                tr('{0} is marked as <b>production</b>.<br><br>{1}?', site.label, what),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes
        return True

    def new_folder(self) -> None:
        if self._read_only():
            return
        name, ok = QInputDialog.getText(self, tr('New folder'), tr('Folder name:'))
        name = name.strip()
        if not (ok and name) or self.session.backend is None:
            return
        path = self.session.backend.join(self.path, name)
        self.session.run(lambda b: b.mkdir(path), lambda _: self.open_dir(self.path, name), self._error)

    def new_file(self) -> None:
        """An empty file in this folder, opened in the editor right away."""
        if self._read_only():
            return
        name, ok = QInputDialog.getText(self, tr('New file'), tr('File name:'))
        name = name.strip()
        if not (ok and name) or self.session.backend is None:
            return
        if "/" in name or "\\" in name:
            self.message.emit(tr('Give just a name (create folders with New folder).'), True)
            return
        path = self.session.backend.join(self.path, name)

        def create(b):
            if b.stat(path) is not None:
                raise FileExistsError(17, tr('{0} already exists', name))
            b.write_bytes(path, b"", atomic=False)
            return b.stat(path)

        def done(entry) -> None:
            self.open_dir(self.path, name)
            if entry is not None:
                self.edit.emit(entry, self)
        self.session.run(create, done, self._error)

    def rename_selected(self) -> None:
        sel = self.selected()
        if len(sel) != 1 or self._read_only():
            return
        e = sel[0]
        name, ok = QInputDialog.getText(self, tr('Rename'), tr('New name:'), text=e.name)
        name = name.strip()
        if not (ok and name and name != e.name) or self.session.backend is None:
            return
        dst = self.session.backend.join(self.session.backend.parent(e.path), name)

        def done(_result) -> None:
            self.history.push(self, [(e.path, dst)])
            self.open_dir(self.path, name)
        self.session.run(lambda b: rename_one(b, e.path, dst), done, self._error)

    def undo_rename(self) -> None:
        """Ctrl+Z: give the last renamed or moved files their old names back, whichever side they're on."""
        last = self.history.pop()
        if last is None:
            self.message.emit(tr('Nothing to undo'), False)
            return
        pane = last.owner

        def done(result) -> None:
            count, failed = result
            pane.refresh()
            if failed:
                QMessageBox.warning(pane, tr('Undo rename'), tr("Some names couldn't be put back:\n\n")
                                    + "\n".join(failed[:12]))
            if count:
                names = pane.session.backend.basename(last.pairs[0][0]) if count == 1 else tr('{0} items', count)
                pane.message.emit(tr('Rename undone: {0}', names), False)

        def error(msg: str) -> None:
            self.history.push(pane, last.pairs)          # nothing was said to be done: try again later
            pane._error(msg)
        pane.session.run(lambda b: undo.undo(b, last.pairs), done, error)

    def delete_selected(self, permanent: bool = False) -> None:
        sel = self.selected()
        if not sel or self._read_only():
            return
        if self._deleting is not None:
            self.message.emit(tr('Something is still running in this list.'), True)
            return
        what = sel[0].name if len(sel) == 1 else tr('{0} items', len(sel))
        trash = self.session.is_local and not permanent
        ask = tr('Move {0} to the {1}?', what, tr(TRASH)) if trash else tr("Delete {0}? This can't be undone.", what)
        if QMessageBox.question(self, tr('Delete'), ask) != QMessageBox.Yes:
            return
        if not self._confirm_prod(tr('Really delete {0} on the server', what)):
            return
        stop = threading.Event()
        state = {"count": 0, "current": "", "shown": 0.0}
        self._deleting = stop
        for it in self._items_for(sel):                       # waiting rows: greyed out, marked
            it.setForeground(0, QColor(C["faint"]))
            it.setText(4, tr('deleting…'))
        doing = tr('Moving to the {0}: {1}', tr(TRASH), what) if trash else tr('Deleting {0}', what)
        self._delete_bar(True, f"{doing} …")

        def tick(path: str) -> None:                          # worker thread: after each removed item
            if stop.is_set():
                raise Cancelled()
            state["count"] += 1
            state["current"] = path
            now = time.monotonic()
            if now - state["shown"] > 0.15:                   # (at most ~7 screen updates a second)
                state["shown"] = now
                n, cur = state["count"], path
                on_ui(lambda: self._delete_bar(True, tr('{0} …  {1} removed  ·  {2}', doing, n, cur)))

        def rm(b):
            from ..core.errors import friendly
            failed, gone = [], []
            for e in sel:                                     # one failure doesn't stop the others
                if stop.is_set():
                    break
                try:
                    if trash:
                        move_to_trash(e.path)
                        tick(e.path)
                    elif e.is_dir and not e.is_link:
                        b.remove_tree(e.path, tick)
                    else:
                        b.remove(e.path)
                        tick(e.path)
                    gone.append(e.path)
                    on_ui(lambda p=e.path: self._drop_row(p))     # off the list as soon as it's gone
                except Cancelled:
                    break
                except Exception as ex:  # noqa: BLE001
                    if b.stat(e.path) is None:                # gone anyway (deleted meanwhile)
                        gone.append(e.path)
                        on_ui(lambda p=e.path: self._drop_row(p))
                        continue
                    failed.append((e.name, friendly(ex)))
            return failed, gone

        def done(result) -> None:
            failed, gone = result
            self._deleting = None
            self._delete_bar(False)
            self.refresh()
            n = state["count"]
            if stop.is_set():
                self.message.emit(tr('Delete stopped: {0} item(s) removed, the rest is still there', n), True)
                return
            if not failed:
                self.message.emit(tr('Moved {0} to the {1}', what, tr(TRASH)) if trash else
                                  tr('Deleted {0}', what) + (tr(' ({0} items)', n) if n > len(sel) else ""), False)
                return
            lines = "\n".join(f"• {name}: {why}" for name, why in failed[:15])
            more = tr('\n… and {0} more', len(failed) - 15) if len(failed) > 15 else ""
            QMessageBox.warning(self, tr('Delete'), tr("Couldn't delete {0} of {1}:\n\n{2}{3}", len(failed), len(sel), lines, more))
            self._error(tr('Delete failed: {0}', failed[0][1]))

        def failed_all(msg: str) -> None:
            self._deleting = None
            self._delete_bar(False)
            self.refresh()
            QMessageBox.warning(self, tr('Delete'), msg)
            self._error(msg)
        self.session.run(rm, done, failed_all)

    def _items_for(self, entries) -> list:
        paths = {e.path for e in entries}
        return [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())
                if isinstance(self.tree.topLevelItem(i), _Item) and self.tree.topLevelItem(i).entry.path in paths]

    def _drop_row(self, path: str) -> None:
        for i in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(i)
            if isinstance(it, _Item) and it.entry.path == path:
                self.tree.takeTopLevelItem(i)
                self.entries = [e for e in self.entries if e.path != path]
                return

    def _delete_bar(self, on: bool, text: str = "") -> None:
        """The status line under the list while a delete runs, with a Stop button."""
        if on:
            self.status.setText(text)
            self.status.setToolTip(text)
            self.stop_btn.show()
        else:
            self.stop_btn.hide()
            self.status.setToolTip("")

    def chmod_selected(self) -> None:
        sel = self.selected()
        if not sel:
            return
        from .dialogs import ChmodDialog
        dlg = ChmodDialog(sel[0].name if len(sel) == 1 else tr('{0} items', len(sel)), sel[0].mode or 0o644, self)
        if not dlg.exec():
            return
        mode, rec = dlg.mode(), dlg.recursive.isChecked()

        def apply(b):
            def one(path, is_dir):
                b.chmod(path, mode)
                if rec and is_dir:
                    for c in b.list(path):
                        one(c.path, c.is_dir and not c.is_link)
            for e in sel:
                one(e.path, e.is_dir and not e.is_link)
        self.session.run(apply, lambda _: self.refresh(), self._error)

    def download_for_drag(self, entries: list[Entry], limit: int) -> list[str] | None:
        """Download files/folders to a temporary folder (blocking, with a progress dialog).
        Used when server files are dropped on Explorer/Finder/the desktop."""
        import uuid

        from PySide6.QtCore import QEventLoop
        from PySide6.QtWidgets import QProgressDialog

        from ..core.vfs import BackendError, Cancelled
        from ..paths import data_dir
        dest = data_dir() / "drag-out" / uuid.uuid4().hex[:8]
        dest.mkdir(parents=True, exist_ok=True)
        state = {"bytes": 0, "cancel": False, "name": ""}
        dlg = QProgressDialog(tr('Downloading for the drop …'), tr('Cancel'), 0, 0, self)
        dlg.setWindowTitle("BlamixFiles")
        dlg.setMinimumDuration(300)
        dlg.canceled.connect(lambda: state.update(cancel=True))
        loop = QEventLoop()
        result: dict = {}

        def progress(n):
            if state["cancel"]:
                raise Cancelled()
            state["bytes"] += n
            if state["bytes"] > limit:
                raise BackendError(tr('More than {0}: drag it to the left pane (or use Download) so it goes through the transfer queue instead.', human_size(limit)))

        def fetch(b):
            from ..core.engine import safe_local_name
            out = []

            def get(e, target_dir):
                local = os.path.join(target_dir, safe_local_name(e.name))
                state["name"] = e.name
                if e.is_dir:
                    os.makedirs(local, exist_ok=True)
                    for c in b.list(e.path):
                        if not (c.is_dir and c.is_link):
                            get(c, local)
                else:
                    with open(local, "wb") as f:
                        b.download(e.path, f, 0, progress)
                return local
            for e in entries:
                out.append(get(e, str(dest)))
            return out

        def done(paths):
            result["paths"] = paths
            loop.quit()

        def failed(msg):
            result["error"] = msg
            loop.quit()
        self.session.run(fetch, done, failed)
        from PySide6.QtCore import QTimer
        timer = QTimer(interval=150)
        timer.timeout.connect(lambda: dlg.setLabelText(
            tr('Downloading {0} … {1}', state['name'], human_size(state['bytes']))))
        timer.start()
        loop.exec()
        timer.stop()
        dlg.reset()
        if "error" in result:
            if result["error"] != "Cancelled":
                self.message.emit(result["error"], True)
            return None
        return result.get("paths")

    def open_terminal(self, path: str = "") -> None:
        from ..core.ssh import resolve_site
        from .terminal import open_terminal
        err = open_terminal(self.session.site, path or self.path, resolve_site)
        if err:
            self.message.emit(err, True)

    def open_in_blamixshell(self) -> None:
        from ..core.ssh import resolve_site
        from .terminal import open_in_blamixshell
        err = open_in_blamixshell(self.session.site, resolve_site, self.window().settings["blamixshell_path"])
        self.message.emit(err or tr('Opening {0} in BlamixShell …', self.session.site.label), bool(err))

    # ------------------------------------------------------------ tools
    def search(self) -> None:
        from .tools import SearchDialog
        if not self.path:
            return
        dlg = SearchDialog(self, self.window())
        dlg.setAttribute(Qt.WA_DeleteOnClose)
        dlg.show()

    def disk_usage(self, folder: str = "") -> None:
        from .usage import UsageDialog
        if not (folder or self.path) or self._read_only():
            return
        dlg = UsageDialog(self, folder or self.path, self.window())
        dlg.setAttribute(Qt.WA_DeleteOnClose)
        dlg.show()

    def calculate_size(self, entry) -> None:
        from .fmt import human_size
        from .tools import calculate_size
        self.message.emit(tr('Adding up {0} …', entry.name), False)

        def done(e, usage, text) -> None:
            self.message.emit(text, usage is None)
            if usage is None:
                return
            for i in range(self.tree.topLevelItemCount()):
                it = self.tree.topLevelItem(i)
                if getattr(it, "entry", None) is not None and it.entry.path == e.path:
                    it.setText(1, human_size(usage.bytes))
                    it.setToolTip(1, text)
        calculate_size(self, entry, done)

    def rename_several(self, entries: list) -> None:
        from .tools import RenameDialog
        RenameDialog(self, entries, self.window()).exec()

    def compare(self, entry) -> None:
        """Compare with the file of the same name in the other list's folder, or with the file selected there."""
        from .tools import compare_files
        other = self.other
        pick = [e for e in other.selected() if not e.is_dir]
        if len(pick) == 1:
            target = pick[0]
        else:
            target = next((e for e in other.entries if e.name == entry.name and not e.is_dir), None)
        if target is None:
            self.message.emit(tr('Select the file to compare with in the other list (no {0} there).', entry.name), True)
            return
        left, right = (self, other) if self.session.is_local else (other, self)
        le, re_ = (entry, target) if left is self else (target, entry)
        compare_files(self.window(), left, le, right, re_)

    def duplicate(self, entries: list) -> None:
        """A copy next to the original, made by the server itself where it can."""
        taken = {e.name for e in self.entries}
        for e in entries:
            stem, ext = (e.name, "") if e.is_dir else os.path.splitext(e.name)
            name, n = f"{stem} copy{ext}", 2
            while name in taken:
                name, n = f"{stem} copy {n}{ext}", n + 1
            taken.add(name)
            self.window().engine.relay(self.session.site, e, self.session.site, self.path, name=name, policy="skip")
        self.message.emit(tr('Duplicating {0} item(s)', len(entries)), False)

    def copy_to_server(self, entries: list) -> None:
        from .tools import RelayDialog
        win = self.window()
        dlg = RelayDialog(win, self.session.site, entries, win)
        if dlg.exec() != QDialog.Accepted:
            return
        dst_site, folder = dlg.destination()
        if dst_site is None:
            return
        for e in entries:
            win.engine.relay(self.session.site, e, dst_site, folder)
        self.message.emit(tr('Copying {0} item(s) to {1}:{2}', len(entries), dst_site.label, folder), False)

    def _menu(self, pos) -> None:
        sel = self.selected()
        m = QMenu(self)
        b = self.session.backend
        remote = not self.session.is_local
        if self.in_archive():
            self._archive_menu(m, sel)
            m.exec(self.tree.viewport().mapToGlobal(pos))
            return
        if sel:
            files = [e for e in sel if not e.is_dir]
            if len(sel) == 1 and sel[0].is_dir:
                m.addAction(icon("folder-open"), tr('Open'), lambda: self.open_dir(sel[0].path))
            if len(sel) == 1:
                m.addAction(icon("eye"), tr('Preview (Space)'), lambda: self.preview_toggle.emit(self))
            if files:
                m.addAction(icon("edit"), tr('Edit (F4)'), self._edit_selected)
                ext = m.addMenu(icon("code"), tr('Edit in another app'))
                ext.addAction(icon("edit"), tr('Open (Shift+F4)'), self._edit_external_selected)
                ext.addSeparator()
                ext.addAction(tr('Choose program…'), lambda: self.edit_external.emit(None, "choose"))
                ext.addAction(tr("Use the system's default app"), lambda: self.edit_external.emit(None, "default"))
            if self.other:
                m.addAction(icon("download" if remote else "upload"),
                            tr('Download') if remote else tr('Upload'), self.send_selected)
            m.addSeparator()
            m.addAction(icon("edit"), tr('Rename (F2)'), self.rename_selected).setEnabled(len(sel) == 1)
            if remote:
                m.addAction(icon("copy"), tr('Duplicate'), lambda: self.duplicate(sel))
            if b is not None and b.caps.chmod:
                m.addAction(icon("lock"), tr('Permissions…'), self.chmod_selected)
            m.addAction(icon("copy"), tr('Copy path'),
                        lambda: QApplication.clipboard().setText("\n".join(e.path for e in sel)))
            how = b.caps.extra.get("share") if b is not None else None
            if how and len(sel) == 1 and not (sel[0].is_dir and how == "required"):
                m.addAction(icon("globe"), tr('Copy share link…'), lambda: share_ui.share(self, sel[0]))
            if b is not None and b.caps.extra.get("versions") and len(sel) == 1 and not sel[0].is_dir:
                m.addAction(icon("refresh"), tr('Versions…'),
                            lambda: share_ui.VersionsDialog(self, sel[0].path, sel[0].name).exec())
            if len(sel) == 1 and sel[0].is_dir:
                m.addAction(icon("gauge"), tr('Calculate size'), lambda: self.calculate_size(sel[0]))
            if len(sel) > 1:
                m.addAction(icon("edit"), tr('Rename several…'), lambda: self.rename_several(sel))
            if len(sel) == 1 and not sel[0].is_dir and self.other is not None:
                m.addAction(icon("split-h"), tr('Compare with the other side'), lambda: self.compare(sel[0]))
            if remote:
                m.addAction(icon("server"), tr('Copy to another server…'), lambda: self.copy_to_server(sel))
            self._compress_menu(m, sel, b)
            m.addSeparator()
            if self.session.is_local:
                m.addAction(icon("trash"), tr('Move to {0}', tr(TRASH)), lambda: self.delete_selected())
                m.addAction(icon("trash", C["danger"]), tr('Delete permanently (Shift+Del)'),
                            lambda: self.delete_selected(permanent=True))
            else:
                m.addAction(icon("trash", C["danger"]), tr('Delete'), lambda: self.delete_selected())
            m.addSeparator()
        if len(self.history):
            m.addAction(icon("retry"), tr('Undo rename (Ctrl+Z)'), self.undo_rename)
        m.addAction(icon("search"), tr('Search here… (Ctrl+Shift+F)'), self.search)
        folder = sel[0].path if len(sel) == 1 and sel[0].is_dir and not sel[0].is_link else self.path
        if folder:
            m.addAction(icon("gauge"), tr('Disk usage…'), lambda: self.disk_usage(folder))
        m.addAction(icon("file"), tr('New file…'), self.new_file)
        m.addAction(icon("folder-plus"), tr('New folder'), self.new_folder)
        m.addAction(icon("refresh"), tr('Refresh'), self.refresh)
        if b is not None and b.caps.extra.get("versions") and self.path.strip("/"):
            m.addAction(icon("trash"), tr('Deleted files…'), lambda: share_ui.deleted_files(self, self.path))
        site = self.session.site
        if site is not None and site.is_ssh:
            m.addSeparator()
            target = sel[0].path if len(sel) == 1 and sel[0].is_dir else self.path
            m.addAction(icon("terminal"), tr('Open SSH terminal here'), lambda: self.open_terminal(target))
            from .terminal import find_blamixshell
            if find_blamixshell(self.window().settings["blamixshell_path"]):
                m.addAction(icon("terminal"), tr('Open in BlamixShell'), self.open_in_blamixshell)
        m.exec(self.tree.viewport().mapToGlobal(pos))
