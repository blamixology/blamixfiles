import argparse
import json
from types import SimpleNamespace

import pytest

from blamixfiles import cli
from blamixfiles.core import ssh
from blamixfiles.models import Site, open_or_create
from blamixfiles.paths import vault_path
from servers import PASSWORD, USER, SFTPTestServer


def run(capsys, *args) -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as ei:
        cli.main(list(args))
    out = capsys.readouterr()
    cli._store_cache.clear()
    return ei.value.code, out.out, out.err


def test_cli_roundtrip(tmp_path, capsys, monkeypatch):
    root = tmp_path / "srv"
    (root / "www").mkdir(parents=True)
    (root / "www" / "a.txt").write_text("hello")
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port,
                    username=USER, password=PASSWORD)
        open_or_create(vault_path(), "master", create=True).upsert(site)
        monkeypatch.setenv("BLAMIXFILES_VAULT_PASSWORD", "master")
        # unknown host key without a terminal -> refused, exit code 3
        code, _, err = run(capsys, "ls", "web:/www")
        assert code == 3 and "not trusted" in err
        try:
            ssh.open_client(site)
        except ssh.UnknownHostKey as e:
            ssh.trust_host_key(e.host_id, e.key)

        code, out, _ = run(capsys, "sites")
        assert code == 0 and "web" in out
        code, out, _ = run(capsys, "ls", "web:/www")
        assert code == 0 and "a.txt" in out

        dl = tmp_path / "dl"
        code, out, _ = run(capsys, "get", "web:/www", str(dl))
        assert code == 0 and (dl / "www" / "a.txt").read_text() == "hello"

        up = tmp_path / "up.txt"
        up.write_text("uploaded")
        url = f"sftp://{USER}:{PASSWORD}@127.0.0.1:{srv.port}/www"
        code, out, _ = run(capsys, "put", str(up), url)
        assert code == 0 and (root / "www" / "up.txt").read_text() == "uploaded"

        code, _, err = run(capsys, "ls", "nosuch:/")
        assert code == 3 and "No saved site" in err
        monkeypatch.setenv("BLAMIXFILES_VAULT_PASSWORD", "wrong")
        code, _, err = run(capsys, "sites")
        assert code == 3 and "Wrong master password" in err


def test_cli_sync(tmp_path, capsys, monkeypatch):
    from blamixfiles.core import sync as S
    root = tmp_path / "srv"
    (root / "www").mkdir(parents=True)
    (root / "www" / "stale.txt").write_text("old")
    local = tmp_path / "dist"
    local.mkdir()
    (local / "app.js").write_text("console.log(1)")
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port,
                    username=USER, password=PASSWORD)
        store = open_or_create(vault_path(), "master", create=True)
        store.upsert(site)
        store.save_profile(S.SyncProfile("deploy", site.id, str(local), "/www",
                                         S.SyncOptions(mirror=True)).to_dict())
        monkeypatch.setenv("BLAMIXFILES_VAULT_PASSWORD", "master")
        try:
            ssh.open_client(site)
        except ssh.UnknownHostKey as e:
            ssh.trust_host_key(e.host_id, e.key)

        code, out, _ = run(capsys, "sync", "deploy", "--dry-run")
        assert code == 0 and "Upload" in out and "Delete on server" in out
        assert not (root / "www" / "app.js").exists()             # dry run changed nothing

        code, _, err = run(capsys, "sync", "deploy")              # deletes need --yes in scripts
        assert code == 3 and "--yes" in err and (root / "www" / "stale.txt").exists()

        code, out, _ = run(capsys, "sync", "deploy", "--yes")
        assert code == 0 and (root / "www" / "app.js").exists() and not (root / "www" / "stale.txt").exists()

        code, out, _ = run(capsys, "sync", str(local), "web:/www", "--json")
        import json
        assert code == 0 and json.loads(out)["actions"] == []     # in sync now

        # an upload that fails keeps the old files, and the run reports it
        (root / "www" / "old.txt").write_text("old")
        (local / "new.js").write_text("new")
        from blamixfiles.core.backends.sftp import SFTPBackend

        def refuse(*a, **k):
            raise PermissionError("disk full")
        with monkeypatch.context() as m:
            m.setattr(SFTPBackend, "upload", refuse)
            code, out, _ = run(capsys, "sync", "deploy", "--yes", "--json")
        doc = json.loads(out)
        assert code == 1 and doc["deleted"] == [] and "Nothing was deleted" in doc["deletes_skipped"]
        assert (root / "www" / "old.txt").exists()

        code, out, _ = run(capsys, "profiles")
        assert "deploy" in out and "[mirror]" in out


