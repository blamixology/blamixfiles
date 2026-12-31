"""The transfer queue panel at the bottom of the window."""
from __future__ import annotations

from PySide6.QtCore import QRect, Qt, QTimer, Signal
from PySide6.QtGui import QActionGroup, QColor, QPainter
from PySide6.QtWidgets import (QComboBox, QHBoxLayout, QHeaderView, QLabel, QMenu, QPushButton,
                               QStyledItemDelegate, QToolButton, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from ..core import engine as E
from ..core.links import MODES
from .fmt import human_size, human_speed
from .theme import C, icon
from .i18n import N_, tr

STATUS_TEXT = {E.QUEUED: N_('Queued'), E.RUNNING: N_('Transferring'), E.DONE: N_('Done'), E.FAILED: N_('Failed'),
               E.SKIPPED: N_('Skipped (exists)'), E.CANCELLED: N_('Cancelled')}
POLICY_TEXT = {"ask": N_('Ask'), "overwrite": N_('Overwrite'), "newer": N_('Overwrite if source is newer'),
               "resume": N_('Resume / overwrite if different size'), "skip": N_('Skip existing')}


def status_color(status: str, default: str) -> str:
    """Looked up on use, so a theme change shows up in the next update."""
    return {E.DONE: C["ok"], E.FAILED: C["danger"], E.CANCELLED: C["faint"], E.SKIPPED: C["muted"]}.get(status, default)


class _BarDelegate(QStyledItemDelegate):
    def paint(self, p: QPainter, opt, index):
        frac = index.data(Qt.UserRole)
        if frac is None:
            return super().paint(p, opt, index)
        r = opt.rect.adjusted(6, opt.rect.height() // 2 - 3, -6, -(opt.rect.height() // 2 - 3))
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(C["surface2"]))
        p.drawRoundedRect(r, 3, 3)
        if frac > 0:
            p.setBrush(QColor(index.data(Qt.UserRole + 1) or C["accent"]))
            p.drawRoundedRect(QRect(r.x(), r.y(), max(6, int(r.width() * min(1.0, frac))), r.height()), 3, 3)
        p.restore()


class QueueView(QWidget):
    summary = Signal(str)

    def __init__(self, engine: E.TransferEngine, settings=None, parent=None):
        super().__init__(parent)
        self.engine = engine
        self.settings = settings
        self.items: dict[int, QTreeWidgetItem] = {}
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        bar = QWidget(objectName="Toolbar")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(10, 4, 10, 4)
        self.title = QLabel(tr('Transfers'), objectName="SectionLabel")
        bl.addWidget(self.title)
        bl.addStretch(1)
        bl.addWidget(QLabel(tr('If the file exists:'), objectName="Hint"))
        self.policy = QComboBox()
        for k, v in E.POLICIES.items():
            self.policy.addItem(tr(POLICY_TEXT.get(k, v)), k)
        self.policy.setCurrentIndex(self.policy.findData(engine.policy))
        self.policy.currentIndexChanged.connect(lambda: setattr(engine, "policy", self.policy.currentData()))
        bl.addWidget(self.policy)

        def tb(name, tip, slot):
            b = QToolButton()
            b.setIcon(icon(name))
            b.setToolTip(tip)
            b.clicked.connect(slot)
            bl.addWidget(b)
            return b
        self.speed_btn = QToolButton()
        self.speed_btn.setIcon(icon("gauge"))
        self.speed_btn.setPopupMode(QToolButton.InstantPopup)
        self.speed_btn.setMenu(self._speed_menu())
        bl.addWidget(self.speed_btn)
        self._update_speed_tip()
        self.pause_btn = tb("pause", tr('Pause the queue'), self._toggle_pause)
        tb("retry", tr('Retry failed'), lambda: engine.retry())
        tb("x", tr('Cancel all'), lambda: engine.cancel())
        tb("clear", tr('Clear finished'), self.clear_finished)
        lay.addWidget(bar)

        # "you have unfinished transfers from last time" banner
        self.banner = QWidget(objectName="Banner")
        bn = QHBoxLayout(self.banner)
        bn.setContentsMargins(12, 6, 12, 6)
        self.banner_text = QLabel("")
        bn.addWidget(self.banner_text, 1)
        resume = QPushButton(icon("play", C["on_accent"]), tr(' Resume'), objectName="Primary")
        resume.clicked.connect(self._resume_restored)
        discard = QPushButton(tr('Discard'))
        discard.clicked.connect(self._discard_restored)
        bn.addWidget(resume)
        bn.addWidget(discard)
        self.banner.hide()
        lay.addWidget(self.banner)

        self.tree = QTreeWidget()
        self.tree.setAccessibleName(tr('Transfer queue'))
        self.tree.setObjectName("Files")
        self._summary_timer = QTimer(self, singleShot=True, interval=200)
        self._summary_timer.timeout.connect(self._update_summary)
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setHeaderLabels([tr('File'), tr('Direction'), tr('Size'), tr('Progress'), tr('Speed'), tr('Status')])
        h = self.tree.header()
        h.setSectionResizeMode(0, QHeaderView.Stretch)
        for i, w in ((1, 260), (2, 80), (3, 140), (4, 90), (5, 220)):
            h.setSectionResizeMode(i, QHeaderView.Interactive)
            self.tree.setColumnWidth(i, w)
        self.tree.setItemDelegateForColumn(3, _BarDelegate(self.tree))
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        lay.addWidget(self.tree, 1)

    # ------------------------------------------------------------ saved queue
    def offer_resume(self, n: int) -> None:
        self.banner_text.setText(tr("{0} transfer(s) didn't finish last time. Resume them?", n))
        self.banner.show()
        self._sync_pause_button()

    def _resume_restored(self) -> None:
        self.banner.hide()
        self.engine.set_paused(False)
        self._sync_pause_button()

    def _discard_restored(self) -> None:
        self.banner.hide()
        self.engine.discard_unfinished()
        self.engine.set_paused(False)
        self._sync_pause_button()
        self.clear_finished()

    # ------------------------------------------------------------ speed limits
    PRESETS = [0, 128, 512, 1024, 2048, 5120, 10240]        # KB/s

    @staticmethod
    def _fmt_limit(kb: int) -> str:
        if not kb:
            return tr('Unlimited')
        return f"{kb // 1024} MB/s" if kb >= 1024 and kb % 1024 == 0 else f"{kb} KB/s"

    def _speed_menu(self) -> QMenu:
        m = QMenu(self)
        for direction, title in (("upload", tr('Upload limit')), ("download", tr('Download limit'))):
            sub = m.addMenu(icon("upload" if direction == "upload" else "download"), title)
            group = QActionGroup(sub)
            current = self.engine.limits[direction].rate // 1024
            for kb in self.PRESETS:
                a = sub.addAction(self._fmt_limit(kb))
                a.setCheckable(True)
                a.setChecked(kb == current)
                group.addAction(a)
                a.triggered.connect(lambda _=False, d=direction, v=kb: self.set_limit(d, v))
            sub.addSeparator()
            custom = sub.addAction(tr('Custom…'))
            custom.triggered.connect(lambda _=False, d=direction: self._custom_limit(d))
            sub.aboutToShow.connect(lambda sub=sub, d=direction: self._check_current(sub, d))
        m.addSeparator()
        self.verify_action = m.addAction(icon("shield"), tr('Verify checksums after each transfer'))
        self.verify_action.setCheckable(True)
        self.verify_action.setChecked(self.engine.verify)
        self.verify_action.setToolTip(tr('Compare SHA-256/MD5 on both sides (needs a shell, HASH command or S3 ETag)'))
        self.verify_action.toggled.connect(self.set_verify)
        links = m.addMenu(tr('Symbolic links'))
        kinds = QActionGroup(links)
        for mode, label in MODES.items():
            a = links.addAction(label)
            a.setCheckable(True)
            a.setChecked(self.engine.links == mode)
            kinds.addAction(a)
            a.triggered.connect(lambda _=False, v=mode: self.set_links(v))
        wait = m.addAction(icon("retry"), tr('Wait for a lost connection'))
        wait.setCheckable(True)
        wait.setChecked(self.engine.wait_online > 0)
        wait.setToolTip(tr("Keep transfers in the queue while the server can't be reached (up to an hour)"))
        wait.toggled.connect(self.set_wait_online)
        return m

    def set_verify(self, on: bool) -> None:
        self.engine.verify = on
        if self.settings is not None:
            self.settings["verify_checksums"] = on
            self.settings.save()

    def set_links(self, mode: str) -> None:
        self.engine.links = mode
        if self.settings is not None:
            self.settings["symlinks"] = mode
            self.settings.save()

    def set_wait_online(self, on: bool) -> None:
        minutes = 0
        if on:
            minutes = int(self.settings["wait_online_minutes"] or 0) if self.settings is not None else 0
            minutes = minutes or 60
        self.engine.wait_online = minutes * 60
        if self.settings is not None:
            self.settings["wait_online_minutes"] = minutes
            self.settings.save()

    def _check_current(self, sub: QMenu, direction: str) -> None:
        current = self.engine.limits[direction].rate // 1024
        for a in sub.actions():
            if a.isCheckable():
                a.setChecked(a.text() == self._fmt_limit(current))

    def _custom_limit(self, direction: str) -> None:
        from PySide6.QtWidgets import QInputDialog
        kb, ok = QInputDialog.getInt(self, tr('Speed limit'), tr('Upload limit in KB/s (0 = unlimited):') if direction == "upload" else tr('Download limit in KB/s (0 = unlimited):'),
                                     self.engine.limits[direction].rate // 1024, 0, 10_000_000, 64)
        if ok:
            self.set_limit(direction, kb)

    def set_limit(self, direction: str, kb: int) -> None:
        self.engine.set_limit(direction, kb * 1024)
        if self.settings is not None:
            self.settings["limit_up_kb" if direction == "upload" else "limit_down_kb"] = kb
            self.settings.save()
        self._update_speed_tip()
        self._update_summary()

    def _update_speed_tip(self) -> None:
        up = self.engine.limits["upload"].rate // 1024
        down = self.engine.limits["download"].rate // 1024
        self.speed_btn.setToolTip(tr('Speed limits: ↑ {0} · ↓ {1}', self._fmt_limit(up), self._fmt_limit(down)))
        limited = bool(up or down)
        self.speed_btn.setIcon(icon("gauge", C["warn"] if limited else None))

    def _sync_pause_button(self) -> None:
        p = self.engine.paused
        self.pause_btn.setIcon(icon("play" if p else "pause"))
        self.pause_btn.setToolTip(tr('Resume the queue') if p else tr('Pause the queue'))
        self._update_summary()

    def _toggle_pause(self) -> None:
        self.engine.set_paused(not self.engine.paused)
        self.banner.hide()
        self._sync_pause_button()

    def update_job(self, job: E.Job) -> None:
        it = self.items.get(job.id)
        if it is None:
            it = QTreeWidgetItem()
            it.setData(0, Qt.UserRole, job.id)
            self.items[job.id] = it
            self.tree.addTopLevelItem(it)
            site = job.site.label
            if job.kind == "relay":
                arrow = f"{site}: {job.src}  →  {job.dst_site.label}: {job.dst}"
            else:
                arrow = f"→ {site}: {job.dst}" if job.kind == "upload" else f"← {site}: {job.src}"
            it.setText(1, arrow)
            it.setToolTip(1, arrow)
            kind_icon = {"upload": "upload", "relay": "server"}.get(job.kind, "download")
            it.setIcon(0, icon("folder" if job.is_dir else kind_icon,
                               C["accent"] if job.is_dir else C["muted"], 16))
            it.setText(0, job.name)
            it.setToolTip(0, job.src)
        it.setText(2, "" if job.is_dir else human_size(job.size))
        frac = 1.0 if job.status == E.DONE else (job.done / job.size if job.size else 0.0)
        it.setData(3, Qt.UserRole, None if job.is_dir else frac)
        it.setData(3, Qt.UserRole + 1, status_color(job.status, C["accent"]))
        it.setText(4, human_speed(job.speed) if job.status == E.RUNNING else "")
        status = job.error or tr(STATUS_TEXT.get(job.status, job.status))
        if job.status == E.DONE and job.verified:
            status = (tr('Done ✓ {0} verified', job.verified.upper()) if job.verified not in ("unsupported",)
                      else tr("Done (server can't checksum)"))
        if job.status == E.RUNNING and job.error:
            status = job.error
        it.setText(5, status)
        it.setToolTip(5, status)
        it.setForeground(5, QColor(status_color(job.status, C["text"])))
        self.tree.viewport().update()
        if not self._summary_timer.isActive():      # the totals walk every job: not on every change
            self._summary_timer.start()

    def _update_summary(self) -> None:
        jobs = self.engine.jobs
        active = sum(1 for j in jobs if j.status in (E.QUEUED, E.RUNNING))
        failed = sum(1 for j in jobs if j.status == E.FAILED)
        speed = sum(j.speed for j in jobs if j.status == E.RUNNING)
        parts = []
        if active:
            parts.append(tr('{0} in queue', active))
        if speed:
            parts.append(human_speed(speed))
        if any(j.waiting and j.status == E.QUEUED for j in jobs):
            parts.append(tr('waiting for the server'))
        if failed:
            parts.append(tr('{0} failed', failed))
        if self.engine.paused:
            parts.append("paused")
        up, down = self.engine.limits["upload"].rate, self.engine.limits["download"].rate
        if up or down:
            parts.append("limited " + " ".join(x for x in (
                f"↑{self._fmt_limit(up // 1024)}" if up else "", f"↓{self._fmt_limit(down // 1024)}" if down else "") if x))
        text = " · ".join(parts)
        self.title.setText("TRANSFERS" + (f"  ·  {text}" if text else ""))
        self.summary.emit(text)

    def clear_finished(self) -> None:
        for jid in self.engine.clear_finished():
            it = self.items.pop(jid, None)
            if it is not None:
                self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(it))
        self._update_summary()

    def _move(self, jid: int, where: str) -> None:
        """Reorder in the engine, then show the list in the same order."""
        self.engine.move(jid, where)
        order = {j.id: i for i, j in enumerate(self.engine.jobs)}
        items = [self.tree.takeTopLevelItem(0) for _ in range(self.tree.topLevelItemCount())]
        items.sort(key=lambda it: order.get(it.data(0, Qt.UserRole), 1 << 30))
        self.tree.addTopLevelItems(items)
        self.tree.setCurrentItem(self.items.get(jid))

    def _menu(self, pos) -> None:
        it = self.tree.itemAt(pos)
        if it is None:
            return
        jid = it.data(0, Qt.UserRole)
        m = QMenu(self)
        m.addAction(icon("x"), tr('Cancel'), lambda: self.engine.cancel(jid))
        m.addAction(icon("retry"), tr('Retry'), lambda: self.engine.retry(jid))
        job = next((j for j in self.engine.jobs if j.id == jid), None)
        if job is not None and job.status == E.QUEUED:
            m.addSeparator()
            for label, where, ic in ((tr('Move to the top (next)'), "top", "up"), (tr('Move up'), "up", "up"),
                                     (tr('Move down'), "down", "download"), (tr('Move to the bottom'), "bottom", "download")):
                m.addAction(icon(ic), label, lambda w=where: self._move(jid, w))
        m.exec(self.tree.viewport().mapToGlobal(pos))
