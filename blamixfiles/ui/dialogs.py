"""Dialogs: vault unlock, sign-in prompts, host keys / certificates, site editor,
"file exists" question, permissions."""
from __future__ import annotations

import stat as statmod
import threading
import time

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame,
                               QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
                               QPushButton, QSpinBox, QVBoxLayout, QWidget)

from ..core import proxy
from ..core.vfs import BackendError
from ..core.backends import DEFAULT_PORTS, OPTIONAL_HOST, PROTOCOLS, STORAGE_CLASSES
from ..models import COLORS, Site
from .theme import C, icon, style_window
from .i18n import tr


class _Base(QDialog):
    def showEvent(self, e):  # noqa: N802
        super().showEvent(e)
        style_window(self)


# ======================================================================= unlock
class UnlockDialog(_Base):
    def __init__(self, create: bool, attempt, parent=None, remember: str = ""):
        """attempt(password) -> str error or '' on success.
        remember: name of the OS keychain to offer ("" = no such option)."""
        super().__init__(parent)
        self.create = create
        self._attempt = attempt
        self.setWindowTitle("BlamixFiles")
        self.setFixedWidth(420)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 30, 32, 26)
        lay.setSpacing(10)

        badge = QLabel()
        badge.setPixmap(icon("lock", C["accent"], 34).pixmap(34, 34))
        lay.addWidget(badge)
        h = QLabel(tr('Create your vault') if create else tr('Unlock BlamixFiles'), objectName="H1")
        h.setStyleSheet("font-size:17pt; font-weight:600;")
        lay.addWidget(h)
        sub = QLabel(
            tr("Sites, passwords and keys are encrypted with AES-256-GCM using a key derived from this master password. There's no way to recover it if you forget it.")
            if create else tr('Enter your master password to decrypt your sites.'))
        sub.setWordWrap(True)
        sub.setObjectName("Muted")
        lay.addWidget(sub)
        lay.addSpacing(8)

        self.pw = QLineEdit(echoMode=QLineEdit.Password, placeholderText=tr('Master password'))
        lay.addWidget(self.pw)
        self.pw2 = QLineEdit(echoMode=QLineEdit.Password, placeholderText=tr('Confirm password'))
        self.pw2.setVisible(create)
        lay.addWidget(self.pw2)
        self.remember = QCheckBox(tr('Unlock automatically with {0}', remember)) if remember else None
        if self.remember:
            self.remember.setToolTip(tr("Stores the master password in your OS account's secure store. Anyone signed in to this account can then open the vault."))
            lay.addWidget(self.remember)
        self.err = QLabel()
        self.err.setStyleSheet(f"color:{C['danger']};")
        self.err.setWordWrap(True)
        self.err.hide()
        lay.addWidget(self.err)

        self.btn = QPushButton(tr('Create vault') if create else tr('Unlock'), objectName="Primary")
        self.btn.setDefault(True)
        self.btn.clicked.connect(self._go)
        lay.addSpacing(6)
        lay.addWidget(self.btn)
        self.pw.returnPressed.connect(self._go if not create else self.pw2.setFocus)
        self.pw2.returnPressed.connect(self._go)

    def _go(self) -> None:
        p = self.pw.text()
        if self.create:
            if len(p) < 8:
                return self._fail(tr('Use at least 8 characters.'))
            if p != self.pw2.text():
                return self._fail(tr("Passwords don't match."))
        self.btn.setEnabled(False)
        self.btn.setText(tr('Deriving key …'))
        self.repaint()
        err = self._attempt(p)
        self.btn.setEnabled(True)
        self.btn.setText(tr('Create vault') if self.create else tr('Unlock'))
        if err:
            self._fail(err)
            self.pw.selectAll()
            self.pw.setFocus()
        else:
            self.accept()

    def remember_checked(self) -> bool:
        return bool(self.remember and self.remember.isChecked())

    def _fail(self, msg: str) -> None:
        self.err.setText(msg)
        self.err.show()




class AuthPromptDialog(_Base):
    """Keyboard-interactive prompts from the server (verification code, OTP, …)."""

    def __init__(self, server_label: str, title: str, instructions: str,
                 prompts: list[tuple[str, bool]], parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr('Sign in to {0}', server_label))
        self.setMinimumWidth(420)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 22, 26, 20)
        lay.setSpacing(10)
        head = QHBoxLayout()
        badge = QLabel()
        badge.setPixmap(icon("shield", C["accent"], 28).pixmap(28, 28))
        head.addWidget(badge)
        h = QLabel(title.strip() or tr('Verification required'), objectName="H2")
        head.addWidget(h, 1)
        lay.addLayout(head)
        sub = QLabel(instructions.strip() or tr('{0} asks for more information to sign you in.', server_label))
        sub.setObjectName("Muted")
        sub.setWordWrap(True)
        lay.addWidget(sub)
        form = QFormLayout()
        form.setVerticalSpacing(10)
        self.fields: list[QLineEdit] = []
        for text, echo in prompts:
            ed = QLineEdit(echoMode=QLineEdit.Normal if echo else QLineEdit.Password)
            low = text.lower()
            if any(w in low for w in ("code", "otp", "token", "verification", "passcode")):
                ed.setPlaceholderText("123456")
                ed.setInputMethodHints(Qt.ImhDigitsOnly)
            form.addRow(text.strip().rstrip(":") or tr('Answer'), ed)
            self.fields.append(ed)
            ed.returnPressed.connect(self._next)
        lay.addLayout(form)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton(tr('Cancel'))
        cancel.clicked.connect(self.reject)
        ok = QPushButton(tr('Sign in'), objectName="Primary")
        ok.setDefault(True)
        ok.clicked.connect(self.accept)
        row.addWidget(cancel)
        row.addWidget(ok)
        lay.addLayout(row)
        if self.fields:
            self.fields[0].setFocus()

    def _next(self) -> None:
        idx = self.fields.index(self.sender())
        if idx + 1 < len(self.fields):
            self.fields[idx + 1].setFocus()
        else:
            self.accept()

    def answers(self) -> list[str]:
        return [f.text() for f in self.fields]




