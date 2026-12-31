"""Share links, and the stored versions of files (the windows behind the file pane's menu)."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QApplication, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout,
                               QInputDialog, QLabel, QMessageBox, QPushButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout)

from ..core.versions import save_version
from .fmt import human_size, human_time
from .theme import style_window

_LIFETIMES = {
    "required": (("1 hour", 3600), ("1 day", 86400), ("7 days", 7 * 86400)),
    "optional": (("No expiry", 0), ("1 day", 86400), ("7 days", 7 * 86400), ("30 days", 30 * 86400)),
}


def share(pane, entry) -> None:
    """Ask how long, confirm (a link makes the file readable by others), put the link on the clipboard."""
    how = pane.session.backend.caps.extra["share"]
    seconds, until = 0, "until you remove the sharing on the provider's website"
    if how in _LIFETIMES:
        labels = [label for label, _ in _LIFETIMES[how]]
        label, ok = QInputDialog.getItem(pane, "Copy share link", "How long should the link work?",
                                         labels, 1, False)
        if not ok:
            return
        seconds = dict(_LIFETIMES[how])[label]
        if seconds:
            until = f"for {label}"
    ask = QMessageBox.question(
        pane, "Copy share link", f"Anyone who has the link will be able to read “{entry.name}” {until}.\n\n"
        "Make the link?", QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
    if ask != QMessageBox.Yes:
        return

    def done(url: str) -> None:
        QApplication.clipboard().setText(url)
        box = QMessageBox(QMessageBox.Information, "Share link", "The link is on the clipboard.", parent=pane)
        box.setInformativeText(url)
        box.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.exec()
    pane.session.run(lambda b: b.share_link(entry.path, seconds), done, pane._error)


class VersionsDialog(QDialog):
    """The stored versions of one file: restore one as current, or save one to this computer."""

    def __init__(self, pane, path: str, name: str):
        super().__init__(pane)
        self.pane, self.path, self.name = pane, path, name
        self.setWindowTitle(f"Versions of {name}")
        self.resize(520, 340)
        layout = QVBoxLayout(self)
        self.info = QLabel("Loading …")
        self.info.setWordWrap(True)
        layout.addWidget(self.info)
        self.list = QTreeWidget()
        self.list.setHeaderLabels(["Stored", "Size", ""])
        self.list.setRootIsDecorated(False)
        self.list.setColumnWidth(0, 190)
        self.list.setAccessibleName("Versions")
        self.list.currentItemChanged.connect(lambda *_: self._buttons())
        layout.addWidget(self.list)
        row = QHBoxLayout()
        self.restore_btn = QPushButton("Restore")
        self.restore_btn.clicked.connect(self._restore)
        self.save_btn = QPushButton("Save as…")
        self.save_btn.clicked.connect(self._save)
        close = QDialogButtonBox(QDialogButtonBox.Close)
        close.rejected.connect(self.reject)
        row.addWidget(self.restore_btn)
        row.addWidget(self.save_btn)
        row.addStretch(1)
        row.addWidget(close)
        layout.addLayout(row)
        style_window(self)
        self._buttons()
        self.load()

    def load(self) -> None:
        self.pane.session.run(lambda b: b.versions(self.path), self._loaded, self._failed)

    def _loaded(self, versions: list) -> None:
        self.list.clear()
        for v in versions:
            note = ("current, " if v.latest else "") + ("deleted here" if v.deleted else "")
            item = QTreeWidgetItem([human_time(v.mtime), "" if v.deleted else human_size(v.size),
                                    note.rstrip(", ")])
            item.setData(0, Qt.UserRole, v)
            self.list.addTopLevelItem(item)
        self.info.setText(f"{len(versions)} stored version(s). Restoring adds a copy on top; nothing is removed.")
        self._buttons()

    def _failed(self, message: str) -> None:
        self.info.setText(message)

    def _current(self):
        item = self.list.currentItem()
        return item.data(0, Qt.UserRole) if item else None

    def _buttons(self) -> None:
        v = self._current()
        self.restore_btn.setEnabled(bool(v) and not v.deleted and not v.latest)
        self.save_btn.setEnabled(bool(v) and not v.deleted)

    def _restore(self) -> None:
        v = self._current()
        ask = QMessageBox.question(self, "Restore", f"Make the version from {human_time(v.mtime)} the current "
                                   f"“{self.name}”?", QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ask != QMessageBox.Yes:
            return

        def done(_) -> None:
            self.load()
            self.pane.refresh()
        self.restore_btn.setEnabled(False)
        self.pane.session.run(lambda b: b.restore_version(self.path, v.id), done, self._failed)

    def _save(self) -> None:
        v = self._current()
        target, _ = QFileDialog.getSaveFileName(self, "Save this version", self.name)
        if not target:
            return
        self.info.setText("Downloading …")
        self.pane.session.run(lambda b: save_version(b, self.path, v.id, target),
                              lambda _: self.info.setText(f"Saved to {target}"), self._failed)


def deleted_files(pane, path: str) -> None:
    def done(entries: list) -> None:
        if not entries:
            QMessageBox.information(pane, "Deleted files", "No deleted files with old versions in this folder.")
            return
        names = [e.name for e in entries]
        name, ok = QInputDialog.getItem(pane, "Deleted files", "Show the versions of:", names, 0, False)
        if ok:
            VersionsDialog(pane, entries[names.index(name)].path, name).exec()
    pane.session.run(lambda b: b.deleted_files(path), done, pane._error)
