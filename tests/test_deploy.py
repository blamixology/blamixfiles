"""Release deploy over SSH."""
from __future__ import annotations

import os
import time

import pytest

from blamixfiles.core import deploy as D
from blamixfiles.core import engine as E
from blamixfiles.core.backends import open_backend
from blamixfiles.core.errors import BackendError
from blamixfiles.models import Site
from servers import PASSWORD, USER, SFTPTestServer
from test_backends import connect
from test_sync import write


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("BLAMIXFILES_HOME", str(tmp_path / "home"))
    local, root = tmp_path / "dist", tmp_path / "srv"
    (root / "app").mkdir(parents=True)
    write(local / "index.html", "v1")
    write(local / "css" / "app.css", "body{}")
    write(local / "uploads" / "dev-only.jpg", "local test data")
    write(local / "node_modules" / "x.js", "1")
    with SFTPTestServer(root, shell=True) as srv:
        site = Site(protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
        b = connect(site)
        yield Env(site, b, local, root / "app", srv)
        b.close()


class Env:
    def __init__(self, site, b, local, app, srv):
        self.site, self.b, self.local, self.app, self.srv = site, b, local, app, srv
        self.profile = D.DeployProfile("web", site.id, str(local), "/app", shared=["uploads"], keep=2)

    def deploy(self):
        engine = E.TransferEngine(lambda s: open_backend(s), workers=3, policy="overwrite")
        try:
            return D.deploy(self.profile, self.site, self.b, engine)
        finally:
            engine.shutdown()

    def link(self, path):
        return self.b.readlink("/app/" + path)

    def releases(self):
        return sorted(os.listdir(self.app / "releases"))


def test_deploy_twice_then_roll_back(env):
    first = env.deploy()
    assert env.link("current") == f"releases/{first.release}"
    release = env.app / "releases" / first.release
    assert (release / "index.html").read_text() == "v1" and (release / "css" / "app.css").exists()
    assert not (release / "node_modules").exists()
    assert env.link(f"releases/{first.release}/uploads") == "../../shared/uploads"
    assert (env.app / "shared" / "uploads").is_dir() and not list((env.app / "shared" / "uploads").iterdir())

    write(env.local / "index.html", "v2")
    second = env.deploy()
    assert second.previous == first.release and env.link("current") == f"releases/{second.release}"
    assert (env.app / "releases" / second.release / "index.html").read_text() == "v2"

    back = D.rollback(env.profile, env.b)
    assert back.release == first.release and env.link("current") == f"releases/{first.release}"
    with pytest.raises(BackendError, match="no earlier release"):
        D.rollback(env.profile, env.b)


def test_old_releases_go_but_shared_files_stay(env):
    env.deploy()
    write(env.app / "shared" / "uploads" / "photo.jpg", "a visitor's photo")
    env.deploy()
    third = env.deploy()
    assert len(env.releases()) == 2 and third.release in env.releases()
    assert (env.app / "shared" / "uploads" / "photo.jpg").read_text() == "a visitor's photo"


def test_a_failed_upload_never_switches(env, monkeypatch):
    first = env.deploy()
    from blamixfiles.core.backends.sftp import SFTPBackend
    real = SFTPBackend.upload

    def broken(self, fp, path, *a, **k):
        if "app.css" in path:
            raise BackendError("disk full")
        return real(self, fp, path, *a, **k)
    monkeypatch.setattr(SFTPBackend, "upload", broken)
    with pytest.raises(BackendError, match="didn't upload"):
        env.deploy()
    assert env.link("current") == f"releases/{first.release}" and env.releases() == [first.release]


def test_commands_before_and_after(env):
    env.profile.before = "composer install"
    env.profile.after = "exit 3"
    result = env.deploy()
    assert env.link("current") == f"releases/{result.release}"
    assert any("failed (3)" in w for w in result.warnings)
    ran = [c for i in env.srv.ifaces for c in i.commands if "composer" in c]
    assert result.release in ran[0] and D.INCOMPLETE not in ran[0]

    env.profile.before = "exit 1"
    with pytest.raises(BackendError, match="before the switch"):
        env.deploy()
    assert env.link("current") == f"releases/{result.release}" and env.releases() == [result.release]


def test_refuses_what_it_could_damage(env):
    (env.app / "current").mkdir()
    with pytest.raises(BackendError, match="real file or folder"):
        env.deploy()
    assert not (env.app / "releases").exists()
    env.profile.remote_dir = "/"
    with pytest.raises(BackendError, match="not /"):
        env.deploy()
    for bad in (["../up"], ["a", "a/b"]):
        with pytest.raises(BackendError):
            D.clean_shared(bad)


def test_release_names_keep_their_order():
    assert D._new_name(["99991231-235959"]) == "99991231-235959-2"
    assert D._new_name(["99991231-235959-9"]) == "99991231-235959-10"
    assert sorted(["99991231-235959-10", "99991231-235959-2", "99991231-235959"], key=D._order)[-1].endswith("-10")


def test_cli(env, tmp_path, monkeypatch, capsys):
    from blamixfiles import cli
    from blamixfiles.models import open_or_create
    store = open_or_create(tmp_path / "v.bfv", "pw", create=True)
    env.site.name = "web"
    store.upsert(env.site)
    monkeypatch.setattr(cli, "store", lambda: store)
    monkeypatch.setattr(cli, "resolve", lambda target: (env.site.copy(), "/app"))

    def run(*args):
        with pytest.raises(SystemExit) as done:
            cli.main(["deploy", *args])
        return done.value.code, capsys.readouterr().out

    assert run(str(env.local), "web:/app", "--save", "site", "--shared", "uploads")[0] == 0
    assert store.find_deploy("SITE")["shared"] == ["uploads"] and not (env.app / "releases").exists()
    assert run("site")[0] == 0
    time.sleep(0.01)
    assert run("site")[0] == 0
    code, out = run("site", "--rollback")
    assert code == 0 and "current is now release" in out
    assert len(open_or_create(tmp_path / "v.bfv", "pw", create=False).deploy_profiles) == 1