# ======================================================================= trust questions
def ask_host_key(parent, host_id: str, key_type: str, fp: str, changed: bool) -> bool:
    if changed:
        box = QMessageBox(QMessageBox.Warning, tr('Host key CHANGED'),
                          tr('<b>The host key for {0} has changed.</b><br><br>This happens after a server reinstall, but it can also mean someone is intercepting the connection. Only continue if you know why it changed.<br><br>New {1} key:<br><code>{2}</code>', host_id, key_type, fp), parent=parent)
        box.addButton(tr('Cancel'), QMessageBox.RejectRole)
        yes = box.addButton(tr('Replace key and connect'), QMessageBox.DestructiveRole)
    else:
        box = QMessageBox(QMessageBox.Question, tr('New server'),
                          tr('First connection to <b>{0}</b>.<br><br>Its {1} key fingerprint is:<br><code>{2}</code><br><br>Trust this server?', host_id, key_type, fp), parent=parent)
        box.addButton(tr('Cancel'), QMessageBox.RejectRole)
        yes = box.addButton(tr('Trust and connect'), QMessageBox.AcceptRole)
    box.exec()
    return box.clickedButton() is yes


def ask_certificate(parent, host: str, fp: str, reason: str) -> bool:
    box = QMessageBox(QMessageBox.Warning, tr('Untrusted certificate'),
                      tr("The TLS certificate of <b>{0}</b> isn't trusted:<br><i>{1}</i><br><br>Self-signed certificates are common on small servers. If you trust this one, BlamixFiles remembers its fingerprint and warns you if it ever changes.<br><br>SHA-256:<br><code>{2}</code>", host, reason, fp), parent=parent)
    box.addButton(tr('Cancel'), QMessageBox.RejectRole)
    yes = box.addButton(tr('Trust this certificate'), QMessageBox.AcceptRole)
    box.exec()
    return box.clickedButton() is yes


def ask_password(parent, site: Site) -> str | None:
    dlg = _Base(parent)
    dlg.setWindowTitle(tr('Sign in to {0}', site.label))
    lay = QVBoxLayout(dlg)
    lay.setContentsMargins(24, 20, 24, 18)
    lay.addWidget(QLabel(tr('Password for <b>{0}</b> at {1}', site.username or 'anonymous', site.host or site.address)))
    ed = QLineEdit(echoMode=QLineEdit.Password)
    lay.addWidget(ed)
    row = QHBoxLayout()
    row.addStretch(1)
    cancel = QPushButton(tr('Cancel'))
    ok = QPushButton(tr('Connect'), objectName="Primary")
    ok.setDefault(True)
    cancel.clicked.connect(dlg.reject)
    ok.clicked.connect(dlg.accept)
    ed.returnPressed.connect(dlg.accept)
    row.addWidget(cancel)
    row.addWidget(ok)
    lay.addLayout(row)
    return ed.text() if dlg.exec() == QDialog.Accepted else None


# ======================================================================= file exists
def _fmt_when(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "?"


class OverwriteDialog(_Base):
    """Target exists. Returns a policy ("overwrite", "resume", "skip", "newer"),
    optionally with "-all", or "cancel"."""

    def __init__(self, name: str, src_size: int, src_mtime: float, dst_size: int, dst_mtime: float,
                 parent=None):
        super().__init__(parent)
        from .fmt import human_size
        self.setWindowTitle(tr('File exists'))
        self.result_policy = "cancel"
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 18)
        lay.setSpacing(10)
        lay.addWidget(QLabel(tr('<b>{0}</b> already exists.', name), objectName="H2"))
        info = QLabel(tr('Source: {0}, modified {1}<br>Target: {2}, modified {3}', human_size(src_size), _fmt_when(src_mtime), human_size(dst_size), _fmt_when(dst_mtime)))
        info.setObjectName("Muted")
        lay.addWidget(info)
        self.all = QCheckBox(tr('Do this for all remaining files'))
        lay.addWidget(self.all)
        row = QHBoxLayout()
        for label, policy in ((tr('Overwrite'), "overwrite"), (tr('If newer'), "newer"),
                              (tr('Resume'), "resume"), (tr('Skip'), "skip")):
            b = QPushButton(label, objectName="Primary" if policy == "overwrite" else "")
            b.clicked.connect(lambda _=False, p=policy: self._pick(p))
            row.addWidget(b)
        if not (0 < dst_size < src_size):
            row.itemAt(2).widget().setEnabled(False)
        cancel = QPushButton(tr('Cancel'))
        cancel.clicked.connect(self.reject)
        row.addStretch(1)
        row.addWidget(cancel)
        lay.addLayout(row)

    def _pick(self, policy: str) -> None:
        self.result_policy = policy + ("-all" if self.all.isChecked() else "")
        self.accept()


