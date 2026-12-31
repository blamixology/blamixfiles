"""Disk usage: the tree adds up to what is on disk, links aren't followed, free space where it's told."""
from __future__ import annotations

import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from servers import PASSWORD, USER, SFTPTestServer

from blamixfiles.core import ssh
from blamixfiles.core import usage as U
from blamixfiles.core.backends import open_backend
from blamixfiles.core.backends.dropbox import DropboxBackend
from blamixfiles.core.backends.gdrive import GDriveBackend
from blamixfiles.core.backends.local import LocalBackend
from blamixfiles.core.backends.onedrive import OneDriveBackend
from blamixfiles.core.backends.webdav import WebDAVBackend
from blamixfiles.core.vfs import is_junction, parse_df
from blamixfiles.models import Site

SIZES = {"a.bin": 5000, "logs/x.log": 70_000, "logs/old/y.log": 30_000, "logs/old/z": 1, "empty/.keep": 0}


def make(root):
    for rel, n in SIZES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * n)


def check(top):
    assert top.size == sum(SIZES.values()) and top.files == len(SIZES)
    assert [n.name for n in top.largest_first()] == ["logs", "a.bin", "empty"]
    logs = top.largest_first()[0]
    assert logs.size == 100_001 and logs.files == 3
    old = next(n for n in logs.children if n.name == "old")
    old.detach()
    assert logs.size == 70_000 and top.size == 75_000 and top.files == 3


def test_sizes_on_this_computer_and_links_are_not_followed(tmp_path):
    root, outside = tmp_path / "w", tmp_path / "outside"
    make(root)
    check(U.scan(LocalBackend(), str(root)))
    outside.mkdir()
    (outside / "big").write_bytes(b"y" * 999_999)
    link = root / "away"
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
    else:
        link.symlink_to(outside)
    top = U.scan(LocalBackend(), str(root))
    away = next(n for n in top.children if n.name == "away")
    assert away.is_link and away.size == 0 and top.size == sum(SIZES.values())
    free, total = LocalBackend().free_space(str(root))
    assert 0 < free <= total
    with pytest.raises(OSError):
        U.scan(LocalBackend(), str(tmp_path / "nothing"))
    assert U.scan(LocalBackend(), str(root), lambda: True).size == 0


def test_sizes_match_on_an_sftp_server(tmp_path):
    root = tmp_path / "srv"
    make(root)
    with SFTPTestServer(root) as srv:
        site = Site(protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
        try:
            b = open_backend(site)
        except ssh.UnknownHostKey as e:
            ssh.trust_host_key(e.host_id, e.key)
            b = open_backend(site)
        try:
            check(U.scan(b, "/"))
            assert b.free_space("/") is None               # this server has no shell to ask
        finally:
            b.close()
    assert sum(os.path.getsize(os.path.join(d, f)) for d, _s, fs in os.walk(root) for f in fs) == sum(SIZES.values())


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows thing")
def test_deleting_a_junction_leaves_its_target(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep").write_text("x")
    link = tmp_path / "j"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    assert is_junction(str(link)) and not is_junction(str(target)) and not is_junction(str(tmp_path / "none"))
    LocalBackend().remove_tree(str(link))
    assert not os.path.lexists(link) and (target / "keep").exists()


def test_free_space_answers():
    assert parse_df("Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                    "/dev/sda1 1000 400 600 40% /\n") == (600 * 1024, 1000 * 1024)
    assert parse_df("") is None and parse_df("df: nope") is None

    def ask(cls, body=None, content=b""):
        answer = SimpleNamespace(json=lambda: body, content=content)
        fake = SimpleNamespace(request=lambda *a, **k: answer, _req=lambda *a, **k: answer)
        return cls.free_space(fake, "/")
    team = {".tag": "team", "allocated": 500, "used": 100, "user_within_team_space_allocated": 0}
    assert ask(DropboxBackend, {"used": 30, "allocation": {".tag": "individual", "allocated": 100}}) == (70, 100)
    assert ask(DropboxBackend, {"used": 30, "allocation": team}) == (400, 500)
    assert ask(OneDriveBackend, {"quota": {"remaining": 1, "total": 9}}) == (1, 9)
    assert ask(GDriveBackend, {"storageQuota": {"limit": "100", "usage": "25"}}) == (75, 100)
    assert ask(GDriveBackend, {"storageQuota": {"usage": "25"}}) is None        # unlimited

    def dav(free):
        return (f'<d:multistatus xmlns:d="DAV:"><d:response><d:propstat><d:prop>'
                f'<d:quota-available-bytes>{free}</d:quota-available-bytes><d:quota-used-bytes>5</d:quota-used-bytes>'
                f'</d:prop></d:propstat></d:response></d:multistatus>').encode()
    assert ask(WebDAVBackend, content=dav(95)) == (95, 100)
    assert ask(WebDAVBackend, content=dav(-3)) is None
    assert ask(WebDAVBackend, content=b'<d:multistatus xmlns:d="DAV:"/>') is None
