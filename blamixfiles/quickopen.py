"""What a short name means: a saved site, else a host alias from ~/.ssh/config."""
from __future__ import annotations

from . import importers
from .core import ssh
from .models import Site, Store


def named_site(store: Store, name: str) -> Site | None:
    """A copy of the saved site, or a site made from the SSH config (not saved)."""
    saved = store.find(name)
    if saved is not None:
        return saved.copy()
    found = importers.ssh_alias(name)
    if found is None:
        return None
    site, jumps = found
    ssh.add_unsaved_sites(jumps)
    return site


def from_address(store: Store, text: str) -> tuple[Site, str]:
    """The address bar: a URL, 'name', 'name:/path', 'ssh name', or [user@]host (SFTP)."""
    text = text.strip()
    if text.startswith("ssh ") and len(text.split()) == 2:
        text = text.split()[1]
    if "://" not in text:
        name, sep, path = text.partition(":")
        if not path.isdigit():                      # host:2222 is a port
            site = named_site(store, name)
            if site is not None:
                if path:
                    site.remote_dir = path
                return site, path
    site, path = Site.from_url(text)
    site.name = site.host
    return site, path