# ======================================================================= permissions
class ChmodDialog(_Base):
    def __init__(self, name: str, mode: int, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr('Permissions of {0}', name))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 18)
        self.boxes: dict[int, QCheckBox] = {}
        grid = QFormLayout()
        bits = statmod.S_IMODE(mode or 0)
        for who, shift in ((tr('Owner'), 6), (tr('Group'), 3), (tr('Others'), 0)):
            w = QWidget()
            r = QHBoxLayout(w)
            r.setContentsMargins(0, 0, 0, 0)
            for label, b in (("read", 4), ("write", 2), ("execute", 1)):
                cb = QCheckBox(label)
                cb.setChecked(bool(bits & (b << shift)))
                cb.toggled.connect(self._sync_octal)
                self.boxes[b << shift] = cb
                r.addWidget(cb)
            grid.addRow(who, w)
        self.octal = QLineEdit(f"{bits:03o}")
        self.octal.setMaxLength(4)
        self.octal.textEdited.connect(self._sync_boxes)
        grid.addRow(tr('Numeric'), self.octal)
        self.recursive = QCheckBox(tr('Apply to everything inside (folders)'))
        lay.addLayout(grid)
        lay.addWidget(self.recursive)
        self._special = bits & 0o7000
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton(tr('Cancel'))
        ok = QPushButton(tr('Apply'), objectName="Primary")
        cancel.clicked.connect(self.reject)
        ok.clicked.connect(self.accept)
        row.addWidget(cancel)
        row.addWidget(ok)
        lay.addLayout(row)

    def mode(self) -> int:
        return self._special | sum(bit for bit, cb in self.boxes.items() if cb.isChecked())

    def _sync_octal(self) -> None:
        self.octal.setText(f"{self.mode():03o}")

    def _sync_boxes(self, text: str) -> None:
        try:
            v = int(text, 8)
        except ValueError:
            return
        self._special = v & 0o7000
        for bit, cb in self.boxes.items():
            cb.blockSignals(True)
            cb.setChecked(bool(v & bit))
            cb.blockSignals(False)


# ======================================================================= site editor
class _Tester(QObject):
    done = Signal(str)


def _tz_from_text(text: str) -> str:
    """'UTC+2', '+2', '+5:30', '-60m', 'auto' -> 'auto' or minutes as text."""
    import re
    t = (text or "").strip().lower().replace(" ", "")
    if t in ("", "auto", "auto-detect", "autodetect"):
        return "auto"
    if t.endswith("m") and t[:-1].lstrip("+-").isdigit():
        return str(int(t[:-1]))
    m = re.fullmatch(r"(?:utc|gmt)?([+-]?)(\d{1,2})(?::?(\d{2}))?", t)
    if not m:
        return "auto"
    mins = int(m.group(2)) * 60 + int(m.group(3) or 0)
    return str(-mins if m.group(1) == "-" else mins)


