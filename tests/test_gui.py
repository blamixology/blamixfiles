"""End-to-end through the real window (offscreen): connect, browse, upload, edit + save."""
from __future__ import annotations

import os
import time

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from blamixfiles.core import engine as E  # noqa: E402
from blamixfiles.models import Site, Store  # noqa: E402
from blamixfiles.settings import Settings  # noqa: E402
from blamixfiles.vault import Vault  # noqa: E402
from servers import PASSWORD, USER, FTPTestServer, SFTPTestServer  # noqa: E402


@pytest.fixture(scope="module")
def app():
    a = QApplication.instance() or QApplication([])
    from blamixfiles.ui.bridge import init_bridge
    from blamixfiles.ui.theme import apply_palette
    init_bridge()
    apply_palette(a)
    return a


def wait(app, cond, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    import blamixfiles.ui.dialogs as D
    monkeypatch.setattr(D, "ask_host_key", lambda *a: True)        # trust the test server
    monkeypatch.setattr(D, "ask_certificate", lambda *a: True)
    from blamixfiles.ui.main_window import MainWindow
    store = Store(Vault.create(tmp_path / "v.bfv", "pw", n_log2=10), {})
    win = MainWindow(store, Settings())
    win.engine.policy = "overwrite"
    win.resize(1400, 860)
    win.show()
    yield win
    win.engine.cancel()
    for t in win.site_tabs():
        t.close()
    win.engine.shutdown()
    win.hide()


@pytest.mark.parametrize("proto", ["sftp", "ftps"])
def test_browse_upload_edit_save(app, window, tmp_path, proto):
    root = tmp_path / "srv"
    root.mkdir()
    (root / "etc").mkdir()
    (root / "etc" / "nginx.conf").write_bytes(b"server {\r\n    listen 80;\r\n}\r\n")
    local = tmp_path / "home"
    local.mkdir()
    (local / "index.html").write_text("<h1>hi</h1>\n")
    Server = SFTPTestServer if proto == "sftp" else FTPTestServer
    kw = {} if proto == "sftp" else {"tls": True, "certdir": tmp_path}
    with Server(root, **kw) as srv:
        site = Site(name="test", protocol=proto, host="127.0.0.1", port=srv.port,
                    username=USER, password=PASSWORD, local_dir=str(local), production=True)
        window.store.upsert(site)
        window.reload_sites()
        window.open_site(window.store.sites[site.id])
        tab = window.site_tabs()[0]
        assert wait(app, lambda: tab.remote.path and tab.remote.entries), tab.remote.status.text()
        assert {e.name for e in tab.remote.entries} == {"etc"}
        assert wait(app, lambda: tab.local.entries)

        # upload by "dropping" the local file on the remote pane
        tab.remote.open_dir("/etc")
        assert wait(app, lambda: tab.remote.path == "/etc" and tab.remote.entries)
        tab.transfer([e for e in tab.local.entries if e.name == "index.html"], tab.local, "")
        assert wait(app, lambda: (root / "etc" / "index.html").exists() and window.engine.pending() == 0)
        assert wait(app, lambda: any(e.name == "index.html" for e in tab.remote.entries)), "pane refreshed"

        # edit nginx.conf in the built-in editor and save it back
        conf = next(e for e in tab.remote.entries if e.name == "nginx.conf")
        window.open_editor(tab.remote_session, conf)
        from blamixfiles.ui.editor import EditorTab
        ed = window.tabs.currentWidget()
        assert isinstance(ed, EditorTab)
        assert wait(app, lambda: ed.loaded)
        assert ed.lexer_name.lower().startswith("nginx")
        assert "CRLF" in ed.status.text()
        new = ed.ed.toPlainText().replace("80", "8080")
        ed.ed.selectAll()
        ed.ed.insertPlainText(new)              # like typing (setPlainText resets "modified")
        assert ed.dirty and ed.tab_title().startswith("•")
        if proto == "sftp":
            window.grab().save(str(tmp_path.parent / f"shot-editor-{proto}.png"))
        ed.save()
        assert wait(app, lambda: not ed.dirty)
        assert (root / "etc" / "nginx.conf").read_bytes() == b"server {\r\n    listen 8080;\r\n}\r\n"

        # someone else changes it -> conflict is detected (answer Cancel)
        (root / "etc" / "nginx.conf").write_bytes(b"server {\r\n    listen 9090;\r\n}\r\n")
        from PySide6.QtWidgets import QMessageBox
        asked = []
        orig = QMessageBox.exec

        def fake_exec(box):
            asked.append(box.text())
            return 0
        QMessageBox.exec = fake_exec
        try:
            ed.ed.insertPlainText("# note\n")
            ed.save()
            assert wait(app, lambda: asked and not ed._saving)
        finally:
            QMessageBox.exec = orig
        assert "changed by someone else" in asked[0]
        assert b"9090" in (root / "etc" / "nginx.conf").read_bytes()
        ed.ed.document().setModified(False)
        if proto == "sftp":
            window.tabs.setCurrentIndex(window.tabs.indexOf(tab))
            wait(app, lambda: False, 0.3)
            window.grab().save(str(tmp_path.parent / f"shot-browser-{proto}.png"))
        assert all(j.status == E.DONE for j in window.engine.jobs)


def test_saved_queue_offered_on_start_and_speed_menu(app, tmp_path, monkeypatch):
    """Transfers left over from last time come back paused with a Resume banner."""
    import blamixfiles.ui.dialogs as D
    monkeypatch.setattr(D, "ask_host_key", lambda *a: True)
    from blamixfiles.core.queue_store import QueueStore
    from blamixfiles.paths import data_dir
    from blamixfiles.ui.main_window import MainWindow
    root = tmp_path / "srv"
    root.mkdir()
    src = tmp_path / "left-over.txt"
    src.write_text("from last session")
    with SFTPTestServer(root) as srv:
        store = Store(Vault.create(tmp_path / "v.bfv", "pw", n_log2=10), {})
        site = Site(name="srv", protocol="sftp", host="127.0.0.1", port=srv.port,
                    username=USER, password=PASSWORD)
        store.upsert(site)
        qs = QueueStore(data_dir() / "queue.db")
        qs.sync(E.Job("upload", site, str(src), "/left-over.txt", size=17, status=E.RUNNING))
        qs.close()

        win = MainWindow(store, Settings())
        win.show()
        try:
            assert win.engine.paused and win.queue.banner.isVisibleTo(win)
            assert "1 transfer" in win.queue.banner_text.text()
            assert not (root / "left-over.txt").exists()
            win.queue._resume_restored()          # the "Resume" button
            # no tab was open for the site: the connector opens one and connects
            assert wait(app, lambda: (root / "left-over.txt").exists() and win.engine.pending() == 0, 20)
            assert (root / "left-over.txt").read_text() == "from last session"
            assert len(win.site_tabs()) == 1

            win.queue.set_limit("upload", 512)
            assert win.engine.limits["upload"].rate == 512 * 1024
            assert "512 KB/s" in win.queue.speed_btn.toolTip()
            assert Settings()["limit_up_kb"] == 512            # remembered
        finally:
            for t in win.site_tabs():
                t.close()
            win.engine.shutdown()
            win.hide()


def test_sync_dialog_preview_apply_and_profile(app, window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QInputDialog, QMessageBox

    from blamixfiles.ui.sync_dialog import SyncDialog
    root = tmp_path / "srv"
    (root / "www").mkdir(parents=True)
    (root / "www" / "stale.html").write_text("old")
    local = tmp_path / "site"
    (local / "css").mkdir(parents=True)
    (local / "index.html").write_text("<h1>new</h1>")
    (local / "css" / "app.css").write_text("body{}")
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port,
                    username=USER, password=PASSWORD, local_dir=str(local), remote_dir="/www",
                    production=True)
        window.store.upsert(site)
        window.open_site(window.store.sites[site.id])
        tab = window.site_tabs()[0]
        assert wait(app, lambda: tab.remote.path == "/www" and tab.local.path == str(local))

        dlg = SyncDialog(window, tab)
        dlg.mirror.setChecked(True)
        dlg.run_compare()
        assert wait(app, lambda: dlg.plan is not None), dlg.summary.text()
        rows = {dlg.tree.topLevelItem(i).text(1): dlg.tree.topLevelItem(i).text(0)
                for i in range(dlg.tree.topLevelItemCount())}
        assert rows == {"index.html": "Upload", "css/": "Create folder on server",
                        "css/app.css": "Upload", "stale.html": "Delete on server"}
        assert "delete on server" in dlg.summary.text()

        warned = []
        monkeypatch.setattr(QMessageBox, "warning",
                            staticmethod(lambda *a, **k: warned.append(a[2]) or QMessageBox.Yes))
        dlg.apply()
        assert wait(app, lambda: (root / "www" / "css" / "app.css").exists() and window.engine.pending() == 0)
        assert "PRODUCTION" in warned[0] and "stale.html" in warned[0]
        assert wait(app, lambda: not (root / "www" / "stale.html").exists())      # deleted afterwards

        # save as a profile, then run it again from the Sync menu: nothing left to do
        monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("Deploy web", True)))
        dlg.save_profile()
        assert window.store.find_profile("deploy web")["options"]["mirror"] is True
        assert any("Deploy web" in a.text() for a in window.sync_menu.actions())
        from blamixfiles.core.sync import SyncProfile
        again = SyncDialog(window, tab, SyncProfile.from_dict(window.store.find_profile("Deploy web")),
                           auto_compare=True)
        assert wait(app, lambda: again.plan is not None)
        assert again.plan.actions == [] and "Nothing to do" in again.summary.text()
        if True:
            again.show()
            dlg.show()
            wait(app, lambda: False, 0.2)
            dlg.grab().save(str(tmp_path.parent / "shot-sync.png"))


