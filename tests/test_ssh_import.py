"""Importing ~/.ssh/config and PuTTY sessions, and opening an SSH host alias."""
from __future__ import annotations

import pytest

from blamixfiles import importers as I
from blamixfiles.core import ssh
from blamixfiles.core.backends import open_backend
from blamixfiles.models import Store
from blamixfiles.quickopen import from_address
from blamixfiles.vault import Vault
from servers import PASSWORD, SFTPTestServer

CONFIG = """
# comment
Include conf.d/*.conf

Host web
    HostName web.example.com
    User deploy
    Port 2222
    ProxyJump inner
Host inner
    HostName 10.0.0.2
    ProxyJump bastion
Host db
    HostName=db.example.com
    ProxyJump admin@bastion:2200,inner
Host loop
    ProxyJump loop
Host cmd
    ProxyCommand nc %h %p
Match exec "touch should-not-run"
    User nobody
Host *
    User everyone
    IdentityFile ~/.ssh/id_test
"""


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BLAMIXFILES_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(ssh, "_unsaved", {})
    (tmp_path / ".ssh" / "conf.d").mkdir(parents=True)


def write(tmp_path, text=CONFIG):
    (tmp_path / ".ssh" / "config").write_text(text)
    (tmp_path / ".ssh" / "conf.d" / "a.conf").write_text("Host bastion\n  HostName bastion.example.com\n  User jump\n")
    return tmp_path / ".ssh" / "config"


def test_config_imports_as_linked_sites(tmp_path):
    sites, notes = I.import_ssh_config(write(tmp_path))
    store = Store(Vault.create(tmp_path / "v", "pw"), {})
    store.save = lambda: None
    store.import_sites(sites)
    web = store.find("web")
    assert (web.host, web.port, web.username, web.protocol) == ("web.example.com", 2222, "deploy", "sftp")
    assert web.auth == "key" and web.key_path.replace("\\", "/").endswith(".ssh/id_test")
    inner = store.sites[web.jump_id]
    bastion = store.sites[inner.jump_id]
    assert (inner.host, inner.username) == ("10.0.0.2", "everyone")
    assert (bastion.host, bastion.username, bastion.jump_id) == ("bastion.example.com", "jump", "")
    # a chain: admin@bastion:2200 first, then inner through *that*, then db
    db = store.find("db")
    second = store.sites[db.jump_id]
    first = store.sites[second.jump_id]
    assert (second.host, first.host, first.port, first.username) == ("10.0.0.2", "bastion.example.com", 2200, "admin")
    assert second.name == "inner (other route)" and second.id != inner.id
    assert store.import_sites(I.import_ssh_config(tmp_path / ".ssh" / "config")[0]) == 0      # again: nothing new
    assert any("loop" in n for n in notes) and any("ProxyCommand" in n for n in notes)
    assert any("Match" in n for n in notes) and not (tmp_path / "should-not-run").exists()


def test_alias_connects_through_its_jump_host(tmp_path):
    root = tmp_path / "srv"
    root.mkdir()
    (root / "hello.txt").write_text("hi")
    with SFTPTestServer(root) as outer, SFTPTestServer(root) as inner:
        write(tmp_path, f"""
Host target
    HostName 127.0.0.1
    Port {inner.port}
    ProxyJump hop
Host hop
    HostName 127.0.0.1
    Port {outer.port}
Host *
    User tester
""")
        store = Store(Vault.create(tmp_path / "v", "pw"), {})
        site, path = from_address(store, "ssh target")
        assert (site.name, site.port, path) == ("target", inner.port, "")
        assert from_address(store, "target:/sub")[0].id == site.id       # stable ids
        jump = ssh.resolve_site(site.jump_id)
        assert jump.port == outer.port and not store.sites               # nothing was saved
        site.auth = jump.auth = "password"
        site.password = jump.password = PASSWORD
        for _ in range(2):
            try:
                open_backend(site).close()
            except ssh.UnknownHostKey as e:
                ssh.trust_host_key(e.host_id, e.key)
        b = open_backend(site)
        assert [e.name for e in b.list("/")] == ["hello.txt"]
        b.close()


def test_address_bar_still_takes_urls_and_hosts(tmp_path):
    write(tmp_path)
    store = Store(Vault.create(tmp_path / "v", "pw"), {})
    assert from_address(store, "sftp://u@web/x")[0].host == "web"
    assert from_address(store, "other.example.com:2200")[0].port == 2200
    assert from_address(store, "u@other.example.com")[0].username == "u"
    assert from_address(store, "web")[0].host == "web.example.com"


def test_putty_sessions(tmp_path):
    folder = tmp_path / "sessions"
    folder.mkdir()
    (folder / "My%20server").write_text("HostName=root@srv.lan\nPortNumber=2022\nProtocol=ssh\n"
                                        "PublicKeyFile=C:\\keys\\a.ppk\nProxyMethod=2\nProxyHost=p\nProxyPort=1080\n")
    (folder / "old").write_text("HostName=h\nProtocol=telnet\n")
    (folder / "plain").write_text("HostName=h\nUserName=u\nProtocol=ssh\nPortNumber=22\nProxyMethod=5\n")
    (folder / "Default%20Settings").write_text("HostName=\nProtocol=ssh\n")
    sites, notes = I.import_putty(str(folder))
    a, b = sites
    assert (a.name, a.host, a.port, a.username, a.auth) == ("My server", "srv.lan", 2022, "root", "key")
    assert (a.proxy, a.key_path) == ("socks5://p:1080", "C:\\keys\\a.ppk")
    assert (b.name, b.port, b.auth, b.proxy) == ("plain", 0, "agent", "")
    assert len(notes) == 1 and "plain" in notes[0]


def test_cli_import_and_alias(tmp_path, monkeypatch, capsys):
    from blamixfiles import cli
    write(tmp_path)
    monkeypatch.setattr(cli, "_store_cache", [Store(Vault.create(tmp_path / "v", "pw"), {})], raising=False)
    monkeypatch.setattr(cli, "store", lambda s=Store(Vault.create(tmp_path / "v2", "pw"), {}): s)
    site, path = cli.resolve("web:/var/www")
    assert (site.host, path) == ("web.example.com", "/var/www")
    with pytest.raises(cli.UsageError, match="SSH config"):
        cli.resolve("nothing:/x")
    cli.store().save = lambda: None
    with pytest.raises(SystemExit) as done:
        cli.main(["import", "ssh"])
    assert done.value.code == 0
    assert "Imported" in capsys.readouterr().out
