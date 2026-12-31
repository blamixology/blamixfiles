# Roadmap 2: AI development plan

Written 2026-11-17 from a review of the code, `README.md`, `ROADMAP.md` (roadmap 1, everything in it is done
except code signing) and a test run. Roadmap 1 made BlamixFiles do more than FileZilla. This one is about three
things: transfers you can trust on a bad day, the jobs a DevOps engineer still opens another tool for, and letting
scripts and AI assistants use the saved sites safely.

It is written to be executed by an AI session one milestone at a time: every milestone has a scope, a size and a
**verify** step that produces a passing test or a visible result.

Sizes: **S** = one working session, **M** = two or three, **L** = four or more and starts with a spike.

Status: ⬜ not started · 🚧 in progress · ✅ done. Update the Status column when a milestone lands.

## 1. Where the project stands

About 23,500 lines, Python 3.10+, PySide6 app + CLI + Textual TUI. Twelve protocols behind one `Backend`
interface (`blamixfiles/core/vfs.py`) with a `Capabilities` record the UI reads to hide what a server can't do.
One Qt-free transfer engine (`core/engine.py`) shared by the app, the CLI and the TUI.

Baseline on this Windows PC, 2026-11-17: `pytest` gives **220 passed, 9 skipped** in 138 s, run with the
uncommitted "delete with live progress" work in the tree (12 files changed, see R0).

### Findings from the review

Read from the code, not reproduced as failures unless stated.

| # | Finding | Where | Effect |
|---|---------|-------|--------|
| 1 | A download is written straight into the final file name | `core/engine.py:630` (`_download_file`) | A dropped connection or a crash leaves half a file that looks complete. Another program can pick it up before it is finished. |
| 2 | The "resume" policy decides by size alone | `core/engine.py:541` (`_decide`) | A half file on one side plus a *changed* source is resumed into a file that is neither version. Only the optional checksum pass catches it. |
| 3 | Sync deletes run as soon as the transfers are queued, not when they have finished | `core/sync.py:273-281` (`apply`) | A mirror sync whose uploads then fail has already removed the old files. |
| 4 | Two-way sync never deletes and reports "same time, different size" as a conflict, because nothing remembers the previous sync | `core/sync.py:6-9` | Deleting a file on one side brings it back on the next run. Two-way is copy-only. |
| 5 | Local delete is permanent | `LocalBackend.remove` / `remove_tree` in `core/backends/local.py` (`os.remove`, `shutil.rmtree`) | No way back from a wrong Delete on this computer. Only the cloud drives use a trash. |
| 6 | Three attempts, at most 8 s apart, then the job fails | `core/engine.py:137`, `:438` | A router restart or a five-minute outage fails the whole queue, and a scheduled night sync with it. |
| 7 | Queue bookkeeping walks the whole job list for every job (`_next_job`, the batch-policy check, `jobs.index`) | `core/engine.py:347`, `:376`, `:308` | Not measured. With 100,000 small files this is expected to become the bottleneck, and every file also costs one `stat` round trip. |
| 8 | Server-to-server copy always goes down to a temp file here and up again, also inside one server. It skips the checksum pass and the per-site speed limits | `core/engine.py:488-517`, `:419`; no `copy` in `Backend` | Copying 10 GB between two folders of one bucket moves 20 GB through this PC. |
| 9 | Uploading a folder follows local symlinks; remote file links are downloaded as their content; links are never recreated although `caps.symlinks` exists | `core/engine.py:449-457`, `:460-462` | A local link loop never ends. A deploy tree with `current -> releases/…` can't be copied faithfully. |
| 10 | No proxy support and `~/.ssh/config` is not read | no match for `socks`, `ssh_config` in the code | Unusable behind a corporate proxy; SSH hosts already set up for `ssh` must be typed in again. |
| 11 | No archives: nothing packs, unpacks or looks inside a zip/tar | `zipfile`/`tarfile` only in `updater.py` | "Zip this folder on the server and download it" needs a terminal. |
| 12 | The app has no tray icon and no desktop notification | no match in `blamixfiles/ui/` | A long transfer finishes, or fails, without telling anyone. |
| 13 | Sync excludes are plain `fnmatch` on the name or the relative path | `core/sync.py:98` | No `!keep-this`, no rules by size or age, no reuse of an existing `.gitignore`. |
| 14 | S3 is files only: no share links, storage class or versions | no match for `presign`, `StorageClass`, `version_id` | The S3 jobs people use Cyberduck or the console for. |
| 15 | Interface text is English only, with no translation layer | no `tr(` layer, no locale lookup | Every string is a literal; translating later means touching every UI file once. |