def test_folder_tree_drag_out_keepalive_and_restore(app, tmp_path, monkeypatch):
    import blamixfiles.ui.dialogs as D
    monkeypatch.setattr(D, "ask_host_key", lambda *a: True)
    monkeypatch.setattr(D, "ask_certificate", lambda *a: True)
    from blamixfiles.ui.file_pane import LazyRemoteFiles
    from blamixfiles.ui.main_window import MainWindow
    root = tmp_path / "srv"
    (root / "var" / "www" / "assets").mkdir(parents=True)
    (root / "var" / "log").mkdir()
    (root / "var" / "www" / "index.html").write_text("<h1>x</h1>")
    (root / "var" / "www" / "assets" / "a.css").write_text("a{}")
    vault = Vault.create(tmp_path / "v.bfv", "pw", n_log2=10)
    with FTPTestServer(root, tls=True, certdir=tmp_path) as srv:
        store = Store(vault, {})
        site = Site(name="ftp", protocol="ftps", host="127.0.0.1", port=srv.port, username=USER,
                    password=PASSWORD, remote_dir="/var/www", local_dir=str(tmp_path))
        store.upsert(site)
        win = MainWindow(store, Settings())
        win.show()
        win.open_site(store.sites[site.id])
        tab = win.site_tabs()[0]
        assert wait(app, lambda: tab.remote.path == "/var/www" and tab.remote.entries)

        # the tree shows /var/www selected with its subfolder, built from the listing
        cur = tab.remote.folders.currentItem()
        assert cur.data(0, Qt.UserRole) == "/var/www"
        assert [cur.child(i).text(0) for i in range(cur.childCount())] == ["assets"]
        # expanding /var lists its siblings lazily; clicking one navigates
        var = cur.parent()
        var.setData(0, Qt.UserRole + 1, False)
        tab.remote.folders._expanded(var)
        assert wait(app, lambda: var.childCount() == 2)
        tab.remote.folders.navigate.emit("/var/log")
        assert wait(app, lambda: tab.remote.path == "/var/log")
        tab.remote.open_dir("/var/www")
        assert wait(app, lambda: tab.remote.path == "/var/www" and tab.remote.entries)

        # dropping on the desktop: files are downloaded when the OS asks for them
        entries = [e for e in tab.remote.entries]
        md = LazyRemoteFiles(tab.remote, entries)
        assert md.hasFormat("text/uri-list")
        urls = md.urls()
        got = {os.path.basename(u.toLocalFile()) for u in urls}
        assert got == {"index.html", "assets"}
        local = [u.toLocalFile() for u in urls]
        assert open(next(p for p in local if p.endswith("index.html"))).read() == "<h1>x</h1>"
        assert os.path.exists(os.path.join(next(p for p in local if p.endswith("assets")), "a.css"))

        # keep-alive pokes an idle FTP login
        sent = []
        b = tab.remote_session.backend
        orig = b.keepalive
        monkeypatch.setattr(b, "keepalive", lambda: (sent.append(1), orig()))
        tab.remote_session.keepalive()
        assert wait(app, lambda: sent)

        # close -> the tab and its folder come back next time
        win.close()
        assert Settings()["open_tabs"][0]["remote"] == "/var/www"
        win2 = MainWindow(Store(vault, {"sites": [vars(store.sites[site.id])]}), Settings())
        win2.show()
        win2.restore_tabs()
        t2 = win2.site_tabs()[0]
        assert wait(app, lambda: t2.remote.path == "/var/www")
        for t in win2.site_tabs():
            t.close()
        win2.engine.shutdown()
        win2.hide()


def test_bookmarks_and_command_palette(app, window, tmp_path, monkeypatch):
    from blamixfiles.ui import palette as P
    root = tmp_path / "srv"
    (root / "var" / "www").mkdir(parents=True)
    (root / "etc").mkdir()
    with SFTPTestServer(root) as srv:
        site = Site(name="web-01", protocol="sftp", host="127.0.0.1", port=srv.port,
                    username=USER, password=PASSWORD, remote_dir="/etc")
        window.store.upsert(site)
        window.open_site(window.store.sites[site.id])
        tab = window.site_tabs()[0]
        assert wait(app, lambda: tab.remote.path == "/etc")
        tab.remote.open_dir("/var/www")
        assert wait(app, lambda: tab.remote.path == "/var/www")

        # bookmark /var/www from the pane's star menu
        tab.remote._fill_bookmarks()
        add = next(a for a in tab.remote.bm_menu.actions() if a.text().startswith("Bookmark"))
        add.trigger()
        assert window.store.bookmarks == [{"site_id": site.id, "path": "/var/www", "name": "www"}]
        tab.remote.open_dir("/etc")
        assert wait(app, lambda: tab.remote.path == "/etc")

        # Ctrl+K: type "www", Enter -> back in /var/www
        seen = {}

        class Capture(P.CommandPalette):
            def exec(self):
                seen["p"] = self
                self.q.setText("www")
                self._run()
                return 1
        monkeypatch.setattr(P, "CommandPalette", Capture)
        window.show_palette()
        titles = [seen["p"].list.item(i).text() for i in range(seen["p"].list.count())]
        assert titles and titles[0].startswith("/var/www")
        assert wait(app, lambda: tab.remote.path == "/var/www")

        # actions and sites are searchable too
        class Look(P.CommandPalette):
            def exec(self):
                seen["q"] = self
                return 0
        monkeypatch.setattr(P, "CommandPalette", Look)
        window.show_palette()
        pal = seen["q"]
        pal.q.setText("web-0")
        assert pal.list.item(0).text().startswith("web-01")
        pal.q.setText("sftp://me@host.example")
        assert pal.list.item(0).text().startswith("Quick connect")


def test_watch_folder_uploads_changes(app, window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    root = tmp_path / "srv"
    (root / "www").mkdir(parents=True)
    local = tmp_path / "site"
    local.mkdir()
    (local / "index.html").write_text("v1")
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port,
                    username=USER, password=PASSWORD, local_dir=str(local), remote_dir="/www")
        window.store.upsert(site)
        window.open_site(window.store.sites[site.id])
        tab = window.site_tabs()[0]
        assert wait(app, lambda: tab.remote.path == "/www" and tab.remote_session.backend is not None)
        asked = []
        monkeypatch.setattr(QMessageBox, "exec", lambda self: asked.append(self.text()) or QMessageBox.Yes)
        tab.watch_btn.setChecked(True)
        assert tab.watcher is not None and asked and "not</b> deleted" in asked[0]
        assert not tab.watch_bar.isHidden()
        tab.watcher.interval, tab.watcher.settle = 0.1, 0.2
        (local / "index.html").write_text("v2, edited")
        up = root / "www" / "index.html"
        assert wait(app, lambda: up.exists() and up.read_text() == "v2, edited", 15)
        assert wait(app, lambda: "1 uploaded" in tab.watch_text.text())
        assert wait(app, lambda: any(e.name == "index.html" for e in tab.remote.entries)), "pane refreshed"
        window.grab().save(str(tmp_path.parent / "shot-watch.png"))
        tab.watch_btn.setChecked(False)
        assert tab.watcher is None and tab.watch_bar.isHidden()


