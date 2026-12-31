"""`blamixfiles mcp`, driven over stdin/stdout like a real client does."""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from blamixfiles import cli, mcpserver
from blamixfiles.core import ssh
from blamixfiles.models import Site, open_or_create
from blamixfiles.paths import data_dir, transfer_log_path, vault_path
from servers import PASSWORD, USER, SFTPTestServer

ROOT = Path(__file__).resolve().parent.parent
SECRET = "correct-horse-battery"       # saved with a site, and lying around in a file on the server


class Client:
    def __init__(self, *args, modern=False):
        env = dict(os.environ, BLAMIXFILES_HOME=str(data_dir()), BLAMIXFILES_VAULT_PASSWORD="master-secret",
                   BLAMIXFILES_NO_KEYCHAIN="1")
        self.p = subprocess.Popen([sys.executable, "-m", "blamixfiles.cli", "mcp", *args], cwd=ROOT, env=env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.modern, self.n, self.seen = modern, 0, ""
        self.timer = threading.Timer(90, self.p.kill)        # a hung server fails the test, not the run
        self.timer.start()

    def send(self, message: dict) -> None:
        self.p.stdin.write((json.dumps(message) + "\n").encode())
        self.p.stdin.flush()

    def receive(self) -> dict:
        line = self.p.stdout.readline().decode()
        assert line, self.p.stderr.read().decode()
        self.seen += line
        return json.loads(line)

    def request(self, method: str, params: dict | None = None) -> dict:
        self.n += 1
        params = dict(params or {})
        if self.modern:
            params["_meta"] = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                               "io.modelcontextprotocol/clientCapabilities": {}}
        self.send({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        answer = self.receive()
        assert answer["id"] == self.n
        return answer

    def call(self, tool: str, /, **arguments) -> tuple[str, bool]:
        result = self.request("tools/call", {"name": tool, "arguments": arguments})["result"]
        return result["content"][0]["text"], result["isError"]

    def ok(self, tool: str, /, **arguments):
        text, error = self.call(tool, **arguments)
        assert not error, text
        return json.loads(text)

    def no(self, tool: str, /, **arguments) -> str:
        text, error = self.call(tool, **arguments)
        assert error, text
        return text

    def close(self) -> None:
        self.p.stdin.close()
        assert self.p.wait(30) == 0, self.p.stderr.read().decode()
        self.timer.cancel()


def _sites(srv, **changes):
    store = open_or_create(vault_path(), "master-secret", create=not vault_path().exists())
    base = dict(protocol="sftp", host="127.0.0.1", port=srv.port, username=USER, password=PASSWORD)
    for name, extra in changes.items():
        store.upsert(Site(name=name, **base, **extra))
    try:
        ssh.open_client(Site(name="x", **base)).close()
    except ssh.UnknownHostKey as e:
        ssh.trust_host_key(e.host_id, e.key)
    return store


@pytest.fixture
def server(tmp_path):
    root = tmp_path / "srv"
    (root / "www" / "sub").mkdir(parents=True)
    (root / "secret").mkdir()
    (root / "www" / "a.txt").write_text("hello")
    (root / "www" / "config.ini").write_text(f"user={USER}\npassword={SECRET}\n")
    (root / "www" / "blob.bin").write_bytes(b"\0\1\2")
    (root / "secret" / "s.txt").write_text("outside")
    with SFTPTestServer(root) as srv:
        _sites(srv, reader={}, writer={"assistant_write": True},
               prod={"assistant_write": True, "production": True},
               limited={"assistant_write": True, "assistant_folders": "/www", "assistant_max_mb": 1})
        open_or_create(vault_path(), "master-secret", create=False).upsert(
            Site(name="other", protocol="ftp", host="ftp.example", password=SECRET))
        yield root


def test_reading_and_refusing(server, tmp_path):
    local = tmp_path / "work"
    local.mkdir()
    (local / "up.txt").write_text("new")
    c = Client("--local", str(local))
    hello = c.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}})
    assert hello["result"]["protocolVersion"] == "2025-06-18" and "tools" in hello["result"]["capabilities"]
    c.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert c.request("ping")["result"] == {}
    names = [t["name"] for t in c.request("tools/list")["result"]["tools"]]
    assert names == ["list_sites", "list_folder", "search", "read_file", "download", "upload",
                     "sync_preview", "sync_apply"]

    sites = {s["name"]: s for s in c.ok("list_sites")}
    assert {n: s["can_change"] for n, s in sites.items()} == {
        "reader": False, "writer": True, "prod": False, "limited": True, "other": False}
    assert set(sites["reader"]) == {"name", "can_change", "folders"}
    assert [e["name"] for e in c.ok("list_folder", site="reader", path="/www")["entries"]][0] == "sub"
    assert c.ok("search", site="reader", path="/", name="*.ini")[0]["path"] == "/www/config.ini"
    assert c.call("read_file", site="reader", path="/www/a.txt") == ("hello", False)
    assert "***" in c.call("read_file", site="reader", path="/www/config.ini")[0]
    assert "text file" in c.no("read_file", site="reader", path="/www/blob.bin")

    # nothing changes a read-only or a production site
    for site, why in (("reader", "read-only"), ("prod", "production")):
        assert why in c.no("upload", site=site, local_path=str(local / "up.txt"), remote_dir="/www")
        assert why in c.no("sync_apply", site=site, local_dir=str(local), remote_dir="/www")
    assert not (server / "www" / "up.txt").exists()

    # folder and size limits
    assert "outside" in c.no("read_file", site="limited", path="/secret/s.txt")
    assert "outside" in c.no("read_file", site="limited", path="/www/../secret/s.txt")
    assert "outside" in c.no("list_folder", site="limited", path="../secret")
    assert c.call("read_file", site="limited", path="a.txt") == ("hello", False)
    (local / "big.bin").write_bytes(b"x" * (2 * 1024 * 1024))
    assert "limit" in c.no("upload", site="limited", local_path=str(local / "big.bin"), remote_dir="/www")
    (local / "big.bin").unlink()

    # local files: only inside --local, and never the vault
    assert "inside" in c.no("upload", site="writer", local_path=str(vault_path()), remote_dir="/www")
    assert "inside" in c.no("upload", site="writer", local_path=str(local / ".." / "srv"), remote_dir="/www")
    assert "inside" in c.no("download", site="reader", path="/www/a.txt", local_dir=str(tmp_path))

    # only saved sites, and protocol mistakes
    assert "No saved site" in c.no("list_folder", site="sftp://u:p@example.com")
    assert "Unknown argument" in c.no("list_sites", extra="1")
    assert "Missing" in c.no("read_file", site="reader")
    assert c.request("tools/call", {"name": "rm", "arguments": {}})["error"]["code"] == -32602
    assert c.request("resources/list")["error"]["code"] == -32601
    c.p.stdin.write(b"not json\n")
    c.p.stdin.flush()
    assert c.receive()["error"]["code"] == -32700
    c.close()

    for secret in (SECRET, "master-secret"):
        assert secret not in c.seen and secret not in transfer_log_path().read_text("utf-8")
    log = transfer_log_path().read_text("utf-8")
    assert "mcp:read_file\treader" in log and "failed\tmcp:upload\tprod" in log