## 2. Targets

| Metric | Today | Target |
|--------|-------|--------|
| Interrupted download leaves a file under the final name | yes | never (`.part`, renamed when complete) |
| Queue with 100,000 small files: time spent outside the network | not measured | measured in R4, then at least 5x lower or shown to be under 5 % of the run |
| Copy inside one S3 bucket / one SSH server | 2x the data through this PC | 0 bytes through this PC |
| Connection lost for 5 minutes during a queue | queue fails | queue waits and finishes |
| Mirror sync when uploads fail | old files already deleted | nothing deleted |
| Two-way sync after deleting a file on one side | file comes back | file is deleted on the other side, shown in the preview |
| Wrong local Delete | gone | in the Recycle Bin / Trash |

## 3. New features

| Feature | Today | Plan |
|---------|-------|------|
| Safe partial files, smarter resume | no | R1 |
| Deletes only after a successful sync | no | R2 |
| Wait for the connection and carry on | 3 tries | R3 |
| Large queues stay fast | unknown | R4 |
| Symlinks: skip, follow or recreate | follow / skip | R5 |
| Server-side copy and move | no | T1 |
| Streamed, verified server-to-server copy | temp file | T2 |
| Many small files as one stream over SSH | no | T3 |
| True two-way sync with deletes | copy-only | S1 |
| `.gitignore`-style filters, size and age rules | fnmatch | S2 |
| Keep replaced and deleted files (rollback folder) | no | S3 |
| Release deploy: upload, switch, keep N, roll back | no | S4 |
| SOCKS5 / HTTP proxy | no | C1 |
| `~/.ssh/config` and PuTTY sessions | PuTTY keys only | C2 |
| Share links, S3 storage class and versions | no | C3 |
| Azure Blob, Google Cloud Storage | no | C4 |
| Recycle Bin / Trash, undo rename and move | no | U1 |
| Quick preview (Space): images, text, PDF first page | Markdown only | U2 |
| Tray icon, notifications, taskbar progress | no | U3 |
| Compress / extract, here and on SSH servers | no | U4 |
| Disk usage view | `du` total only | U5 |
| Translations (Romanian first) | English | U6 |
| CLI: `cp`, `cat`, `share`, `--json` on every command | partly | A1 |
| MCP server: AI assistants work with saved sites | no | A2 |
| Profiles as files for teams and CI | vault only | A3 |

## 4. Milestones

### Phase R: transfers you can trust