def test_gui_edit_in_other_app_uploads_and_detects_conflicts(app, window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    import blamixfiles.ui.external as X
    root = tmp_path / "srv"
    (root / "www").mkdir(parents=True)
    (root / "www" / "app.js").write_text("console.log(1)\n")
    launched = []
    monkeypatch.setattr(X, "launch", lambda program, path: launched.append(path))
    answers = []
    monkeypatch.setattr(QMessageBox, "exec", lambda self: answers.pop(0) if answers else QMessageBox.Yes)
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port, username=USER,
                    password=PASSWORD, remote_dir="/www")
        window.store.upsert(site)
        window.open_site(window.store.sites[site.id])
        tab = window.site_tabs()[0]
        assert wait(app, lambda: tab.remote.path == "/www" and tab.remote.entries)
        entry = next(e for e in tab.remote.entries if e.name == "app.js")
        window.edit_external(entry, tab.remote)
        assert wait(app, lambda: launched), "opened in the other app"
        local = launched[0]
        assert open(local).read() == "console.log(1)\n"
        ext = window.external
        ext.edits.settle = 0.2
        assert window.external_btn.isVisibleTo(window) and "1 file" in window.external_btn.text()

        # saved in the other app -> asked -> uploaded
        open(local, "w").write("console.log(2)\n")
        answers[:] = [QMessageBox.Yes]
        assert wait(app, lambda: (root / "www" / "app.js").read_text() == "console.log(2)\n", 10)
        e = ext.edits.edits[0]
        assert wait(app, lambda: e.uploads == 1)

        # someone changes the server copy, then we save again -> conflict -> keep theirs
        time.sleep(1.1)
        (root / "www" / "app.js").write_text("console.log('theirs')\n")
        open(local, "w").write("console.log(3)\n")
        answers[:] = [QMessageBox.Yes, QMessageBox.Cancel]          # upload? yes. overwrite? no
        assert wait(app, lambda: not answers and id(e) not in ext._busy, 10)
        time.sleep(0.3)
        assert (root / "www" / "app.js").read_text() == "console.log('theirs')\n"

        # next save: no conflict any more (their version is the base) -> uploaded
        open(local, "w").write("console.log(4)\n")
        answers[:] = [QMessageBox.Yes]
        assert wait(app, lambda: (root / "www" / "app.js").read_text() == "console.log(4)\n", 10)
        ext.stop(e)
        assert not window.external_btn.isVisibleTo(window)


# ------------------------------------------------------------------ 1.0 features
def test_controls_have_accessible_names(app, tmp_path):
    """Every button / search box in the window and in the site dialog can be named by a screen reader."""
    from PySide6.QtWidgets import QAbstractButton, QLineEdit

    from blamixfiles.ui.dialogs import SiteDialog
    from blamixfiles.ui.main_window import MainWindow
    store = Store(Vault.create(tmp_path / "v.bfv", "pw", n_log2=10), {})
    site = Site(name="web", protocol="ftp", host="127.0.0.1", username=USER, password=PASSWORD, local_dir=str(tmp_path))
    store.upsert(site)
    win = MainWindow(store, Settings())
    win.show()
    app.processEvents()
    unnamed = [(type(w).__name__, w.toolTip()) for w in win.findChildren(QAbstractButton)
               if not (w.accessibleName() or w.text().strip())]
    unnamed += [("QLineEdit", w.placeholderText()) for w in win.findChildren(QLineEdit)
                if not w.accessibleName() and w.isVisibleTo(win) and w.placeholderText()]
    assert not unnamed, unnamed
    assert win.site_tree.accessibleName() == "Servers" and win.queue.tree.accessibleName() == "Transfer queue"
    assert win.sidebar_btn.accessibleName() == "Show/hide the server list"

    dlg = SiteDialog(site, [], win)
    dlg.show()
    app.processEvents()
    assert not [w for w in dlg.findChildren(QAbstractButton) if not (w.accessibleName() or w.text().strip())]
    dlg.close()
    win.engine.shutdown()
    win.close()


def test_site_limits_in_dialog_and_transfer_log_dialog(app, tmp_path):
    from blamixfiles.core.engine import Job, TransferLog
    from blamixfiles.ui.dialogs import SiteDialog, TransferLogDialog
    site = Site(name="web", protocol="sftp", host="h", limit_up_kb=300, limit_down_kb=0)
    dlg = SiteDialog(site, [], None)
    assert dlg.limit_up.value() == 300 and dlg.limit_down.value() == 0
    dlg.limit_down.setValue(150)
    s = dlg._collect()
    assert (s.limit_up_kb, s.limit_down_kb) == (300, 150)
    assert Site.from_dict({"name": "old"}).limit_up_kb == 0          # sites saved before 1.0 still load

    log = tmp_path / "transfers.log"
    j1 = Job("upload", site, "/local/a.txt", "/srv/a.txt", size=5)
    j1.status, j1.done = E.DONE, 5
    j2 = Job("download", site, "/srv/b.txt", "/local/b.txt", size=9)
    j2.status, j2.error = E.FAILED, "connection lost"
    for j in (j1, j2):
        TransferLog(log).add(j)
    d = TransferLogDialog(log)
    text = d.view.toPlainText().splitlines()
    assert "b.txt" in text[0] and "✖" in text[0] and "connection lost" in text[0]        # newest first
    assert "a.txt" in text[1] and "✔" in text[1]
    assert TransferLogDialog(tmp_path / "none.log").view.toPlainText() == "Nothing transferred yet."


def test_f6_switches_between_the_two_lists(app, tmp_path):
    from blamixfiles.ui.main_window import MainWindow
    with FTPTestServer(tmp_path) as srv:
        store = Store(Vault.create(tmp_path / "v.bfv", "pw", n_log2=10), {})
        site = Site(name="ftp", protocol="ftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD,
                    local_dir=str(tmp_path))
        store.upsert(site)
        win = MainWindow(store, Settings())
        win.show()
        win.open_site(store.sites[site.id])
        tab = win.site_tabs()[0]
        assert wait(app, lambda: tab.remote.entries is not None and tab.remote.path)
        tab.local.tree.setFocus()
        win.switch_pane()
        assert wait(app, lambda: tab.remote.tree.hasFocus())
        win.switch_pane()
        assert wait(app, lambda: tab.local.tree.hasFocus())
        win.engine.cancel()
        tab.close()
        win.engine.shutdown()


