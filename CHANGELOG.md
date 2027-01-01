# Changelog

## Unreleased

## 1.3.0 - 2027-01-01

- Delete shows live progress (items removed, the current one, a Stop button), drops items from the list as they go, and shows a dialog when something can't be deleted; FTP also removes hidden files the server doesn't list.
- Transfers are written to a `.blamixfiles-part` file and renamed when complete; resume starts over when the source changed; half files are no longer synced.
- Mirror sync deletes only after all transfers succeeded (nothing is deleted if one failed or was cancelled); a case-only rename no longer risks deleting the new file.
- When the connection is lost the queue waits for the server (1 hour by default, `--wait-online` on the command line) instead of failing after three tries.
- Large queues are much faster (20,000 small files over SFTP: 3.4x in the benchmark). Fixed: uploading over a symlink on SFTP replaced the link instead of writing through it.
- Symbolic links can be followed, skipped or recreated (transfers, sync profiles, `--links`); a folder link that loops no longer uploads forever.
- Copying within one server is done by the server (SFTP/SCP, S3, WebDAV, Google Drive, Dropbox, OneDrive); new *Duplicate* in the right-click menu. S3 renames of files over 5 GB work now.
- Server-to-server copies no longer need a temporary file for most targets, respect both sites' speed limits, are verified when checksums are on, and never leave a half file under the final name.
- New per-site option for SFTP/SCP: send or fetch new folders of many small files as one tar stream. Fixed: SCP sites could get a cut-off folder listing or command output from OpenSSH servers.
- Two-way sync profiles remember the last run: deletes now propagate (also in scheduled and `--yes` runs; they never did before), one-sided changes go the right way, and files changed on both sides can be kept as two copies (`--keep-both`)
- Filters for sync and watch use `.gitignore` syntax, can read the folder's `.gitignore` files (`--gitignore`), and sync can be limited by size and age (`--max-size`, `--newer`). A trailing `/` now means folders only; mirror mode no longer deletes a folder that holds left-out files
- Sync can keep what it replaces or deletes in `.blamixfiles-backup` (`--backup`), and undo the last runs (*Sync → Undo last sync*, `sync --undo`)
- Release deploy for SSH sites: releases folder, shared folders, atomic `current` switch, commands before and after, rollback (*Sync → Release deploy*, `blamixfiles deploy`)
- SOCKS5 and HTTP proxy per site, or the system setting (all protocols except SMB)
- Import from `~/.ssh/config` (ProxyJump as jump hosts) and PuTTY; SSH host names work in quick connect and the CLI
- Share links (S3, Dropbox, Google Drive, OneDrive, Nextcloud); S3 storage class and object versions
- Sync and deploy profiles as YAML files: `profile export`, `sync -f`, `deploy -f`, with a CI example
- `blamixfiles mcp`: AI assistants can work with saved sites (read-only unless a site allows changes)
- Two transfers to the same file no longer run at once: pressing Duplicate twice could leave no copy
- Command line: `cp` (server to server), `cat`, `chmod`, and `--json` on every command that prints a result
- The app is also in Romanian (*View → Language*; follows the system by default)
- Fixed: deleting a Windows folder junction for good removes the junction (it failed with an error); cloud-synced folders are no longer mistaken for junctions
- *Disk usage…*: folder sizes as a tree with bars, free space where reported, delete from there; `du` prints free space too
- Compress and extract (zip, tar.gz; 7z read), here and on SSH servers, look inside archives, and *Download as archive*. New dependency: py7zr
- Notifications when transfers finish or fail while the window is in the background, taskbar progress, a tray menu (pause, speed limits, watches) and *keep running in the tray*
- Quick preview (Space): pictures, the start of text files and the first page of PDFs in a side panel, for local and server files. Narrow file lists now hide Owner, Permissions and Modified before squeezing out the names
- Fix: renaming onto a name that already exists replaced that file without asking; the app and terminal UI now refuse
- Delete on this computer goes to the Recycle Bin / Trash (Shift+Delete is permanent); Ctrl+Z undoes renames, moves and bulk renames, on either side and in the terminal UI
- Azure Blob Storage (account key or SAS token; access tiers, share links, versions) and Google Cloud Storage (HMAC keys)

