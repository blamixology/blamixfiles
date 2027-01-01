# BlamixFiles

[![tests](https://github.com/blamixology/blamixfiles/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/blamixology/blamixfiles/actions/workflows/tests.yml)
[![build](https://github.com/blamixology/blamixfiles/actions/workflows/release.yml/badge.svg)](https://github.com/blamixology/blamixfiles/actions/workflows/release.yml)
[![release](https://img.shields.io/github/v/release/blamixology/blamixfiles)](https://github.com/blamixology/blamixfiles/releases/latest)
[![downloads](https://img.shields.io/github/downloads/blamixology/blamixfiles/total)](https://github.com/blamixology/blamixfiles/releases)
[![license](https://img.shields.io/github/license/blamixology/blamixfiles)](LICENSE)
[![python](https://img.shields.io/badge/python-3.10%2B-blue)](pyproject.toml)
[![platforms](https://img.shields.io/badge/platforms-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)](https://github.com/blamixology/blamixfiles/releases/latest)

A free, open-source file transfer client: a modern FileZilla alternative. **SFTP, SCP, FTP/FTPS, WebDAV,
S3, SMB, Google Drive, Dropbox and OneDrive** in one portable app, with a **built-in editor** that saves
straight to the server, **compare & sync** with a preview of every change, and an **encrypted password
vault**. Windows, macOS and Linux, plus a command line and a terminal UI.

![BlamixFiles: this computer on the left, the server on the right, the transfer queue below](docs/screenshots/main.png)

> Sister app to [BlamixShell](https://github.com/blamixology/blamixshell) (SSH client): same vault format,
> same themes, same look, and *Open in BlamixShell* from any SSH site.

**Contents:** [Install](#install) · [Screenshots](#screenshots) · [Features](#features) ·
[Command line](#command-line) · [Cloud drives](#cloud-drives-google-drive-dropbox-onedrive) ·
[Terminal UI](#terminal-ui) · [Development](#development)

## Install

Download from the [latest release](https://github.com/blamixology/blamixfiles/releases/latest):

| System | File |
|---|---|
| Windows (installer) | `BlamixFiles-x.y.z-x64.msi`: for all users or just you; updates itself |
| Windows (portable) | `BlamixFiles-windows-x64.zip`: unzip anywhere, run `BlamixFiles.exe`; your data stays in `data\` next to it |
| macOS (Apple Silicon / Intel) | `BlamixFiles-macos-arm64.zip` / `BlamixFiles-macos-x64.zip` |
| Linux | `BlamixFiles-linux-x64.tar.gz` |
| Command line / terminal UI only | `pip install git+https://github.com/blamixology/blamixfiles` (needs git; for the terminal UI `pip install "blamixfiles[tui] @ git+https://github.com/blamixology/blamixfiles"`, `[gui]` for the app) |

The apps aren't code-signed yet: on Windows, SmartScreen → *More info → Run anyway*; on macOS, right-click →
*Open* the first time.

## Why another FTP client?

| | FileZilla | BlamixFiles |
|---|---|---|
| Saved passwords | base64 in `sitemanager.xml` unless you set a master password | Always encrypted (AES-256-GCM, scrypt); can unlock with the OS keychain |
| Installer | has shipped bundled offers | Clean portable zip or MSI, no bundles, no telemetry |
| Editing a remote file | download → external editor → confirm re-upload | Opens in a tab with syntax highlighting; **Ctrl+S** saves to the server |
| Folder sync | highlights differences; no one-click sync | Compare → preview every change → apply; saved profiles, schedules, hooks |
| S3, WebDAV, cloud drives | paid (FileZilla Pro) | included: S3, WebDAV, SMB, Google Drive, Dropbox, OneDrive |
| Scripting | no scripted transfers | `blamixfiles get/put/ls/find/mv/rm/mkdir/sync` with saved sites, `--json` output |

Also: saves from the editor go to a temp file that is then renamed over the original (no half-written
configs if the connection drops), keep permissions, line endings and encoding, and warn you if someone
else changed the file meanwhile. On 2FA SSH servers you enter the code once; transfers reuse that login.

## Screenshots

| | |
|---|---|
| ![Built-in editor with syntax highlighting](docs/screenshots/editor.png) **Built-in editor:** edit on the server, Ctrl+S saves | ![A Markdown file next to its formatted page](docs/screenshots/editor-markdown.png) **Markdown:** text, side by side, or only the formatted page |
| ![Compare & sync preview](docs/screenshots/sync.png) **Compare & sync:** every change listed before anything happens | ![Search a server](docs/screenshots/search.png) **Search a server** by name, size and age |
| ![Bulk rename preview](docs/screenshots/rename.png) **Bulk rename** with a live preview | ![Command palette](docs/screenshots/palette.png) **Command palette (Ctrl+K):** sites, bookmarks, profiles, actions |
| ![Light theme](docs/screenshots/light.png) **Themes:** six of them (here Light), switched live | ![Nord theme](docs/screenshots/nord.png) **Nord** |
| ![Terminal UI](docs/screenshots/tui.svg) **Terminal UI** for servers without a desktop | |

## Features

### Connect

- **Protocols:** SFTP (password, keys, SSH agent, keyboard-interactive/2FA), SCP (SSH servers without SFTP),
  FTP, FTPS explicit and implicit, WebDAV/WebDAVS (Nextcloud, ownCloud, NAS), S3-compatible storage
  (AWS, Backblaze B2, Cloudflare R2, Wasabi, Hetzner, MinIO, …), **Azure Blob Storage**, **Google Cloud Storage**,
  **SMB** (Windows shares, NAS boxes),
  **Google Drive, Dropbox, OneDrive** (sign in with the browser): all free, no "Pro" tier
- **Site manager:** groups, colors, a **production flag** (red tab, extra confirmation before deleting or
  uploading), per-site parallel transfers and speed limits, a start folder on both sides
- **Jump hosts:** reach servers behind a bastion (chains work)
- **Host keys and certificates:** checked on every connection; unknown or changed ones are shown with their
  fingerprint and must be accepted (self-signed FTPS/WebDAV certificates can be pinned)
- **SSH keys:** right-click an SSH site → *Set up key login…* makes an Ed25519 key, puts it on the server
  (like `ssh-copy-id`) and switches the site to it
- **Import** from FileZilla, WinSCP (WinSCP.ini or the registry, saved passwords included), BlamixShell, PuTTY
  saved sessions and `~/.ssh/config` (ProxyJump becomes jump hosts). A host name from your SSH config also
  works directly in quick connect and the CLI, without importing it
- **Terminals:** *Open SSH terminal here* opens a shell in the folder you're looking at; *Open in BlamixShell*
  hands the site to [BlamixShell](https://github.com/blamixology/blamixshell) 1.17+ (its saved server is reused)
- **Share links:** *Copy share link…* for S3, Google Cloud Storage and Azure (expires, at most 7 days), Dropbox, Google Drive, OneDrive and
  Nextcloud. It asks first, because anyone with the link can read the file. Google Drive links don't expire, and
  Dropbox expiry needs a paid account
- **S3 extras:** choose the storage class of uploads; on buckets with versioning, restore or download older
  versions and bring back deleted files
- **Azure Blob Storage:** the storage account name and an account key or SAS token; access tiers, and versions
  where the account keeps them. A SAS token can't make share links. **Google Cloud Storage:** an HMAC key pair
  (Cloud Storage → Settings → Interoperability); object versions aren't offered
- **Proxies:** SOCKS5 or HTTP (CONNECT) per site, with a login kept in the vault, or this computer's proxy
  setting; works for SSH, FTP/FTPS, WebDAV, S3, Azure, Google Cloud Storage and the cloud drives. SMB can't use one. A site with a proxy
  never connects around it
- **Old FTP servers:** file times from servers that only speak `LIST` are corrected for the server's
  time zone (detected automatically, or set per site), so sync doesn't re-copy unchanged files

### Browse and organise

- **Dual-pane browser:** this computer on the left, the server on the right, each with a folder tree;
  drag & drop between panes, from Explorer/Finder, and out to Explorer/Finder/the desktop; filter, sort,
  rename, delete, new file, new folder, permissions (chmod), copy path; tabs reopen where you left off
- **Quick preview (Space):** a side panel with the selected file, on either side: pictures with their pixel
  size, the start of text files, the first page of a PDF. Server files are only read when you look, big ones not
  at all, and nothing is saved to disk
- **Archives:** make and unpack zip and tar.gz, unpack 7z, and look inside one like a folder (read-only).
  On SSH servers *Compress* and *Extract here* run the server's own `tar`/`zip`/`unzip` with a Stop button,
  and *Download as archive* fetches a folder as one .tar.gz. Always into a new file or folder
- **Disk usage:** right-click a folder for a tree of what takes the space, biggest first with a bar for
  each share, free space where the server says it, and delete from there. `blamixfiles du` shows free
  space too
- **Languages:** English and Romanian, chosen in *View → Language* (it follows the system until you pick)
- **In the background:** a notification when the queue finishes or a transfer fails while you're elsewhere,
  progress on the Windows taskbar button (a count on the macOS dock), and a tray icon to pause, limit speed
  or stop a folder watch. Closing the window can leave it running in the tray (asked when a watch is on; or
  *View → Keep running in the tray*)
- **Way back:** deleting on this computer goes to the Recycle Bin / Trash (**Shift+Delete** deletes for good;
  deletes on a server are still permanent). **Ctrl+Z** undoes the last rename, move or bulk rename on either
  side, and never overwrites a file that has taken the old name since
- **Search a server (Ctrl+Shift+F):** by name (wildcards), size and age, in a folder and everything below it;
  open the result's folder or download the hits. Right-click a folder → **Calculate size**
- **Bulk rename:** select several files → *Rename several…*: find/replace (or regex), change case, number
  them (`photo-{n:03}{ext}`), with a preview that flags clashes before anything is renamed
- **Compare two files:** right-click → *Compare with the other side* shows the differences between the
  file here and the one on the server
- **Bookmarks** for folders you use often, and a **command palette (Ctrl+K)** to jump to any site,
  bookmark, sync profile or action

### Transfer

- **Transfer queue:** parallel transfers per site, whole folders, resume, retry on dropped connections
  (never on wrong passwords), cancel, pause, an "if the file exists" policy (ask, overwrite, if newer,
  resume, skip), timestamps preserved; reorder waiting transfers (move to the top, up, down, bottom);
  unfinished transfers are offered again after a restart or crash
- **No half files under the real name:** a transfer is written to `….blamixfiles-part` and renamed when
  complete (SFTP, SCP, FTP/FTPS, SMB and downloads), and resuming starts over if the source changed meanwhile
- **Rides out outages:** if the server can't be reached, the queue waits and tries again (up to an hour;
  speed menu → *Wait for a lost connection*, or `--wait-online 30m` on the command line)
- **Server to server:** right-click → *Copy to another server…* (or to another folder on the same one);
  streamed through memory to SFTP, FTP, SMB and Dropbox targets (the others use a temporary file), with each
  site's speed limits and the checksum check
- **Speed limits** for all transfers and per server, and a plain-text **transfer log**
  (View → Transfer log…, `blamixfiles log`)
- **Thousands of small files over SSH:** tick *Small files* in the site to send a new folder as one `tar`
  stream (about 5x faster in our 20,000-file test; needs a shell and `tar` on the server)
- **Copies within one server are made by the server** (SFTP/SCP with a shell, S3, Azure, Google Cloud Storage, WebDAV, Google Drive, Dropbox,
  OneDrive), so nothing travels through this computer; right-click → *Duplicate* makes a copy next to the original
- **Symbolic links:** copy what they point to (default), skip them, or recreate the same link on the other side
  (SFTP, SCP, this computer): speed menu → *Symbolic links*, the sync window, or `--links`. Folder links that
  loop are skipped
- **Large queues:** tens of thousands of small files don't slow the queue itself down (folder uploads list each
  target folder once instead of asking about every file)
- **Checksums:** optionally verify every transfer (SHA-256/MD5 on the server via `sha256sum`, FTP `HASH`,
  or the S3 ETag)
- **Big files resume:** S3 multipart, Azure block and Nextcloud chunked uploads pick up where they stopped, even
  after a crash or restart (parts already on the server are checked against your file first)

### Sync and automation

- **Compare & sync:** pick two folders, see every change before it happens (upload, download, create,
  delete, conflicts), untick what you don't want, apply. One-way or both ways, by time and size, size only
  or content; mirror mode deletes extras only when you ask for it, and only after every transfer has succeeded
- **Profiles:** save a sync and run it again from the Sync menu or `blamixfiles sync "Deploy web"`
- **Two-way sync that remembers:** a saved *Both ways* profile records each run, so a file deleted on one side
  is deleted on the other (every delete is listed first) and a change goes the right way. A file changed on both
  sides is left alone unless you tick it (or pass `--keep-both`), which keeps both under two names. The first run
  never deletes. **Scheduled and `--yes` runs carry deletes through without asking**
- **Scheduled syncs:** Sync → *Schedule profile* runs a profile daily or every few hours with the app
  closed (Windows Task Scheduler / cron); *After sync…* runs a command or calls a webhook when it's done
- **Watch a folder (Ctrl+Shift+W):** save a file locally and it's on the server a second later, with a live
  list of what went up; new folders are created, `.git`/`node_modules`/editor temp files are skipped,
  half-written files wait until they're complete, and local deletes are never pushed
- **Filters:** the *Skip* box, `--exclude` and `--ignore` take `.gitignore` syntax (`!keep.log`, `/build`,
  `temp/`, `**`), and *Use .gitignore* / `--gitignore` also applies the folder's own files to sync and watch.
  Sync can be limited by size and age (`--max-size 100M`, `--newer 7d`). Mirror mode never removes a whole
  folder that holds something left out
- **Undo a sync:** tick *Keep what it replaces or deletes* (or `--backup`) and those files are moved to
  `.blamixfiles-backup/<date-time>/` on the same side, for the last 5 runs. *Sync → Undo last sync*, or
  `blamixfiles sync --undo "Deploy web"`, puts them back and removes what the run added; anything changed since
  is left alone. **On a web server, block access to `.blamixfiles-backup`**, or old files can be downloaded
- **Release deploy (SSH):** *Sync → Release deploy* uploads a folder into `releases/<time>/`, links the shared
  folders (`uploads`, logs), runs your command, then switches the `current` link in one step and keeps the last
  5 releases; one click rolls back. Point the web server at `…/current`. A failed upload or command changes
  nothing. Command line: `blamixfiles deploy ./dist web:/var/www/app --save site`, `blamixfiles deploy site`,
  `blamixfiles deploy site --rollback`

### Edit

- **Built-in editor:** 500+ languages (Pygments), nginx/Apache/systemd/.env detection, line numbers,
  find/replace (regex), go to line, toggle comment, auto-indent; large files open read-only
- **Markdown:** `.md` files can be shown as text, side by side with the formatted page (headings, tables,
  lists, code, links; it follows what you type and where you scroll), or only the formatted page
- **Edit in another app (Shift+F4):** prefer VS Code or Notepad++? The file opens there, and every save
  is uploaded back (asks first; checks nobody changed the server copy in the meantime)

### Security and privacy

- **Encrypted vault:** sites, passwords, keys, bookmarks and cloud tokens in one file, AES-256-GCM with a
  key derived from your master password (scrypt); unlock with **Windows Credential Manager, macOS Keychain
  or the Linux Secret Service** if you want (File → Unlock with …)
- **No telemetry.** The only thing it contacts on its own is GitHub Releases, once a day, to check for an
  update (switch it off in the Help menu, or for everyone with `policy.ini`)
- **Diagnostics:** Help → *Diagnostics…* collects versions, settings (no passwords) and recent transfers for a
  problem report; after a crash the app offers the crash report next time. Nothing is ever sent by itself

### Look and feel

- **Themes:** Midnight, Graphite, Nord, Solarized Dark, Light, High contrast, or follow the system; they
  switch live (View → Theme), and the terminal UI uses the same ones
- **Keyboard and screen readers:** every control has a name, **F6** switches between the two lists,
  **Ctrl+K** reaches every action
- **Updates:** one-click install (Windows installer and portable, Linux and macOS when the app sits in a
  folder you can write to); "Install update from file…" with a SHA-256 check for computers without internet
- **Portable:** data (vault, known_hosts, settings) lives in `data/` next to the app

## Command line

```
blamixfiles sites
blamixfiles ls   mysite:/var/www
blamixfiles mkdir mysite:/var/www/new/deeper                    # with parents
blamixfiles mv   mysite:/var/www/a.txt /var/www/archive/a.txt   # rename or move on the same server
blamixfiles rm   -r --yes mysite:/var/www/old                   # folders need -r; scripts need --yes
blamixfiles log  -n 20                                          # the latest finished transfers
blamixfiles find mysite:/var/www --name "*.log" --larger 10M    # search (also --newer 7d, --older 30d)
blamixfiles du   mysite:/var/www                                # folder size
blamixfiles keygen && blamixfiles copy-id mysite                # make an SSH key, install it on the server
blamixfiles schedule "Deploy web" --daily 02:30                 # also --every 6, --off, --list
blamixfiles login "My Drive"                                    # sign in to a Google Drive/Dropbox/OneDrive site
blamixfiles diagnostics                                         # for a problem report
blamixfiles get  mysite:/var/log/nginx ./logs
blamixfiles put  ./dist sftp://deploy@example.com/var/www --if-exists newer
blamixfiles sync ./dist mysite:/var/www --mirror --dry-run     # preview, then drop --dry-run
blamixfiles sync "Deploy web" --yes                             # a profile saved in the app
blamixfiles sync ./dist mysite:/var/www --json                  # plan and result as one JSON document
blamixfiles profile export "Deploy web" -o deploy.yaml          # no secrets: keep it in the repository
blamixfiles sync -f deploy.yaml                                 # (--site sftp://… on a machine without the site)
blamixfiles watch ./site mysite:/var/www --ignore "*.map"       # upload every change, Ctrl+C to stop
blamixfiles import filezilla
blamixfiles import winscp                                       # WinSCP.ini or the Windows registry
blamixfiles import blamixshell                                  # asks for the BlamixShell master password
blamixfiles import putty                                        # PuTTY's saved sessions
blamixfiles import ssh                                          # ~/.ssh/config
blamixfiles ls web:/var/www                                     # "web" = a Host in ~/.ssh/config
blamixfiles share myS3:/bucket/report.pdf --expires 2d          # prints a link anyone can open
blamixfiles versions myS3:/bucket/report.pdf                    # then --restore ID, or --get ID folder
blamixfiles cp   web:/var/www nas:/backups                      # server to server, into that folder
blamixfiles cat  web:/var/log/app.log                           # a file to standard output
blamixfiles chmod 644 web:/var/www/index.html
```

Saved sites come from the vault (`BLAMIXFILES_VAULT_PASSWORD`, the OS keychain if you enabled it in the app, or a prompt).
Exit codes: `0` ok, `1` some transfers failed, `2` connection/login problem, `3` usage error.

Sync and deploy profiles can be saved as YAML files and run in CI: see [docs/ci-deploy.md](docs/ci-deploy.md).

### `--json`

Every command except `cat`, `watch` and `tui` takes `--json` and then prints one JSON document on standard
output; errors stay plain text on standard error, with the same exit codes. Sizes are bytes, times Unix seconds.

| Command | Document |
|---|---|
| `sites` | `[{name, group, address}]` |
| `ls` | `[{name, dir, size, mtime, perms, storage?}]` |
| `find` | `[{path, dir, size, mtime}]` |
| `du` | `{bytes, files, folders, unreadable, free?, total?}` |
| `get`, `put`, `cp` | `{result: {done, skipped, bytes, failed: [{path, error}]}}` |
| `sync` | `{summary, actions: [{action, path, dir, reason, bytes}]}`, plus `result`, `deleted`, `delete_errors`, `deletes_skipped`, `hooks?` when it runs |
| `sync --undo` | `{restored, kept, errors}` |
| `log` | `[{time, status, direction, site, source, destination, bytes, seconds, error}]` |
| `profiles` | `[{name, local, site, remote, direction, mirror}]` |
| `profile export` | `{name, type, yaml}`; with `-o`: `{name, type, file}` |
| `mkdir` / `rm` / `mv` | `{created}` / `{deleted}` / `{from, to}` |
| `chmod` | `{path, mode}` |
| `share` | `{url, expires_seconds}` |
| `versions` | `[{id, mtime, size, latest, deleted}]`; `--deleted`: `[{path, mtime}]`; `--restore`: `{restored, version}`; `--get`: `{saved, version}` |
| `deploy` | `{release, previous, warnings}`; `--save`: `{saved}` |
| `schedule` | `--list`: `[{profile, schedule}]`; set: `{profile, schedule}`; `--off`: `{profile, removed}` |
| `import` | `{source, added, already, notes}` |
| `keygen` / `copy-id` | `{path, public_path, public_key}` / `{key, site, added}` |
| `login` / `diagnostics` | `{site, signed_in}` / `{report}` |

## AI assistants (MCP)

`blamixfiles mcp` is a local [MCP](https://modelcontextprotocol.io) server on stdin/stdout, so an assistant
such as Claude Desktop or Claude Code can work with your saved sites. It needs the installed Python package
(not the packaged app) and the master password, from `BLAMIXFILES_VAULT_PASSWORD` or the OS keychain.

```json
{"mcpServers": {"blamixfiles": {"command": "blamixfiles", "args": ["mcp", "--local", "C:/work"]}}}
```

```
claude mcp add blamixfiles -- blamixfiles mcp --local C:/work
```

Tools: `list_sites`, `list_folder`, `search`, `read_file` (text, up to 1 MB); with `--local` also `download`,
`upload`, `sync_preview` and `sync_apply`. `--site NAME` (repeatable) offers only those sites.

What an assistant may do:

- Saved sites only, never a URL.
- A site is **read-only** until you tick *AI assistants may change files here* (edit the site).
  Production sites are always read-only.
- Per site you can limit it to some server folders, and set the largest file it may move (default 20 MB).
- Local files only inside the `--local` folders, never the BlamixFiles data folder.
- There is no delete tool and sync never mirrors. `upload` and `download` keep existing files unless the call
  says `overwrite`; a sync replaces files that differ.
- Saved passwords, keys and tokens are blanked out of answers (those of 4 characters or more).
- Every call is a line in the transfer log.

It can read every file of every site it is offered, including configuration files with other people's
passwords in them, and what it reads goes to the assistant's provider. Use `--site` and the folder limit to
keep it to what it needs.

## Cloud drives (Google Drive, Dropbox, OneDrive)

Add a site, pick the provider and press **Sign in…**: the provider's page opens in your browser, and the
app gets a token it keeps in the encrypted vault (refreshed automatically). Each provider needs an app
registration: release builds have one built in when the repository has them as secrets
(`BLAMIXFILES_GDRIVE_CLIENT_ID` / `_SECRET`, `BLAMIXFILES_DROPBOX_CLIENT_ID`, `BLAMIXFILES_ONEDRIVE_CLIENT_ID`);
otherwise enter your own in the site (Google Cloud console: OAuth client *Desktop app*; Dropbox app console:
redirect `http://127.0.0.1:53682/`; Microsoft Entra: public client, redirect `http://localhost`).
Deleting moves to the provider's trash / recycle bin. Google Docs, Sheets and Slides are listed but can't
be downloaded as files (export them in Drive).

**SMB:** the share is part of the start folder (`/Public`, `/Media/Films`); user names can be
`DOMAIN\user` or `user@domain`.

## Terminal UI

![The terminal UI: sites, then this computer and the server side by side](docs/screenshots/tui.svg)

For servers with no desktop (works over SSH): `pip install "blamixfiles[tui] @ git+https://github.com/blamixology/blamixfiles"`, then

```
blamixfiles tui
```

Unlock the vault, pick a site (`/` filters, `u` opens an address, `n`/`e`/`d` add, edit, delete a site), then
browse this computer on the left and the server on the right. `Tab` switches pane, `Space` marks files,
`F5`/`c` copies to the other pane (with the same queue as the app: parallel, resume, "file exists" questions),
`F7`/`m` new folder, `F2`/`r` rename (`Ctrl+Z`/`u` undoes it), `Del`/`d` delete (permanent here), `v` view a text file, `e`/`F4` edit it in `$EDITOR`
(uploaded again on save, with a check that nobody changed it meanwhile), `h` hidden files, `x` cancel
transfers, `t` retry failed, `Esc` back to the sites. SSH two-factor prompts are asked on screen. Themes are
the app's (`Ctrl+P` → "Change theme").

## Run from source

```
git clone https://github.com/blamixology/blamixfiles
cd blamixfiles
./dev.sh run        # Git Bash on Windows, macOS, Linux  (or run.bat from cmd)
```

Needs Python 3.10+. The first run creates `.venv` and installs the requirements.

## Development

Everything goes through `dev.sh` (Git Bash on Windows, or any bash on macOS/Linux):

| Command | What it does |
|---|---|
| `./dev.sh setup` | create `.venv`, install the app, test and build tools |
| `./dev.sh run` | start the app from source |
| `./dev.sh cli ls mysite:/` | run the command-line tool |
| `./dev.sh test [-k name]` | run the tests |
| `./dev.sh check` | lint + tests + app selftest (what CI runs) |
| `./dev.sh ship` | `check`, then `git pull --rebase` and push |
| `./dev.sh build` | portable app in `dist/BlamixFiles` + zip, checked with a selftest |
| `./dev.sh msi --test` | Windows installer (all users or just you), installed/upgraded/removed as a test |
| `./dev.sh release v0.1.0` | `check`, bump the version, write CHANGELOG from the commits, commit, tag, push (`--dry-run` to preview) |
| `./dev.sh screenshots` | redraw the README pictures (`docs/screenshots/`) from a demo vault and a local test server |
| `./dev.sh clean` | remove build output and caches |

The tests start real SFTP (paramiko), FTP/FTPS (pyftpdlib), WebDAV (wsgidav) and S3 (moto)
servers in-process, so no daemons are needed (SCP runs against a throwaway OpenSSH `sshd` when
one can be started), and include an end-to-end test that drives the actual window offscreen.
`build.bat` and `run.bat` remain for people using cmd instead of Git Bash.

## How this is built

> 🤖 **DevOps-designed, AI-written.** I'm a DevOps engineer, not a software developer. The code in
> this repository is written by AI (Claude). My part is the product: what to build and why, based on
> day-to-day infrastructure work; the requirements, workflows and UI; testing on real machines,
> reporting what breaks, and deciding what ships.

Security reviews are very welcome. The parts that matter most are the vault encryption
(`blamixfiles/vault.py`), host-key checking (`blamixfiles/core/ssh.py`) and certificate
handling (`blamixfiles/core/backends/ftp.py`).

## Made by

<img src="blamixfiles/assets/blamixology.png" alt="Blamixology Tech" height="36">

BlamixFiles is built and maintained by [Blamixology](https://blamixology.ro/en): custom software, automation and AI solutions.

## Support

BlamixFiles is free and will stay free: no ads, no "Pro" tier. If it saves you time,
you can [buy me a coffee ☕](https://ko-fi.com/blamixology).

## License

MIT