# ------------------------------------------------------------------ 1.1 tools
def test_tools_search_size_rename_compare_relay(app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QDialog

    from blamixfiles.ui import editor as ED
    from blamixfiles.ui import tools as TL
    from blamixfiles.ui.main_window import MainWindow
    srv_root, loc = tmp_path / "srv", tmp_path / "loc"
    (srv_root / "pics").mkdir(parents=True)
    for i in range(3):
        (srv_root / "pics" / f"IMG_{i}.jpg").write_bytes(b"x" * (1000 * (i + 1)))
    (srv_root / "notes.txt").write_text("one\ntwo\n")
    loc.mkdir()
    (loc / "notes.txt").write_text("one\nTWO\n")
    with FTPTestServer(srv_root) as srv:
        store = Store(Vault.create(tmp_path / "v.bfv", "pw", n_log2=10), {})
        site = Site(name="ftp", protocol="ftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD,
                    local_dir=str(loc))
        store.upsert(site)
        win = MainWindow(store, Settings())
        win.engine.policy = "overwrite"
        win.show()
        win.open_site(store.sites[site.id])
        tab = win.site_tabs()[0]
        try:
            assert wait(app, lambda: tab.remote.path == "/" and any(e.name == "pics" for e in tab.remote.entries))
            assert wait(app, lambda: tab.local.path == str(loc) and tab.local.entries)

            # search the server
            dlg = TL.SearchDialog(tab.remote, win)
            dlg.name.setText("*.jpg")
            dlg.larger.setText("1.5k")
            dlg.start()
            assert wait(app, lambda: not dlg._running)
            found = sorted(dlg.results.topLevelItem(i).text(0) for i in range(dlg.results.topLevelItemCount()))
            assert found == ["/pics/IMG_1.jpg", "/pics/IMG_2.jpg"], found
            dlg.larger.setText("lots")
            dlg.start()
            assert "Not a size" in dlg.status.text()
            dlg.reject()

            # folder size, shown in the list
            pics = next(e for e in tab.remote.entries if e.name == "pics")
            tab.remote.calculate_size(pics)
            item = lambda: next(tab.remote.tree.topLevelItem(i) for i in range(tab.remote.tree.topLevelItemCount())  # noqa: E731
                                if getattr(tab.remote.tree.topLevelItem(i), "entry", None) is not None
                                and tab.remote.tree.topLevelItem(i).entry.name == "pics")
            assert wait(app, lambda: item().text(1) not in ("", None))
            assert "6000" in item().toolTip(1) or "5.9" in item().text(1)

            # compare notes.txt here and there
            shown = {}
            monkeypatch.setattr(ED.DiffDialog, "exec", lambda self: shown.setdefault("text", self.findChildren(
                __import__("PySide6.QtWidgets", fromlist=["QPlainTextEdit"]).QPlainTextEdit)[0].toPlainText()))
            notes = next(e for e in tab.local.entries if e.name == "notes.txt")
            tab.local.compare(notes)
            assert wait(app, lambda: "text" in shown)
            assert "-TWO" in shown["text"] and "+two" in shown["text"]

            # copy to "another server" (the same one, another folder)
            monkeypatch.setattr(TL.RelayDialog, "exec", lambda self: (self.path.setText("/pics"), QDialog.Accepted)[1])
            remote_notes = next(e for e in tab.remote.entries if e.name == "notes.txt")
            tab.remote.copy_to_server([remote_notes])
            assert wait(app, lambda: (srv_root / "pics" / "notes.txt").exists() and not win.engine.pending(), 20)

            # duplicate, here over FTP (no server-side copy: through this computer)
            tab.remote.duplicate([remote_notes])
            tab.remote.duplicate([remote_notes])
            assert wait(app, lambda: not win.engine.pending(), 20)
            assert (srv_root / "notes copy.txt").read_text() == "one\ntwo\n"

            # bulk rename in /pics
            tab.remote.open_dir("/pics")
            assert wait(app, lambda: tab.remote.path == "/pics" and len(tab.remote.entries) == 4)
            imgs = [e for e in tab.remote.entries if e.name.startswith("IMG_")]
            rd = TL.RenameDialog(tab.remote, imgs, win)
            rd.template.setText("holiday-{n:02}{ext}")
            assert rd.apply_btn.isEnabled() and "3 will be renamed" in rd.summary.text()
            rd.apply()
            assert wait(app, lambda: sorted(p.name for p in (srv_root / "pics").glob("holiday-*")) ==
                        ["holiday-01.jpg", "holiday-02.jpg", "holiday-03.jpg"])
        finally:
            win.engine.cancel()
            tab.close()
            win.engine.shutdown()


def test_queue_reorder_watch_list_and_diagnostics(app, tmp_path):
    from blamixfiles.ui.main_window import MainWindow
    from blamixfiles.ui.tools import DiagnosticsDialog
    store = Store(Vault.create(tmp_path / "v.bfv", "pw", n_log2=10), {})
    win = MainWindow(store, Settings())
    win.engine.set_paused(True)
    site = Site(name="x")
    jobs = win.engine.add([E.Job("upload", site, f"/f{i}", f"/r{i}") for i in range(3)])
    app.processEvents()
    win.queue._move(jobs[2].id, "top")
    order = [win.queue.tree.topLevelItem(i).data(0, Qt.UserRole) for i in range(3)]
    assert order == [jobs[2].id, jobs[0].id, jobs[1].id] and [j.id for j in win.engine.jobs] == order
    win.engine.cancel()

    d = DiagnosticsDialog({"theme": "Nord"})
    assert "theme = 'Nord'" in d.view.toPlainText()
    assert DiagnosticsDialog({}, "Crash:\nboom").view.toPlainText() == "Crash:\nboom"
    win.engine.shutdown()


def test_site_dialog_cloud_and_smb_fields(app):
    from blamixfiles.ui.dialogs import SiteDialog
    dlg = SiteDialog(None, [], None)
    dlg.show()
    form = dlg.form

    def shown(w) -> bool:
        return form.isRowVisible(w)
    dlg.proto.setCurrentIndex(dlg.proto.findData("gdrive"))
    assert shown(dlg.client_id) and shown(dlg.client_secret) and shown(dlg.signin_widget)
    assert not shown(dlg.hp_widget) and not shown(dlg.auth)
    assert "Not signed in" in dlg.signin_state.text()
    dlg.proto.setCurrentIndex(dlg.proto.findData("dropbox"))
    assert shown(dlg.client_id) and not shown(dlg.client_secret)
    dlg.oauth_token = '{"access_token": "a", "refresh_token": "r", "expires_at": 0}'
    dlg._save()
    assert dlg.result() and dlg.site.protocol == "dropbox" and dlg.site.auth == "oauth"
    assert dlg.site.name == "Dropbox" and dlg.site.oauth_token.startswith("{")

    dlg = SiteDialog(None, [], None)
    dlg.show()
    dlg.proto.setCurrentIndex(dlg.proto.findData("smb"))
    assert dlg.form.isRowVisible(dlg.hp_widget) and not dlg.form.isRowVisible(dlg.client_id)
    assert dlg.form.labelForField(dlg.remote_dir).text() == "Share / folder"
    assert [dlg.auth.itemData(i) for i in range(dlg.auth.count())] == ["password", "ask"]
    dlg.close()


def test_site_dialog_azure_and_google_storage_fields(app):
    from blamixfiles.ui.dialogs import SiteDialog
    dlg = SiteDialog(None, [], None)
    dlg.show()

    def label(w) -> str:
        return dlg.form.labelForField(w).text()

    def classes() -> list[str]:
        return [dlg.storage.itemText(i) for i in range(dlg.storage.count())]
    dlg.proto.setCurrentIndex(dlg.proto.findData("gcs"))
    assert "NEARLINE" in classes() and dlg.form.isRowVisible(dlg.region)
    dlg.proto.setCurrentIndex(dlg.proto.findData("azure"))
    assert "Cool" in classes() and "NEARLINE" not in classes() and not dlg.form.isRowVisible(dlg.region)
    assert (label(dlg.user), label(dlg.password)) == ("Account name", "Key or SAS token")
    dlg.user.setText("acct")
    dlg.storage.setCurrentText("Cool")
    dlg._save()                                   # no endpoint needed: it follows from the account
    assert dlg.result() and (dlg.site.protocol, dlg.site.host, dlg.site.s3_storage_class) == ("azure", "", "COOL")


def test_delete_goes_to_the_trash_and_renames_can_be_undone(app, window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QInputDialog, QMessageBox

    import blamixfiles.ui.file_pane as FP
    asked = []
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: asked.append(a[2]) or QMessageBox.Yes))
    bin_ = tmp_path / "bin"
    bin_.mkdir()

    class FakeTrash:                              # the real one would fill this computer's Recycle Bin
        @staticmethod
        def moveToTrash(path):
            if path.endswith("stuck.txt"):
                return False, ""
            os.replace(path, bin_ / os.path.basename(path))
            return True, str(bin_ / os.path.basename(path))
    monkeypatch.setattr(FP, "QFile", FakeTrash)

    local, root = tmp_path / "L", tmp_path / "srv"
    local.mkdir()
    root.mkdir()
    for name in ("keep.txt", "old.txt", "gone.txt", "stuck.txt"):
        (local / name).write_text(name)
    (root / "page.html").write_text("page")
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port, username=USER,
                    password=PASSWORD, local_dir=str(local))
        window.store.upsert(site)
        window.open_site(window.store.sites[site.id])
        tab = window.site_tabs()[0]
        left, right = tab.local, tab.remote
        assert wait(app, lambda: left.path == str(local) and len(left.entries) == 4 and len(right.entries) == 1)

        def pick(pane, *names):
            pane.tree.clearSelection()
            for i in range(pane.tree.topLevelItemCount()):
                it = pane.tree.topLevelItem(i)
                if getattr(it, "entry", None) is not None and it.entry.name in names:
                    it.setSelected(True)

        def rename(pane, old, new):
            pick(pane, old)
            monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: (new, True)))
            pane.rename_selected()
            assert wait(app, lambda: new in {e.name for e in pane.entries})

        # delete on this computer: into the trash; Shift+Delete: gone for good
        pick(left, "gone.txt")
        left.delete_selected()
        assert wait(app, lambda: (bin_ / "gone.txt").exists() and left._deleting is None)
        assert "gone.txt" not in os.listdir(local) and FP.TRASH in asked[-1]
        pick(left, "keep.txt")
        left.delete_selected(permanent=True)
        assert wait(app, lambda: not (local / "keep.txt").exists() and left._deleting is None)
        assert not (bin_ / "keep.txt").exists() and "can't be undone" in asked[-1]

        # a file the trash won't take is kept
        warned = []
        monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: warned.append(a[2])))
        pick(left, "stuck.txt")
        left.delete_selected()
        assert wait(app, lambda: warned)
        assert (local / "stuck.txt").exists() and "Shift+Delete" in warned[-1]

        # Ctrl+Z undoes the last rename, whichever side it was on
        rename(left, "old.txt", "new.txt")
        rename(right, "page.html", "index.html")
        assert right.history is left.history and len(left.history) == 2
        left.undo_rename()
        assert wait(app, lambda: (root / "page.html").exists() and not (root / "index.html").exists())
        right.undo_rename()
        assert wait(app, lambda: "old.txt" in {e.name for e in left.entries})
        assert not (local / "new.txt").exists()

        # never over a file that has taken the old name meanwhile
        rename(left, "old.txt", "new.txt")
        (local / "old.txt").write_text("someone else")
        warned.clear()
        left.undo_rename()
        assert wait(app, lambda: warned)
        assert (local / "old.txt").read_text() == "someone else" and (local / "new.txt").read_text() == "old.txt"

        # F2 onto a name that's in use: refused, both files stay, nothing to undo
        said = []
        left.message.connect(lambda text, error: said.append(text))
        pick(left, "new.txt")
        monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("old.txt", True)))
        before = len(left.history)
        left.rename_selected()
        assert wait(app, lambda: any("already exists" in t for t in said))
        assert (local / "old.txt").read_text() == "someone else" and len(left.history) == before

        # bulk rename is one step
        from blamixfiles.ui.tools import RenameDialog
        left.refresh()
        assert wait(app, lambda: {"old.txt", "new.txt"} <= {e.name for e in left.entries})
        dlg = RenameDialog(left, [e for e in left.entries if e.name in ("old.txt", "new.txt")], window)
        dlg.find.setText("e")
        dlg.repl.setText("3")
        dlg.update_preview()
        dlg.apply()
        assert wait(app, lambda: len(left.history) == 1 and (local / "n3w.txt").exists())
        left.undo_rename()
        assert wait(app, lambda: (local / "old.txt").exists() and (local / "new.txt").exists())


