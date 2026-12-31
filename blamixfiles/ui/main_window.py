"""Main window: site list, quick connect, tabs (site = local | remote panes; editor tabs),
transfer queue."""
from __future__ import annotations

import os
import threading
import time
import webbrowser

from PySide6.QtCore import QByteArray, QSize, Qt, QTimer
from PySide6.QtGui import QAction, QActionGroup, QColor, QIcon, QKeySequence
from PySide6.QtWidgets import (QApplication, QCheckBox, QDialog, QFileDialog, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMainWindow, QMenu,
                               QMessageBox, QPlainTextEdit, QPushButton, QSplitter, QTabBar, QTabWidget,
                               QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import __version__, keychain, updater
from ..core.batch import Batch
from ..core import engine as E
from ..core.errors import friendly
from ..core.queue_store import QueueStore
from ..core.vfs import Entry
from ..models import Site, Store
from ..quickopen import from_address
from ..paths import data_dir, transfer_log_path
from ..settings import Settings
from ..vault import Vault, WrongPassword
from .bridge import ask_on_ui, on_ui
from .dialogs import OverwriteDialog, SiteDialog
from .editor import EditorTab
from .file_pane import FilePane
from .queue_view import QueueView
from .rowtree import RowTree
from .session import Session
from . import a11y, platform_ui, theme
from . import taskbar
from .tray import Tray
from .theme import C, icon, style_window

from ..links import COMPANY, COMPANY_URL, KOFI_URL as KOFI, REPO_URL as GITHUB
from . import i18n
from .i18n import tr


class SiteTab(QWidget):
    """Local files on the left, the server on the right, a connection log below."""

    def __init__(self, win: "MainWindow", site: Site, start_path: str = ""):
        super().__init__()
        self.win = win
        self.site = site
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.log_view = QPlainTextEdit(readOnly=True)
        self.log_view.setMaximumBlockCount(500)
        self.log_view.setFixedHeight(64)
        self.log_view.setStyleSheet(f"border:none; border-top:1px solid {C['border']}; border-radius:0;"
                                    f"font-size:8.5pt; color:{C['muted']};")

        self.local_session = Session(None, self)
        self.remote_session = Session(site, self, on_site_changed=win.site_changed, log=self.log)
        local_start = site.local_dir or win.settings["last_local_dir"] or os.path.expanduser("~")
        self.local = FilePane(self.local_session, tr('This computer'), local_start)
        self.remote = FilePane(self.remote_session, site.label, start_path or site.remote_dir)
        if site.production:
            self.remote.title.setText(tr('{0}  ·  PRODUCTION', site.label))
            self.remote.title.setObjectName("Prod")
        self.local.other, self.remote.other = self.remote, self.local
        self.remote.history = self.local.history      # Ctrl+Z undoes the last rename on either side

        mid = QWidget()
        ml = QVBoxLayout(mid)
        ml.setContentsMargins(4, 0, 4, 0)
        ml.addStretch(1)
        up = QToolButton()
        up.setIcon(icon("arrow-right", C["accent"]))
        up.setToolTip(tr('Upload selected'))
        up.clicked.connect(self.local.send_selected)
        down = QToolButton()
        down.setIcon(icon("arrow-left", C["accent"]))
        down.setToolTip(tr('Download selected'))
        down.clicked.connect(self.remote.send_selected)
        sync = QToolButton()
        sync.setIcon(icon("sync", C["accent"]))
        sync.setToolTip(tr('Compare && sync these two folders (Ctrl+Shift+S)'))
        sync.clicked.connect(lambda: win.open_sync(self))
        self.watch_btn = QToolButton(checkable=True)
        self.watch_btn.setIcon(icon("eye", C["accent"]))
        self.watch_btn.setToolTip(tr('Watch the local folder and upload every file that changes'))
        self.watch_btn.toggled.connect(self._toggle_watch)
        ml.addWidget(up)
        ml.addWidget(down)
        ml.addSpacing(14)
        ml.addWidget(sync)
        ml.addWidget(self.watch_btn)
        ml.addStretch(1)

        split = QSplitter(Qt.Horizontal)
        split.addWidget(self.local)
        split.addWidget(mid)
        split.addWidget(self.remote)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(2, 1)
        split.setCollapsible(1, False)
        self.split = split
        self.preview = None                     # the quick preview panel, once asked for
        self._preview_from = None
        # "watching C:\site -> /var/www" bar (shown while a folder watch runs)
        self.watcher = None
        self.watch_bar = QWidget(objectName="Banner")
        wb = QHBoxLayout(self.watch_bar)
        wb.setContentsMargins(12, 5, 8, 5)
        dot = QLabel()
        dot.setPixmap(icon("eye", C["ok"], 16).pixmap(16, 16))
        wb.addWidget(dot)
        self.watch_text = QLabel("")
        wb.addWidget(self.watch_text, 1)
        self.watch_list_btn = QPushButton(tr('Show files'), checkable=True)
        self.watch_list_btn.toggled.connect(lambda on: (self.watch_list.setVisible(on),
                                                        self.watch_list_btn.setText(tr('Hide files') if on else tr('Show files'))))
        wb.addWidget(self.watch_list_btn)
        stop = QPushButton(tr('Stop watching'))
        stop.clicked.connect(lambda: self.watch_btn.setChecked(False))
        wb.addWidget(stop)
        self.watch_bar.hide()
        lay.addWidget(self.watch_bar)
        # what the watch uploaded, newest first (live)
        self.watch_list = QTreeWidget()
        self.watch_list.setObjectName("Files")
        self.watch_list.setRootIsDecorated(False)
        self.watch_list.setHeaderLabels([tr('Time'), tr('File'), tr('Status')])
        self.watch_list.setColumnWidth(0, 80)
        self.watch_list.setColumnWidth(1, 520)
        self.watch_list.setMaximumHeight(160)
        self.watch_list.setAccessibleName(tr('Files uploaded by the folder watch'))
        self.watch_list.hide()
        self.watch_items: dict[int, QTreeWidgetItem] = {}
        lay.addWidget(self.watch_list)
        lay.addWidget(split, 1)
        lay.addWidget(self.log_view)

        for pane in (self.local, self.remote):
            pane.transfer.connect(self.transfer)
            pane.upload_paths.connect(lambda paths, target: self.upload(paths, target))
            pane.edit.connect(lambda e, p: win.open_editor(p.session, e))
            pane.edit_external.connect(win.edit_external)
            pane.message.connect(win.show_message)
            pane.preview_toggle.connect(self.toggle_preview)
            pane.looked_at.connect(self._preview_follow)
        self.local.bookmarks = self.remote.bookmarks = win.bookmarks
        tree = bool(win.settings["show_tree"])
        self.local.set_tree_visible(tree)
        self.remote.set_tree_visible(tree)
        self.local.start()
        self.remote.start()
        self._keepalive = QTimer(self, interval=60_000)
        self._keepalive.timeout.connect(self.remote_session.keepalive)
        self._keepalive.start()

    # ------------------------------------------------------------ quick preview
    def toggle_preview(self, pane: FilePane) -> None:
        if self.preview is not None and self.preview.isVisible() and pane is self._preview_from:
            self.close_preview()
            return
        if self.preview is None:
            from .preview import PreviewPanel
            self.preview = PreviewPanel(self)
            self.preview.closed.connect(self.close_preview)
            self.split.addWidget(self.preview)
        if self.preview.isHidden():
            self.preview.show()
            sizes = self.split.sizes()
            total = sum(sizes) or self.split.width()
            side = total * 3 // 10
            rest = (total - side - sizes[1]) // 2
            self.split.setSizes([rest, sizes[1], rest, side])
        self._preview_from = pane
        self._preview_follow(pane)

    def _preview_follow(self, pane: FilePane) -> None:
        if self.preview is None or self.preview.isHidden():
            return
        self._preview_from = pane
        self.preview.show_entry(pane.session, pane.focused_entry())

    def close_preview(self) -> None:
        if self.preview is not None:
            self.preview.show_entry(None, None)     # stop whatever is still loading
            self.preview.hide()
            if self._preview_from is not None:
                self._preview_from.tree.setFocus()

    def log(self, msg: str, error: bool = False) -> None:
        stamp = time.strftime("%H:%M:%S")
        on_ui(lambda: self.log_view.appendPlainText(f"{stamp}  {'✖ ' if error else ''}{msg}"))

    def transfer(self, entries: list[Entry], src: FilePane, target: str) -> None:
        into_local = src is not self.local and not os.path.isdir(target or self.local.path)
        if (src is self.local and self.local.in_archive()) or (into_local and self.local.in_archive()):
            self.win.show_message(tr("Archives can't be transferred out of or into directly: extract first (right-click → Extract)."), True)
            return
        if src is self.local:
            self.upload([e.path for e in entries], target or self.remote.path)
        else:
            dest = target or self.local.path
            for e in entries:
                self.win.engine.download(self.remote_session.site, e, dest)

    def upload(self, paths: list[str], target: str) -> None:
        if not target:
            return
        if any(not os.path.lexists(p) for p in paths):           # (dragged from inside an archive)
            self.win.show_message(tr('Extract it from the archive first.'), True)
            return
        join = (self.remote_session.backend.join if self.remote_session.backend
                else (lambda a, b: a.rstrip("/") + "/" + b))
        for p in paths:
            self.win.engine.upload(self.remote_session.site, p, target, remote_join=join)

    # ------------------------------------------------------------ folder watch
    def _toggle_watch(self, on: bool) -> None:
        if not on:
            self.stop_watch()
            return
        if self.watcher is not None:
            return
        from ..core import watch as W
        local, remote = self.local.path, self.remote.path
        site = self.remote_session.site
        backend = self.remote_session.backend
        if not local or not remote or backend is None or self.local.in_archive():
            self.win.show_message(tr('Connect to the server first, then open the folders to keep in step.'), True)
            self.watch_btn.setChecked(False)
            return
        warn = (tr("<p style='color:%s'><b>%s is marked as production.</b></p>") % (C["danger"], site.label)
                if site.production else "")
        box = QMessageBox(QMessageBox.Question, tr('Watch folder'),
                          tr("{0}<p>Upload every file that changes in<br><b>{1}</b><br>to <b>{2}:{3}</b>?</p><p>New and changed files go up as soon as they're saved. Files you delete locally are <b>not</b> deleted on the server. Already-different files aren't touched: use Compare &amp; sync for those first.</p><p style='color:{4}'>Skipped: .git, node_modules, editor temp files…</p>", warn, local, site.label, remote, C['muted']),
                          QMessageBox.Yes | QMessageBox.Cancel, self)
        box.button(QMessageBox.Yes).setText(tr('Start watching'))
        gitignore = QCheckBox(tr("Also skip what the folder's .gitignore files list"))
        box.setCheckBox(gitignore)
        if box.exec() != QMessageBox.Yes:
            self.watch_btn.setChecked(False)
            return
        join = backend.join
        engine = self.win.engine

        def changed(rels: list[str]) -> None:
            jobs = W.queue_uploads(engine, site, local, remote, rels, join)
            if jobs:
                on_ui(lambda: self._watch_update(len(jobs), rels, jobs))
        self.watcher = W.FolderWatcher(local, changed, on_error=lambda m: self.log(tr('watch: {0}', m), True),
                                       gitignore=gitignore.isChecked())
        try:
            self.watcher.start()
        except OSError as e:
            self.watcher = None
            self.watch_btn.setChecked(False)
            self.win.show_message(tr("Can't watch {0}: {1}", local, e.strerror or e), True)
            return
        self.watch_count = 0
        self.watch_target = f"{local}  →  {site.label}:{remote}"
        self.watch_text.setText(tr('Watching  {0}', self.watch_target))
        self.watch_bar.show()
        self.log(tr('Watching {0} → {1}', local, remote))
        self.win.tab_watch_changed(self)

    WATCH_LIST_MAX = 300

    def _watch_update(self, n: int, rels: list[str], jobs: list | None = None) -> None:
        for j in jobs or []:
            if j.is_dir:
                continue
            it = QTreeWidgetItem([time.strftime("%H:%M:%S"), os.path.relpath(j.src, self.local.path), tr('queued')])
            it.setToolTip(1, f"{j.src}  →  {j.dst}")
            self.watch_list.insertTopLevelItem(0, it)
            self.watch_items[j.id] = it
        while self.watch_list.topLevelItemCount() > self.WATCH_LIST_MAX:
            old = self.watch_list.takeTopLevelItem(self.watch_list.topLevelItemCount() - 1)
            self.watch_items = {k: v for k, v in self.watch_items.items() if v is not old}
        self.watch_count += n
        last = rels[-1] if rels else ""
        self.watch_text.setText(tr('Watching  {0}   ·   {1} uploaded', self.watch_target, self.watch_count)
                                + (tr('   ·   last: {0}', last) if last else ""))
        for r in rels:
            self.log(tr('changed: {0}', r))

    def watch_job_changed(self, job) -> None:
        it = self.watch_items.get(job.id)
        if it is None:
            return
        text = {E.DONE: "uploaded", E.FAILED: tr('failed: {0}', job.error), E.RUNNING: tr('uploading …'),
                E.SKIPPED: "skipped", E.CANCELLED: "cancelled"}.get(job.status, job.status)
        it.setText(2, text)
        it.setForeground(2, QColor(C["danger"] if job.status == E.FAILED else
                                   C["ok"] if job.status == E.DONE else C["muted"]))
        if job.status in (E.DONE, E.FAILED, E.SKIPPED, E.CANCELLED):
            self.watch_items.pop(job.id, None)

    def stop_watch(self) -> None:
        if self.watcher is None:
            return
        self.watcher.stop()
        self.watcher = None
        self.watch_bar.hide()
        self.log(tr('Stopped watching'))
        if self.watch_btn.isChecked():
            self.watch_btn.setChecked(False)
        self.win.tab_watch_changed(self)

    def close(self) -> None:
        self.stop_watch()
        self._keepalive.stop()
        self.win.settings["last_local_dir"] = self.local.path
        for pane in (self.local, self.remote):
            if pane._deleting is not None:
                pane._deleting.set()                    # stop a delete, compress … still running
        if self.preview is not None:
            self.preview.shutdown()
        self.local_session.close()
        self.remote_session.close()


class TabIcon(QLabel):
    """A tab's icon, drawn by us (see _Tabs). Keeps its QIcon so a theme change can redraw it."""

    def __init__(self, ico: QIcon):
        super().__init__()
        self.set_qicon(ico)

    def set_qicon(self, ico: QIcon) -> None:
        self.qicon = ico
        self.setPixmap(ico.pixmap(16, 16))


class _Tabs(QTabWidget):
    """Tabs whose icon and close button we place ourselves. The style-sheet tab keeps 6 px of margin
    above the label, and Qt centers its own icon/close button on the whole tab, so both land a few
    pixels above the text; each sits in a small holder that parks it on the label's line."""

    OFFSET = 3          # px the icon / button is pushed down from the middle of the tab

    def _holder(self, child, size: int, left: int = 0) -> QWidget:
        holder = QWidget()
        holder.setFixedSize(size + 4 + left, 24)
        child.setParent(holder)
        child.move(left, 12 + self.OFFSET - child.height() // 2)
        return holder

    def addTab(self, widget, *args):  # noqa: N802
        if len(args) == 2:                          # (widget, icon, label)
            ico, label = args
            index = super().addTab(widget, label)
            self.setTabIcon(index, ico)
            return index
        return super().addTab(widget, *args)

    def setTabIcon(self, index: int, ico) -> None:  # noqa: N802
        bar = self.tabBar()
        old = bar.tabButton(index, QTabBar.LeftSide)
        if old is not None and getattr(old, "icon_label", None) is not None and not ico.isNull():
            old.icon_label.set_qicon(ico)
            return
        if ico.isNull():
            bar.setTabButton(index, QTabBar.LeftSide, None)
            return
        label = TabIcon(ico)
        label.setFixedSize(16, 16)
        holder = self._holder(label, 16, left=8)
        holder.icon_label = label
        bar.setTabButton(index, QTabBar.LeftSide, holder)

    def tabInserted(self, index: int) -> None:  # noqa: N802
        super().tabInserted(index)
        btn = QToolButton(objectName="TabClose", toolTip=tr('Close tab'))
        btn.setIcon(icon("x", C["muted"], 14))
        btn.setIconSize(QSize(14, 14))
        btn.setFixedSize(20, 20)
        btn.setCursor(Qt.ArrowCursor)
        btn.clicked.connect(lambda _=False, b=btn: self._close_for(b))
        holder = self._holder(btn, 20)
        holder.btn = btn
        self.tabBar().setTabButton(index, QTabBar.RightSide, holder)

    def _close_for(self, btn) -> None:
        bar = self.tabBar()
        for i in range(bar.count()):
            holder = bar.tabButton(i, QTabBar.RightSide)
            if holder is not None and getattr(holder, "btn", None) is btn:
                self.tabCloseRequested.emit(i)
                return


class MainWindow(QMainWindow):
    def __init__(self, store: Store, settings: Settings):
        super().__init__()
        self.store = store
        self.settings = settings
        store.keep_tokens()
        self.keychain_account = ""          # set by main(); empty in tests
        self.setWindowTitle("BlamixFiles")
        self.resize(1320, 820)
        from .palette import Bookmarks
        self.bookmarks = Bookmarks(store)
        from ..core.ssh import set_site_resolver
        set_site_resolver(lambda sid: self.store.sites.get(sid))      # jump hosts
        self.queue_store = QueueStore(data_dir() / "queue.db", keep_site=lambda sid: sid in self.store.sites)
        self.engine = E.TransferEngine(self._connector, workers=int(settings["workers"]),
                                       on_change=lambda j: on_ui(lambda: self._job_changed(j)),
                                       policy=settings["policy"], ask=self._ask_overwrite,
                                       preserve_mtime=bool(settings["preserve_mtime"]),
                                       store=self.queue_store,
                                       limit_up=int(settings["limit_up_kb"]) * 1024,
                                       limit_down=int(settings["limit_down_kb"]) * 1024,
                                       verify=bool(settings["verify_checksums"]),
                                       wait_online=int(settings["wait_online_minutes"]) * 60,
                                       links=settings["symlinks"],
                                       log_path=transfer_log_path())
        self._refresh_timer = QTimer(singleShot=True, interval=400)
        self._refresh_timer.timeout.connect(self._refresh_targets)
        self._refresh_dirs: set[tuple[int, str]] = set()

        root = QWidget()
        rl = QHBoxLayout(root)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)
        self.sidebar = self._build_sidebar()
        rl.addWidget(self.sidebar)

        right = QWidget()
        vl = QVBoxLayout(right)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(0)
        qc = QWidget(objectName="Toolbar")
        ql = QHBoxLayout(qc)
        ql.setContentsMargins(10, 8, 10, 8)
        self.sidebar_btn = QToolButton(toolTip=tr('Show/hide the server list (Ctrl+B)'))
        self.sidebar_btn.setIcon(icon("sidebar"))
        self.sidebar_btn.clicked.connect(self.toggle_sidebar)
        ql.addWidget(self.sidebar_btn)
        self.quick = QLineEdit(placeholderText=tr('Quick connect:  site or SSH host name   sftp://user@host/path   ftp://…   ftps://…   (Ctrl+L)'))
        self.quick.returnPressed.connect(self.quick_connect)
        ql.addWidget(self.quick, 1)
        go = QPushButton(tr('Connect'), objectName="Primary")
        go.clicked.connect(self.quick_connect)
        ql.addWidget(go)
        vl.addWidget(qc)

        self.tabs = _Tabs()
        self.tabs.tabBar().setDrawBase(False)       # the 1 px light line the style draws under the tabs
        self.tabs.setMovable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.welcome = self._build_welcome()
        self.tabs.addTab(self.welcome, tr('Welcome'))
        self.queue = QueueView(self.engine, settings)
        self.queue.summary.connect(self._queue_summary)
        vsplit = QSplitter(Qt.Vertical)
        vsplit.addWidget(self.tabs)
        vsplit.addWidget(self.queue)
        vsplit.setStretchFactor(0, 4)
        vsplit.setStretchFactor(1, 1)
        vsplit.setSizes([600, 200])
        self.vsplit = vsplit
        vl.addWidget(vsplit, 1)
        rl.addWidget(right, 1)
        self.setCentralWidget(root)

        self.status_label = QLabel("")
        self.statusBar().addWidget(self.status_label, 1)
        self.external_btn = QToolButton(objectName="Ghost")
        self.external_btn.setPopupMode(QToolButton.InstantPopup)
        self.external_btn.hide()
        self.statusBar().addPermanentWidget(self.external_btn)
        self.queue_label = QLabel("")
        self.statusBar().addPermanentWidget(self.queue_label)
        self._build_menu()
        self.reload_sites()
        restored = self.queue_store.load(self.store.sites)
        if restored:
            self.engine.restore(restored, paused=True)
            self.queue.offer_resume(len(restored))
        self.sidebar.setVisible(bool(settings["show_sidebar"]))
        try:                                   # "Follow the system" also follows the OS while the app runs
            QApplication.instance().styleHints().colorSchemeChanged.connect(self._system_scheme_changed)
        except AttributeError:
            pass
        from .update import Updates
        self.updates = Updates(self)
        self.force_quit = False             # set by the updater: quit without the "are you sure" questions
        self._quitting = False              # File → Quit: don't stay in the tray
        self.batch = Batch()
        self._said_failure = False
        self.tray = Tray(self)
        self._batch_timer = QTimer(self, interval=400)          # progress, and "is the queue empty now?"
        self._batch_timer.timeout.connect(self._batch_tick)
        QApplication.instance().commitDataRequest.connect(self._session_ending)     # logoff: don't hold it up
        geo = settings["window_geometry"]
        if geo:
            self.restoreGeometry(QByteArray.fromBase64(geo.encode()))

    # ------------------------------------------------------------ layout
    def _build_sidebar(self) -> QWidget:
        side = QWidget(objectName="Sidebar")
        side.setFixedWidth(250)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(12, 14, 12, 12)
        sl.setSpacing(8)
        from .dialogs import _logo
        brand = QHBoxLayout()
        brand.setSpacing(10)
        logo = _logo("app.png", 30, self)
        if logo:
            brand.addWidget(logo)
        bt = QVBoxLayout()
        bt.setSpacing(0)
        bt.addWidget(QLabel("BlamixFiles", objectName="Brand", toolTip=tr('Version {0}', __version__)))
        bt.addWidget(QLabel("SFTP · FTP · S3 · SMB · Cloud", objectName="BrandSub", toolTip=tr('Version {0}', __version__)))
        brand.addLayout(bt, 1)
        sl.addLayout(brand)
        self.search = QLineEdit(placeholderText=tr('Search sites'), objectName="Search")
        self.search.textChanged.connect(self.reload_sites)
        sl.addWidget(self.search)
        row = QHBoxLayout()
        row.addWidget(QLabel(tr('SITES'), objectName="SectionLabel"))
        row.addStretch(1)
        add = QToolButton()
        add.setIcon(icon("plus"))
        add.setToolTip(tr('New site (Ctrl+N)'))
        add.clicked.connect(self.new_site)
        row.addWidget(add)
        sl.addLayout(row)
        self.site_tree = RowTree()
        self.site_tree.setObjectName("ServerTree")
        self.site_tree.setHeaderHidden(True)
        self.site_tree.setIndentation(12)
        self.site_tree.itemActivated.connect(self._site_activated)
        self.site_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.site_tree.customContextMenuRequested.connect(self._site_menu)
        sl.addWidget(self.site_tree, 1)
        coffee = QPushButton(icon("coffee", C["muted"]), tr('  Buy me a coffee'), objectName="Ghost")
        coffee.setToolTip(tr('BlamixFiles is free. If it saves you time, a coffee keeps it going.'))
        coffee.clicked.connect(lambda: webbrowser.open(KOFI))
        ver = QPushButton(f"v{__version__}", objectName="Ghost")
        ver.setToolTip(tr('About BlamixFiles'))
        ver.setStyleSheet(f"color:{C['faint']}; font-size:8.5pt; padding:6px 8px;")
        ver.clicked.connect(self.about)
        bottom = QHBoxLayout()
        bottom.setSpacing(0)
        bottom.addWidget(coffee, 1)
        bottom.addWidget(ver)
        sl.addLayout(bottom)
        return side

    def _build_welcome(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(60, 50, 60, 50)
        lay.addWidget(QLabel(tr('Welcome to BlamixFiles'), objectName="H1"))
        sub = QLabel(tr('Double-click a site on the left, add one with <b>+</b>, or type an address in Quick connect.<br><br>• Drag files between the two panes (or from Explorer/Finder) to transfer them.<br>• Double-click a text file to edit it right here. <b>Ctrl+S</b> saves it back to the server.<br>• Moving from FileZilla or WinSCP? <b>File → Import</b> brings your sites over (BlamixShell servers too).'))
        sub.setWordWrap(True)
        sub.setObjectName("Muted")
        lay.addWidget(sub)
        row = QHBoxLayout()
        b1 = QPushButton(icon("plus", C["on_accent"]), tr(' New site'), objectName="Primary")
        b1.clicked.connect(self.new_site)
        b2 = QPushButton(icon("import"), tr(' Import sites'))
        im = QMenu(b2)
        im.addAction(tr('From FileZilla…'), self.import_filezilla)
        im.addAction(tr('From WinSCP…'), self.import_winscp)
        im.addAction(tr('From BlamixShell…'), self.import_blamixshell)
        b2.setMenu(im)
        row.addWidget(b1)
        row.addWidget(b2)
        row.addStretch(1)
        lay.addLayout(row)
        lay.addStretch(1)
        return w

    def _build_menu(self) -> None:
        mb = self.menuBar()
        f = mb.addMenu(tr('&File'))

        def act(menu, text, slot, shortcut=None, ic=None):
            a = QAction(icon(ic) if ic else None, text, self) if ic else QAction(text, self)
            if shortcut:
                a.setShortcut(QKeySequence(shortcut))
            a.triggered.connect(slot)
            menu.addAction(a)
            return a
        act(f, tr('New site…'), self.new_site, "Ctrl+N", "plus")
        act(f, tr('Quick connect'), lambda: (self.quick.setFocus(), self.quick.selectAll()), "Ctrl+L", "bolt")
        act(f, tr('Command palette…'), self.show_palette, "Ctrl+K", "search")
        f.addSeparator()
        act(f, tr('Import from FileZilla…'), self.import_filezilla, None, "import")
        act(f, tr('Import from WinSCP…'), self.import_winscp, None, "import")
        act(f, tr('Import from BlamixShell…'), self.import_blamixshell, None, "import")
        act(f, tr('Import from PuTTY…'), self.import_putty, None, "import")
        act(f, tr('Import from SSH config…'), self.import_ssh_config, None, "import")
        f.addSeparator()
        if keychain.available():
            self.keychain_act = act(f, tr('Unlock with {0}', keychain.backend_name()), self.toggle_keychain)
            self.keychain_act.setCheckable(True)
            self.keychain_act.setToolTip(tr('Remember the master password in the OS secure store'))
            f.aboutToShow.connect(lambda: self.keychain_act.setChecked(self._keychain_saved()))
            f.addSeparator()
        if platform_ui.can_make_desktop_shortcut():
            act(f, tr('Create desktop shortcut'), self.make_desktop_shortcut)
            f.addSeparator()
        act(f, tr('Close tab'), lambda: self.close_tab(self.tabs.currentIndex()), "Ctrl+W")
        act(f, tr('Quit'), self.quit, "Ctrl+Q")
        self._deploying: set[str] = set()
        self.sync_menu = mb.addMenu(tr('&Sync'))
        self.reload_profiles()
        v = mb.addMenu(tr('&View'))
        act(v, tr('Show/hide transfer queue'), lambda: self.queue.setVisible(not self.queue.isVisible()), "Ctrl+J")
        act(v, tr('Switch between the two file lists'), self.switch_pane, "F6")
        act(v, tr('Transfer log…'), self.show_transfer_log)
        act(v, tr('Show/hide server list'), self.toggle_sidebar, "Ctrl+B")
        act(v, tr('Show/hide folder trees'), self.toggle_trees, "Ctrl+T")
        for key, label in (("notifications", tr('Notify when transfers finish or fail')),
                           ("keep_in_tray", tr('Keep running in the tray when closed'))):
            a = v.addAction(label)
            a.setCheckable(True)
            a.setChecked(bool(self.settings[key]))
            a.toggled.connect(lambda on, k=key: self._set_option(k, on))
        tm = v.addMenu(tr('Theme'))
        grp = QActionGroup(self)
        current = theme.canonical(self.settings["theme"])
        for name in theme.theme_names():
            a = tm.addAction(tr('Follow the system') if name == theme.SYSTEM else name)
            a.setCheckable(True)
            a.setChecked(name == current)
            a.triggered.connect(lambda _=False, n=name: self.set_theme(n))
            grp.addAction(a)
        lm = v.addMenu(tr('Language'))
        languages = QActionGroup(self)
        for code, name in (("", tr('Follow the system')), *i18n.LANGUAGES.items()):
            a = lm.addAction(name)
            a.setCheckable(True)
            a.setChecked(code == self.settings["language"])
            a.triggered.connect(lambda _=False, c=code: self._set_language(c))
            languages.addAction(a)
        h = mb.addMenu(tr('&Help'))
        act(h, tr('Check for updates'), lambda: self.updates.check(manual=True), None, "refresh")
        act(h, tr('Install update from file…'), lambda: self.updates.from_file(), None, "import")
        auto = act(h, tr('Check for updates automatically'), self._set_auto_updates)
        auto.setCheckable(True)
        auto.setChecked(updater.updates_allowed(self.settings))
        auto.setEnabled(updater.update_check_policy() is None)       # an admin policy can lock it
        h.addSeparator()
        act(h, tr('BlamixFiles on GitHub'), lambda: webbrowser.open(GITHUB), None, "github")
        act(h, tr('Report a problem'), lambda: webbrowser.open(GITHUB + "/issues"), None, "help")
        act(h, tr('☕ Buy me a coffee'), lambda: webbrowser.open(KOFI), None, "coffee")
        act(h, tr('Made by {0}', COMPANY), lambda: webbrowser.open(COMPANY_URL), None, "link")
        act(h, tr('Diagnostics…'), self.show_diagnostics, None, "help")
        h.addSeparator()
        act(h, tr('About BlamixFiles'), self.about)

    def make_desktop_shortcut(self) -> None:
        err = platform_ui.create_desktop_shortcut()
        if err:
            QMessageBox.warning(self, tr('Desktop shortcut'), err)
        else:
            self.show_message(tr('Desktop shortcut created'))

    def _set_auto_updates(self, on: bool) -> None:
        self.settings["check_updates"] = bool(on)
        self.settings.save()

    def unsaved_editors(self) -> list:
        return [self.tabs.widget(i) for i in range(self.tabs.count())
                if isinstance(self.tabs.widget(i), EditorTab) and self.tabs.widget(i).dirty]

    def switch_pane(self) -> None:
        """F6: move the keyboard focus between this computer's list and the server's list."""
        tab = self.tabs.currentWidget()
        if isinstance(tab, SiteTab):
            on_local = tab.local.isAncestorOf(QApplication.focusWidget() or tab)
            (tab.remote if on_local else tab.local).tree.setFocus()

    def show_diagnostics(self, crash_text: str = "") -> None:
        from .tools import DiagnosticsDialog
        DiagnosticsDialog(self.settings.data, crash_text, self).exec()

    def check_crashes(self) -> None:
        """Offer the newest crash report once, the first time the app starts after a crash."""
        from .. import diagnostics
        seen = float(self.settings["crash_seen"] or 0)
        new = diagnostics.new_crashes(seen)
        self.settings["crash_seen"] = time.time()
        self.settings.save()
        if not new or not seen:                       # (first run ever: nothing to compare against)
            return
        box = QMessageBox(QMessageBox.Warning, "BlamixFiles", tr('BlamixFiles closed unexpectedly last time. Do you want to see the report (to send it with a problem report)?'),
                          QMessageBox.Yes | QMessageBox.No, self)
        box.button(QMessageBox.Yes).setText(tr('Show the report'))
        box.button(QMessageBox.No).setText(tr('Not now'))
        if box.exec() == QMessageBox.Yes:
            self.show_diagnostics(new[0].read_text(encoding="utf-8", errors="replace"))

    def show_transfer_log(self) -> None:
        from .dialogs import TransferLogDialog
        TransferLogDialog(transfer_log_path(), self).exec()

    def toggle_sidebar(self) -> None:
        show = not self.sidebar.isVisible()
        self.sidebar.setVisible(show)
        self.settings["show_sidebar"] = show
        self.settings.save()

    def set_theme(self, name: str) -> None:
        """Switch the running app to a theme and remember the choice."""
        self.settings["theme"] = name
        self.settings.save()
        self.apply_theme(name)

    def apply_theme(self, name: str) -> None:
        theme.switch_theme(QApplication.instance(), name)
        for i in range(self.tabs.count()):
            w = self.tabs.widget(i)
            if isinstance(w, EditorTab):
                w.restyle()
        self.show_message(tr('Theme: {0}', theme.CURRENT))

    def _system_scheme_changed(self, *_args) -> None:
        if theme.canonical(self.settings["theme"]) == theme.SYSTEM:
            self.apply_theme(theme.SYSTEM)

    # ---- unlock with the OS keychain
    def _keychain_saved(self) -> bool:
        return bool(self.keychain_account and keychain.load(self.keychain_account))

    def toggle_keychain(self) -> None:
        name = keychain.backend_name()
        if not self.keychain_account or self._keychain_saved():
            keychain.delete(self.keychain_account)
            return
        pw, ok = QInputDialog.getText(self, tr('Unlock automatically'), tr('Master password to store in {0}:', name),
                                      QLineEdit.Password)
        if not ok:
            return
        try:
            Vault.open(self.store.vault.path, pw)
        except WrongPassword:
            QMessageBox.warning(self, tr('Unlock automatically'), tr('Wrong master password.'))
            return
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, tr('Unlock automatically'), str(e))
            return
        if not keychain.save(self.keychain_account, pw):
            QMessageBox.warning(self, tr('Unlock automatically'), tr("Couldn't store the password in {0}.", name))

    def show_palette(self) -> None:
        from .palette import CommandPalette
        entries = []
        for site in sorted(self.store.sites.values(), key=lambda x: x.label.lower()):
            entries.append((site.label, site.address + (f"  ·  {site.group}" if site.group else ""),
                            lambda s=site: self.open_site(s), "server"))
        for b in self.store.bookmarks:
            site = self.store.sites.get(b["site_id"]) if b["site_id"] else None
            if b["site_id"] and site is None:
                continue
            where = site.label if site else tr('This computer')
            entries.append((b["path"], tr('bookmark · {0}', where), lambda b=b: self.open_bookmark(b), "star"))
        for p in self.store.sync_profiles:
            if p["site_id"] in self.store.sites:
                entries.append((p["name"], tr('sync profile'), lambda p=p: self.run_profile(p), "sync"))
        for d in self.store.deploy_profiles:
            if d["site_id"] in self.store.sites:
                entries.append((d["name"], tr('release deploy'), lambda d=d: self.run_deploy(d), "upload"))
        actions = [(tr('New site'), self.new_site, "plus"), (tr('Compare & sync current tab'), self.open_sync, "sync"),
                   (tr('Import from FileZilla'), self.import_filezilla, "import"),
                   (tr('Import from WinSCP'), self.import_winscp, "import"),
                   (tr('Import from BlamixShell'), self.import_blamixshell, "import"),
                   (tr('Import from PuTTY'), self.import_putty, "import"),
                   (tr('Import from SSH config'), self.import_ssh_config, "import"),
                   (tr('Watch local folder & upload changes (current tab)'), self.toggle_watch, "eye"),
                   (tr('Transfer log'), self.show_transfer_log, "download"),
                   (tr('Show/hide server list'), self.toggle_sidebar, "sidebar"),
                   (tr('Show/hide folder trees'), self.toggle_trees, "folder"),
                   (tr('Show/hide transfer queue'), lambda: self.queue.setVisible(not self.queue.isVisible()), "download"),
                   (tr('Pause/resume transfers'), self.queue._toggle_pause, "pause"),
                   (tr('Retry failed transfers'), lambda: self.engine.retry(), "retry"),
                   (tr('Check for updates'), lambda: self.updates.check(manual=True), "refresh"),
                   (tr('Install update from file'), lambda: self.updates.from_file(), "import"),
                   (tr('Buy me a coffee'), lambda: webbrowser.open(KOFI), "coffee")]
        entries += [(t, "action", cb, ic) for t, cb, ic in actions]
        pal = CommandPalette(entries, self, anchor=self.quick)
        pal.quick_connect = lambda text: (self.quick.setText(text), self.quick_connect())
        pal.exec()

    def open_bookmark(self, b: dict) -> None:
        if not b["site_id"]:                      # a local folder: current site tab's left pane
            tab = self.tabs.currentWidget()
            if isinstance(tab, SiteTab):
                tab.local.open_dir(b["path"])
            else:
                self.show_message(tr('Open a site tab first: local bookmarks open in its left pane.'), True)
            return
        site = self.store.sites.get(b["site_id"])
        tab = next((t for t in self.site_tabs() if t.remote_session.site.id == b["site_id"]), None)
        if tab is None:
            self.open_site(site, b["path"])
        else:
            self.tabs.setCurrentWidget(tab)
            tab.remote.open_dir(b["path"])

    def toggle_trees(self) -> None:
        show = not bool(self.settings["show_tree"])
        self.settings["show_tree"] = show
        self.settings.save()
        for t in self.site_tabs():
            t.local.set_tree_visible(show)
            t.remote.set_tree_visible(show)

    # ------------------------------------------------------------ restore tabs
    def _save_open_tabs(self) -> None:
        tabs = []
        for t in self.site_tabs():
            sid = t.remote_session.site.id
            if sid in self.store.sites:                # quick-connect tabs aren't saved
                tabs.append({"site_id": sid, "remote": t.remote.path, "local": t.local.path})
        self.settings["open_tabs"] = tabs

    def restore_tabs(self) -> None:
        if not self.settings["restore_tabs"]:
            return
        for t in self.settings["open_tabs"] or []:
            site = self.store.sites.get(t.get("site_id"))
            if site is None:
                continue
            s = site.copy()
            if t.get("local"):
                s.local_dir = t["local"]
            self.open_site(s, t.get("remote", ""))

    # ------------------------------------------------------------ sync
    def reload_profiles(self) -> None:
        m = self.sync_menu
        m.clear()
        a = m.addAction(icon("sync"), tr('Compare && sync current tab…'), lambda: self.open_sync())
        a.setShortcut(QKeySequence("Ctrl+Shift+S"))
        rm = m.addMenu(icon("upload"), tr('Release deploy'))
        rm.addAction(tr('New release deploy…'), lambda: self.edit_deploy())
        for d in self.store.deploy_profiles:
            sub = rm.addMenu(d["name"])
            sub.addAction(tr('Deploy now'), lambda d=d: self.run_deploy(d))
            sub.addAction(tr('Roll back to the previous release'), lambda d=d: self.run_deploy(d, back=True))
            sub.addAction(tr('Edit…'), lambda d=d: self.edit_deploy(d))
            sub.addAction(tr('Delete'), lambda d=d: self._delete_deploy(d["name"]))
        w = m.addAction(icon("eye"), tr('Watch local folder && upload changes'), self.toggle_watch)
        w.setShortcut(QKeySequence("Ctrl+Shift+W"))
        profiles = self.store.sync_profiles
        if profiles:
            m.addSeparator()
            for p in profiles:
                site = self.store.sites.get(p["site_id"])
                label = f"{p['name']}   ({(site.label if site else tr('site deleted'))})"
                act = m.addAction(icon("star"), label, lambda p=p: self.run_profile(p))
                act.setEnabled(site is not None)
            m.addSeparator()
            from ..core import schedule as SC
            if SC.available():
                sm = m.addMenu(icon("bolt"), tr('Schedule profile'))
                planned = SC.listing()
                for p in profiles:
                    when = planned.get(p["name"], "")
                    sm.addAction(p["name"] + (f"   ({when})" if when else ""),
                                 lambda p=p, when=when: self.schedule_profile(p["name"], when))
            um = m.addMenu(icon("retry"), tr('Undo last sync'))
            for p in profiles:
                um.addAction(p["name"], lambda p=p: self.undo_sync(p))
            dm = m.addMenu(icon("trash"), tr('Delete profile'))
            for p in profiles:
                dm.addAction(p["name"], lambda p=p: self._delete_profile(p["name"]))

    def after_sync(self, plan, site, jobs: list, hooks: tuple | None, refresh) -> None:
        """Once a sync's transfers have ended: run its deletes (only if all succeeded), then the
        profile's hooks. hooks = (name, command, webhook, info) or None."""
        from ..core import sync as S
        from ..core.backends.local import LocalBackend
        timer = QTimer(self, interval=500)

        def check() -> None:
            if any(j.status in (E.QUEUED, E.RUNNING) for j in jobs):
                return
            timer.stop()
            timer.deleteLater()

            def work() -> None:
                cleanup = S.finish(plan, jobs, site, self.engine.connector, LocalBackend())
                problem = bool(cleanup.skipped or cleanup.errors)
                if cleanup.deleted or problem:
                    on_ui(lambda: (self.show_message(tr('Sync: {0}', cleanup.summary()), problem), refresh()))
                for note in (cleanup.history_error, cleanup.rollback_error):
                    if note:
                        on_ui(lambda note=note: self.show_message(note, True))
                if hooks is None:
                    return
                name, command, webhook, info = hooks
                failed = sum(j.status != E.DONE for j in jobs)
                result = dict(info, status="failed" if failed or problem else "ok",
                              files=sum(j.status == E.DONE for j in jobs),
                              bytes=sum(j.size for j in jobs if j.status == E.DONE), failed=failed)
                notes = S.run_hooks(name, command, webhook, result)
                on_ui(lambda: self.show_message(tr('After sync “{0}”: ', name) + "; ".join(notes)))
            threading.Thread(target=work, daemon=True, name="sync-finish").start()
        timer.timeout.connect(check)
        timer.start()

    # ------------------------------------------------------------ release deploy
    def edit_deploy(self, p: dict | None = None) -> None:
        from ..core import deploy as D
        from .tools import DeployDialog
        sites = sorted((s for s in self.store.sites.values() if s.is_ssh), key=lambda s: s.label.lower())
        if not sites:
            self.show_message(tr('Release deploy needs a saved SFTP or SCP site'), True)
            return
        if p:
            data = D.DeployProfile.from_dict(p)
        else:
            tab = self.tabs.currentWidget()
            here = isinstance(tab, SiteTab) and tab.remote_session.site.is_ssh
            data = D.DeployProfile("", tab.remote_session.site.id if here else sites[0].id,
                                   tab.local.path if here else "", tab.remote.path if here else "")
        dlg = DeployDialog(sites, data, self)
        if dlg.exec() != QDialog.Accepted:
            return
        new = dlg.profile()
        if p and p["name"].lower() != new.name.lower():
            self.store.delete_deploy(p["name"])
        self.store.save_deploy(new.to_dict())
        self.reload_profiles()

    def run_deploy(self, p: dict, back: bool = False) -> None:
        from ..core import deploy as D
        prof = D.DeployProfile.from_dict(p)
        site = self.store.sites.get(prof.site_id)
        if site is None:
            return
        if prof.name in self._deploying:
            self.show_message(tr('“{0}” is already being deployed', prof.name), True)
            return
        what = tr('Go back to the previous release') if back else tr('Deploy')
        if (back or site.production) and QMessageBox.question(
                self, what, f"{what}: “{prof.name}”\n\n{site.label}:{prof.remote_dir}"
                + (tr('\n\nThis is a PRODUCTION server.') if site.production else "")) != QMessageBox.Yes:
            return
        self._deploying.add(prof.name)

        def log(text: str) -> None:
            on_ui(lambda: self.show_message(f"{prof.name}: {text}"))

        def work() -> None:
            try:
                b = self.engine.connector(site)
                try:
                    result = D.rollback(prof, b, log) if back else D.deploy(prof, site, b, self.engine, log)
                finally:
                    b.close()
                text = tr('{0}: now on release {1}', prof.name, result.release)
                if result.warnings:
                    text += ". " + "; ".join(result.warnings)
                problem = any("failed" in w or "didn't run" in w for w in result.warnings)
            except Exception as e:  # noqa: BLE001
                text, problem = tr('{0}: not switched. {1}', prof.name, friendly(e)), True
            self._deploying.discard(prof.name)
            on_ui(lambda: self.show_message(text, problem))
        threading.Thread(target=work, daemon=True, name="deploy").start()

    def _delete_deploy(self, name: str) -> None:
        if QMessageBox.question(self, tr('Delete deploy'), tr('Delete the deploy “{0}”? Nothing on the server is touched.', name)) == QMessageBox.Yes:
            self.store.delete_deploy(name)
            self.reload_profiles()

    def undo_sync(self, p: dict) -> None:
        from ..core import rollback
        from ..core import sync as S
        from ..core.backends.local import LocalBackend
        site = self.store.sites.get(p["site_id"])
        if site is None:
            return
        items = rollback.runs(rollback.key_for(site, p["local_dir"], p["remote_dir"]))
        if not items:
            self.show_message(tr('Nothing to undo for “{0}”: it has no run with a rollback folder', p['name']), True)
            return
        warn = tr('\n\n{0} is a PRODUCTION server.', site.label) if site.production else ""
        if QMessageBox.question(self, tr('Undo last sync'),
                                tr('Undo the sync of “{0}” from {1}?\n\nFiles it replaced or deleted are put back, and files it added are removed. Anything changed since is left alone.{2}', p['name'], items[-1]['stamp'], warn)) != QMessageBox.Yes:
            return

        def work() -> None:
            try:
                remote = self.engine.connector(site)
                try:
                    out = S.undo_last(site, p["local_dir"], p["remote_dir"], remote, LocalBackend())
                finally:
                    remote.close()
                text = tr('Undo “{0}”: ', p['name']) + (out.summary() if out else tr('nothing to undo'))
                problem = bool(out and (out.errors or out.kept))
            except Exception as e:  # noqa: BLE001
                text, problem = tr('Undo “{0}” failed: {1}', p['name'], friendly(e)), True
            on_ui(lambda: self.show_message(text, problem))
        threading.Thread(target=work, daemon=True, name="sync-undo").start()

    def schedule_profile(self, name: str, current: str = "") -> None:
        from ..core import schedule as SC
        from .tools import ScheduleDialog
        dlg = ScheduleDialog(self, name, current, self)
        if dlg.exec() != QDialog.Accepted:
            return
        when = dlg.choice()
        try:
            if when is None:
                SC.remove(name)
                self.show_message(tr('“{0}” no longer runs on a schedule', name))
            else:
                SC.install(name, when)
                self.show_message(tr('“{0}” will sync {1}', name, when.describe()))
        except (OSError, ValueError) as e:
            QMessageBox.warning(self, tr('Schedule'), tr("Couldn't set up the schedule:\n{0}", e))
        self.reload_profiles()

    def _delete_profile(self, name: str) -> None:
        if QMessageBox.question(self, tr('Delete profile'), tr('Delete the sync profile “{0}”?', name)) == QMessageBox.Yes:
            self.store.delete_profile(name)
            self.reload_profiles()

    def open_sync(self, tab=None, profile=None, auto: bool = False) -> None:
        from .sync_dialog import SyncDialog
        tab = tab or self.tabs.currentWidget()
        if not isinstance(tab, SiteTab):
            self.show_message(tr('Open a site first: sync compares the two folders of a site tab.'), True)
            return
        if tab.local.in_archive():
            self.show_message(tr('Leave the archive first: sync compares two folders.'), True)
            return
        SyncDialog(self, tab, profile, auto_compare=auto).exec()

    def run_profile(self, p: dict) -> None:
        from ..core.sync import SyncProfile
        prof = SyncProfile.from_dict(p)
        site = self.store.sites.get(prof.site_id)
        if site is None:
            return
        tab = next((t for t in self.site_tabs() if t.remote_session.site.id == site.id), None)
        if tab is None:
            self.open_site(site, prof.remote_dir)
            tab = self.site_tabs()[-1]
        self.tabs.setCurrentWidget(tab)
        self.open_sync(tab, prof, auto=True)

    # ------------------------------------------------------------ sites
    def reload_sites(self, *_a) -> None:
        q = self.search.text() if hasattr(self, "search") else ""
        self.site_tree.clear()
        groups: dict[str, QTreeWidgetItem] = {}

        def group_item(path: str) -> QTreeWidgetItem | None:
            if not path:
                return None
            if path in groups:
                return groups[path]
            parent_path, _, name = path.rpartition("/")
            parent = group_item(parent_path)
            it = QTreeWidgetItem([name])
            it.setIcon(0, icon("folder", C["faint"], 16))
            it.setFlags(it.flags() & ~Qt.ItemIsSelectable)
            (parent.addChild(it) if parent else self.site_tree.addTopLevelItem(it))
            it.setExpanded(True)
            groups[path] = it
            return it
        for s in sorted(self.store.sites.values(), key=lambda s: (s.group.lower(), s.label.lower())):
            if not s.matches(q):
                continue
            it = QTreeWidgetItem([s.label])
            it.setData(0, Qt.UserRole, s.id)
            it.setIcon(0, icon("server", s.color or (C["danger"] if s.production else C["muted"]), 16))
            it.setToolTip(0, s.address + (f"\n{s.notes}" if s.notes else ""))
            parent = group_item(s.group)
            (parent.addChild(it) if parent else self.site_tree.addTopLevelItem(it))

    def _site_activated(self, item, _col=0) -> None:
        sid = item.data(0, Qt.UserRole)
        if sid and sid in self.store.sites:
            self.open_site(self.store.sites[sid])

    def _site_menu(self, pos) -> None:
        it = self.site_tree.itemAt(pos)
        sid = it.data(0, Qt.UserRole) if it else None
        m = QMenu(self)
        if sid:
            s = self.store.sites[sid]
            m.addAction(icon("plug"), tr('Connect'), lambda: self.open_site(s))
            m.addAction(icon("edit"), tr('Edit…'), lambda: self.edit_site(s))
            m.addAction(icon("copy"), tr('Duplicate'), lambda: self._duplicate(s))
            if s.is_ssh:
                m.addAction(icon("lock"), tr('Set up key login…'), lambda: self.setup_key(s))
                from .terminal import find_blamixshell
                if find_blamixshell(self.settings["blamixshell_path"]):
                    m.addAction(icon("terminal"), tr('Open in BlamixShell'), lambda: self.open_in_blamixshell(s))
            m.addSeparator()
            m.addAction(icon("trash", C["danger"]), tr('Delete'), lambda: self.delete_site(s))
        else:
            m.addAction(icon("plus"), tr('New site…'), self.new_site)
        m.exec(self.site_tree.viewport().mapToGlobal(pos))

    def open_in_blamixshell(self, site) -> None:
        from .terminal import open_in_blamixshell
        err = open_in_blamixshell(site, lambda sid: self.store.sites.get(sid), self.settings["blamixshell_path"])
        self.show_message(err or tr('Opening {0} in BlamixShell …', site.label), bool(err))

    def setup_key(self, site) -> None:
        from .tools import KeySetupDialog
        KeySetupDialog(self, site, self).exec()

    def new_site(self) -> None:
        dlg = SiteDialog(None, self.store.all_groups(), self, sites=list(self.store.sites.values()))
        if dlg.exec():
            self.store.upsert(dlg.site)
            self.reload_sites()

    def edit_site(self, s: Site) -> None:
        dlg = SiteDialog(s, self.store.all_groups(), self, sites=list(self.store.sites.values()))
        if dlg.exec():
            self.store.upsert(dlg.site)
            self.reload_sites()

    def _duplicate(self, s: Site) -> None:
        c = s.copy()
        from ..models import _id
        c.id = _id()
        c.name = (s.name or s.host) + " (copy)"
        self.store.upsert(c)
        self.reload_sites()

    def delete_site(self, s: Site) -> None:
        if QMessageBox.question(self, tr('Delete site'), tr('Delete “{0}” from your vault?', s.label)) == QMessageBox.Yes:
            self.store.delete(s.id)
            self.reload_sites()
            self.reload_profiles()

    def site_changed(self, site: Site) -> None:
        """A session learned something worth keeping (a pinned certificate)."""
        def apply():
            s = self.store.sites.get(site.id)
            if s is not None and s.tls_pinned != site.tls_pinned:
                s.tls_pinned = site.tls_pinned
                self.store.save()
        on_ui(apply)

    def import_filezilla(self) -> None:
        from ..importers import filezilla_default_path, import_filezilla
        default = filezilla_default_path()
        path = str(default) if default.exists() else ""
        if not path:
            path, _ = QFileDialog.getOpenFileName(self, tr('FileZilla sitemanager.xml'), str(default.parent),
                                                  tr('FileZilla sites (sitemanager.xml *.xml)'))
        if not path:
            return
        try:
            sites = import_filezilla(path)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, tr('Import'), tr('Could not read {0}:\n{1}', path, e))
            return
        added = self.store.import_sites(sites)
        self.reload_sites()
        with_pw = sum(1 for s in sites if s.password)
        QMessageBox.information(
            self, tr('Imported from FileZilla'),
            tr('Imported {0} new site(s) from\n{1}\n\n', added, path)
            + (tr('{0} saved password(s) are now encrypted in your BlamixFiles vault. FileZilla keeps its own copy in that file (unencrypted unless you set a master password there), so consider removing it.', with_pw) if with_pw else ""))

    def _imported(self, app: str, where: str, sites: list, notes: list[str]) -> None:
        added = self.store.import_sites(sites)
        self.reload_sites()
        with_pw = sum(1 for x in sites if x.password)
        msg = tr('Imported {0} new site(s) from {1}', added, where)
        if len(sites) - added:
            msg += tr(' ({0} already here)', len(sites) - added)
        msg += "."
        if with_pw:
            msg += tr('\n\n{0} saved password(s) are now encrypted in your BlamixFiles vault.', with_pw)
        if notes:
            msg += "\n\n" + "\n".join("• " + n for n in notes[:12])
            if len(notes) > 12:
                msg += tr('\n… and {0} more', len(notes) - 12)
        QMessageBox.information(self, tr('Imported from {0}', app), msg)

    def import_putty(self) -> None:
        from .. import importers as I
        src = I.putty_default_source() or QFileDialog.getExistingDirectory(self, tr('PuTTY sessions folder'))
        if not src:
            return
        try:
            sites, notes = I.import_putty(src)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, tr('Import from PuTTY'), str(e))
            return
        self._imported("PuTTY", tr('the Windows registry') if src == "registry" else src, sites, notes)

    def import_ssh_config(self) -> None:
        from .. import importers as I
        default = I.ssh_config_path()
        path = str(default) if default.is_file() else \
            QFileDialog.getOpenFileName(self, tr('SSH config file'), str(default.parent))[0]
        if not path:
            return
        try:
            sites, notes = I.import_ssh_config(path)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, tr('Import from SSH config'), str(e))
            return
        self._imported(tr('SSH config'), path, sites, notes)

    def import_winscp(self) -> None:
        from .. import importers as I
        src = I.winscp_default_source()
        if src == "registry":
            r = QMessageBox.question(
                self, tr('Import from WinSCP'),
                tr('Read the sessions WinSCP keeps in the Windows registry?\n\nChoose No to pick a WinSCP.ini file instead.'),
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel)
            if r == QMessageBox.Cancel:
                return
            if r == QMessageBox.No:
                src = ""
        if not src:
            src, _ = QFileDialog.getOpenFileName(self, "WinSCP.ini", os.path.expanduser("~"),
                                                 tr('WinSCP settings (WinSCP.ini *.ini)'))
            if not src:
                return
        try:
            sites, notes = I.import_winscp(src)
        except Exception as e:  # noqa: BLE001 (shown to the user)
            QMessageBox.warning(self, tr('Import from WinSCP'), tr("Couldn't read the WinSCP sessions:\n{0}", e))
            return
        self._imported("WinSCP", tr('the Windows registry') if src == "registry" else src, sites, notes)

    def import_blamixshell(self) -> None:
        from PySide6.QtWidgets import QInputDialog

        from .. import importers as I
        found = I.blamixshell_default_path()
        path = str(found) if found else ""
        if not path:
            path, _ = QFileDialog.getOpenFileName(self, tr('BlamixShell vault'), os.path.expanduser("~"),
                                                  tr('BlamixShell vault (vault.sdv *.sdv)'))
            if not path:
                return
        while True:
            pw, ok = QInputDialog.getText(self, tr('Import from BlamixShell'),
                                          tr('BlamixShell master password for\n{0}:', path), QLineEdit.Password)
            if not ok:
                return
            try:
                sites, notes = I.import_blamixshell(path, pw)
                break
            except I.ImportError_ as e:
                if "password" not in str(e).lower():
                    QMessageBox.warning(self, tr('Import from BlamixShell'), str(e))
                    return
                QMessageBox.warning(self, tr('Import from BlamixShell'), str(e))
            except Exception as e:  # noqa: BLE001
                QMessageBox.warning(self, tr('Import from BlamixShell'), tr("Couldn't read the vault:\n{0}", e))
                return
        self._imported("BlamixShell", path, sites, notes)

    # ------------------------------------------------------------ tabs
    def open_site(self, site: Site, path: str = "") -> None:
        if site.id in self.store.sites:
            self.store.touch(site.id)
        tab = SiteTab(self, site, path)
        i = self.tabs.addTab(tab, icon("server", site.color or (C["danger"] if site.production else C["muted"]), 16),
                             site.label)
        self.tabs.setTabToolTip(i, site.address)
        self.tabs.setCurrentIndex(i)
        a11y.apply(tab)
        tab.local.tree.setFocus()
        if self.tabs.indexOf(self.welcome) != -1:
            self.tabs.removeTab(self.tabs.indexOf(self.welcome))

    def quick_connect(self) -> None:
        text = self.quick.text().strip()
        if not text:
            return
        try:
            site, path = from_address(self.store, text)
        except ValueError as e:
            self.show_message(str(e), True)
            return
        self.open_site(site, path)

    def open_editor(self, session: Session, entry: Entry) -> None:
        for i in range(self.tabs.count()):
            w = self.tabs.widget(i)
            if isinstance(w, EditorTab) and w.session is session and w.path == entry.path:
                self.tabs.setCurrentIndex(i)
                return
        ed = EditorTab(session, entry)
        i = self.tabs.addTab(ed, icon("code", C["accent"], 16), entry.name)
        self.tabs.setTabToolTip(i, f"{session.label}: {entry.path}")
        self.tabs.setCurrentIndex(i)
        ed.title_changed.connect(lambda t, w=ed: self._retitle(w, t))
        ed.message.connect(self.show_message)
        ed.saved.connect(lambda _p, s=session: self._refresh_panes_of(s))
        ed.open_external.connect(lambda s=session, e=entry: self.external.open(s, e))

    # ------------------------------------------------------------ edit in another app
    @property
    def external(self):
        if getattr(self, "_external", None) is None:
            from .external import ExternalEditor
            self._external = ExternalEditor(self)
        return self._external

    def edit_external(self, entry, pane_or_cmd) -> None:
        if pane_or_cmd == "choose":
            self.external.choose_program()
            return
        if pane_or_cmd == "default":
            self.external.use_default_app()
            return
        self.external.open(pane_or_cmd.session, entry)

    def external_status(self, n: int) -> None:
        """Status bar: 'N files open in other apps', with a menu to stop watching them."""
        self.external_btn.setVisible(n > 0)
        if not n:
            return
        self.external_btn.setText(tr('✎ {0} file(s) open in other apps', n))
        m = QMenu(self.external_btn)
        for e in list(self.external.edits.edits):
            sub = m.addMenu(f"{e.name}   ({e.site.label})")
            sub.addAction(tr('Open again'), lambda e=e: self.external._launch(e))
            sub.addAction(tr('Upload now'), lambda e=e: self.external._upload(e))
            sub.addAction(tr('Stop watching'), lambda e=e: self.external.stop(e))
        self.external_btn.setMenu(m)

    def toggle_watch(self) -> None:
        tab = self.tabs.currentWidget()
        if isinstance(tab, SiteTab):
            tab.watch_btn.toggle()
        else:
            self.show_message(tr('Open a site tab first.'), True)

    def _set_language(self, code: str) -> None:
        if code == self.settings["language"]:
            return
        self.settings["language"] = code
        self.settings.save()
        QMessageBox.information(self, tr('Language'), tr('The language changes the next time BlamixFiles starts.'))

    def _set_option(self, key: str, on: bool) -> None:
        self.settings[key] = on
        self.settings.save()

    def tab_watch_changed(self, tab: "SiteTab") -> None:
        """A watching tab gets an eye icon, so it's visible from any tab."""
        i = self.tabs.indexOf(tab)
        if i == -1:
            return
        site = tab.site
        if tab.watcher is not None:
            self.tabs.setTabIcon(i, icon("eye", C["ok"], 16))
            self.tabs.setTabToolTip(i, tr('{0}\nWatching {1}', site.address, tab.local.path))
        else:
            self.tabs.setTabIcon(i, icon("server", site.color or (C["danger"] if site.production else C["muted"]), 16))
            self.tabs.setTabToolTip(i, site.address)

    def _retitle(self, w: QWidget, title: str) -> None:
        i = self.tabs.indexOf(w)
        if i != -1:
            self.tabs.setTabText(i, title)

    def close_tab(self, index: int) -> None:
        w = self.tabs.widget(index)
        if w is None:
            return
        if isinstance(w, EditorTab) and w.dirty:
            r = QMessageBox.question(self, tr('Unsaved changes'), tr('Save changes to {0}?', w.name),
                                     QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel)
            if r == QMessageBox.Cancel:
                return
            if r == QMessageBox.Save:
                w.save()
                return
        if isinstance(w, SiteTab):
            editors = [self.tabs.widget(i) for i in range(self.tabs.count())
                       if isinstance(self.tabs.widget(i), EditorTab)
                       and self.tabs.widget(i).session is w.remote_session]
            if any(e.dirty for e in editors):
                QMessageBox.information(self, tr('Unsaved changes'),
                                        tr("Save or close the files you're editing on this site first."))
                return
            busy = [j for j in self.engine.jobs
                    if j.site.id == w.remote_session.site.id and j.status in (E.QUEUED, E.RUNNING)]
            if busy and QMessageBox.question(
                    self, tr('Transfers running'),
                    tr("{0} transfer(s) for {1} haven't finished. Close the tab and cancel them?", len(busy), w.site.label)) != QMessageBox.Yes:
                return
            for j in busy:
                self.engine.cancel(j.id)
            for e in editors:
                self.tabs.removeTab(self.tabs.indexOf(e))
            if getattr(self, "_external", None) is not None:
                self._external.forget_session(w.remote_session)
            w.close()
        self.tabs.removeTab(index)
        if self.tabs.count() == 0:
            self.tabs.addTab(self.welcome, tr('Welcome'))

    def site_tabs(self) -> list[SiteTab]:
        return [self.tabs.widget(i) for i in range(self.tabs.count()) if isinstance(self.tabs.widget(i), SiteTab)]

    # ------------------------------------------------------------ transfers
    def _connector(self, site: Site):
        """Called on transfer threads. Reuse the site's tab (its login, 2FA, pinned
        certificate); if no tab is open (e.g. a transfer restored from last time),
        open one, so every question (host key, password, code) can be asked."""
        def find_or_open():
            for t in self.site_tabs():
                if t.remote_session.site.id == site.id:
                    return t
            known = self.store.sites.get(site.id, site)
            self.open_site(known)
            return self.site_tabs()[-1]
        tab = ask_on_ui(find_or_open)
        tab.remote_session.ensure_connected()
        return tab.remote_session.transfer_connector(site)

    def _ask_overwrite(self, job: E.Job, existing) -> str:
        def ask():
            if job.kind == "upload":
                st = os.stat(job.src)
                src_size, src_m = st.st_size, st.st_mtime
            else:
                src_size, src_m = job.size, job.mtime
            dlg = OverwriteDialog(os.path.basename(job.dst.rstrip("/\\")), src_size, src_m,
                                  existing.size, existing.mtime, self)
            return dlg.result_policy if dlg.exec() else "cancel"
        return ask_on_ui(ask)

    # ------------------------------------------------------------ notifications, taskbar, tray
    def in_background(self) -> bool:
        return not self.isVisible() or self.isMinimized() or QApplication.activeWindow() is None

    def notify(self, title: str, text: str, error: bool = False) -> None:
        if not (self.settings["notifications"] and self.in_background()):
            return
        self.tray.notify(title, text, error)
        QApplication.alert(self)                  # flashes the taskbar button / bounces the dock icon

    def _batch_tick(self) -> None:
        if not self.batch:
            self._batch_timer.stop()
            return
        summary = self.batch.finish()
        if summary is None:
            fraction, failed = self.batch.progress()
            state = taskbar.PAUSED if self.engine.paused else taskbar.ERROR if failed else taskbar.NORMAL
            taskbar.show(self, fraction, self.engine.pending(), state)
            first = next(iter(self.batch.failures()), None)
            if first is not None and not self._said_failure:        # don't wait for the rest to say so
                self._said_failure = True
                self.notify(tr('A transfer failed'), f"{first.name}: {first.error}", True)
            return
        self._batch_timer.stop()
        self._said_failure = False
        taskbar.show(self, None)
        if not summary.worth_saying:
            return
        done = tr('{0} file(s) transferred', summary.done) if summary.done else ""
        if summary.failed:
            why = f"{summary.first_failed}: {summary.error}"
            self.notify(tr('{0} transfer(s) failed', summary.failed), "\n".join(p for p in (why, done) if p), True)
        else:
            self.notify(tr('Transfers finished'), done)

    def bring_back(self) -> None:
        QApplication.instance().setQuitOnLastWindowClosed(True)
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def quit(self) -> None:
        was_hidden = not self.isVisible()
        if was_hidden:
            self.bring_back()                     # any "are you sure?" needs to be seen
        self._quitting = True
        if self.close():
            if was_hidden:
                QApplication.instance().quit()
        else:
            self._quitting = False

    def _session_ending(self, *_a) -> None:
        self._quitting = True

    def _stay_in_tray(self) -> bool:
        """Closing the window: hide it and keep running? None of this without a tray."""
        if self._quitting or self.force_quit or not self.tray.available:
            return False
        if self.settings["keep_in_tray"]:
            return True
        watching = [t for t in self.site_tabs() if t.watcher is not None]
        if not watching:
            return False
        box = QMessageBox(QMessageBox.Question, tr('Folder watch running'),
                          tr('{0} folder watch(es) are running. Keep BlamixFiles running in the tray so they carry on?', len(watching)), parent=self)
        keep = box.addButton(tr('Keep running'), QMessageBox.AcceptRole)
        box.addButton(tr('Quit'), QMessageBox.DestructiveRole)
        box.exec()
        return box.clickedButton() is keep

    def _job_changed(self, job: E.Job) -> None:
        self.queue.update_job(job)
        self.batch.saw(job)
        if self.batch and not self._batch_timer.isActive():
            self._batch_timer.start()
        for t in self.site_tabs():
            if t.watch_items:
                t.watch_job_changed(job)
        if job.status != E.DONE:
            return
        # refresh the destination pane if it shows the folder the file/folder landed in
        for t in self.site_tabs():
            if job.kind == "upload" and t.remote_session.site.id == job.site.id and t.remote_session.backend:
                self._refresh_dirs.add((id(t.remote), t.remote_session.backend.parent(job.dst)))
            elif job.kind == "download":
                self._refresh_dirs.add((id(t.local), os.path.dirname(job.dst)))
            elif (job.kind == "relay" and t.remote_session.site.id == job.dst_site.id
                  and t.remote_session.backend):
                self._refresh_dirs.add((id(t.remote), t.remote_session.backend.parent(job.dst)))
        self._refresh_timer.start()

    def _refresh_targets(self) -> None:
        dirs, self._refresh_dirs = self._refresh_dirs, set()
        for t in self.site_tabs():
            for pane in (t.local, t.remote):
                if (id(pane), pane.path) in dirs:
                    pane.refresh()

    def _refresh_panes_of(self, session: Session) -> None:
        for t in self.site_tabs():
            for pane in (t.local, t.remote):
                if pane.session is session:
                    pane.refresh()

    def _queue_summary(self, text: str) -> None:
        self.queue_label.setText(text)

    # ------------------------------------------------------------ misc
    def show_message(self, msg: str, error: bool = False) -> None:
        self.status_label.setText(("✖  " if error else "") + msg)
        self.status_label.setStyleSheet(f"color:{C['danger'] if error else C['muted']};")

    def about(self) -> None:
        from .dialogs import AboutDialog
        AboutDialog(self).exec()

    def showEvent(self, e):  # noqa: N802
        super().showEvent(e)
        style_window(self)

    def closeEvent(self, e):  # noqa: N802
        if self._stay_in_tray():
            QApplication.instance().setQuitOnLastWindowClosed(False)    # a dialog closing mustn't end us
            e.ignore()
            self.hide()
            self.tray.notify(tr('BlamixFiles is still running'), tr('Click the tray icon to bring it back.'))
            return
        dirty = self.unsaved_editors()
        busy = self.engine.pending()
        if (dirty or busy) and not self.force_quit:
            parts = []
            if dirty:
                parts.append(tr('{0} unsaved file(s)', len(dirty)))
            if busy:
                parts.append(tr('{0} transfer(s) not finished (saved sites resume next time)', busy))
            if QMessageBox.question(self, tr('Quit BlamixFiles?'), tr(' and ').join(parts).capitalize()
                                    + tr('. Quit anyway?')) != QMessageBox.Yes:
                e.ignore()
                return
        self.settings["window_geometry"] = bytes(self.saveGeometry().toBase64()).decode()
        self.settings["policy"] = self.engine.policy
        self._save_open_tabs()
        # unfinished transfers stay in the saved queue: offered again on the next start
        self.engine.store = None
        for t in self.site_tabs():
            t.close()
        self.settings.save()
        self.engine.shutdown()
        self._batch_timer.stop()
        taskbar.show(self, None)
        self.tray.close()
        super().closeEvent(e)