| ID | Status | Scope | Size | Verify |
|----|--------|-------|------|--------|
| R0 | ✅ | Commit the pending "delete with live progress" work (12 changed files), `./dev.sh check` green on a clean tree. | S | `git status` clean, check passes |
| R1 | ✅ | **Partial files.** Downloads, and uploads over SFTP, SCP, FTP and SMB, go to `<name>.<tag>.blamixfiles-part` next to the target and are renamed when complete. The tag comes from the source's size and time, so a changed source starts over (no sidecar file). S3, WebDAV and the cloud drives upload straight to the target; server-to-server copies too (see T2). Sync, watch and folder transfers skip part files (findings 1, 2). | M | test: kill a download midway, the final name doesn't exist; change the source, resume starts over; unchanged source resumes at the offset |
| R2 | ✅ | **Deletes last.** `sync.apply` returns the delete actions instead of running them; the caller runs them only when every queued transfer of that plan is done, and skips them with a clear message when one failed. Same in the app, the CLI and scheduled runs (finding 3). | S | test: a plan with a failing upload deletes nothing; a clean plan deletes after the last transfer |
| R3 | ✅ | **Wait for the connection.** After the quick retries, a job whose error is a connection error goes to a "waiting for the server" state: the engine probes the site with growing pauses (up to 5 min, total limit configurable, default 1 h) and resumes. Never for login or permission errors, as today. CLI: `--wait-online 30m`. | M | test with the in-process SFTP server: stop it mid-queue, start it 20 s later, the queue finishes with no failed job |
| R4 | ✅ | **Large queues.** First a benchmark: `tests/bench_queue.py` uploads 20,000 one-kilobyte files to the local test server and prints time per phase. Then fix what it shows: per-site ready queues instead of scanning `jobs`, a running counter instead of `any(...)`, one listing per target folder instead of a `stat` per file. | M | benchmark numbers before and after in this file |
| R5 | ✅ | **Symlinks.** One setting per transfer and per sync profile: skip, follow (today), or recreate where `caps.symlinks`. Loop guard on local folder links (finding 9). | S | test: a local loop uploads once and ends; a link survives an SFTP round trip in "recreate" |

R4 numbers (`python tests/bench_queue.py`, this Windows PC, 4 workers, 1 KB files, saved queue and transfer log on):

| Run | Before | After |
|-----|--------|-------|
| 20,000 files, no-op server (engine cost only) | 147.3 s (136 files/s) | 12.7 s (1578 files/s) |
| 20,000 files, in-process SFTP server | 167.5 s (119 files/s) | 48.6 s (412 files/s) |
| 2,000 files, no-op server with 20 ms per request | 62.4 s (32 files/s) | 46.6 s (43 files/s) |

The largest cost was not the job scan but the saved queue: one disk flush per status change (125 of 147 s).

### Phase T: speed

| ID | Status | Scope | Size | Verify |
|----|--------|-------|------|--------|
| T1 | ✅ | **Server-side copy.** `Backend.copy(src, dst)` plus `caps.copy`. S3 `CopyObject` (multipart copy above 5 GB), WebDAV `COPY`, SFTP/SCP `cp -a` through the SSH connection, the copy calls of Google Drive, Dropbox and OneDrive. The engine uses it when source and target are the same site, and falls back to the relay otherwise. Also "Duplicate" in the right-click menu. Check each provider's current API documentation before coding. | M | test per backend: copy inside one server moves 0 bytes through the client (counted in the progress callback) |
| T2 | ✅ | **Relay without a temp file.** A bounded in-memory pipe between download and upload for target backends that take a stream (keep the temp file where a backend needs the size or `seek`: note which ones in `caps.extra`). Apply per-site limits and the checksum pass to relay jobs (finding 8). | M | test: relay of a 200 MB file creates no temp file and verifies; throttled site is respected |
| T3 | ✅ | **Many small files over SSH.** When a folder upload or download to an SSH site has more than a threshold of small files and the server has `tar`, send them as one `tar` stream through an exec channel and unpack on the other side. Off by default per site until the benchmark from R4 shows the gain; falls back silently. | L | R4 benchmark: 20,000 small files at least 5x faster against OpenSSH; identical tree and times afterwards |

### Phase S: sync and deploy

