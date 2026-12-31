"""Archives: made and read here, looked into like folders, and packed/unpacked on an SSH server."""
from __future__ import annotations

import io
import os
import tarfile
import zipfile

import pytest
from servers import OpenSSHServer

from blamixfiles.core import archive as A
from blamixfiles.core import remote_archive as R
from blamixfiles.core import ssh
from blamixfiles.core.backends import open_backend
from blamixfiles.core.backends.local import LocalBackend
from blamixfiles.core.vfs import BackendError, Cancelled
from blamixfiles.models import Site


@pytest.fixture
def work(tmp_path):
    src = tmp_path / "w" / "site"
    (src / "logs" / "empty").mkdir(parents=True)
    (src / "index.html").write_text("<p>hi</p>")
    (src / "logs" / "a.log").write_bytes(b"a" * 700_000)
    return tmp_path / "w"


def tree(root):
    return {os.path.relpath(os.path.join(d, n), root).replace(os.sep, "/")
            for d, dirs, files in os.walk(root) for n in dirs + files}


WHOLE = {"site", "site/index.html", "site/logs", "site/logs/a.log", "site/logs/empty"}


def pack(work, name):
    target = str(work / name)
    if name.endswith(".7z"):
        py7zr = pytest.importorskip("py7zr")
        with py7zr.SevenZipFile(target, "w") as z:
            z.writeall(str(work / "site"), "site")
    else:
        seen = []
        A.compress([str(work / "site")], target, "zip" if name.endswith(".zip") else "tar.gz", seen.append)
        assert sum(seen) == 700_009
    return target


@pytest.mark.parametrize("name", ["a.zip", "a.tar.gz", "a.7z"])
def test_pack_look_inside_and_extract(work, name):
    path = pack(work, name)
    out = A.extract(path, str(work))
    assert out == str(work / "a") and tree(out) == WHOLE
    assert (work / "a" / "site" / "logs" / "a.log").read_bytes() == b"a" * 700_000
    assert A.extract(path, str(work)) == str(work / "a 2")                  # never into an existing folder

    b = LocalBackend()
    assert [e.name for e in b.list(path)] == ["site"]
    inside = {e.name: e for e in b.list(os.path.join(path, "site"))}
    assert inside["logs"].is_dir and inside["index.html"].size == 9
    assert b.stat(os.path.join(path, "site", "nope")) is None
    fp = io.BytesIO()
    b.download(os.path.join(path, "site", "index.html"), fp, offset=3)
    assert fp.getvalue() == b"hi</p>"
    some = A.extract(path, str(work), inner=["site/logs"])                  # one folder out of it
    assert tree(some) == {"logs", "logs/a.log", "logs/empty"}


def test_nothing_leaves_the_folder_and_links_are_left_out(tmp_path):
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as z:
        for n in ("../evil", "/abs", "C:/drive", "ok/../../evil2", "fine", "con.txt"):
            z.writestr(n, "x")
    out = A.extract(str(bad), str(tmp_path))
    assert "evil" not in os.listdir(tmp_path) and "evil2" not in os.listdir(tmp_path)
    assert {"fine", "abs"} <= set(os.listdir(out)) and len(os.listdir(out)) == 3
    links = tmp_path / "links.tar"
    with tarfile.open(links, "w") as t:
        info = tarfile.TarInfo("out")
        info.type, info.linkname = tarfile.SYMTYPE, str(tmp_path)
        t.addfile(info)
        t.addfile(tarfile.TarInfo("out/file"), io.BytesIO(b""))
    out = A.extract(str(links), str(tmp_path))
    assert os.path.isdir(os.path.join(out, "out")) and not os.path.islink(os.path.join(out, "out"))


