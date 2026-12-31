"""Compare & sync: pick folders and rules, see every change before it happens, apply."""
from __future__ import annotations

import threading

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QHBoxLayout, QHeaderView,
                               QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton, QRadioButton,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from ..core import filters as F
from ..core import sync as S
from ..core.links import MODES
from ..core.syncstate import State
from ..core.backends.local import LocalBackend
from .bridge import on_ui
from .fmt import human_size, human_time
from .theme import C, icon, style_window
from .i18n import tr



def kind_color(kind) -> str:
    """Looked up on use, so a theme change shows up in the next rows."""
    return {S.UPLOAD: C["accent"], S.DOWNLOAD: C["accent2"], S.MKDIR_REMOTE: C["muted"],
            S.MKDIR_LOCAL: C["muted"], S.DELETE_REMOTE: C["danger"], S.DELETE_LOCAL: C["danger"],
            S.CONFLICT: C["warn"]}[kind]


ICONS = {S.UPLOAD: "upload", S.DOWNLOAD: "download", S.MKDIR_REMOTE: "folder-plus",
         S.MKDIR_LOCAL: "folder-plus", S.DELETE_REMOTE: "trash", S.DELETE_LOCAL: "trash", S.CONFLICT: "help"}


class SyncDialog(QDialog):
    def __init__(self, win, tab, profile: S.SyncProfile | None = None, auto_compare: bool = False):
        super().__init__(win)
        self.win, self.tab = win, tab
        self.site = tab.remote_session.site
        self.plan: S.Plan | None = None
        self._cancel = False
        self._busy = False
        self.setWindowTitle(tr('Compare & sync · {0}', self.site.label))
        self.resize(1080, 680)
        opt = profile.options if profile else S.SyncOptions(
            tolerance=2.0 if self.site.is_ssh else 60.0)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(10)

        paths = QHBoxLayout()
        self.local_dir = QLineEdit(profile.local_dir if profile else tab.local.path)
        self.remote_dir = QLineEdit(profile.remote_dir if profile else tab.remote.path)
        paths.addWidget(QLabel(tr('This computer')))
        paths.addWidget(self.local_dir, 1)
        paths.addWidget(QLabel("⇄"))
        paths.addWidget(QLabel(self.site.label + (tr('  ·  PRODUCTION') if self.site.production else ""),
                               objectName="Prod" if self.site.production else ""))
        paths.addWidget(self.remote_dir, 1)
        lay.addLayout(paths)

        opts = QHBoxLayout()
        self.dir_group = QButtonGroup(self)
        for i, (key, label) in enumerate(((S.UPLOAD, tr('Upload  →')), (S.DOWNLOAD, tr('←  Download')),
                                          ("both", tr('⇄  Both ways')))):
            rb = QRadioButton(label)
            rb.setProperty("key", key)
            rb.setChecked(opt.direction == key)
            self.dir_group.addButton(rb, i)
            opts.addWidget(rb)
        self.mirror = QCheckBox(tr('Mirror (delete extra files)'))
        self.mirror.setChecked(opt.mirror)
        self.mirror.setToolTip(tr("Also delete files that don't exist on the source side. Every delete is listed below before anything happens."))
        opts.addSpacing(12)
        opts.addWidget(self.mirror)
        self.backup = QCheckBox(tr('Keep what it replaces or deletes'))
        self.backup.setChecked(opt.backup)
        self.backup.setToolTip(tr("Move those files to .blamixfiles-backup on the same side, so that Sync → Undo last sync can put them back. On a web server, make sure that folder can't be downloaded."))
        self.backup_keep = opt.backup_keep
        opts.addWidget(self.backup)
        opts.addStretch(1)
        opts.addWidget(QLabel(tr('Compare by')))
        self.compare_by = QComboBox()
        self.compare_by.addItem(tr('size + modified time'), "mtime")
        self.compare_by.addItem(tr('size only'), "size")
        self.compare_by.addItem(tr('content checksum (slow)'), "checksum")
        self.compare_by.setCurrentIndex(self.compare_by.findData(opt.compare))
        opts.addWidget(self.compare_by)
        lay.addLayout(opts)

        ex = QHBoxLayout()
        ex.addWidget(QLabel(tr('Skip')))
        self.excludes = QLineEdit(", ".join(opt.excludes))
        self.excludes.setToolTip(tr('What to leave out, comma separated, as in .gitignore: *.log, /build, temp/, !keep.log'))
        ex.addWidget(self.excludes, 1)
        self.gitignore = QCheckBox(tr('Use .gitignore'))
        self.gitignore.setToolTip(tr('Also leave out what the .gitignore files in the folder on this computer list'))
        self.gitignore.setChecked(opt.gitignore)
        ex.addWidget(self.gitignore)
        self.tolerance = opt.tolerance
        ex.addWidget(QLabel(tr('Links')))
        self.links = QComboBox()
        for mode, label in MODES.items():
            self.links.addItem(label, mode)
        self.links.setCurrentIndex(max(0, self.links.findData(opt.links)))
        self.links.setToolTip(tr('What to do with symbolic links'))
        ex.addWidget(self.links)
        self.compare_btn = QPushButton(icon("refresh", C["on_accent"]), tr(' Compare'), objectName="Primary")
        self.compare_btn.clicked.connect(self.run_compare)
        ex.addWidget(self.compare_btn)
        lay.addLayout(ex)

        limits = QHBoxLayout()
        limits.addWidget(QLabel(tr('Only files')))
        self.limits: dict[str, QLineEdit] = {}
        for key, label, hint, show in (("max_size", tr('up to'), tr('any size'), F.format_size),
                                       ("min_size", tr('at least'), tr('any size'), F.format_size),
                                       ("newer", tr('changed in the last'), "7d, 12h", F.format_age),
                                       ("older", tr('unchanged for'), "30d, 2w", F.format_age)):
            limits.addWidget(QLabel(label))
            edit = QLineEdit(show(getattr(opt, key)))
            edit.setPlaceholderText(hint)
            edit.setMaximumWidth(90)
            edit.setAccessibleName(tr('Only files {0}', label))
            edit.textEdited.connect(lambda *_: self._invalidate())
            self.limits[key] = edit
            limits.addWidget(edit)
        limits.addStretch(1)
        lay.addLayout(limits)

        self.dir_group.buttonToggled.connect(lambda *_: self._direction_changed())
        self._direction_changed()
        for w in (self.local_dir, self.remote_dir, self.excludes):
            w.textEdited.connect(lambda *_: self._invalidate())
        self.mirror.toggled.connect(lambda *_: self._invalidate())
        self.compare_by.currentIndexChanged.connect(lambda *_: self._invalidate())
        self.links.currentIndexChanged.connect(lambda *_: self._invalidate())
        self.gitignore.toggled.connect(lambda *_: self._invalidate())
        self.backup.toggled.connect(lambda *_: self._invalidate())

        self.tree = QTreeWidget()
        self.tree.setObjectName("Files")
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setHeaderLabels([tr('Action'), tr('Path'), tr('Here'), tr('On the server'), tr('Why')])
        h = self.tree.header()
        h.setSectionResizeMode(1, QHeaderView.Stretch)
        for i, w in ((0, 225), (2, 165), (3, 165), (4, 220)):
            h.setSectionResizeMode(i, QHeaderView.Interactive)
            self.tree.setColumnWidth(i, w)
        self.tree.itemChanged.connect(lambda *_: self._update_summary())
        lay.addWidget(self.tree, 1)

        bottom = QHBoxLayout()
        self.summary = QLabel(tr('Press Compare to see what would change. Nothing is changed until you press Apply.'))
        self.summary.setObjectName("Muted")
        self.summary.setWordWrap(True)
        bottom.addWidget(self.summary, 1)
        self.hooks_btn = QPushButton(icon("bolt"), tr(' After sync…'))
        self.hooks_btn.setToolTip(tr('Run a command or call a webhook when the transfers are done'))
        self.hooks_btn.clicked.connect(self.edit_hooks)
        bottom.addWidget(self.hooks_btn)
        self.save_btn = QPushButton(icon("star"), tr(' Save as profile'))
        self.save_btn.clicked.connect(self.save_profile)
        bottom.addWidget(self.save_btn)
        close = QPushButton(tr('Close'))
        close.clicked.connect(self.reject)
        bottom.addWidget(close)
        self.apply_btn = QPushButton(icon("play", C["on_accent"]), tr(' Apply'), objectName="Primary")
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self.apply)
        bottom.addWidget(self.apply_btn)
        lay.addLayout(bottom)
        self.profile_name = profile.name if profile else ""
        self.after_command = profile.after_command if profile else ""
        self.webhook_url = profile.webhook_url if profile else ""
        self._hooks_label()
        if auto_compare:
            self.run_compare()

    def showEvent(self, e):  # noqa: N802
        super().showEvent(e)
        style_window(self)

    # ------------------------------------------------------------ options
    def options(self) -> S.SyncOptions:
        """Raises ValueError for a size or age that can't be read."""
        limits = {key: (F.parse_size if "size" in key else F.parse_age)(edit.text())
                  for key, edit in self.limits.items()}
        direction = self.dir_group.checkedButton().property("key")
        return S.SyncOptions(direction=direction, mirror=self.mirror.isChecked() and direction != "both",
                             compare=self.compare_by.currentData(), tolerance=self.tolerance,
                             excludes=[x.strip() for x in self.excludes.text().split(",") if x.strip()],
                             links=self.links.currentData(), gitignore=self.gitignore.isChecked(),
                             backup=self.backup.isChecked(), backup_keep=self.backup_keep, **limits)

    def _direction_changed(self) -> None:
        both = self.dir_group.checkedButton().property("key") == "both"
        self.mirror.setEnabled(not both)
        if both:
            self.mirror.setToolTip(tr('Two-way sync has no mirror mode. A saved profile remembers each run, so a file deleted on one side is deleted on the other.'))
        else:
            self.mirror.setToolTip(tr("Also delete files that don't exist on the source side. Every delete is listed below before anything happens."))
        self._invalidate()

    def _invalidate(self) -> None:
        if self.plan is not None:
            self.plan = None
            self.tree.clear()
            self.apply_btn.setEnabled(False)
            self.summary.setText(tr('Options changed: press Compare again.'))

    # ------------------------------------------------------------ compare
    def run_compare(self) -> None:
        if self._busy:
            self._cancel = True
            return
        try:
            opt = self.options()
        except ValueError as e:
            self.summary.setText(f"✖ {e}")
            return
        local_root, remote_root = self.local_dir.text().strip(), self.remote_dir.text().strip()
        if not local_root or not remote_root:
            return
        self._busy, self._cancel = True, False
        self.compare_btn.setText(tr(' Stop'))
        self.apply_btn.setEnabled(False)
        self.tree.clear()
        self.summary.setText(tr('Scanning …'))
        stop = lambda: self._cancel  # noqa: E731
        saved = self._saved_profile(local_root, remote_root)

        def progress(side):
            def cb(folder):
                on_ui(lambda: self.summary.setText(tr('Scanning {0}: {1}', side, folder)))
            return cb

        # local and server are scanned at the same time
        local_result: dict = {}
        rules = None

        def scan_local():
            try:
                local_result["v"] = S.scan(LocalBackend(), local_root, rules, progress("here"), stop)
            except BaseException as e:  # noqa: BLE001
                local_result["e"] = e
        def scan_remote(b):
            nonlocal rules
            progress("here")(tr('.gitignore files') if opt.gitignore else ".")
            rules = S.make_filter(opt, local_root)        # both scans must use the same rules
            t = threading.Thread(target=scan_local, daemon=True)
            t.start()
            remote = S.scan(b, remote_root, rules, progress("server"), stop)
            t.join()
            if "e" in local_result:
                raise local_result["e"]
            if opt.links == "recreate" and not b.caps.symlinks:
                opt.links = "follow"              # this server has no links
            state = State(saved, self.site.id, local_root, remote_root) if saved else None
            plan = S.compare(local_result["v"], remote, local_root, remote_root, opt, state, rules)
            if plan.to_check:
                S.resolve_checksums(plan, LocalBackend(), b, progress(tr('both sides')), stop)
            return plan
        self.tab.remote_session.run(scan_remote, self._compared, self._failed)

    def _saved_profile(self, local_root: str, remote_root: str) -> str:
        """The profile name, if these folders are the ones it was saved with (else it has no history)."""
        p = self.win.store.find_profile(self.profile_name) if self.profile_name else None
        same = p and (p["site_id"], p["local_dir"], p["remote_dir"]) == (self.site.id, local_root, remote_root)
        return p["name"] if same else ""

    def _failed(self, msg: str) -> None:
        self._busy = False
        self.compare_btn.setText(tr(' Compare'))
        self.summary.setText(tr('Stopped.') if msg == "Cancelled" else f"✖ {msg}")

    def _compared(self, plan: S.Plan) -> None:
        self._busy = False
        self.compare_btn.setText(tr(' Compare'))
        self.plan = plan
        self.tree.blockSignals(True)
        for a in plan.actions:
            it = QTreeWidgetItem([S.ACTION_LABELS[a.kind], a.rel + ("/" if a.is_dir else ""),
                                  self._describe(a.local), self._describe(a.remote), a.reason])
            it.setData(0, Qt.UserRole, a)
            it.setIcon(0, icon(ICONS[a.kind], kind_color(a.kind), 16))
            it.setForeground(0, QColor(kind_color(a.kind)))
            if a.kind == S.CONFLICT and a.can_keep_both and plan.options.direction == "both":
                a.enabled = False
                it.setText(0, tr('Conflict: keep both?'))
                it.setToolTip(0, tr('Tick to keep both: the copy here is renamed “(conflict date)”, and each side gets both files.'))
                it.setCheckState(0, Qt.Unchecked)
            elif a.kind == S.CONFLICT:
                a.enabled = False
                it.setFlags(it.flags() & ~Qt.ItemIsUserCheckable)
            else:
                it.setCheckState(0, Qt.Checked if a.enabled else Qt.Unchecked)
            self.tree.addTopLevelItem(it)
        self.tree.blockSignals(False)
        self._update_summary()
        if plan.state and plan.options.direction == "both" and not any(a.kind != S.CONFLICT for a in plan.actions):
            try:                      # already in step: that is what the next run compares against
                S.remember(plan, [], self.site, None, LocalBackend())
            except Exception as e:  # noqa: BLE001
                self.win.show_message(tr("The sync history wasn't saved: {0}", e), True)

    @staticmethod
    def _describe(e) -> str:
        if e is None:
            return "—"
        if e.is_dir:
            return "folder"
        return f"{human_size(e.size)} · {human_time(e.mtime)}"

    def _update_summary(self) -> None:
        if self.plan is None:
            return
        for i in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(i)
            a = it.data(0, Qt.UserRole)
            if a.kind != S.CONFLICT:
                a.enabled = it.checkState(0) == Qt.Checked
            elif it.flags() & Qt.ItemIsUserCheckable:
                a.enabled = a.keep_both = it.checkState(0) == Qt.Checked
        p = self.plan
        text = p.summary()
        size = p.transfer_bytes()
        if size:
            text += tr(' · {0} to transfer', human_size(size))
        self.summary.setText(text)
        self.apply_btn.setEnabled(any(a.enabled for a in p.actions))

    # ------------------------------------------------------------ apply
    def apply(self) -> None:
        p = self.plan
        if p is None:
            return
        deletes = [a for a in p.actions if a.enabled and a.kind in S.DELETES]
        if deletes:
            there = sum(a.kind == S.DELETE_REMOTE for a in deletes)
            here = len(deletes) - there
            where = (tr('on the server') if not here else tr('on this computer') if not there
                     else tr('({0} on the server, {1} on this computer)', there, here))
            sample = "\n".join("  " + a.rel for a in deletes[:8]) + ("\n  …" if len(deletes) > 8 else "")
            warn = (tr('\n\n{0} is a PRODUCTION server.', self.site.label) if self.site.production
                    and there else "")
            if QMessageBox.warning(self, tr('Delete files?'),
                                   tr('This deletes {0} item(s) {1}:\n\n{2}{3}\n\nThey are deleted after all transfers have succeeded. ', len(deletes), where, sample, warn)
                                   + (tr('They are kept in the rollback folder. ') if p.options.backup
                                      else tr("This can't be undone. ")) + tr('Continue?'),
                                   QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
        self.apply_btn.setEnabled(False)
        self.summary.setText(tr('Applying …'))
        site = self.site
        if p.state is None:           # saved as a profile after the compare: remember this run too
            saved = self._saved_profile(p.local_root, p.remote_root)
            if saved:
                p.state = State(saved, site.id, p.local_root, p.remote_root)

        def run(b):
            return S.apply(p, site, self.win.engine, b, LocalBackend())
        self.tab.remote_session.run(run, self._applied, self._failed)

    def _applied(self, jobs) -> None:
        n = len(jobs)
        deletes = len(S.pending_deletes(self.plan))
        text = tr('Sync: {0} transfer(s) queued', n) if n else tr('Sync: done')
        if n and deletes:
            text += tr('; {0} item(s) will be deleted when they have succeeded', deletes)
        self.win.show_message(text, False)
        hooks = None
        if self.after_command.strip() or self.webhook_url.strip():
            hooks = (self.profile_name or tr('{0} sync', self.site.label), self.after_command, self.webhook_url,
                     {"site": self.site.label, "local": self.local_dir.text().strip(),
                      "remote": self.remote_dir.text().strip()})
        tab = self.tab

        def refresh() -> None:
            try:
                tab.local.refresh()
                tab.remote.refresh()
            except RuntimeError:          # the tab was closed meanwhile
                pass
        if deletes or (n and hooks) or self.plan.state or self.plan.run:
            self.win.after_sync(self.plan, self.site, jobs, hooks, refresh)
        refresh()
        self.accept()

    # ------------------------------------------------------------ hooks
    def _hooks_label(self) -> None:
        on = bool(self.after_command.strip() or self.webhook_url.strip())
        self.hooks_btn.setText(tr(' After sync ✓') if on else tr(' After sync…'))

    def edit_hooks(self) -> None:
        from .tools import HooksDialog
        dlg = HooksDialog(self.after_command, self.webhook_url, self)
        if dlg.exec() != QDialog.Accepted:
            return
        self.after_command = dlg.command.text().strip()
        self.webhook_url = dlg.webhook.text().strip()
        self._hooks_label()
        if self.profile_name:                      # an existing profile keeps the change right away
            prof = self.win.store.find_profile(self.profile_name)
            if prof is not None:
                prof = dict(prof, after_command=self.after_command, webhook_url=self.webhook_url)
                self.win.store.save_profile(prof)

    # ------------------------------------------------------------ profiles
    def save_profile(self) -> None:
        if self.site.id not in self.win.store.sites:
            QMessageBox.information(self, tr('Save profile'), tr('Save this connection as a site first (profiles belong to a saved site).'))
            return
        name, ok = QInputDialog.getText(self, tr('Save sync profile'), tr('Profile name:'),
                                        text=self.profile_name or tr('{0} sync', self.site.label))
        name = name.strip()
        if not (ok and name):
            return
        try:
            options = self.options()
        except ValueError as e:
            QMessageBox.warning(self, tr('Save profile'), str(e))
            return
        prof = S.SyncProfile(name, self.site.id, self.local_dir.text().strip(),
                             self.remote_dir.text().strip(), options,
                             after_command=self.after_command, webhook_url=self.webhook_url)
        self.win.store.save_profile(prof.to_dict())
        self.profile_name = name
        self.win.reload_profiles()
        self.win.show_message(tr('Saved sync profile “{0}”. Run it from the Sync menu or: blamixfiles sync "{1}"', name, name), False)