| ID | Status | Scope | Size | Verify |
|----|--------|-------|------|--------|
| S1 | ✅ | **Two-way sync that remembers.** After each successful sync of a profile, store what both sides looked like (path, size, mtime, hash when known) in a small SQLite file per profile under `data/`. The planner then knows "deleted there" from "new here", proposes deletes in two-way mode (each one a visible line, as now), and marks a file changed on both sides as a real conflict with a "keep both" choice (`name (conflict 2026-11-17).ext`). Without a state file the behaviour stays as today (finding 4). | L | tests: delete on one side propagates; edit on both sides gives a conflict and both copies survive; first run never deletes |
| S2 | ✅ | **Filters.** `.gitignore` syntax (negation, `/anchored`, `dir/`, `**`) for sync and watch, a "use the folder's .gitignore" switch, and rules by size and age (`--max-size 100M`, `--newer 7d`). Old patterns keep working (finding 13). | M | pattern tests taken from the git documentation's examples |
| S3 | ✅ | **Rollback folder.** Per profile: "keep what a sync replaces or deletes" moves those files into `.blamixfiles-backup/<date-time>/` on the same side (server-side move, so it is cheap), keeps the last N runs, and "Undo last sync" puts them back. CLI: `--backup`, `blamixfiles sync --undo "Deploy web"`. | M | test: sync, undo, tree identical to before |
| S4 | ✅ | **Release deploy** for SSH sites: upload to `releases/<timestamp>/`, link shared folders, switch the `current` symlink in one rename, keep the last N releases, optional command before and after the switch, one-click and `blamixfiles deploy --rollback`. Needs R5 and T1. | L | test against the throwaway `sshd`: deploy twice, roll back, `current` points at the first release; a failed upload never switches |

T2 benchmark (2026-12-31, 200 MB between two in-process SFTP servers, loopback, two runs each):
before 4.9 s and 5.0 s with 200 MB written to a temp file; after 4.9 s and 5.0 s with none. Latency not measured.
Streamed: targets on SFTP, FTP, SMB, this computer, Dropbox. Temp file still: SCP, S3, WebDAV, Google Drive, OneDrive.

T3 benchmark (2026-12-31, 20,000 files of 1 KB, Windows client, OpenSSH 8.2 under WSL2 on the same PC,
4 workers, two runs): upload 15.8-17.0 s file by file, 2.3-3.2 s as one stream; download 32.6-33.0 s file by file,
6.3-6.4 s as one stream. Network latency not measured (file by file would suffer more from it). The stream is
used only for a folder that is new on the receiving side, with checksums off; the site setting stays off by default.

### Phase C: connect

| ID | Status | Scope | Size | Verify |
|----|--------|-------|------|--------|
| C1 | ✅ | **Proxy.** SOCKS5 and HTTP CONNECT, per site or "use the system setting", with optional proxy login kept in the vault. Covers SSH (a proxied socket for paramiko), FTP control and data connections, and the HTTP backends (httpx, boto3). | M | tests with an in-process SOCKS5 server: SFTP, FTP passive and WebDAV all list through it; direct access blocked in the test |
| C2 | ✅ | **`~/.ssh/config` and PuTTY.** Import hosts (HostName, User, Port, IdentityFile, ProxyJump as a jump-host chain); "ssh host alias" works in the address bar and the CLI; import PuTTY saved sessions from the registry. | M | fixture config with a ProxyJump chain imports as linked sites |
| C3 | ✅ | **Share links and S3 extras.** "Copy share link" (S3 presigned URL with an expiry, Dropbox / Google Drive / OneDrive / Nextcloud share links); S3 storage class on upload and as a column; browse and restore object versions on versioned buckets. | M | moto tests for presign, storage class and versions; cloud fakes for share links |
| C4 | ✅ | **Azure Blob Storage and Google Cloud Storage** as backends (GCS first through its S3-compatible endpoint with HMAC keys as a preset; native only if that falls short). | M each | backend test suite (`tests/test_backends.py` pattern) against Azurite / a fake |

### Phase U: daily use

