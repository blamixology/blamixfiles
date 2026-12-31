"""The quick preview panel (Space): the selected file of either list, without downloading it for keeps.

It reads on its own thread and its own connection, so browsing never waits for it. What it has
read stays in memory until the tab closes."""
from __future__ import annotations

from collections import OrderedDict

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QFontDatabase, QImage, QImageReader, QKeySequence, QPixmap, QShortcut
from PySide6.QtPdf import QPdfDocument
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QPlainTextEdit, QSizePolicy, QStackedWidget, QToolButton,
                               QVBoxLayout, QWidget)

from ..core import preview as P
from ..core.backends.local import LocalBackend
from ..core.errors import friendly
from ..core.vfs import Cancelled
from .bridge import Worker
from .fmt import human_size, human_time
from .theme import icon
from .i18n import tr

CACHE_BYTES = 64 * 1024 * 1024
SHOWN_PX = 1600                       # pictures are decoded no bigger than this


class _Picture(QLabel):
    """A picture scaled down to whatever room there is (never up)."""

    def __init__(self):
        super().__init__(alignment=Qt.AlignCenter)
        self.full = QPixmap()
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)

    def show_image(self, image: QImage) -> None:
        self.full = QPixmap.fromImage(image)
        self._fit()

    def resizeEvent(self, e):  # noqa: N802
        super().resizeEvent(e)
        self._fit()

    def _fit(self) -> None:
        if self.full.isNull():
            self.clear()
            return
        room = self.size()
        small = self.full.width() <= room.width() and self.full.height() <= room.height()
        self.setPixmap(self.full if small else self.full.scaled(room, Qt.KeepAspectRatio, Qt.SmoothTransformation))


def _picture(data: bytes) -> tuple[QImage, QSize]:
    """(image to show, its real size in pixels)."""
    raw = QByteArray(data)
    buf = QBuffer(raw)
    buf.open(QIODevice.ReadOnly)
    reader = QImageReader(buf)
    reader.setDecideFormatFromContent(True)
    reader.setAutoTransform(True)
    size = reader.size()
    if max(size.width(), size.height()) > SHOWN_PX:
        reader.setScaledSize(size.scaled(SHOWN_PX, SHOWN_PX, Qt.KeepAspectRatio))
    image = reader.read()
    return image, size if size.isValid() else image.size()


def _first_page(data: bytes) -> tuple[QImage, int]:
    raw = QByteArray(data)
    buf = QBuffer(raw)
    buf.open(QIODevice.ReadOnly)
    doc = QPdfDocument()
    doc.load(buf)
    pages = doc.pageCount()
    if pages < 1:
        return QImage(), 0
    points = doc.pagePointSize(0)
    size = QSize(int(points.width()), int(points.height())).scaled(SHOWN_PX, SHOWN_PX, Qt.KeepAspectRatio)
    page = doc.render(0, size)
    paper = QImage(page.size(), QImage.Format_RGB32)      # a PDF page has no background of its own
    paper.fill(Qt.white)
    from PySide6.QtGui import QPainter
    painter = QPainter(paper)
    painter.drawImage(0, 0, page)
    painter.end()
    doc.close()
    return paper, pages