def test_copying_and_sync(server, tmp_path, capsys, monkeypatch):
    local = tmp_path / "work"
    (local / "site").mkdir(parents=True)
    (local / "site" / "new.txt").write_text("new")
    (local / "site" / "a.txt").write_text("a longer text than on the server")
    c = Client("--local", str(local), modern=True)
    found = c.request("server/discover")["result"]
    assert "2026-07-28" in found["supportedVersions"] and found["resultType"] == "complete"

    assert c.ok("download", site="reader", path="/www/a.txt", local_dir=str(local / "dl"))["done"] == 1
    (local / "dl" / "a.txt").write_text("mine")
    assert c.ok("download", site="reader", path="/www/a.txt", local_dir=str(local / "dl"))["skipped"] == 1
    assert (local / "dl" / "a.txt").read_text() == "mine"
    c.ok("download", site="reader", path="/www/a.txt", local_dir=str(local / "dl"), overwrite=True)
    assert (local / "dl" / "a.txt").read_text() == "hello"

    preview = c.ok("sync_preview", site="writer", local_dir=str(local / "site"), remote_dir="/www")
    monkeypatch.setenv("BLAMIXFILES_VAULT_PASSWORD", "master-secret")
    with pytest.raises(SystemExit):
        cli.main(["sync", str(local / "site"), "writer:/www", "--dry-run", "--json"])
    cli._store_cache.clear()
    assert preview == json.loads(capsys.readouterr().out)
    assert not (server / "www" / "new.txt").exists()

    done = c.ok("sync_apply", site="writer", local_dir=str(local / "site"), remote_dir="/www")
    assert done["result"]["failed"] == [] and (server / "www" / "new.txt").read_text() == "new"
    assert (server / "www" / "config.ini").exists()                 # nothing is deleted

    assert c.ok("upload", site="writer", local_path=str(local / "site" / "new.txt"),
                remote_dir="/www/sub")["done"] == 1
    # unticking the site in the app takes effect without restarting the server
    store = open_or_create(vault_path(), "master-secret", create=False)
    writer = next(s for s in store.sites.values() if s.name == "writer")
    writer.assistant_write = False
    store.upsert(writer)
    assert "read-only" in c.no("upload", site="writer", local_path=str(local / "site"), remote_dir="/www")
    assert c.request("tools/list")["result"]["resultType"] == "complete"
    c.close()


def test_without_local_and_one_site(server):
    c = Client("--site", "reader")
    assert [t["name"] for t in c.request("tools/list")["result"]["tools"]] == [
        "list_sites", "list_folder", "search", "read_file"]
    assert [s["name"] for s in c.ok("list_sites")] == ["reader"]
    assert "No saved site" in c.no("list_folder", site="writer")
    c.close()


def test_links_do_not_lead_out(tmp_path):
    site = Site(name="s", assistant_folders="/www")
    backend = SimpleNamespace(join=lambda a, b: a.rstrip("/") + "/" + b, home=lambda: "/",
                              stat=lambda p: SimpleNamespace(is_link=p == "/www/out"))
    with pytest.raises(mcpserver.Refused, match="link"):
        mcpserver.remote_path(site, backend, "/www/out/passwd")
    with pytest.raises(mcpserver.Refused, match="link"):
        mcpserver.no_links(site, [SimpleNamespace(is_link=True, path="/www/d/out")])
    mcpserver.no_links(Site(name="open"), [SimpleNamespace(is_link=True, path="/www/d/out")])

    work, elsewhere = tmp_path / "work", tmp_path / "elsewhere"
    (work / "d").mkdir(parents=True)
    elsewhere.mkdir()
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(elsewhere), str(work / "d" / "j"))
    else:
        os.symlink(elsewhere, work / "d" / "j")
    server = mcpserver.Server(SimpleNamespace(), [str(work)])
    with pytest.raises(mcpserver.Refused, match="link"):
        server._local_files(str(work / "d"))
    with pytest.raises(mcpserver.Refused, match="inside"):
        server._local(str(work / "d" / "j"))