def test_quick_preview_of_server_and_local_files(app, window, tmp_path, monkeypatch):
    from PySide6.QtCore import QMarginsF, Qt
    from PySide6.QtGui import QColor, QImage, QPageSize, QPainter, QPdfWriter
    from PySide6.QtTest import QTest

    from blamixfiles.core.backends.sftp import SFTPBackend
    from blamixfiles.core.vfs import Entry
    fetched = []
    real = SFTPBackend.download
    monkeypatch.setattr(SFTPBackend, "download", lambda self, path, *a: fetched.append(path) or real(self, path, *a))

    local, root = tmp_path / "L", tmp_path / "srv"
    local.mkdir()
    root.mkdir()
    (local / "here.txt").write_text("on this computer")
    image = QImage(320, 200, QImage.Format_RGB32)
    image.fill(QColor("#4dabf7"))
    assert image.save(str(root / "photo.png"))
    pdf = QPdfWriter(str(root / "doc.pdf"))
    pdf.setPageSize(QPageSize(QPageSize.A4))
    pdf.setPageMargins(QMarginsF(20, 20, 20, 20))
    painter = QPainter(pdf)
    painter.drawText(100, 100, "First page")
    pdf.newPage()
    painter.end()
    (root / "notes.txt").write_text("line one\nline two\n")
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port, username=USER,
                    password=PASSWORD, local_dir=str(local))
        window.store.upsert(site)
        window.open_site(window.store.sites[site.id])
        tab = window.site_tabs()[0]
        left, right = tab.local, tab.remote
        assert wait(app, lambda: left.path == str(local) and len(right.entries) == 3 and len(left.entries) == 1)

        def pick(pane, name):
            for i in range(pane.tree.topLevelItemCount()):
                it = pane.tree.topLevelItem(i)
                if getattr(it, "entry", None) is not None and it.entry.name == name:
                    pane.tree.setCurrentItem(it)

        pick(right, "photo.png")
        assert tab.preview is None and not fetched                # nothing is read until asked
        right.tree.setFocus()
        QTest.keyClick(right.tree, Qt.Key_Space)
        panel = tab.preview
        assert panel is not None and panel.isVisible() and tab.split.sizes()[3] > 0
        app.processEvents()
        assert right.tree.columnWidth(0) >= 150 and right.tree.isColumnHidden(4)    # names stay readable
        assert wait(app, lambda: "320 × 200 pixels" in panel.info.text())
        assert panel.stack.currentWidget() is panel.picture and not panel.picture.pixmap().isNull()

        pick(right, "notes.txt")                                  # the panel follows the selection
        assert wait(app, lambda: panel.text.toPlainText() == "line one\nline two\n"
                    and panel.stack.currentWidget() is panel.text)
        pick(right, "doc.pdf")
        assert wait(app, lambda: "page 1 of 2" in panel.info.text())
        count = len(fetched)
        pick(right, "photo.png")                                  # seen before: not fetched again
        assert wait(app, lambda: "320 × 200" in panel.info.text()) and len(fetched) == count

        panel.show_entry(right.session, Entry("film.mkv", "/film.mkv", size=2 * 1024 ** 3))
        assert wait(app, lambda: "Too big" in panel.message.text()) and len(fetched) == count

        pick(left, "here.txt")                                   # (already selected here: a click follows)
        left.tree.itemClicked.emit(left.tree.currentItem(), 0)
        assert wait(app, lambda: panel.text.toPlainText() == "on this computer")
        left.tree.setFocus()
        QTest.keyClick(left.tree, Qt.Key_Space)                   # Space again closes it
        assert panel.isHidden()


def test_one_notification_per_batch_and_only_in_the_background(app, window, tmp_path, monkeypatch):
    said = []
    away = [True]
    monkeypatch.setattr(window.tray, "notify", lambda title, text, error=False: said.append((title, text, error)))
    monkeypatch.setattr(window, "in_background", lambda: away[0])
    local, root = tmp_path / "L", tmp_path / "srv"
    local.mkdir()
    root.mkdir()
    for i in range(6):
        (local / f"f{i}").write_bytes(b"x" * 2000)
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
        window.store.upsert(site)
        window.open_site(window.store.sites[site.id])
        tab = window.site_tabs()[0]
        assert wait(app, lambda: tab.remote.path == "/")

        def send(names):
            for n in names:
                window.engine.upload(window.store.sites[site.id], str(local / n), "/")

        def settled():
            return not window.batch and not window._batch_timer.isActive()

        send(["f0", "f1", "f2"])
        assert wait(app, lambda: said and settled())
        assert said == [("Transfers finished", "3 file(s) transferred", False)]

        said.clear()
        send(["f3"])
        window.engine.upload(window.store.sites[site.id], str(local / "f4"), "/f0")     # f0 is a file
        assert wait(app, lambda: (root / "f3").exists() and settled() and said, 40)
        assert [s for s in said if s[0] == "1 transfer(s) failed"] and said[-1][2]
        assert len([s for s in said if s[0] == "1 transfer(s) failed"]) == 1

        said.clear()
        away[0] = False                                    # the window is in front: say nothing
        send(["f4"])
        assert wait(app, lambda: (root / "f4").exists() and settled())
        assert not said
        away[0] = True
        window.settings["notifications"] = False           # switched off
        send(["f5"])
        assert wait(app, lambda: (root / "f5").exists() and settled())
        assert not said


