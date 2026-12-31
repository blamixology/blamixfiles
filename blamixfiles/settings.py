"""Non-secret preferences (plain JSON next to the vault)."""
from __future__ import annotations

import json

from .paths import settings_path

DEFAULTS = {
    "window_geometry": "",
    "window_state": "",
    "policy": "ask",
    "workers": 4,
    "symlinks": "follow",      # follow | skip | recreate
    "wait_online_minutes": 60, # wait this long for a lost server before failing (0 = don't)
    "preserve_mtime": True,
    "last_local_dir": "",
    "limit_up_kb": 0,          # speed limits in KB/s, 0 = unlimited
    "limit_down_kb": 0,
    "verify_checksums": False, # compare SHA-256/MD5 after each transfer
    "show_tree": True,         # folder tree above each file list
    "notifications": True,     # say when transfers finish or fail while the window is in the background
    "language": "",            # "", "en" or "ro"; "" follows the system
    "keep_in_tray": False,     # closing the window leaves the app running in the tray
    "restore_tabs": True,      # reopen site tabs (and their folders) on start
    "open_tabs": [],
    "theme": "Midnight",       # a theme name or "System"
    "show_sidebar": True,      # the server list on the left
    "check_updates": True,     # daily check against GitHub Releases (an admin policy can lock it off)
    "last_update_check": 0,
    "skip_version": "",        # "Skip this version" in the update dialog
    "crash_seen": 0,           # newest crash report already offered (time)
    "blamixshell_path": "",    # "" = find BlamixShell where it's usually installed
    "external_editor": "",     # program for "Edit in another app" ("" = the system default app)
}


class Settings:
    def __init__(self):
        self.data = dict(DEFAULTS)
        try:
            self.data.update(json.loads(settings_path().read_text("utf-8")))
        except (OSError, ValueError):
            pass

    def __getitem__(self, key):
        return self.data.get(key, DEFAULTS.get(key))

    def __setitem__(self, key, value):
        self.data[key] = value

    def save(self) -> None:
        try:
            settings_path().write_text(json.dumps(self.data, indent=2), "utf-8")
        except OSError:
            pass
