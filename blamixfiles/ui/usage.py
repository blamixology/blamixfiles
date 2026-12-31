"""Disk usage: the folders under one folder as a tree, biggest first, with a bar for each one's share.
Scanning and deleting run on their own thread and connection, so the file lists stay usable."""
from __future__ import annotations

import threading
import time

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (QHBoxLayout, QHeaderView, QLabel, QMenu, QMessageBox, QPushButton,
                               QStyledItemDelegate, QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from ..core import usage as U
from ..core.errors import friendly
from ..core.vfs import Cancelled
from .bridge import on_ui
from .file_pane import TRASH, move_to_trash
from .fmt import human_size
from .theme import C, icon
from .tools import _close, _Dialog, own_connection
from .i18n import tr

NODE, SHARE = Qt.UserRole, Qt.UserRole + 1
AT_MOST = 500                      # rows shown per folder; the rest are summed up in one line


class _Bar(QStyledItemDelegate):
    def paint(self, p: QPainter, option, index) -> None:
        super().paint(p, option, index)
        share = index.data(SHARE)
        if share is None:
            return
        r = QRectF(option.rect).adjusted(6, 6, -52, -6)
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        faint = QColor(C["faint"])
        faint.setAlpha(60)
        p.setBrush(faint)
        p.drawRoundedRect(r, 3, 3)
        p.setBrush(QColor(C["accent"]))
        p.drawRoundedRect(QRectF(r.x(), r.y(), r.width() * share, r.height()), 3, 3)
        p.setPen(QColor(C["faint"]))
        p.drawText(QRectF(option.rect).adjusted(0, 0, -6, 0), Qt.AlignRight | Qt.AlignVCenter, f"{share:.0%}")
        p.restore()


class UsageDialog(_Dialog):
    def __init__(self, pane, root: str, parent=None):
        super().__init__(parent)
        self.pane = pane
        self.root = root
        self.top: U.Node | None = None
        self._stop = threading.Event()
        self._busy = False
        self.setWindowTitle(tr('Disk usage · {0}', pane.title.text()))
        self.resize(820, 560)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 14)
        self.head = QLabel(root)
        self.head.setTextFormat(Qt.PlainText)
        self.head.setWordWrap(True)
        lay.addWidget(self.head)
        self.room = QLabel("", objectName="Muted")
        lay.addWidget(self.room)

        self.tree = QTreeWidget()
        self.tree.setObjectName("Files")
        self.tree.setHeaderLabels([tr('Name'), tr('Size'), tr('Share of its folder'), tr('Files')])
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree.setColumnWidth(2, 220)
        self.tree.setItemDelegateForColumn(2, _Bar(self.tree))
        self.tree.setSelectionMode(QTreeWidget.ExtendedSelection)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.tree.itemExpanded.connect(self._fill)
        self.tree.itemDoubleClicked.connect(self._open)
        self.tree.setAccessibleName(tr('Folder sizes'))
        lay.addWidget(self.tree, 1)

        bottom = QHBoxLayout()
        self.status = QLabel("", objectName="Muted")
        bottom.addWidget(self.status, 1)
        self.show_btn = QPushButton(icon("folder-open"), tr(' Show in list'))
        self.show_btn.clicked.connect(lambda: self._open(self.tree.currentItem()))
        bottom.addWidget(self.show_btn)
        self.delete_btn = QPushButton(icon("trash"), tr(' Move to {0}', tr(TRASH)) if pane.session.is_local else tr(' Delete'))
        self.delete_btn.clicked.connect(lambda: self.delete_selected())
        bottom.addWidget(self.delete_btn)
        self.stop_btn = QPushButton(tr('Stop'))
        self.stop_btn.clicked.connect(lambda: self._stop.set())
        bottom.addWidget(self.stop_btn)
        self.again = QPushButton(icon("refresh"), tr(' Scan again'))
        self.again.clicked.connect(self.scan)
        bottom.addWidget(self.again)
        lay.addLayout(bottom)
        self.scan()

    # ------------------------------------------------------------ scanning
    def _busy_now(self, on: bool) -> None:
        self._busy = on
        self.stop_btn.setVisible(on)
        for w in (self.again, self.delete_btn):
            w.setEnabled(not on)

    def scan(self) -> None:
        if self._busy:
            return
        self._busy_now(True)
        self._stop = stop = threading.Event()
        self.top = None
        self.tree.clear()
        self.status.setText(tr('Counting …'))
        shown = [0.0]

        def progress(u) -> None:
            now = time.monotonic()
            if now - shown[0] > 0.15:
                shown[0] = now
                text = tr('Counting …  {0} file(s), {1}', u.files, human_size(u.bytes))
                on_ui(lambda: self._busy and self.status.setText(text))

        def job() -> None:
            top, room, error = None, None, ""
            try:
                b = own_connection(self.pane)
                try:
                    top = U.scan(b, self.root, stop.is_set, progress)
                    room = b.free_space(self.root)
                finally:
                    _close(b)
            except Exception as e:  # noqa: BLE001
                error = friendly(e)
            on_ui(lambda: self._scanned(top, room, error, stop.is_set()))
        threading.Thread(target=job, daemon=True, name="usage").start()

    def _scanned(self, top, room, error: str, stopped: bool) -> None:
        self._busy_now(False)
        if error:
            self.status.setText(error)
            return
        self.top = top
        self.room.setText(tr('{0} free of {1}', human_size(room[0]), human_size(room[1])) if room
                          else tr('Free space: not reported here'))
        self._show()
        if stopped:
            self.status.setText(tr('Stopped: these sizes are incomplete.  ') + self.status.text())

    def _show(self) -> None:
        self.tree.clear()
        top = self.top
        unreadable, todo = 0, [top]
        while todo:
            n = todo.pop()
            unreadable += n.unreadable
            todo.extend(c for c in n.children if c.is_dir)
        self.status.setText(tr('{0} in {1} file(s)', human_size(top.size), top.files)
                            + (tr("; {0} folder(s) couldn't be read", unreadable) if unreadable else ""))
        self._add(self.tree.invisibleRootItem(), top)

    def _add(self, parent: QTreeWidgetItem, node: U.Node) -> None:
        ordered = node.largest_first()
        for n in ordered[:AT_MOST]:
            note = " (link)" if n.is_link else tr(" (can't be read)") if n.unreadable else ""
            it = QTreeWidgetItem([n.name + note, "" if n.is_link or n.unreadable else human_size(n.size), "",
                                  str(n.files) if n.is_dir and not n.is_link else ""])
            it.setData(0, NODE, n)
            it.setData(2, SHARE, n.size / node.size if node.size else 0.0)
            it.setIcon(0, icon("folder" if n.is_dir else "file"))
            for col in (1, 3):
                it.setTextAlignment(col, Qt.AlignRight | Qt.AlignVCenter)
            if n.children:                                  # filled when opened
                it.setChildIndicatorPolicy(QTreeWidgetItem.ShowIndicator)
            parent.addChild(it)
        rest = ordered[AT_MOST:]
        if rest:
            parent.addChild(QTreeWidgetItem([tr('… and {0} smaller items', len(rest)),
                                             human_size(sum(n.size for n in rest))]))

    def _fill(self, it: QTreeWidgetItem) -> None:
        node = it.data(0, NODE)
        if node is not None and not it.childCount():
            self._add(it, node)

    # ------------------------------------------------------------ doing something about it
    def _selected(self) -> list[U.Node]:
        picked = [n for it in self.tree.selectedItems() if (n := it.data(0, NODE)) is not None]
        chosen = set(picked)

        def inside(n) -> bool:                       # already covered by a selected folder
            up = n.parent
            while up is not None and up not in chosen:
                up = up.parent
            return up is not None
        return [n for n in picked if not inside(n)]

    def _menu(self, pos) -> None:
        if self._busy or not self._selected():
            return
        m = QMenu(self)
        m.addAction(icon("folder-open"), tr('Show in list'), lambda: self._open(self.tree.currentItem()))
        m.addAction(icon("trash", C["danger"]), self.delete_btn.text().strip(), lambda: self.delete_selected())
        m.exec(self.tree.viewport().mapToGlobal(pos))

    def _open(self, it, _col: int = 0) -> None:
        node = it.data(0, NODE) if it is not None else None
        if node is None:
            return
        self.pane.open_dir(node.parent.path, select=node.name)

    def delete_selected(self) -> None:
        nodes = self._selected()
        if self._busy or not nodes:
            return
        trash = self.pane.session.is_local
        what = nodes[0].name if len(nodes) == 1 else tr('{0} items', len(nodes))
        size = human_size(sum(n.size for n in nodes))
        ask = tr('Move {0} ({1}) to the {2}?', what, size, tr(TRASH)) if trash else tr("Delete {0} ({1})? This can't be undone.", what, size)
        if QMessageBox.question(self, tr('Delete'), ask) != QMessageBox.Yes:
            return
        if not self.pane._confirm_prod(tr('Really delete {0} on the server', what)):
            return
        self._busy_now(True)
        self._stop = stop = threading.Event()
        self.status.setText(tr('Deleting {0} …', what))
        count = [0, 0.0]

        def tick(path: str) -> None:
            if stop.is_set():
                raise Cancelled()
            count[0] += 1
            now = time.monotonic()
            if now - count[1] > 0.15:
                count[1] = now
                text = tr('Deleting {0} …  {1} removed', what, count[0])
                on_ui(lambda: self._busy and self.status.setText(text))

        def job() -> None:
            gone, failed = [], []
            try:
                b = own_connection(self.pane)
                try:
                    for n in nodes:
                        if stop.is_set():
                            break
                        try:
                            if trash:
                                move_to_trash(n.path)
                            elif n.is_junction:
                                b.rmdir(n.path)                    # the junction, not what it points to
                            elif n.is_dir and not n.is_link:
                                b.remove_tree(n.path, tick)
                            else:
                                b.remove(n.path)
                            gone.append(n)
                        except Cancelled:
                            break
                        except Exception as e:  # noqa: BLE001
                            failed.append(f"• {n.name}: {friendly(e)}")
                finally:
                    _close(b)
            except Exception as e:  # noqa: BLE001
                failed.append(friendly(e))
            on_ui(lambda: self._deleted(gone, failed, stop.is_set()))
        threading.Thread(target=job, daemon=True, name="usage-delete").start()

    def _deleted(self, gone: list, failed: list, stopped: bool) -> None:
        self._busy_now(False)
        self.pane.refresh()
        opened = self._open_paths()
        for n in gone:
            n.detach()
        self._show()
        self._reopen(self.tree.invisibleRootItem(), opened)
        if stopped:                                       # a folder may be half gone: count again
            self.scan()
        elif failed:
            QMessageBox.warning(self, tr('Delete'), tr("Couldn't delete:\n\n") + "\n".join(failed[:15]))

    def _open_paths(self) -> set:
        out, todo = set(), [self.tree.invisibleRootItem()]
        while todo:
            it = todo.pop()
            for i in range(it.childCount()):
                child = it.child(i)
                if child.isExpanded():
                    out.add(child.data(0, NODE).path)
                    todo.append(child)
        return out

    def _reopen(self, parent, paths: set) -> None:
        for i in range(parent.childCount()):
            it = parent.child(i)
            node = it.data(0, NODE)
            if node is not None and node.path in paths:
                it.setExpanded(True)
                self._fill(it)
                self._reopen(it, paths)

    def done(self, result: int) -> None:
        self._stop.set()                                  # closing stops whatever is running
        super().done(result)