- Don't run two transfers to the same target at once (f914d23)
- Fix the flaky Azure resumed-upload test (3e6f08c)
- Profiles as files: profile export, sync -f, deploy -f (A3) (09197d2)
- MCP server: AI assistants work with saved sites (A2) (367174a)
- Command line: cp, cat, chmod and --json everywhere (A1) (d9c5f25)
- Romanian translation and a language setting (U6) (dca134f)
- Delete a junction itself, and don't take cloud folders for junctions (9d7c13e)
- Disk usage view and free space (U5) (ef1ad06)
- Compress, extract and look inside archives (U4) (d2bb1eb)
- Notifications, taskbar progress and a tray menu (U3) (1ba0cf9)
- Quick preview panel (U2) (9f6a1e4)
- Don't let a rename replace an existing file (fc2072d)
- Trash for local deletes, and undo for renames (U1) (f12d934)
- Azure Blob Storage and Google Cloud Storage (C4) (265c8a6)
- Share links, S3 storage class and object versions (5ffb128)
- Import from ~/.ssh/config and PuTTY; SSH host names work directly (5a3d874)
- SOCKS5 and HTTP proxy per site (3609555)
- Release deploy with rollback (13a901f)
- Sync backups and undo (5e771f2)
- Sync filters: .gitignore, size and age limits (396099d)
- Two-way sync that remembers the last run (5dd89ad)
- Test: remove the looping folder link afterwards (95d1229)
- Small files over SSH: send new folders as one tar stream (76641f2)
- Server-to-server copy: stream through memory, limit and verify (b3cd74b)
- Server-side copy within one server; Duplicate (f62da58)
- Symbolic links: follow, skip or recreate; stop on looping folder links (0b84633)
- Transfer queue: much faster with many small files; keep SFTP symlinks (8398c9a)
- Transfer queue: wait for an unreachable server instead of failing (feb91de)
- Sync: delete only after every transfer succeeded (5c38388)
- Transfers go to a part file and are renamed when complete (a92384c)
- Roadmap 2: transfer safety, speed, sync/deploy and automation plan (041c71d)
- Delete: live progress with a Stop button, failures shown in a dialog; FTP removes hidden files (1672fa0)
- File lists: New file (right-click and toolbar), opens it in the editor (d142c32)

## 1.2.0 - 2026-10-09

- Editor: Markdown as text, side by side, or the formatted page (from BlamixShell); screenshot (b5f12d9)
- Fix: 'Do this for all remaining files' kept asking (parallel workers each asked); the answer now lasts for the batch only (ee1af43)
- README: all features grouped by task, install table, screenshot gallery; ./dev.sh screenshots (27b64cb)

## 1.1.1 - 2026-10-08

- Tests: shut Qt down in order at the end of the run (Linux segfault at exit after all tests passed) (4eef590)
- Open in BlamixShell (BlamixShell --connect user@host:port [--key] [--jump], needs BlamixShell 1.17+) (d9c7a9d)

## 1.1.0 - 2026-10-08

- 1.1: cloud drives (Google Drive, Dropbox, OneDrive) and SMB; server search, folder sizes, bulk rename, file compare, server-to-server copy, queue order, scheduled syncs with hooks, watch list, SSH key setup, diagnostics (8dc9f8a)

## 1.0.1 - 2026-10-07

- Keychain on macOS/Linux: store the password as ASCII (macOS prints non-ASCII passwords as hex) (1bb462d)

## 1.0.0 - 2026-10-07

- 1.0: CLI mkdir/rm/mv/log and --json, per-site speed limits, transfer log, TUI 2FA/view/edit/sites/themes, Linux and macOS updates, accessibility, more tests (09075ac)

## 0.6.3 - 2026-10-06

- Remove the bright 1px line along the tab bar (Fusion frame colors follow the theme background) (013a8df)

## 0.6.2 - 2026-10-06

- Show the version in the sidebar footer (click for About) (886e171)

## 0.6.1 - 2026-10-06

- TUI: keep the cursor on refresh (fixes flaky copy test); updater script: escape the exe path (18a7222)

## 0.6.0 - 2026-10-06

- Folder tree and server list: one-piece selection/hover highlight (no seam, no accent block) (77854d4)
- Tabs: draw the tab icon ourselves so icon, label and close button share one line (7fb34a4)

## 0.5.0 - 2026-10-06

- Live theme switching (no restart), follow the OS light/dark setting while running (f12eb9f)

## 0.4.1 - 2026-10-06

- MSI: drop the desktop shortcut (Desktop on another drive broke upgrades, error 1307); create it from the app; updater retries without rollback (09bab84)

## 0.4.0 - 2026-10-06