def test_tray_menu_and_keeping_running(app, window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from blamixfiles.ui.tray import Tray

    def entries():
        window.tray.fill()
        return [a.text() for a in window.tray.menu.actions() if a.text()]
    assert entries() == ["Show BlamixFiles", "Pause transfers", "Upload limit", "Download limit", "Quit"]
    window.tray.menu.actions()[2].trigger()
    assert window.engine.paused and "Resume transfers" in entries()
    window.queue._toggle_pause()

    # without a tray, closing is closing; with one, it can stay
    assert not window._stay_in_tray()
    monkeypatch.setattr(Tray, "available", property(lambda self: True))
    shown = []
    monkeypatch.setattr(window.tray, "notify", lambda *a: shown.append(a))
    assert not window._stay_in_tray()                      # nothing running, option off
    window.settings["keep_in_tray"] = True
    window.close()
    assert window.isHidden() and shown
    window.bring_back()
    assert window.isVisible()
    window._quitting = True
    assert not window._stay_in_tray()                      # File → Quit means quit
    window._quitting = False
    window.settings["keep_in_tray"] = False

    # a running watch: asks, and the tray menu can stop it
    local, root = tmp_path / "L", tmp_path / "srv"
    local.mkdir()
    root.mkdir()
    monkeypatch.setattr(QMessageBox, "exec", lambda self: None)
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda self: self.buttons()[0])
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port, username=USER,
                    password=PASSWORD, local_dir=str(local))
        window.store.upsert(site)
        window.open_site(window.store.sites[site.id])
        tab = window.site_tabs()[0]
        assert wait(app, lambda: tab.remote.path == "/" and tab.local.path == str(local))
        tab.watcher = type("W", (), {"stop": lambda self: None})()
        tab.watch_target = "L → web:/"
        assert "Watching: web" in entries()
        assert window._stay_in_tray()
        sub = next(a for a in window.tray.menu.actions() if a.text() == "Watching: web").menu()
        tab.watch_btn.blockSignals(True)
        tab.watch_btn.setChecked(True)
        tab.watch_btn.blockSignals(False)
        sub.actions()[-1].trigger()
        assert tab.watcher is None


def test_compress_look_inside_and_extract_from_the_lists(app, window, tmp_path, monkeypatch):
    from blamixfiles.ui import archive_actions

    local, root = tmp_path / "L", tmp_path / "srv"
    (local / "docs").mkdir(parents=True)
    root.mkdir()
    (local / "docs" / "a.txt").write_text("alpha")
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port, username=USER,
                    password=PASSWORD, local_dir=str(local))
        window.store.upsert(site)
        window.open_site(window.store.sites[site.id])
        tab = window.site_tabs()[0]
        pane = tab.local
        assert wait(app, lambda: tab.remote.path == "/" and [e.name for e in pane.entries] == ["docs"])
        said = []
        pane.message.connect(lambda text, error: said.append((text, error)))

        archive_actions.compress(pane, pane.entries, "zip")
        assert wait(app, lambda: {e.name for e in pane.entries} == {"docs", "docs.zip"})
        item = next(pane.tree.topLevelItem(i) for i in range(pane.tree.topLevelItemCount())
                    if pane.tree.topLevelItem(i).entry.name == "docs.zip")
        pane._activated(item, 0)                                   # double-click looks inside
        assert wait(app, lambda: [e.name for e in pane.entries] == ["docs"])
        assert pane.in_archive()
        pane.tree.selectAll()
        pane.delete_selected()
        assert "can only be read" in said[-1][0]
        window.open_sync(tab)
        assert (local / "docs.zip").exists()

        tab.transfer(pane.entries, pane, tab.remote.path)          # not straight out of an archive
        assert not list(root.iterdir())
        archive_actions.extract_from_inside(pane, pane.entries)    # to the other list only if it's local
        assert wait(app, lambda: (local / "docs 2").is_dir() or (local / "docs" / "docs").is_dir())
        assert wait(app, lambda: pane._deleting is None)
        pane.go_up()
        assert wait(app, lambda: not pane.in_archive() and "docs.zip" in [e.name for e in pane.entries])
        assert any(p.name.startswith("docs ") and p.is_dir() for p in local.iterdir())
        archive_actions.extract(pane, next(e for e in pane.entries if e.name == "docs.zip"))
        assert wait(app, lambda: pane._deleting is None and len(list(local.rglob("a.txt"))) == 3)
        assert wait(app, lambda: len(pane.entries) == len(os.listdir(local)))


def test_disk_usage_window_shows_and_deletes(app, window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from blamixfiles.ui.usage import NODE, UsageDialog

    root = tmp_path / "srv"
    (root / "logs" / "old").mkdir(parents=True)
    (root / "logs" / "old" / "y").write_bytes(b"y" * 3000)
    (root / "logs" / "x").write_bytes(b"x" * 1000)
    (root / "a").write_bytes(b"a" * 500)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
        window.store.upsert(site)
        window.open_site(window.store.sites[site.id])
        tab = window.site_tabs()[0]
        pane = tab.remote
        assert wait(app, lambda: pane.path == "/" and len(pane.entries) == 2)
        dlg = UsageDialog(pane, "/", window)

        def rows(parent):
            return [(parent.child(i).text(0), parent.child(i).data(0, NODE)) for i in range(parent.childCount())]
        top = dlg.tree.invisibleRootItem()
        assert wait(app, lambda: not dlg._busy and top.childCount() == 2)
        assert [n for n, _ in rows(top)] == ["logs", "a"] and dlg.top.size == 4500
        assert "not reported" in dlg.room.text()
        logs = top.child(0)
        logs.setExpanded(True)
        assert [n for n, _ in rows(logs)] == ["old", "x"]

        dlg._open(logs.child(1))                                    # show it in the list
        assert wait(app, lambda: pane.path == "/logs" and pane.selected() and pane.selected()[0].name == "x")

        logs.child(0).setSelected(True)
        dlg.delete_selected()
        assert wait(app, lambda: not dlg._busy and not (root / "logs" / "old").exists())
        logs = top.child(0)
        assert logs.isExpanded() and [n for n, _ in rows(logs)] == ["x"] and dlg.top.size == 1500
        dlg.close()
        assert wait(app, lambda: [e.name for e in pane.entries] == ["x"])


def test_markdown_files_show_text_side_by_side_or_preview(app, tmp_path):
    from blamixfiles.core.vfs import Entry
    from blamixfiles.ui.editor import EditorTab, is_markdown
    from blamixfiles.ui.main_window import MainWindow
    assert is_markdown("/srv/app/README.md") and is_markdown("notes.MARKDOWN") and not is_markdown("/etc/hosts")
    root = tmp_path / "srv"
    root.mkdir()
    (root / "README.md").write_bytes(b"# Deploy\n\n| step | command |\n|---|---|\n| 1 | `git pull` |\n\n- [x] backup\n")
    (root / "hosts").write_bytes(b"127.0.0.1 localhost\n")
    with FTPTestServer(root) as srv:
        store = Store(Vault.create(tmp_path / "v.bfv", "pw", n_log2=10), {})
        site = Site(name="ftp", protocol="ftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD,
                    local_dir=str(tmp_path))
        store.upsert(site)
        win = MainWindow(store, Settings())
        win.resize(1200, 700)
        win.show()
        win.open_site(store.sites[site.id])
        tab = win.site_tabs()[0]
        try:
            assert wait(app, lambda: tab.remote.entries)
            EditorTab.md_view = "split"
            win.open_editor(tab.remote_session, Entry(name="README.md", path="/README.md", size=80))
            ed = win.tabs.currentWidget()
            assert wait(app, lambda: ed.loaded)
            assert not ed.md_buttons["split"].isHidden() and ed.md_buttons["split"].isChecked()
            assert not ed.ed.isHidden() and not ed.preview.isHidden()                       # side by side
            html = ed.preview.toHtml()
            assert "Deploy" in html and "<table" in html and "git pull" in html            # formatted, not raw
            ed.set_view("preview")
            assert ed.ed.isHidden() and not ed.preview.isHidden()
            ed.set_view("split")
            ed.ed.selectAll()
            ed.ed.insertPlainText("# Rollback\n")                                          # follows what you type
            assert wait(app, lambda: "Rollback" in ed.preview.toPlainText())
            ed.restyle()                                                                    # a theme change
            ed.set_view("text")
            assert ed.preview.isHidden() and not ed.ed.isHidden() and EditorTab.md_view == "text"
            ed.ed.document().setModified(False)
            win.open_editor(tab.remote_session, Entry(name="hosts", path="/hosts", size=20))
            other = win.tabs.currentWidget()
            assert wait(app, lambda: other.loaded)
            assert all(b.isHidden() for b in other.md_buttons.values()) and other.preview.isHidden()   # not Markdown
        finally:
            EditorTab.md_view = "split"
            win.engine.cancel()
            tab.close()
            win.engine.shutdown()


@pytest.mark.parametrize("proto", ["ftp", "sftp"])
def test_new_file_creates_and_opens_it(app, tmp_path, monkeypatch, proto):
    from PySide6.QtWidgets import QInputDialog

    from blamixfiles.ui.main_window import MainWindow
    root = tmp_path / "srv"
    root.mkdir()
    (root / "exists.txt").write_text("keep me")
    Server = FTPTestServer if proto == "ftp" else SFTPTestServer
    with Server(root) as srv:
        store = Store(Vault.create(tmp_path / "v.bfv", "pw", n_log2=10), {})
        site = Site(name=proto, protocol=proto, host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD,
                    local_dir=str(tmp_path))
        store.upsert(site)
        if proto == "sftp":
            from test_backends import connect
            connect(site).close()
        win = MainWindow(store, Settings())
        win.show()
        win.open_site(store.sites[site.id])
        tab = win.site_tabs()[0]
        try:
            assert wait(app, lambda: tab.remote.entries)
            monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("notes.md", True)))
            tab.remote.new_file()
            assert wait(app, lambda: (root / "notes.md").exists())
            assert (root / "notes.md").read_bytes() == b""
            assert wait(app, lambda: getattr(win.tabs.currentWidget(), "name", "") == "notes.md"
                        and win.tabs.currentWidget().loaded)                     # opened in the editor
            monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("exists.txt", True)))
            tab.remote.new_file()
            app.processEvents()
            time.sleep(0.5)
            app.processEvents()
            assert (root / "exists.txt").read_text() == "keep me"                    # never overwritten
            monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("a/b.txt", True)))
            tab.remote.new_file()
            assert not (root / "a").exists()
        finally:
            win.engine.cancel()
            tab.close()
            win.engine.shutdown()