def test_cli_mkdir_mv_rm_and_json(tmp_path, capsys, monkeypatch):
    import json
    root = tmp_path / "srv"
    (root / "www").mkdir(parents=True)
    (root / "www" / "a.txt").write_text("hello")
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port,
                    username=USER, password=PASSWORD)
        open_or_create(vault_path(), "master", create=True).upsert(site)
        monkeypatch.setenv("BLAMIXFILES_VAULT_PASSWORD", "master")
        try:
            ssh.open_client(site)
        except ssh.UnknownHostKey as e:
            ssh.trust_host_key(e.host_id, e.key)

        assert run(capsys, "mkdir", "web:/www/new/deeper")[0] == 0
        assert (root / "www" / "new" / "deeper").is_dir()
        assert run(capsys, "mv", "web:/www/a.txt", "/www/new/b.txt")[0] == 0
        assert (root / "www" / "new" / "b.txt").read_text() == "hello" and not (root / "www" / "a.txt").exists()

        code, _, err = run(capsys, "rm", "web:/www/new")                     # folder without -r
        assert code == 3 and "-r" in err
        code, _, err = run(capsys, "rm", "-r", "web:/www/new")                # in a script: needs --yes
        assert code == 3 and "--yes" in err
        assert run(capsys, "rm", "-r", "--yes", "web:/www/new")[0] == 0
        assert not (root / "www" / "new").exists()
        assert run(capsys, "rm", "web:/")[0] == 3

        up = tmp_path / "up.txt"
        up.write_text("x")
        code, out, err = run(capsys, "put", "--json", str(up), "web:/www")
        assert out.strip(), err
        doc = json.loads(out)
        assert code == 0 and doc["result"]["done"] == 1 and doc["result"]["failed"] == []

        local = tmp_path / "local"
        local.mkdir()
        (local / "n.txt").write_text("new")
        code, out, err = run(capsys, "sync", "--json", str(local), "web:/www")
        assert out.strip(), (code, err)
        doc = json.loads(out)
        assert code == 0 and doc["actions"] and doc["result"]["done"] >= 1
        assert (root / "www" / "n.txt").read_text() == "new"


def test_cli_find_du_keygen_copy_id_schedule(tmp_path, capsys, monkeypatch):
    import json
    root = tmp_path / "srv"
    (root / "www" / "logs").mkdir(parents=True)
    (root / "www" / "logs" / "a.log").write_bytes(b"x" * 3000)
    (root / "www" / "index.html").write_text("hi")
    with SFTPTestServer(root) as srv:
        site = Site(name="web", protocol="sftp", host="127.0.0.1", port=srv.port,
                    username=USER, password=PASSWORD)
        st = open_or_create(vault_path(), "master", create=True)
        st.upsert(site)
        st.save_profile({"name": "Deploy", "site_id": site.id, "local_dir": str(tmp_path), "remote_dir": "/www",
                         "options": {}})
        monkeypatch.setenv("BLAMIXFILES_VAULT_PASSWORD", "master")
        try:
            ssh.open_client(site)
        except ssh.UnknownHostKey as e:
            ssh.trust_host_key(e.host_id, e.key)

        code, out, _ = run(capsys, "find", "web:/www", "--name", "*.log", "--json")
        assert code == 0 and [h["path"] for h in json.loads(out)] == ["/www/logs/a.log"]
        assert run(capsys, "find", "web:/www", "--name", "nothing-like-this")[0] == 1
        assert run(capsys, "find", "web:/www", "--larger", "huge")[0] == 3
        code, out, _ = run(capsys, "du", "web:/www", "--json")
        assert code == 0 and json.loads(out) == {"bytes": 3002, "files": 2, "folders": 1, "unreadable": 0}

        key = tmp_path / "id_cli"
        code, out, _ = run(capsys, "keygen", str(key), "--no-passphrase", "--comment", "cli-test")
        assert code == 0 and (tmp_path / "id_cli.pub").exists() and "cli-test" in out
        code, out, _ = run(capsys, "copy-id", "web", "--key", str(key) + ".pub")
        assert code == 0 and "Added" in out
        code, out, _ = run(capsys, "copy-id", "web", "--key", str(key) + ".pub")
        assert code == 0 and "Already there" in out

        from blamixfiles.core import schedule as SC
        calls = []
        monkeypatch.setattr(SC, "available", lambda: True)
        monkeypatch.setattr(SC, "install", lambda name, when: calls.append((name, when)))
        monkeypatch.setattr(SC, "listing", lambda: {"Deploy": "every day at 02:00"})
        code, out, err = run(capsys, "schedule", "Deploy", "--daily", "02:00")
        assert code == 0 and calls[0][0] == "Deploy" and calls[0][1].daily == "02:00" and "keychain" in err
        assert run(capsys, "schedule", "Nope", "--daily", "02:00")[0] == 3
        assert run(capsys, "schedule", "Deploy", "--daily", "26:00")[0] == 3
        code, out, _ = run(capsys, "schedule", "--list")
        assert code == 0 and "Deploy" in out and "02:00" in out

        code, out, _ = run(capsys, "diagnostics")
        assert code == 0 and "BlamixFiles" in out and "Python" in out