class SiteDialog(_Base):
    def __init__(self, site: Site | None, groups: list[str], parent=None, sites: list | None = None):
        super().__init__(parent)
        self.site = site.copy() if site else Site()
        self.all_sites = sites or []
        self.setWindowTitle(tr('Edit site') if site else tr('New site'))
        self.setMinimumWidth(600)
        s = self.site
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 18)
        form = QFormLayout()
        form.setVerticalSpacing(9)
        self.name = QLineEdit(s.name, placeholderText=tr('My web server'))
        self.proto = QComboBox()
        for k, v in PROTOCOLS.items():
            self.proto.addItem(v, k)
        self.proto.setCurrentIndex(max(0, self.proto.findData(s.protocol)))
        self.host = QLineEdit(s.host, placeholderText=tr('example.com or 10.0.0.5'))
        self.port = QSpinBox()
        self.port.setRange(0, 65535)
        self.port.setSpecialValueText(tr('default'))
        self.port.setValue(s.port)
        self.port.setFixedWidth(120)
        self.hp_widget = QWidget()
        hp = QHBoxLayout(self.hp_widget)
        hp.setContentsMargins(0, 0, 0, 0)
        hp.addWidget(self.host, 1)
        hp.addWidget(QLabel(tr('Port')))
        hp.addWidget(self.port)
        self.user = QLineEdit(s.username)
        self.auth = QComboBox()
        self.password = QLineEdit(s.password, echoMode=QLineEdit.Password)
        self.key_path = QLineEdit(s.key_path, placeholderText="~/.ssh/id_ed25519")
        browse = QPushButton(tr('Browse…'))
        browse.clicked.connect(self._browse_key)
        kp = QHBoxLayout()
        kp.addWidget(self.key_path, 1)
        kp.addWidget(browse)
        self.key_row = QWidget()
        self.key_row.setLayout(kp)
        kp.setContentsMargins(0, 0, 0, 0)
        self.passphrase = QLineEdit(s.passphrase, echoMode=QLineEdit.Password,
                                    placeholderText=tr('only if the key is encrypted'))
        self.remote_dir = QLineEdit(s.remote_dir, placeholderText=tr('login folder'))
        self.local_dir = QLineEdit(s.local_dir, placeholderText=tr('home folder'))
        self.group = QComboBox(editable=True)
        self.group.addItems([""] + groups)
        self.group.setCurrentText(s.group)
        self.color = QComboBox()
        for col in COLORS:
            self.color.addItem(tr('none') if not col else col, col)
        self.color.setCurrentIndex(max(0, self.color.findData(s.color)))
        self.production = QCheckBox(tr('Production: red tab, extra confirmation before deleting'))
        self.production.setChecked(s.production)
        self.ai_write = QCheckBox(tr('AI assistants may change files here'))
        self.ai_write.setChecked(s.assistant_write)
        self.ai_write.setToolTip(tr("For `blamixfiles mcp`. Without the tick an assistant can only list, search, read and download.\nProduction sites can never be changed by an assistant."))
        self.production.toggled.connect(lambda on: self.ai_write.setEnabled(not on))
        self.ai_write.setEnabled(not s.production)
        self.ai_folders = QPlainTextEdit(s.assistant_folders)
        self.ai_folders.setFixedHeight(48)
        self.ai_folders.setPlaceholderText(tr('all folders'))
        self.ai_folders.setAccessibleName(tr('Folders for assistants'))
        self.ai_folders.setToolTip(tr('Server folders an AI assistant may use, one per line.'))
        self.ai_max = QSpinBox()
        self.ai_max.setRange(0, 100_000)
        self.ai_max.setSuffix(" MB")
        self.ai_max.setSpecialValueText(tr('default (20 MB)'))
        self.ai_max.setValue(s.assistant_max_mb)
        self.ai_max.setAccessibleName(tr('Largest file for assistants'))
        self.passive = QCheckBox(tr('Passive mode (recommended)'))
        self.passive.setChecked(s.ftp_passive)
        self.tz = QComboBox(editable=True)
        self.tz.setToolTip(tr("Only for servers that list files with LIST (old servers): their times are in the server's own time zone. Auto-detect compares with MDTM."))
        self.tz.addItem("Auto-detect", "auto")
        for h in range(-12, 15):
            self.tz.addItem(f"UTC{'+' if h >= 0 else '-'}{abs(h)}", str(h * 60))
        cur = (s.ftp_tz or "auto").strip()
        i = self.tz.findData(cur)
        if i >= 0:
            self.tz.setCurrentIndex(i)
        else:
            self.tz.setEditText(cur)
        self.region = QLineEdit(s.s3_region, placeholderText=tr('e.g. eu-central-1 (empty = provider default)'))
        self.storage = QComboBox()
        self.storage.setEditable(True)
        self.storage.lineEdit().setPlaceholderText(tr('provider default'))
        self.storage.setToolTip(tr("What files you upload are stored as. Files in an archive class (GLACIER, DEEP_ARCHIVE,\nAzure's Archive) can't be downloaded again without restoring them first."))
        self.jump = QComboBox()
        self.jump.addItem(tr('none (connect directly)'), "")
        for other in sorted(self.all_sites, key=lambda x: x.label.lower()):
            if other.id != s.id and other.is_ssh:
                self.jump.addItem(f"{other.label}  ({other.username + '@' if other.username else ''}{other.host})",
                                  other.id)
        self.jump.setCurrentIndex(max(0, self.jump.findData(s.jump_id)))
        self.jump.setToolTip(tr('Reach this server through another SSH site (a bastion / ProxyJump).'))
        kind = s.proxy if s.proxy in ("", "system") else ("socks5" if s.proxy.startswith("socks") else "http")
        self.proxy_kind = QComboBox()
        for label, val in ((tr('none'), ""), (tr("this computer's setting"), "system"), ("SOCKS5", "socks5"),
                           (tr('HTTP (CONNECT)'), "http")):
            self.proxy_kind.addItem(label, val)
        self.proxy_kind.setCurrentIndex(max(0, self.proxy_kind.findData(kind)))
        self.proxy_kind.setAccessibleName(tr('Proxy type'))
        self.proxy_address = QLineEdit("" if kind in ("", "system") else s.proxy.split("://", 1)[-1],
                                       placeholderText="proxy.example.com:1080")
        self.proxy_address.setAccessibleName(tr('Proxy address'))
        self.proxy_row = QWidget()
        row = QHBoxLayout(self.proxy_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.proxy_kind)
        row.addWidget(self.proxy_address, 1)
        self.proxy_login = QWidget()
        row = QHBoxLayout(self.proxy_login)
        row.setContentsMargins(0, 0, 0, 0)
        self.proxy_user = QLineEdit(s.proxy_user, placeholderText=tr('user (if the proxy asks)'))
        self.proxy_user.setAccessibleName(tr('Proxy user name'))
        self.proxy_password = QLineEdit(s.proxy_password, echoMode=QLineEdit.Password, placeholderText="password")
        self.proxy_password.setAccessibleName(tr('Proxy password'))
        row.addWidget(self.proxy_user)
        row.addWidget(self.proxy_password)
        self.proxy_kind.currentIndexChanged.connect(lambda *_: self._proxy_changed())
        self.parallel = QSpinBox()
        self.parallel.setRange(1, 10)
        self.parallel.setValue(s.parallel)
        self.limit_up = QSpinBox()
        self.limit_up.setRange(0, 10_000_000)
        self.limit_up.setSuffix(" KB/s")
        self.limit_up.setSpecialValueText(tr('no limit'))
        self.limit_up.setValue(s.limit_up_kb)
        self.limit_down = QSpinBox()
        self.limit_down.setRange(0, 10_000_000)
        self.limit_down.setSuffix(" KB/s")
        self.limit_down.setSpecialValueText(tr('no limit'))
        self.limit_down.setValue(s.limit_down_kb)
        for w in (self.limit_up, self.limit_down):
            w.setToolTip(tr('Applies to this server only, on top of the limit in the transfer queue.'))
        self.tar = QCheckBox(tr('Send new folders with many small files as one stream'))
        self.tar.setChecked(s.tar_small_files)
        self.tar.setToolTip(tr("Much faster for thousands of small files. Needs a shell and tar on the server.\nUsed only when the folder doesn't exist yet and checksums are off."))
        self.notes = QPlainTextEdit(s.notes)
        self.notes.setFixedHeight(60)
        # cloud drives: the app registration + the browser sign-in
        self.client_id = QLineEdit(s.oauth_client_id, placeholderText=tr('empty = the app id built into this release'))
        self.client_id.setToolTip(tr('Only if you registered your own app with the provider (or this copy has none built in)'))
        self.client_secret = QLineEdit(s.oauth_client_secret, echoMode=QLineEdit.Password,
                                       placeholderText=tr('Google only'))
        self.oauth_token = s.oauth_token
        self.signin_widget = QWidget()
        si = QHBoxLayout(self.signin_widget)
        si.setContentsMargins(0, 0, 0, 0)
        self.signin_btn = QPushButton(icon("globe"), tr(' Sign in…'))
        self.signin_btn.setToolTip(tr("Opens the provider's sign-in page in your browser"))
        self.signin_btn.clicked.connect(self._sign_in)
        self.signin_state = QLabel("")
        si.addWidget(self.signin_btn)
        si.addWidget(self.signin_state, 1)

        form.addRow(tr('Name'), self.name)
        form.addRow(tr('Protocol'), self.proto)
        form.addRow(tr('Host'), self.hp_widget)
        form.addRow(tr('Region'), self.region)
        form.addRow(tr('Storage class'), self.storage)
        form.addRow(tr('Jump host'), self.jump)
        form.addRow(tr('Proxy'), self.proxy_row)
        form.addRow(tr('Proxy login'), self.proxy_login)
        form.addRow(tr('Username'), self.user)
        form.addRow(tr('App / client id'), self.client_id)
        form.addRow(tr('Client secret'), self.client_secret)
        form.addRow(tr('Account'), self.signin_widget)
        form.addRow(tr('Login'), self.auth)
        form.addRow(tr('Password'), self.password)
        form.addRow(tr('Private key'), self.key_row)
        form.addRow(tr('Key passphrase'), self.passphrase)
        form.addRow(tr('Remote folder'), self.remote_dir)
        form.addRow(tr('Local folder'), self.local_dir)
        form.addRow(tr('Group'), self.group)
        form.addRow(tr('Color'), self.color)
        form.addRow("", self.production)
        form.addRow("", self.ai_write)
        form.addRow(tr('Folders for assistants'), self.ai_folders)
        form.addRow(tr('Largest file for assistants'), self.ai_max)
        form.addRow("FTP", self.passive)
        form.addRow(tr('Server time zone'), self.tz)
        form.addRow(tr('Parallel transfers'), self.parallel)
        form.addRow(tr('Upload limit'), self.limit_up)
        form.addRow(tr('Download limit'), self.limit_down)
        form.addRow(tr('Small files'), self.tar)
        form.addRow(tr('Notes'), self.notes)
        self.form = form
        lay.addLayout(form)

        self.test_msg = QLabel()
        self.test_msg.setWordWrap(True)
        self.test_msg.setObjectName("Muted")
        lay.addWidget(self.test_msg)
        row = QHBoxLayout()
        self.test_btn = QPushButton(tr('Test connection'))
        self.test_btn.clicked.connect(self._test)
        row.addWidget(self.test_btn)
        row.addStretch(1)
        cancel = QPushButton(tr('Cancel'))
        save = QPushButton(tr('Save'), objectName="Primary")
        save.setDefault(True)
        cancel.clicked.connect(self.reject)
        save.clicked.connect(self._save)
        row.addWidget(cancel)
        row.addWidget(save)
        lay.addLayout(row)

        self.proto.currentIndexChanged.connect(self._proto_changed)
        self.auth.currentIndexChanged.connect(self._auth_changed)
        self._proto_changed(keep_auth=s.auth)
        self._tester = _Tester()
        self._tester.done.connect(self._tested)

    def _label(self, field, text: str) -> None:
        lbl = self.form.labelForField(field)
        if lbl is not None:
            lbl.setText(text)

    def _proto_changed(self, *_a, keep_auth: str | None = None) -> None:
        proto = self.proto.currentData()
        ssh_ = proto in ("sftp", "scp")
        s3 = proto in ("s3", "gcs")
        azure = proto == "azure"
        chosen = self.storage.currentText() if self.storage.count() else self.site.s3_storage_class
        self.storage.clear()
        self.storage.addItems(["", *STORAGE_CLASSES.get(proto, ())])
        self.storage.setCurrentText(chosen)
        dav = proto in ("webdav", "webdavs")
        smb = proto == "smb"
        cloud = proto in ("gdrive", "dropbox", "onedrive")
        cur = keep_auth or self.auth.currentData()
        self.auth.blockSignals(True)
        self.auth.clear()
        if ssh_:
            opts = [(tr('Password'), "password"), (tr('Private key'), "key"), (tr('SSH agent / default keys'), "agent"),
                    (tr('Ask for the password each time'), "ask")]
        elif s3 or azure or dav or smb:
            opts = [(tr('Keys / password') if s3 or azure else tr('Password'), "password"), (tr('Ask each time'), "ask")]
        elif cloud:
            opts = [(tr('Sign in with the browser'), "oauth")]
        else:
            opts = [(tr('Password'), "password"), (tr('Anonymous'), "anonymous"), (tr('Ask for the password each time'), "ask")]
        for label, val in opts:
            self.auth.addItem(label, val)
        self.auth.setCurrentIndex(max(0, self.auth.findData(cur)))
        self.auth.blockSignals(False)
        self.port.setSpecialValueText(tr('default ({0})', DEFAULT_PORTS.get(proto, 22)))
        self.form.setRowVisible(self.passive, proto.startswith("ftp"))
        self.form.setRowVisible(self.tz, proto.startswith("ftp"))
        self.form.setRowVisible(self.region, s3)
        self.form.setRowVisible(self.storage, s3 or azure)
        self.form.setRowVisible(self.jump, ssh_ and self.jump.count() > 1)
        self.form.setRowVisible(self.tar, ssh_)
        self.form.setRowVisible(self.proxy_row, not smb)
        self._proxy_changed()
        for w in (self.client_id, self.signin_widget):
            self.form.setRowVisible(w, cloud)
        self.form.setRowVisible(self.client_secret, proto == "gdrive")
        self.form.setRowVisible(self.hp_widget, not cloud)
        self.form.setRowVisible(self.auth, not cloud)
        self._signin_label()
        self._label(self.hp_widget, tr('Endpoint') if s3 or azure else tr('Host'))
        self._label(self.user, tr('Account name') if azure else tr('Access key') if s3 else tr('Username'))
        self._label(self.password, tr('Key or SAS token') if azure else tr('Secret key') if s3 else
                    (tr('App password') if dav else tr('Password')))
        self._label(self.remote_dir, tr('Container / folder') if azure else tr('Bucket / folder') if s3 else
                    (tr('WebDAV path') if dav else (tr('Share / folder') if smb else tr('Remote folder'))))
        if cloud:
            self._label(self.user, tr('Label (optional)'))
        self.host.setPlaceholderText(
            tr('empty = ACCOUNT.blob.core.windows.net') if azure else
            tr('empty = storage.googleapis.com') if proto == "gcs" else
            tr('s3.amazonaws.com, s3.eu-central-003.backblazeb2.com, http://minio.lan:9000 …') if s3 else
            "cloud.example.com" if dav else tr('nas.local, fileserver or 10.0.0.5') if smb else tr('example.com or 10.0.0.5'))
        self.remote_dir.setPlaceholderText(
            tr('my-container/backups (empty = list all containers)') if azure else
            tr('my-bucket/backups (empty = list all buckets)') if s3 else
            tr('Nextcloud: /remote.php/dav/files/USERNAME') if dav else
            tr('/Public or /Share/folder (the share is required)') if smb else
            tr('/ (the whole drive) or /Folder') if cloud else tr('login folder'))
        if smb:
            self.user.setPlaceholderText(tr('user, DOMAIN\\user or user@domain'))
        self._auth_changed()

    def _proxy_changed(self) -> None:
        kind = self.proxy_kind.currentData()
        self.proxy_address.setVisible(kind not in ("", "system"))
        self.form.setRowVisible(self.proxy_login, bool(kind) and self.proto.currentData() != "smb")

    def _auth_changed(self, *_a) -> None:
        a = self.auth.currentData()
        self.form.setRowVisible(self.password, a == "password")
        self.form.setRowVisible(self.key_row, a == "key")
        self.form.setRowVisible(self.passphrase, a == "key")
        self.form.setRowVisible(self.user, a != "anonymous")

    # ---- cloud sign-in
    def _signin_label(self) -> None:
        if self.oauth_token:
            self.signin_state.setText(tr("<span style='color:{0}'>Signed in</span>", C['ok']))
        else:
            self.signin_state.setText(tr("<span style='color:{0}'>Not signed in yet</span>", C['muted']))

    def _sign_in(self) -> None:
        import json
        import threading

        from ..core import oauth
        from .bridge import on_ui
        proto = self.proto.currentData()
        probe = self._collect()
        try:
            cid, secret = oauth.client_for(probe)
        except oauth.OAuthError as e:
            QMessageBox.warning(self, tr('Sign in'), str(e))
            return
        self.signin_btn.setEnabled(False)
        self.signin_state.setText(tr('Waiting for the browser … (finish signing in there)'))

        def work() -> None:
            try:
                token = oauth.authorize(proto, cid, secret, proxy_url=oauth.token_proxy(probe))
                on_ui(lambda: self._signed_in(json.dumps(token), ""))
            except (oauth.OAuthError, BackendError) as e:
                on_ui(lambda m=str(e): self._signed_in("", m))
        threading.Thread(target=work, daemon=True, name="oauth").start()

    def _signed_in(self, token: str, err: str) -> None:
        self.signin_btn.setEnabled(True)
        if token:
            self.oauth_token = token
            self._signin_label()
        else:
            self.signin_state.setText(f"<span style='color:{C['danger']}'>{err}</span>")

    def _browse_key(self) -> None:
        import os
        path, _ = QFileDialog.getOpenFileName(self, tr('Private key'), os.path.expanduser("~/.ssh"))
        if path:
            self.key_path.setText(path)

    def _collect(self) -> Site:
        s = self.site.copy()
        s.name = self.name.text().strip()
        s.protocol = self.proto.currentData()
        s.host = self.host.text().strip()
        s.port = self.port.value()
        s.username = self.user.text().strip()
        s.auth = self.auth.currentData()
        s.password = self.password.text() if s.auth == "password" else ""
        s.key_path = self.key_path.text().strip()
        s.passphrase = self.passphrase.text()
        s.remote_dir = self.remote_dir.text().strip()
        s.local_dir = self.local_dir.text().strip()
        s.group = self.group.currentText().strip("/ ")
        s.color = self.color.currentData() or ""
        s.production = self.production.isChecked()
        s.assistant_write = self.ai_write.isChecked() and not s.production
        s.assistant_folders = self.ai_folders.toPlainText().strip()
        s.assistant_max_mb = self.ai_max.value()
        s.ftp_passive = self.passive.isChecked()
        s.ftp_tz = self._tz_value()
        s.s3_region = self.region.text().strip()
        s.s3_storage_class = self.storage.currentText().strip().upper() if s.protocol in STORAGE_CLASSES else ""
        s.jump_id = (self.jump.currentData() or "") if s.is_ssh else ""
        s.parallel = self.parallel.value()
        s.limit_up_kb = self.limit_up.value()
        s.limit_down_kb = self.limit_down.value()
        s.tar_small_files = s.is_ssh and self.tar.isChecked()
        s.oauth_client_id = self.client_id.text().strip()
        s.oauth_client_secret = self.client_secret.text().strip()
        s.oauth_token = self.oauth_token
        kind, address = self.proxy_kind.currentData(), self.proxy_address.text().strip()
        if s.protocol == "smb" or (kind not in ("", "system") and not address):
            kind = ""
        s.proxy = kind if kind in ("", "system") else f"{kind}://{address.split('://', 1)[-1]}"
        s.proxy_user = self.proxy_user.text().strip() if s.proxy else ""
        s.proxy_password = self.proxy_password.text() if s.proxy else ""
        if s.is_cloud:
            s.auth = "oauth"
        s.notes = self.notes.toPlainText()
        return s

    def _tz_value(self) -> str:
        i = self.tz.currentIndex()
        if i >= 0 and self.tz.itemText(i) == self.tz.currentText():
            return self.tz.itemData(i)
        return _tz_from_text(self.tz.currentText())

    def _save(self) -> None:
        s = self._collect()
        if not s.host and not s.is_cloud and s.protocol not in OPTIONAL_HOST:
            self.test_msg.setText(tr('Enter a host name.'))
            return
        kind = self.proxy_kind.currentData()
        if kind in ("socks5", "http") and s.protocol != "smb":
            try:                      # never save "a proxy" that would quietly connect directly
                proxy.parse(s.proxy or "?")
            except BackendError as e:
                self.test_msg.setText(str(e) if s.proxy else tr("Enter the proxy's address, as host:port."))
                return
        if s.is_cloud and not s.name:
            s.name = PROTOCOLS[s.protocol]
        self.site = s
        self.accept()

    def _test(self) -> None:
        s = self._collect()
        if not s.host and s.protocol not in OPTIONAL_HOST:
            self.test_msg.setText(tr('Enter a host name.'))
            return
        self.test_btn.setEnabled(False)
        self.test_msg.setText(tr('Connecting …'))

        def run():
            from ..core import ssh
            from ..core.backends import make_backend
            from ..core.backends.ftp import UntrustedCertificate
            from ..core.errors import friendly
            try:
                if s.is_ssh and s.protocol == "sftp":
                    msg = ssh.test_connection(s)
                else:
                    b = make_backend(s)
                    try:
                        b.connect()
                        b.close()
                        msg = ""
                    except UntrustedCertificate as e:
                        msg = tr("OK. Self-signed certificate ({0}); you'll be asked to trust it.", e.reason)
                    except ssh.UnknownHostKey as e:
                        msg = (tr("OK. Host key not yet trusted ({0} {1}); you'll be asked on first connect.", e.key.get_name(), ssh.fingerprint(e.key)))
            except Exception as e:  # noqa: BLE001
                msg = friendly(e)
            self._tester.done.emit(msg)
        threading.Thread(target=run, daemon=True).start()

    def _tested(self, msg: str) -> None:
        self.test_btn.setEnabled(True)
        ok = not msg or msg.startswith("OK")
        self.test_msg.setText(("✔ " + (msg or tr('Connected successfully.'))) if ok else "✖ " + msg)
        self.test_msg.setStyleSheet(f"color:{C['ok'] if ok else C['danger']};")