def test_stop_damage_and_existing_names_leave_nothing(work):
    def stop(n):
        raise Cancelled()
    with pytest.raises(Cancelled):
        A.compress([str(work / "site")], str(work / "x.zip"), "zip", stop)
    path = pack(work, "a.tar.gz")
    with pytest.raises(Cancelled):
        A.extract(path, str(work), stop)
    with pytest.raises(BackendError, match="already exists"):
        A.compress([str(work / "site")], path, "tar.gz")
    (work / "broken.zip").write_bytes(b"PK\x03\x04 not really")
    with pytest.raises(BackendError, match="damaged"):
        A.extract(str(work / "broken.zip"), str(work))
    assert sorted(os.listdir(work)) == ["a.tar.gz", "broken.zip", "site"]
    assert A.stem("x.tar.gz") == "x" and A.kind("X.TGZ") == "tar" and not A.kind("x.txt")
    assert A.split(os.path.join(path, "site")) == (path, "site") and A.split(str(work / "site")) is None


class _Chan:
    """A stand-in for a server's shell: records the commands, answers as told."""

    def __init__(self, out=b"", status=0):
        self.out, self.status = [b"BFPID 42\n", out], status

    def recv(self, n):
        return self.out.pop(0) if self.out else b""

    def recv_exit_status(self):
        return self.status

    def set_combine_stderr(self, on):
        pass

    def settimeout(self, t):
        pass

    def close(self):
        pass


class _Server(LocalBackend):
    connected = True

    def __init__(self, status=0):
        self.commands, self.status = [], status

    def command(self, line):
        self.commands.append(line)
        return _Chan(b"one\ntwo\n", 0 if line.startswith(("command -v", "kill")) else self.status)


def test_server_commands_quote_names_and_clean_up(tmp_path):
    b = _Server()
    with pytest.raises(FileNotFoundError):       # the stand-in makes no file, so the last rename fails
        R.compress(b, str(tmp_path), ["-rf", "a b;x"], "out", "tar.gz", lambda: None)
    assert "exec tar -czvf " in b.commands[1] and "./-rf './a b;x'" in b.commands[1]

    (tmp_path / "s.zip").write_bytes(b"")
    b = _Server(status=9)
    with pytest.raises(BackendError, match="Extracting failed"):
        R.extract(b, str(tmp_path / "s.zip"), lambda: None)
    assert set(os.listdir(tmp_path)) - {"data"} == {"s.zip"}

    presses = iter([None])

    def stop_on_second():
        if next(presses, "done") == "done":
            raise Cancelled()
    b = _Server()
    with pytest.raises(Cancelled):
        R.extract(b, str(tmp_path / "s.zip"), stop_on_second)
    assert b.commands[-1] == "kill 42"            # the program on the server is stopped too
    with pytest.raises(BackendError, match="zip and tar"):
        R.extract(b, str(tmp_path / "s.7z"), lambda: None)


@pytest.mark.skipif(not OpenSSHServer.available(), reason="needs OpenSSH sshd and root")
def test_compress_extract_and_download_on_a_real_sshd(tmp_path):
    root = tmp_path / "remote"
    (root / "-odd dir").mkdir(parents=True)
    (root / "-odd dir" / "it's $x.txt").write_text("hello")
    with OpenSSHServer(tmp_path / "sshd") as srv:
        site = Site(protocol="scp", host="127.0.0.1", port=srv.port, username=srv.user,
                    auth="key", key_path=str(srv.client_key))
        try:
            b = open_backend(site)
        except ssh.UnknownHostKey as e:
            ssh.trust_host_key(e.host_id, e.key)
            b = open_backend(site)
        try:
            made = R.compress(b, str(root), ["-odd dir"], "pack", "tar.gz", lambda: None)
            out = R.extract(b, made, lambda: None)
            assert tree(out) == {"-odd dir", "-odd dir/it's $x.txt"}
            R.download(b, str(root), ["-odd dir"], str(tmp_path / "got.tar.gz"), lambda: None)
            assert A.listing(str(tmp_path / "got.tar.gz"), "-odd dir")[0].size == 5
        finally:
            b.close()