def test_packaged_app_runs_cli_commands(monkeypatch, capsys):
    """BlamixFiles.exe sync … (a scheduled task) goes to the command line, not the window."""
    from blamixfiles import cli as C
    from blamixfiles import main as M
    seen = []
    monkeypatch.setattr(C, "main", lambda argv: seen.append(argv))
    monkeypatch.setattr(M.sys, "argv", ["BlamixFiles.exe", "sync", "Deploy", "--yes"])
    assert M._cli_from_app() and seen == [["sync", "Deploy", "--yes"]]
    monkeypatch.setattr(M.sys, "argv", ["BlamixFiles.exe", "C:/some/file.txt"])
    assert not M._cli_from_app()
    parser_cmds = set()
    import argparse
    orig = argparse.ArgumentParser.parse_args

    def grab(self, args=None, namespace=None):
        for a in self._actions:
            if isinstance(a, argparse._SubParsersAction):
                parser_cmds.update(a.choices)
        raise SystemExit(0)
    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", grab)
    try:
        C.__dict__["main"]                                      # (patched above)
        monkeypatch.undo()
        monkeypatch.setattr(argparse.ArgumentParser, "parse_args", grab)
        with pytest.raises(SystemExit):
            C.main(["--version"])
    finally:
        monkeypatch.setattr(argparse.ArgumentParser, "parse_args", orig)
    assert parser_cmds and parser_cmds <= C.COMMANDS, parser_cmds - C.COMMANDS


def test_wait_online_argument():
    assert [cli._duration(t) for t in ("90s", "30m", "2h", "0")] == [90, 1800, 7200, 0]
    for bad in ("soon", "5", "-1m", ""):
        with pytest.raises(argparse.ArgumentTypeError):
            cli._duration(bad)