# ======================================================================= about
def open_url(url: str) -> None:
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QDesktopServices
    QDesktopServices.openUrl(QUrl(url))


def _logo(name: str, height: int, widget) -> QLabel | None:
    """A crisp (HiDPI-aware) image label from assets/, or None if the file is missing."""
    from PySide6.QtGui import QPixmap
    from ..paths import assets_dir
    pm = QPixmap(str(assets_dir() / name))
    if pm.isNull():
        return None
    dpr = widget.devicePixelRatioF()
    pm = pm.scaledToHeight(int(height * dpr), Qt.SmoothTransformation)
    pm.setDevicePixelRatio(dpr)
    lbl = QLabel()
    lbl.setPixmap(pm)
    return lbl


class AboutDialog(_Base):
    def __init__(self, parent=None):
        super().__init__(parent)
        from .. import __version__, links
        self.setWindowTitle(tr('About BlamixFiles'))
        self.setFixedWidth(480)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 24, 28, 20)
        lay.setSpacing(10)
        head = QHBoxLayout()
        head.setSpacing(12)
        logo = _logo("app.png", 44, self)
        if logo:
            head.addWidget(logo)
        name = QVBoxLayout()
        name.setSpacing(0)
        name.addWidget(QLabel("BlamixFiles", objectName="H1"))
        name.addWidget(QLabel(tr('Version {0}', __version__), objectName="Muted"))
        head.addLayout(name, 1)
        lay.addLayout(head)
        lay.addWidget(QLabel(tr('File transfer client for SFTP, SCP, FTP/FTPS, WebDAV and S3, with a built-in editor, compare & sync and an encrypted vault.'), wordWrap=True))
        lay.addWidget(QLabel(tr('Free and open source (MIT). No ads, no bundled installers, no tracking, no paid tier.'), objectName="Muted", wordWrap=True))

        a = C["accent"]
        lk = QLabel(tr("<a style='color:{0}' href='{1}'>GitHub</a> &nbsp;·&nbsp; <a style='color:{2}' href='{3}'>Release notes</a> &nbsp;·&nbsp; <a style='color:{4}' href='{5}'>Report a problem</a>", a, links.REPO_URL, a, links.RELEASES_URL, a, links.ISSUES_URL))
        lk.setOpenExternalLinks(True)
        lk.setWordWrap(True)
        lay.addWidget(lk)

        lay.addSpacing(6)
        box = QFrame(objectName="SupportBox")
        box.setStyleSheet(f"#SupportBox {{ background:{C['surface']}; border:1px solid {C['border']};"
                          " border-radius:12px; }")
        bl = QVBoxLayout(box)
        bl.setContentsMargins(16, 12, 16, 14)
        bl.setSpacing(10)
        bl.addWidget(QLabel(tr('If BlamixFiles saves you time, you can buy me a coffee. Thanks!'), wordWrap=True))
        row = QHBoxLayout()
        coffee = QPushButton(icon("coffee", C["on_accent"]), tr(' Buy me a coffee'), objectName="Primary")
        coffee.clicked.connect(lambda: open_url(links.KOFI_URL))
        sponsor = QPushButton(icon("heart", C["muted"]), tr(' Sponsor on GitHub'))
        sponsor.clicked.connect(lambda: open_url(links.SPONSOR_URL))
        row.addWidget(coffee)
        row.addWidget(sponsor)
        row.addStretch(1)
        bl.addLayout(row)
        lay.addWidget(box)

        # made by: a quiet credit - the logo, and under it the link (both open the company site)
        lay.addSpacing(6)
        brand = _logo("blamixology.png", 34, self)
        if brand:
            brand.setCursor(Qt.PointingHandCursor)
            brand.setToolTip(links.COMPANY_URL)
            brand.mousePressEvent = lambda _e: open_url(links.COMPANY_URL)
            lay.addWidget(brand)
        made = QLabel(tr("<span style='color:{0}'>Made by:</span> <a style='color:{1}' href='{2}'>blamixology.ro</a>", C['muted'], a, links.COMPANY_URL))
        made.setOpenExternalLinks(True)
        lay.addWidget(made)

        row = QHBoxLayout()
        row.addStretch(1)
        close = QPushButton(tr('Close'))
        close.setDefault(True)
        close.clicked.connect(self.accept)
        row.addWidget(close)
        lay.addSpacing(4)
        lay.addLayout(row)