class PreviewPanel(QWidget):
    closed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumWidth(260)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        head = QHBoxLayout()
        self.name = QLabel(tr('Preview'), objectName="H2", wordWrap=True)
        head.addWidget(self.name, 1)
        close = QToolButton()
        close.setIcon(icon("x"))
        close.setToolTip(tr('Close the preview (Space)'))
        close.setAccessibleName(tr('Close the preview'))
        close.clicked.connect(self.closed)
        head.addWidget(close)
        lay.addLayout(head)
        self.info = QLabel("", objectName="Hint", wordWrap=True)
        self.info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self.info)
        self.stack = QStackedWidget()
        self.message = QLabel("", objectName="Hint", wordWrap=True, alignment=Qt.AlignCenter)
        self.picture = _Picture()
        self.text = QPlainTextEdit(readOnly=True)
        self.text.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.text.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.text.setAccessibleName(tr('Start of the file'))
        for w in (self.message, self.picture, self.text):
            self.stack.addWidget(w)
        lay.addWidget(self.stack, 1)
        QShortcut(QKeySequence(Qt.Key_Escape), self, activated=self.closed.emit,
                  context=Qt.WidgetWithChildrenShortcut)

        self.worker = Worker("preview")
        self._connections: dict = {}            # session -> backend (only touched on the worker)
        self._cache: OrderedDict = OrderedDict()
        self._wanted = 0                        # the request being shown; older ones are dropped
        self._target = None
        self._timer = QTimer(self, singleShot=True, interval=150)     # arrowing down a list stays smooth
        self._timer.timeout.connect(self._fetch)

    # ------------------------------------------------------------ what to show
    def show_entry(self, session, entry) -> None:
        self._wanted += 1
        self._target = None
        self._timer.stop()
        self.picture.full = QPixmap()
        if entry is None:
            self.name.setText(tr('Preview'))
            self.info.setText("")
            self._say(tr('Select a file to preview it.'))
            return
        self.name.setText(entry.name)
        self.info.setText(self._describe(entry))
        self._target = (session, entry)
        cached = self._cache.get(self._key(session, entry))
        if cached is not None:
            self._target = None
            self._cache.move_to_end(self._key(session, entry))
            self._show(entry, cached)
            return
        self._say(tr('Loading …'))
        self._timer.start()

    @staticmethod
    def _key(session, entry):
        return (id(session), entry.path, entry.size, entry.mtime)

    @staticmethod
    def _describe(entry) -> str:
        parts = [] if entry.is_dir else [human_size(entry.size)]
        if entry.mtime:
            parts.append(tr('changed {0}', human_time(entry.mtime)))
        if entry.perms:
            parts.append(entry.perms)
        if entry.is_link:
            parts.append(tr('link to {0}', entry.link_target) if entry.link_target else tr('link'))
        return "  ·  ".join(parts)

    def _fetch(self) -> None:
        if self._target is None:
            return
        session, entry = self._target
        number = self._wanted

        def stopped() -> bool:
            return number != self._wanted

        def work():
            if stopped():
                raise Cancelled()
            backend = self._connection(session)
            try:
                result = P.load(backend, entry, stopped)
            except BaseException:
                self._drop(session)             # whatever went wrong, start clean next time
                raise
            if result.cut_off:
                self._drop(session)
            return result

        def done(result) -> None:
            if not result.cut_off or result.kind == "text":
                self._remember(self._key(session, entry), result)
            if not stopped():
                self._show(entry, result)

        def failed(e) -> None:
            if not stopped() and not isinstance(e, Cancelled):
                self._say(friendly(e))
        self.worker.submit(work, done, failed)

    def _connection(self, session):
        b = self._connections.get(session)
        if b is None or not b.connected:
            b = LocalBackend() if session.is_local else session.transfer_connector(session.site)
            b.read_ahead = False                # only the start may be wanted
            self._connections[session] = b
        return b

    def _drop(self, session) -> None:
        b = self._connections.pop(session, None)
        if b is not None and not session.is_local:
            try:
                b.close()
            except Exception:  # noqa: BLE001
                pass

    def _remember(self, key, result) -> None:
        self._cache[key] = result
        while sum(len(r.data) + len(r.text) for r in self._cache.values()) > CACHE_BYTES and len(self._cache) > 1:
            self._cache.popitem(last=False)

    # ------------------------------------------------------------ showing it
    def _say(self, text: str) -> None:
        self.message.setText(text)
        self.stack.setCurrentWidget(self.message)

    def _show(self, entry, result: P.Preview) -> None:
        details = self._describe(entry)
        if result.kind == "text":
            self.text.setPlainText(result.text)
            self.stack.setCurrentWidget(self.text)
            extra = result.note
        elif result.kind == "image":
            image, size = _picture(result.data)
            if image.isNull():
                self._say(tr("This picture can't be read."))
                return
            self.picture.show_image(image)
            self.stack.setCurrentWidget(self.picture)
            extra = tr('{0} × {1} pixels', size.width(), size.height())
        elif result.kind == "pdf":
            image, pages = _first_page(result.data)
            if image.isNull():
                self._say(tr("This PDF can't be shown (damaged, or protected by a password)."))
                return
            self.picture.show_image(image)
            self.stack.setCurrentWidget(self.picture)
            extra = tr('page 1 of {0}', pages)
        else:
            self._say(result.note)
            return
        self.info.setText("  ·  ".join(p for p in (details, extra) if p))

    def shutdown(self) -> None:
        self._wanted += 1
        self._timer.stop()
        self._cache.clear()

        def close_all() -> None:
            for session in list(self._connections):
                self._drop(session)
            self.worker.stop()                  # from its own thread, so the close above happens first
        self.worker.submit(close_all)
