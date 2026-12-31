"""The tray icon: notifications, and a menu to steer transfers and watches without the window."""
from __future__ import annotations

from PySide6.QtGui import QActionGroup
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from .theme import icon
from .i18n import tr


class Tray:
    def __init__(self, win):
        self.win = win
        self.icon = QSystemTrayIcon(QApplication.windowIcon() if not QApplication.windowIcon().isNull()
                                    else icon("sync"), win)
        self.icon.setToolTip("BlamixFiles")
        self.menu = QMenu(win)
        self.menu.aboutToShow.connect(self.fill)
        self.icon.setContextMenu(self.menu)
        self.icon.activated.connect(self._activated)
        self.icon.messageClicked.connect(win.bring_back)
        if self.available:
            self.icon.show()

    @property
    def available(self) -> bool:
        return QSystemTrayIcon.isSystemTrayAvailable()

    def _activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.win.bring_back()

    def notify(self, title: str, text: str, error: bool = False) -> None:
        if self.available:
            self.icon.showMessage(title, text,
                                  QSystemTrayIcon.Warning if error else QSystemTrayIcon.Information, 8000)

    def fill(self) -> None:
        win, m = self.win, self.menu
        m.clear()
        m.addAction(tr('Show BlamixFiles'), win.bring_back)
        m.addSeparator()
        paused = win.engine.paused
        m.addAction(icon("play" if paused else "pause"), tr('Resume transfers') if paused else tr('Pause transfers'),
                    win.queue._toggle_pause)
        for direction, title in (("upload", tr('Upload limit')), ("download", tr('Download limit'))):
            sub = m.addMenu(icon(direction), title)
            group = QActionGroup(sub)
            current = win.engine.limits[direction].rate // 1024
            for kb in win.queue.PRESETS:
                a = sub.addAction(win.queue._fmt_limit(kb))
                a.setCheckable(True)
                a.setChecked(kb == current)
                group.addAction(a)
                a.triggered.connect(lambda _=False, d=direction, v=kb: win.queue.set_limit(d, v))
        watching = [t for t in win.site_tabs() if t.watcher is not None]
        if watching:
            m.addSeparator()
            for tab in watching:
                sub = m.addMenu(icon("eye"), tr('Watching: {0}', tab.site.label))
                sub.addAction(tab.watch_target).setEnabled(False)
                sub.addAction(tr('Stop watching'), lambda t=tab: t.watch_btn.setChecked(False))
        m.addSeparator()
        m.addAction(tr('Quit'), win.quit)

    def close(self) -> None:
        self.icon.hide()
