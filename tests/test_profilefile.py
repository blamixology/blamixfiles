"""Profiles as YAML files: export here, run with -f on a machine that only has a matching site."""
import json
import shutil

import pytest

from blamixfiles import cli
from blamixfiles.core import profilefile as PF
from blamixfiles.core import ssh
from blamixfiles.core.deploy import DeployProfile
from blamixfiles.core.sync import SyncOptions, SyncProfile
from blamixfiles.models import Site, open_or_create
from blamixfiles.paths import vault_path
from servers import PASSWORD, USER, SFTPTestServer
from test_cli import run


def _site(srv, name="web"):
    site = Site(name=name, protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
    store = open_or_create(vault_path(), "master", create=not vault_path().exists())
    store.upsert(site)
    try:
        ssh.open_client(site).close()
    except ssh.UnknownHostKey as e:
        ssh.trust_host_key(e.host_id, e.key)
    return store, site


def test_export_then_run_from_the_file(tmp_path, capsys, monkeypatch):
    root, repo = tmp_path / "srv", tmp_path / "repo"
    (root / "www").mkdir(parents=True)
    (root / "www" / "old.txt").write_text("old")
    (repo / "dist").mkdir(parents=True)
    (repo / "dist" / "index.html").write_text("<p>")
    (repo / "dist" / "map.js.map").write_text("{}")
    monkeypatch.setenv("BLAMIXFILES_VAULT_PASSWORD", "master")
    with SFTPTestServer(root) as srv:
        store, site = _site(srv)
        opt = SyncOptions(mirror=True, excludes=["*.map"], tolerance=2.0)
        store.save_profile(SyncProfile("Deploy web", site.id, str(repo / "dist"), "/www", opt,
                                       after_command="echo local", webhook_url="https://hooks.example/T0KEN"
                                       ).to_dict())
        code, out, err = run(capsys, "sync", "Deploy web", "--dry-run", "--json")
        assert code == 0, err
        saved_plan = json.loads(out)

        file = repo / "deploy.yaml"
        code, _, err = run(capsys, "profile", "export", "Deploy web", "-o", str(file))
        assert code == 0, err
        text = file.read_text("utf-8")
        assert "local: dist\n" in text and "site: web\n" in text and "not in this file" in text
        for secret in (PASSWORD + "\n", "T0KEN", "echo local", "127.0.0.1", site.id):
            assert secret not in text.replace("site: web", "")

        # another machine: a copy of the repository, an empty vault with a site of the same name
        other = tmp_path / "checkout"
        shutil.copytree(repo, other)
        vault_path().unlink()
        _site(srv)
        code, out, err = run(capsys, "sync", "-f", str(other / "deploy.yaml"), "--dry-run", "--json")
        assert code == 0 and json.loads(out) == saved_plan, err
        code, _, err = run(capsys, "sync", "-f", str(other / "deploy.yaml"))
        assert code == 3 and "--yes" in err                    # mirroring still has to be allowed
        assert run(capsys, "sync", "-f", str(other / "deploy.yaml"), "--yes")[0] == 0
        assert (root / "www" / "index.html").exists() and not (root / "www" / "old.txt").exists()
        assert not (root / "www" / "map.js.map").exists()

        # no vault at all, the site given as a URL (keys or, here, a password)
        vault_path().unlink()
        cli._store_cache.clear()
        url = f"sftp://{USER}:{PASSWORD}@127.0.0.1:{srv.port}"
        code, out, err = run(capsys, "sync", "-f", str(file), "--site", url, "--dry-run", "--json")
        assert code == 0 and json.loads(out)["actions"] == [], err
        (root / "elsewhere").mkdir()                        # a path in the URL replaces the file's folder
        code, out, _ = run(capsys, "sync", "-f", str(file), "--site", url + "/elsewhere", "--dry-run", "--json")
        assert [a["path"] for a in json.loads(out)["actions"]] == ["index.html"]

        assert "leave them out" in run(capsys, "sync", "x", "-f", str(file))[2]
        assert "sync profile" in run(capsys, "deploy", "-f", str(file))[2]


def test_deploy_round_trip_and_powershell_encoding(tmp_path):
    (tmp_path / "out").mkdir()
    prof = DeployProfile("site", "id", str(tmp_path / "out"), "/srv/app", shared=["uploads"], keep=3,
                         after="systemctl reload app")
    file = tmp_path / "d.yaml"
    file.write_text(PF.dump(PF.DEPLOY, prof, "web", str(tmp_path)), encoding="utf-16")
    loaded = PF.load(str(file))
    assert (loaded.kind, loaded.site) == ("deploy", "web")
    prof.site_id = ""
    assert loaded.profile == prof


@pytest.mark.parametrize("change, why", [
    ("options: {mirorr: true}", "mirorr"),
    ("options: {mirror: 'yes'}", "mirror"),
    ("options: {direction: up}", "upload"),
    ("options: {max_size: -1}", "max_size"),
    ("webhook_url: https://example.com", "webhook_url"),
    ("options: [mirror]", "options"),
])
def test_mistakes_in_a_file_are_errors(tmp_path, change, why):
    file = tmp_path / "s.yaml"
    file.write_text(f"blamixfiles: 1\ntype: sync\nname: n\nsite: web\nlocal: .\nremote: /www\n{change}\n")
    with pytest.raises(PF.ProfileFileError, match=why):
        PF.load(str(file))


@pytest.mark.parametrize("text", ["", "a: [", "blamixfiles: 2\ntype: sync\n", "blamixfiles: 1\ntype: sync\n",
                                  "!!python/object/apply:os.system ['echo no']\n"])
def test_not_a_profile(tmp_path, text):
    file = tmp_path / "s.yaml"
    file.write_text(text)
    with pytest.raises(PF.ProfileFileError):
        PF.load(str(file))
