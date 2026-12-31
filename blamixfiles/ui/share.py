"""Share links, and the stored versions of files (the windows behind the file pane's menu)."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QApplication, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout,
                               QInputDialog, QLabel, QMessageBox, QPushButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout)

from ..core.versions import save_version
from .fmt import human_size, human_time
from .theme import style_window
from .i18n import N_, tr

_LIFETIMES = {
    "required": ((N_('1 hour'), 3600), (N_('1 day'), 86400), (N_('7 days'), 7 * 86400)),
    "optional": ((N_('No expiry'), 0), (N_('1 day'), 86400), (N_('7 days'), 7 * 86400), (N_('30 days'), 30 * 86400)),
}


def share(pane, entry) -> None:
    """Ask how long, confirm (a link makes the file readable by others), put the link on the clipboard."""
    how = pane.session.backend.caps.extra["share"]
    seconds, until = 0, tr("until you remove the sharing on the provider's website")
    if how in _LIFETIMES:
        labels = [tr(label) for label, _ in _LIFETIMES[how]]
        label, ok = QInputDialog.getItem(pane, tr('Copy share link'), tr('How long should the link work?'),
                                         labels, 1, False)
        if not ok:
            return
        seconds = _LIFETIMES[how][labels.index(label)][1]
        if seconds:
            until = tr('for {0}', label)
    ask = QMessageBox.question(
        pane, tr('Copy share link'), tr('Anyone who has the link will be able to read “{0}” {1}.\n\nMake the link?', entry.name, until), QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
    if ask != QMessageBox.Yes:
        return

    def done(url: str) -> None:
        QApplication.clipboard().setText(url)
        box = QMessageBox(QMessageBox.Information, tr('Share link'), tr('The link is on the clipboard.'), parent=pane)
        box.setInformativeText(url)
        box.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.exec()
    pane.session.run(lambda b: b.share_link(entry.path, seconds), done, pane._error)


class VersionsDialog(QDialog):
    """The stored versions of one file: restore one as current, or save one to this computer."""

    def __init__(self, pane, path: str, name: str):
        super().__init__(pane)
        self.pane, self.path, self.name = pane, path, name
        self.setWindowTitle(tr('Versions of {0}', name))
        self.resize(520, 340)
        layout = QVBoxLayout(self)
        self.info = QLabel(tr('Loading …'))
        self.info.setWordWrap(True)
        layout.addWidget(self.info)
        self.list = QTreeWidget()
        self.list.setHeaderLabels([tr('Stored'), tr('Size'), ""])
        self.list.setRootIsDecorated(False)
        self.list.setColumnWidth(0, 190)
        self.list.setAccessibleName(tr('Versions'))
        self.list.currentItemChanged.connect(lambda *_: self._buttons())
        layout.addWidget(self.list)
        row = QHBoxLayout()
        self.restore_btn = QPushButton(tr('Restore'))
        self.restore_btn.clicked.connect(self._restore)
        self.save_btn = QPushButton(tr('Save as…'))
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
            note = ("current, " if v.latest else "") + (tr('deleted here') if v.deleted else "")
            item = QTreeWidgetItem([human_time(v.mtime), "" if v.deleted else human_size(v.size),
                                    note.rstrip(", ")])
            item.setData(0, Qt.UserRole, v)
            self.list.addTopLevelItem(item)
        self.info.setText(tr('{0} stored version(s). Restoring adds a copy on top; nothing is removed.', len(versions)))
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
        ask = QMessageBox.question(self, tr('Restore'), tr('Make the version from {0} the current “{1}”?', human_time(v.mtime), self.name), QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ask != QMessageBox.Yes:
            return

        def done(_) -> None:
            self.load()
            self.pane.refresh()
        self.restore_btn.setEnabled(False)
        self.pane.session.run(lambda b: b.restore_version(self.path, v.id), done, self._failed)

    def _save(self) -> None:
        v = self._current()
        target, _ = QFileDialog.getSaveFileName(self, tr('Save this version'), self.name)
        if not target:
            return
        self.info.setText(tr('Downloading …'))
        self.pane.session.run(lambda b: save_version(b, self.path, v.id, target),
                              lambda _: self.info.setText(tr('Saved to {0}', target)), self._failed)


def deleted_files(pane, path: str) -> None:
    def done(entries: list) -> None:
        if not entries:
            QMessageBox.information(pane, tr('Deleted files'), tr('No deleted files with old versions in this folder.'))
            return
        names = [e.name for e in entries]
        name, ok = QInputDialog.getItem(pane, tr('Deleted files'), tr('Show the versions of:'), names, 0, False)
        if ok:
            VersionsDialog(pane, entries[names.index(name)].path, name).exec()
    pane.session.run(lambda b: b.deleted_files(path), done, pane._error)