def test_delete_shows_progress_can_stop_and_reports_failures(app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from blamixfiles.core.backends.ftp import FTPBackend
    from blamixfiles.ui.main_window import MainWindow
    root = tmp_path / "srv"
    (root / "big").mkdir(parents=True)
    for i in range(60):
        (root / "big" / f"f{i:02}.txt").write_text("x")
    (root / "big" / ".htaccess").write_text("hidden")
    (root / "one.txt").write_text("x")
    (root / "two.txt").write_text("x")
    slow = FTPBackend.remove

    def slow_remove(self, path):                         # a slow server: ~20 ms per file
        time.sleep(0.02)
        return slow(self, path)
    monkeypatch.setattr(FTPBackend, "remove", slow_remove)
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: warnings.append(a[2])))
    with FTPTestServer(root) as srv:
        store = Store(Vault.create(tmp_path / "v.bfv", "pw", n_log2=10), {})
        site = Site(name="ftp", protocol="ftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD,
                    local_dir=str(tmp_path))
        store.upsert(site)
        win = MainWindow(store, Settings())
        win.show()
        win.open_site(store.sites[site.id])
        tab = win.site_tabs()[0]
        pane = tab.remote
        try:
            assert wait(app, lambda: {e.name for e in pane.entries} >= {"big", "one.txt", "two.txt"})

            def select(*names):
                pane.tree.clearSelection()
                for i in range(pane.tree.topLevelItemCount()):
                    it = pane.tree.topLevelItem(i)
                    if getattr(it, "entry", None) is not None and it.entry.name in names:
                        it.setSelected(True)

            # live progress, then the folder leaves the list (hidden file included)
            select("big", "one.txt")
            pane.delete_selected()
            seen = []
            assert wait(app, lambda: (seen.append(pane.status.text()) or "removed" in pane.status.text()), 10)
            assert not pane.stop_btn.isHidden()
            assert wait(app, lambda: pane._deleting is None, 20)
            assert not (root / "big").exists() and not (root / "one.txt").exists() and not warnings
            assert any("removed" in t for t in seen) and pane.stop_btn.isHidden()
            assert wait(app, lambda: "big" not in {e.name for e in pane.entries})

            # Stop: what's gone stays gone, the rest stays, no error dialog
            (root / "big2").mkdir()
            for i in range(80):
                (root / "big2" / f"g{i:02}.txt").write_text("x")
            pane.refresh()
            assert wait(app, lambda: "big2" in {e.name for e in pane.entries})
            select("big2")
            pane.delete_selected()
            assert wait(app, lambda: "removed" in pane.status.text(), 10)
            pane.stop_btn.click()
            assert wait(app, lambda: pane._deleting is None, 20)
            left = len(list((root / "big2").iterdir()))
            assert 0 < left < 80 and not warnings

            # a failure is shown, not just written in the status line
            monkeypatch.setattr(FTPBackend, "remove", lambda self, p: (_ for _ in ()).throw(
                __import__("ftplib").error_perm("550 Permission denied")))
            select("two.txt")
            pane.delete_selected()
            assert wait(app, lambda: warnings, 10)
            assert "two.txt" in warnings[0] and "Permission denied" in warnings[0]
            assert (root / "two.txt").exists()
        finally:
            win.engine.cancel()
            tab.close()
            win.engine.shutdown()