# ======================================================================= transfer log
class TransferLogDialog(_Base):
    """The latest finished transfers (newest first), from the plain-text log file."""

    def __init__(self, path, parent=None):
        super().__init__(parent)
        from ..core.engine import read_log
        self._path = path
        self._read = read_log
        self.setWindowTitle(tr('Transfer log'))
        self.resize(900, 460)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.addWidget(QLabel(tr('Finished transfers'), objectName="H2"))
        lay.addWidget(QLabel(f"{path}", objectName="Hint"))
        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setLineWrapMode(QPlainTextEdit.NoWrap)
        lay.addWidget(self.view, 1)
        row = QHBoxLayout()
        refresh = QPushButton(icon("refresh"), tr(' Refresh'))
        refresh.clicked.connect(self.reload)
        open_btn = QPushButton(icon("file"), tr(' Open the file'))
        open_btn.clicked.connect(self._open)
        close = QPushButton(tr('Close'), objectName="Primary")
        close.clicked.connect(self.accept)
        row.addWidget(refresh)
        row.addWidget(open_btn)
        row.addStretch(1)
        row.addWidget(close)
        lay.addLayout(row)
        self.reload()

    def reload(self) -> None:
        lines = self._read(self._path, 500)
        out = []
        for ln in reversed(lines):
            c = ln.split("\t") + [""] * 9
            mark = {"done": "✔", "failed": "✖", "skipped": "·", "cancelled": "–"}.get(c[1], " ")
            arrow = "→" if c[2] == "upload" else "←"
            what = c[4] if c[2] == "upload" else c[5]
            out.append(f"{c[0]}  {mark} {c[3]} {arrow} {what}  {c[6]} B" + (f"   {c[8]}" if c[8] else ""))
        self.view.setPlainText("\n".join(out) if out else tr('Nothing transferred yet.'))

    def _open(self) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._path)))