| ID | Status | Scope | Size | Verify |
|----|--------|-------|------|--------|
| U1 | ✅ | **Trash and undo.** Local Delete moves to the Recycle Bin / Trash (Qt's `QFile.moveToTrash`; confirm it in the PySide6 version in use), Shift+Delete stays permanent. Ctrl+Z undoes the last rename, move or bulk rename on either side (finding 5). | S-M | GUI test: delete, file is in the trash folder; rename, undo, old name back. The terminal UI gets undo, not the trash (it comes from Qt, which the core and the TUI don't use); the CLI keeps no history to undo |
| U2 | ✅ | **Quick preview.** Space shows the selected file in a side panel: images, text head, PDF first page, sizes and times; remote files are fetched up to a size cap and cached for the session. | M | offscreen GUI test: preview of a remote PNG shows its pixel size; a 2 GB file is not fetched. Desktop app only: the terminal UI already opens text files with `v` and can't draw pictures; the CLI has no selection to preview |
| U3 | ✅ | **Tray and notifications.** Notification when a queue finishes or a transfer fails while the window is in the background, taskbar / dock progress, tray menu with pause, speed limit and the running watches; "keep running in the tray" for watches (finding 12). | M | GUI test with a fake notifier: one notification per finished batch, none while the window is active. A failure in a long batch is also said right away; folder-watch uploads only speak up when they fail. Progress: Windows taskbar, a count on the macOS dock (Qt offers no more). Desktop app only |
| U4 | ✅ | **Compress and extract.** Local: zip, tar.gz, 7z read. SSH servers: "Compress here" / "Extract here" run `tar` / `zip` / `unzip` on the server with progress and a Stop button; "Download as archive". Look inside an archive as if it were a folder (read-only) on this computer (finding 11). | M-L | tests against the throwaway `sshd`; names with spaces and quotes survive. 7z is read with py7zr (LGPL). Server side unpacks zip and tar, not 7z. Desktop app only: in a terminal the server's own tar/zip already do this |
| U5 | ✅ | **Disk usage view.** A sortable tree of folder sizes with bars (built on `core/search.py`'s walk), free space where the protocol reports it, "delete from here". | S-M | test: sizes match `du` on the test server. Sizes are file lengths; links and junctions aren't followed. Free space: local, SSH (via `df`), SMB, WebDAV, Dropbox, Drive, OneDrive; not FTP, S3, Azure, GCS. CLI: `du` gained free space; the tree itself is desktop only |
| U6 | ✅ | **Translations.** A `tr()` layer with plain `.json` catalogues, a script that lists untranslated strings, Romanian as the first language, the language chosen in View (finding 15). | L | a test fails when a UI string is not wrapped; the app starts in Romanian in the offscreen test. Desktop app only; messages that come from the core (server and backend errors), the CLI and the terminal UI stay English. New texts: wrap in `tr()`, then `python tools/i18n.py` lists what to translate |

### Phase A: automation and AI

| ID | Status | Scope | Size | Verify |
|----|--------|-------|------|--------|
| A1 | ✅ | **CLI completeness.** `cp` (server to server, uses T1), `cat`, `share` (C3), `chmod`, and `--json` on every command that prints a list or a result. One documented JSON shape and the same exit codes as today. | S-M | `tests/test_cli.py`: every command parses as JSON with `--json`. Not `cat` (the output is the file), `watch` (a running log) or `tui`. Shapes are in the README |
| A2 | ✅ | **MCP server: `blamixfiles mcp`.** A local stdio server that lets an AI assistant (Claude Desktop, Claude Code, others) work with the saved sites: list sites (names only), list / search / read text files, download, upload, sync preview, sync apply. Rules: read-only unless the site is ticked "allow changes from assistants"; production sites always refuse changes; passwords, keys and tokens are never returned; every call lands in the transfer log; file size and path limits per site. Read the current MCP specification and Python SDK documentation first. | M-L | tests drive the server over stdio: a write to a read-only site is refused, a secret never appears in any response, a sync preview matches `sync --dry-run --json`. No SDK dependency (it needs Python 3.11): tools-only protocol written in `mcpserver.py`, current and `initialize` versions. Not in the packaged app |
| A3 | ✅ | **Profiles as files.** `blamixfiles profile export "Deploy web" > deploy.yaml` (no secrets, the site by name), `blamixfiles sync -f deploy.yaml`, so a sync or a deploy can live in a repository and run in CI with `BLAMIXFILES_VAULT_PASSWORD` or a one-off `--site sftp://…`. A ready GitHub Actions example in `docs/`. | S-M | round trip test: export, import on an empty vault with a matching site, same plan. A file carries no local command or webhook; uses PyYAML |

## 5. Order

```
R0 -> R1 -> R2 -> R3 -> R4 -> R5
            T1 (after R0) -> T2 ;  T3 after R4
            S2 any time ;  S1 after R2 ;  S3 after T1 ;  S4 after R5 + T1
            C1, C2 any time ;  C3, C4 after T1
            U1, U3 any time ;  U2, U5 any time ;  U4 after T1 ;  U6 last (touches every UI file)
            A1 after T1 + C3 ;  A2 after A1 ;  A3 after S2
```

The shortest route to a release worth calling 1.3 is R0-R3, T1, U1, U3, C1. The part no competitor has is
S1 + S3 + S4 + A2.

## 6. Working rules for AI sessions

1. One milestone per session. Start by reading this file and the milestone's files; end by updating its Status
   here, adding a line under "Unreleased" in `CHANGELOG.md`, and the README where a feature is user-visible.
2. `./dev.sh check` (lint, tests, app selftest) is green before and after. No commit, push or release unless the
   user asks; releases go through `./dev.sh release`.
3. Every new backend ability gets a method with a safe default in `Backend` and a flag in `Capabilities`. The app,
   the CLI and the TUI read the flag; nothing branches on the protocol name.
4. Tests use the in-process servers in `tests/servers.py` and `tests/cloudfakes.py`. A feature without a test
   against one of them is not done. GUI work adds a case to `tests/test_gui.py` (offscreen).
5. Core stays Qt-free (`blamixfiles/core/`), so the CLI and the TUI get each feature in the same milestone or the
   milestone says why not.
6. Nothing in this roadmap may weaken the safety rules that exist: deletes are always visible lines in a preview,
   production sites ask again, host keys and certificates are checked, secrets live only in the vault.
7. For provider APIs (S3, Google Drive, Dropbox, Graph, Azure), the MCP protocol and PySide6 details, read the
   current documentation first. Remembered API shapes are not reliable.
8. Performance milestones (R4, T2, T3) quote benchmark numbers before and after in this file. No number, not done.
9. Saved data stays readable by older versions: new `Site` and profile fields are optional with defaults
   (`Site.from_dict` already ignores unknown keys), and the vault format does not change.

## 7. Out of scope

- A paid tier, accounts or any telemetry: the README promises none.
- Mounting a server as a drive letter: needs a file-system driver (WinFsp / macFUSE) and its installer.
- rsync's delta algorithm: needs rsync on the server; T3 and checksum sync cover most of the gain.
- Client-side encryption of uploaded files: a format people must be able to open for years; not started without
  a separate design and a security review.
- A phone app.

## 8. Risks

- **R1** changes where resumed bytes live. Queues saved by 1.2 must still resume or restart cleanly; test the
  upgrade path with a saved queue from the current version.
- **S1** is the one feature that can delete data by design. It ships behind the existing preview, never deletes
  on a first run, and S3's rollback folder should land in the same release.
- **T3** depends on `tar` behaviour that differs between GNU, BusyBox and BSD. Detect and fall back; never assume.
- **C1**: FTP data connections through a proxy and boto3's proxy settings are the fiddly parts; the SSH side is
  simple.
- **A2** gives a language model a path to real servers. The default is read-only, changes are opt-in per site,
  and what the model reads from a server is data, not instructions: the server must not offer any tool that runs
  commands.
- **U6** touches every UI file. Do it when no other UI milestone is open, in one go.