def test_two_way_profile_remembers(app, window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from blamixfiles.core.sync import SyncOptions, SyncProfile
    from blamixfiles.ui.sync_dialog import SyncDialog
    monkeypatch.setenv("BLAMIXFILES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: QMessageBox.Yes))
    local, root = tmp_path / "L", tmp_path / "srv"
    local.mkdir()
    (root / "www").mkdir(parents=True)
    (local / "keep.txt").write_text("k")
    (local / "gone.txt").write_text("g")
    (local / "both.txt").write_text("b")
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port, username=USER,
                    password=PASSWORD,
                    local_dir=str(local), remote_dir="/www")
        window.store.upsert(site)
        window.open_site(window.store.sites[site.id])
        tab = window.site_tabs()[0]
        assert wait(app, lambda: tab.remote.path == "/www" and tab.local.path == str(local))
        profile = SyncProfile("Both", site.id, str(local), "/www", SyncOptions(direction="both"))
        window.store.save_profile(profile.to_dict())

        def compare():
            dlg = SyncDialog(window, tab, profile, auto_compare=True)
            assert wait(app, lambda: dlg.plan is not None), dlg.summary.text()
            return dlg

        compare().apply()
        assert wait(app, lambda: (root / "www" / "both.txt").exists() and window.engine.pending() == 0)
        from blamixfiles.core.syncstate import State
        assert wait(app, lambda: len(State("Both", site.id, str(local), "/www").items or {}) == 3)

        (local / "gone.txt").unlink()
        (local / "both.txt").write_text("edited here")
        (root / "www" / "both.txt").write_text("edited on the server")
        dlg = compare()
        rows = {dlg.tree.topLevelItem(i).text(1): dlg.tree.topLevelItem(i)
                for i in range(dlg.tree.topLevelItemCount())}
        assert rows["gone.txt"].text(0) == "Delete on server"
        assert rows["both.txt"].text(0) == "Conflict: keep both?"
        rows["both.txt"].setCheckState(0, Qt.Checked)
        dlg.apply()
        assert wait(app, lambda: not (root / "www" / "gone.txt").exists() and window.engine.pending() == 0)
        assert wait(app, lambda: len(list(local.iterdir())) == 3 and
                    sorted(p.name for p in local.iterdir()) == sorted(p.name for p in (root / "www").iterdir()))
        assert (local / "both.txt").read_text() == "edited on the server"

        # .gitignore and the size rule reach the scan; a size that can't be read is reported
        (local / ".gitignore").write_text("*.log\n")
        (local / "noisy.log").write_text("x")
        (local / "big.bin").write_text("x" * 3000)
        dlg = compare()
        dlg.gitignore.setChecked(True)
        dlg.limits["max_size"].setText("2K")
        dlg._invalidate()
        dlg.run_compare()
        assert wait(app, lambda: dlg.plan is not None), dlg.summary.text()
        assert {a.rel for a in dlg.plan.actions} == {".gitignore"} and dlg.plan.filtered == {"big.bin"}
        dlg.limits["max_size"].setText("lots")
        dlg._invalidate()
        dlg.run_compare()
        assert dlg.plan is None and "not a size" in dlg.summary.text()


def test_sync_backup_and_undo_from_the_menu(app, window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from blamixfiles.core.sync import SyncOptions, SyncProfile
    from blamixfiles.ui.sync_dialog import SyncDialog
    monkeypatch.setenv("BLAMIXFILES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: QMessageBox.Yes))
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))
    local, root = tmp_path / "L", tmp_path / "srv"
    local.mkdir()
    (root / "www").mkdir(parents=True)
    (local / "page.html").write_text("the new page")
    (root / "www" / "page.html").write_text("old")
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port, username=USER,
                    password=PASSWORD, local_dir=str(local), remote_dir="/www")
        window.store.upsert(site)
        window.open_site(window.store.sites[site.id])
        tab = window.site_tabs()[0]
        assert wait(app, lambda: tab.remote.path == "/www" and tab.local.path == str(local))
        profile = SyncProfile("Deploy", site.id, str(local), "/www", SyncOptions(backup=True))
        window.store.save_profile(profile.to_dict())
        window.reload_profiles()
        dlg = SyncDialog(window, tab, profile, auto_compare=True)
        assert dlg.backup.isChecked()
        assert wait(app, lambda: dlg.plan is not None), dlg.summary.text()
        def text():      # the file is briefly gone (or, on Windows, locked) while it is moved
            try:
                return (root / "www" / "page.html").read_text()
            except (FileNotFoundError, PermissionError):
                return None

        dlg.apply()
        assert wait(app, lambda: text() == "the new page")
        from blamixfiles.core import rollback
        key = rollback.key_for(window.store.sites[site.id], str(local), "/www")
        assert wait(app, lambda: rollback.runs(key) and "sig" in rollback.runs(key)[-1]["ops"][0])
        window.undo_sync(window.store.find_profile("Deploy"))
        assert wait(app, lambda: text() == "old" and not rollback.runs(key))


def test_release_deploy_from_the_menu(app, window, tmp_path, monkeypatch):
    from blamixfiles.core import deploy as D
    from blamixfiles.ui.tools import DeployDialog
    monkeypatch.setenv("BLAMIXFILES_HOME", str(tmp_path / "home"))
    local, root = tmp_path / "dist", tmp_path / "srv"
    local.mkdir()
    (root / "app").mkdir(parents=True)
    (local / "index.html").write_text("v1")
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port, username=USER,
                    password=PASSWORD)
        window.store.upsert(site)
        window.open_site(window.store.sites[site.id])
        assert wait(app, lambda: window.site_tabs()[0].remote.path)     # connected, host key trusted

        dlg = DeployDialog([site], D.DeployProfile("Web", site.id, str(local), "/app", shared=["uploads"]))
        assert dlg.profile().shared == ["uploads"] and dlg.profile().keep == 5
        window.store.save_deploy(dlg.profile().to_dict())
        window.reload_profiles()
        assert any("Release deploy" in a.text() for a in window.sync_menu.actions())
        window.run_deploy(window.store.find_deploy("web"))
        assert wait(app, lambda: not window._deploying), "deploy did not finish"
        assert len(list((root / "app" / "releases").iterdir())) == 1 and (root / "app" / "shared" / "uploads").is_dir()


def test_site_dialog_proxy_fields(app):
    from blamixfiles.ui.dialogs import SiteDialog
    dlg = SiteDialog(Site(protocol="sftp", host="h", proxy="socks5://p:1080", proxy_user="u", proxy_password="pw"),
                     [])
    s = dlg._collect()
    assert (s.proxy, s.proxy_user, s.proxy_password) == ("socks5://p:1080", "u", "pw")
    dlg.proxy_kind.setCurrentIndex(dlg.proxy_kind.findData("http"))
    assert dlg._collect().proxy == "http://p:1080"
    dlg.proxy_address.setText("")
    dlg._save()
    assert "proxy's address" in dlg.test_msg.text()      # not silently saved as a direct connection
    dlg.proxy_kind.setCurrentIndex(0)
    s = dlg._collect()
    assert (s.proxy, s.proxy_user, s.proxy_password) == ("", "", "")


def test_versions_window_and_share_confirmation(app, monkeypatch):
    from types import SimpleNamespace

    from PySide6.QtWidgets import QInputDialog, QMessageBox, QWidget

    from blamixfiles.core.vfs import Version
    from blamixfiles.ui import share

    calls = []
    backend = SimpleNamespace(caps=SimpleNamespace(extra={"share": "required"}),
                              share_link=lambda *a: calls.append(a) or "https://x",
                              versions=lambda p: [Version("2", 2000.0, 5, latest=True), Version("1", 1000.0, 3)])
    pane = QWidget()
    pane.session = SimpleNamespace(backend=backend, run=lambda fn, ok, err: ok(fn(backend)))
    pane.refresh = pane._error = lambda *a: None

    dlg = share.VersionsDialog(pane, "/b/f", "f")
    assert dlg.list.topLevelItemCount() == 2 and not dlg.restore_btn.isEnabled()
    dlg.list.setCurrentItem(dlg.list.topLevelItem(0))
    assert not dlg.restore_btn.isEnabled() and dlg.save_btn.isEnabled()      # current: nothing to restore
    dlg.list.setCurrentItem(dlg.list.topLevelItem(1))
    assert dlg.restore_btn.isEnabled()

    monkeypatch.setattr(QInputDialog, "getItem", staticmethod(lambda *a, **k: ("1 day", True)))
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.No))
    share.share(pane, SimpleNamespace(path="/b/f", name="f"))
    assert calls == []                                                       # no link without a yes


def test_the_app_starts_in_romanian(app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from blamixfiles.ui import i18n
    from blamixfiles.ui.main_window import MainWindow

    monkeypatch.delenv("BLAMIXFILES_LANG", raising=False)
    assert i18n.set_language("ro", app) == "ro"
    try:
        win = MainWindow(Store(Vault.create(tmp_path / "v.bfv", "pw", n_log2=10), {}), Settings())
        win.show()
        menus = [a.text() for a in win.menuBar().actions()]
        assert menus == ["&Fișier", "&Sincronizare", "&Vizualizare", "&Ajutor"]
        box = QMessageBox(QMessageBox.Question, "t", "?", QMessageBox.Yes | QMessageBox.No)
        assert [box.button(b).text() for b in (QMessageBox.Yes, QMessageBox.No)] == ["Da", "Nu"]
        win.force_quit = True
        win.close()
    finally:
        i18n.set_language("en", app)


def test_assistant_settings_in_the_site_dialog(app):
    from blamixfiles.ui.dialogs import SiteDialog
    dlg = SiteDialog(Site(name="web", protocol="sftp", host="h"), [], None)
    assert not dlg.ai_write.isChecked() and dlg.ai_write.isEnabled()      # read-only until the user says so
    dlg.ai_write.setChecked(True)
    dlg.ai_folders.setPlainText("/var/www\n/srv\n")
    dlg.ai_max.setValue(5)
    s = dlg._collect()
    assert (s.assistant_write, s.assistant_folders, s.assistant_max_mb) == (True, "/var/www\n/srv", 5)
    dlg.production.setChecked(True)                                        # production: never
    assert not dlg.ai_write.isEnabled() and not dlg._collect().assistant_write
    dlg.close()