def _web(srv, name="web"):
    site = Site(name=name, protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
    open_or_create(vault_path(), "master", create=not vault_path().exists()).upsert(site)
    try:
        ssh.open_client(site).close()
    except ssh.UnknownHostKey as e:
        ssh.trust_host_key(e.host_id, e.key)
    return site


def test_cli_cp_cat_chmod(tmp_path, capsys, monkeypatch):
    one, two = tmp_path / "one", tmp_path / "two"
    (one / "www" / "css").mkdir(parents=True)
    (two / "backup").mkdir(parents=True)
    (one / "www" / "a.bin").write_bytes(b"\x00\x01binary\n")
    (one / "www" / "css" / "s.css").write_text("body{}")
    monkeypatch.setenv("BLAMIXFILES_VAULT_PASSWORD", "master")
    with SFTPTestServer(one) as first, SFTPTestServer(two) as second:
        _web(first)
        _web(second, "nas")
        code, out, err = run(capsys, "cp", "web:/www", "nas:/backup", "--json")
        assert code == 0, err
        assert json.loads(out)["result"]["done"] == 2
        assert (two / "backup" / "www" / "css" / "s.css").read_text() == "body{}"
        assert run(capsys, "cp", "web:/www/a.bin", "web:/www/css")[0] == 0          # within one server
        assert (one / "www" / "css" / "a.bin").exists()
        url = f"sftp://{USER}:{PASSWORD}@127.0.0.1:{first.port}"                  # same server, other name
        code, out, _ = run(capsys, "cp", "web:/www", url + "/www/css", "--json")
        assert code == 1 and "into itself" in json.loads(out)["result"]["failed"][0]["error"]
        assert run(capsys, "cp", "web:/nope", "nas:/backup")[0] == 3

        code, out, _ = run(capsys, "cat", "web:/www/css/s.css")
        assert (code, out) == (0, "body{}")
        assert run(capsys, "cat", "web:/www")[0] == 3
        code, out, _ = run(capsys, "chmod", "600", "web:/www/a.bin", "--json")
        assert code == 0 and json.loads(out) == {"path": "/www/a.bin", "mode": "600"}
        assert run(capsys, "chmod", "rw", "web:/www/a.bin")[0] == 3


def test_cli_every_command_prints_json(tmp_path, capsys, monkeypatch):
    from blamixfiles.core import deploy, keys, oauth, schedule
    from blamixfiles.core.vfs import Version

    root, local = tmp_path / "srv", tmp_path / "local"
    (root / "www").mkdir(parents=True)
    (root / "www" / "a.txt").write_text("hello")
    local.mkdir()
    (local / "new.txt").write_text("x")
    zilla = tmp_path / "sitemanager.xml"
    zilla.write_text("<FileZilla3><Servers><Server><Host>h.example</Host><Protocol>1</Protocol>"
                     "<User>u</User><Name>old</Name></Server></Servers></FileZilla3>")
    monkeypatch.setenv("BLAMIXFILES_VAULT_PASSWORD", "master")
    # the parts that would reach outside this computer
    monkeypatch.setattr(schedule, "available", lambda: True)
    monkeypatch.setattr(schedule, "listing", lambda: {"p": "daily 02:00"})
    monkeypatch.setattr(deploy, "deploy", lambda *a, **k: deploy.Result("r2", "r1"))
    monkeypatch.setattr(keys, "install", lambda b, line: True)
    monkeypatch.setattr(oauth, "client_for", lambda site: ("id", ""))
    monkeypatch.setattr(oauth, "token_proxy", lambda site: "")
    monkeypatch.setattr(oauth, "authorize", lambda *a, **k: {"refresh_token": "t"})
    used = set()

    def ok(*args, codes=(0,)):
        code, out, err = run(capsys, *args, "--json")
        assert code in codes, f"{args}: {err}"
        used.add(args[0])
        return json.loads(out)

    with SFTPTestServer(root) as srv:
        _web(srv)
        open_or_create(vault_path(), "master", create=False).upsert(Site(name="drive", protocol="gdrive"))
        assert ok("sites")[0]["name"]
        assert ok("ls", "web:/www")[0]["name"] == "a.txt"
        ok("get", "web:/www/a.txt", str(tmp_path / "dl"))
        ok("put", str(local / "new.txt"), "web:/www")
        ok("cp", "web:/www/a.txt", "web:/")
        assert ok("find", "web:/www", "--name", "*.txt")
        assert ok("du", "web:/www")["files"] == 2
        assert ok("mkdir", "web:/www/d") == {"created": "/www/d"}
        assert ok("mv", "web:/www/new.txt", "/www/d/new.txt")["to"] == "/www/d/new.txt"
        ok("chmod", "644", "web:/www/a.txt")
        assert ok("rm", "web:/www/d/new.txt") == {"deleted": "/www/d/new.txt"}
        ok("sync", str(local), "web:/www/d")
        assert ok("log")
        assert "report" in ok("diagnostics")
        made = ok("keygen", str(tmp_path / "key"), "--no-passphrase")
        assert made["public_key"].startswith("ssh-ed25519")
        assert ok("copy-id", "web", "--key", made["public_path"])["added"]
        assert ok("deploy", str(local), "web:/www/app", "--save", "site") == {"saved": "site"}
        assert ok("deploy", "site")["release"] == "r2"
        assert ok("profiles") == []
        assert "type: deploy" in ok("profile", "export", "site")["yaml"]
        assert ok("schedule", "--list") == [{"profile": "p", "schedule": "daily 02:00"}]
        assert ok("import", "filezilla", str(zilla))["added"] == 1
        assert ok("login", "drive")["signed_in"]

    class Cloud:                                                        # a server with links and versions
        caps = SimpleNamespace(extra={"share": "optional", "versions": True})

        def share_link(self, path, seconds):
            return "https://example/x"

        def versions(self, path):
            return [Version("v1", 0.0, 3, latest=True)]

        def home(self):
            return "/"

        def close(self):
            pass
    monkeypatch.setattr(cli, "connect", lambda site: Cloud())
    assert ok("share", "web:/a")["url"] == "https://example/x"
    assert ok("versions", "web:/a")[0]["id"] == "v1"

    every = next(a for a in cli.build_parser()._actions if isinstance(a, argparse._SubParsersAction)).choices
    assert used == set(every) - cli.NO_JSON == cli.COMMANDS - cli.NO_JSON