- Terminal UI: blamixfiles tui (browse, copy, rename, delete over SSH) (fb06ab1)
- README: badges (tests, build, release, downloads, license, python, platforms) (92e89fe)

## 0.3.0 - 2026-10-05

- Updates: daily check, one-click install (MSI/portable), install from file (b6160b3)

## 0.2.0 - 2026-10-05

- Six themes; hide the server list (Ctrl+B); own tab close button (12d0bd6)
- File list: dotfiles were drawn black on dark; use the muted theme color (c2e3858)

## 0.1.0 - 2026-10-05

First release: SFTP, SCP, FTP/FTPS, WebDAV and S3 client with a dual-pane browser, a transfer queue that
survives restarts (with speed limits), a built-in editor that saves straight to the server,
compare & sync with a preview of every change, an encrypted vault, FileZilla import and a CLI.
Also: jump hosts, folder trees, drag to the desktop, checksum verification, bookmarks, a
command palette, tab restore, FTP keep-alive and a Windows installer.
Watch a local folder and upload every change (app and `blamixfiles watch`); big S3 and Nextcloud
uploads resume after a crash or restart; About dialog with "made by Blamixology".
Import from WinSCP and BlamixShell; FTP server time zone correction; edit files in another app
(VS Code, Notepad++, …) with upload on save.
Unlock the vault with the OS keychain (Windows Credential Manager, macOS Keychain, Linux Secret Service;
the CLI uses it too); six themes like BlamixShell plus "follow the system" (View → Theme); the server list can be hidden (Ctrl+B).

- dev.sh release: force UTF-8 so commit subjects with arrows don't crash on Windows (9cecdfa)
- Unlock vault with OS keychain; light and system theme; Open in BlamixShell prepared (commented out) (06ecce5)
- Import from WinSCP and BlamixShell; FTP server time zone; edit in another app (ff46754)
- Watch folder & upload changes; resumable S3 multipart and Nextcloud chunked uploads (059e729)
- About: made by Blamixology (logo + link); CI: Node 24 actions, MSI and portable apps as separate downloads (ed8e1d7)
- Jump hosts, folder trees, drag to desktop, tab restore, checksums, MSI, bookmarks, Ctrl+K (18230d0)
- SCP, WebDAV and S3 support; clearer selftest (1d7d1b9)
- SCP, WebDAV and S3 support (fc8b544)
- Compare & sync with preview, sync profiles, blamixfiles sync (6e4f731)
- Saved transfer queue, speed limits, release builds for Windows/macOS/Linux (22e6112)
- BlamixFiles 0.1 dev: SFTP/FTP/FTPS client, queue, editor, vault, CLI, dev.sh (650f015)
- BlamixFiles 0.1 dev: SFTP/FTP/FTPS client, queue, editor, vault, CLI, dev.sh (6df8140)
Updates: a quiet daily check on GitHub Releases, one-click install for the MSI and portable Windows builds, and
"Install update from file…" (with SHA-256 check) for computers without internet; admins can switch the check off
(`BLAMIXFILES_UPDATE_CHECK=off` or `policy.ini`).
Terminal UI (`blamixfiles tui`): browse and copy between this computer and a server from any terminal, even over SSH.
Installer: no desktop shortcut in the MSI any more (a Desktop folder on another drive made upgrades fail with error 1307);
File → Create desktop shortcut does it from the app, and the in-app updater retries once without rollback files.
1.0: CLI `mkdir`, `rm`, `mv`, `log` and `--json` results; speed limits per site and a transfer log (View → Transfer log…);
the terminal UI got SSH two-factor prompts, view/edit files, site management and the app's themes; updates on
Linux and macOS; named controls for screen readers and F6 to switch lists; more tests (MSI upgrade through the
updater's own script, keychain commands, Linux swap script).
1.1: Google Drive, Dropbox, OneDrive and SMB; search a server and folder sizes; bulk rename; compare two files;
server-to-server copy; reorder the queue; scheduled syncs with after-sync commands and webhooks; a live list for
folder watches; SSH key setup (also `keygen` / `copy-id`); diagnostics and crash reports. New CLI commands:
`find`, `du`, `keygen`, `copy-id`, `schedule`, `login`, `diagnostics`.
"Open in BlamixShell" for SSH sites (site list and server list right-click; needs BlamixShell 1.17 or newer).
Editor: Markdown files can be shown as text, side by side with the formatted page, or only the page (like BlamixShell).
New file… in the file lists (right-click or the toolbar): creates an empty file and opens it in the editor.
