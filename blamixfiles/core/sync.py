"""Folder compare & sync: scan both sides, build a plan the user can review, apply it.

Safety rules:
- Nothing is deleted unless the plan was made in *mirror* mode, and every delete is a
  visible line in the plan.
- Without a history of previous syncs a missing file could mean "new here" or "deleted
  there", so two-way then only copies (new files, and the newer copy of changed files).
- A saved two-way profile remembers what both sides looked like (syncstate.py). It can
  then propose a delete, but only of a file that is unchanged since the two sides last
  matched; folders are removed only once empty; and a side that suddenly lists nothing
  is never taken to mean "delete everything".
- Files changed on both sides are conflicts, left alone unless the user picks "keep both".
- Timestamps are compared with a tolerance (FTP servers often report minutes only).
"""
from __future__ import annotations

import datetime
import os
import posixpath
import time
from dataclasses import asdict, dataclass, field
from typing import Callable

from . import rollback
from .engine import DONE, Job, TransferEngine
from .errors import BackendError, friendly
from .filters import Filter
from .links import FOLLOW, RECREATE, SKIP, loops, portable
from .partial import is_part
from .syncstate import State, state_dir, state_key
from .vfs import Backend, Cancelled, Entry

UPLOAD, DOWNLOAD = "upload", "download"
MKDIR_REMOTE, MKDIR_LOCAL = "mkdir-remote", "mkdir-local"
DELETE_REMOTE, DELETE_LOCAL = "delete-remote", "delete-local"
CONFLICT = "conflict"
ACTION_LABELS = {UPLOAD: "Upload", DOWNLOAD: "Download", MKDIR_REMOTE: "Create folder on server",
                 MKDIR_LOCAL: "Create local folder", DELETE_REMOTE: "Delete on server",
                 DELETE_LOCAL: "Delete locally", CONFLICT: "Conflict (skipped)"}
DELETES = (DELETE_REMOTE, DELETE_LOCAL)

DEFAULT_EXCLUDES = [".git", ".svn", ".hg", ".DS_Store", "Thumbs.db", "desktop.ini",
                    "*.blamixfiles-tmp", "__pycache__", "node_modules"]


@dataclass
class SyncOptions:
    direction: str = UPLOAD          # upload (local -> server) | download | both
    mirror: bool = False             # also delete what doesn't exist on the source side
    compare: str = "mtime"           # mtime: size + modified time | size: size only | checksum: content
    tolerance: float = 2.0           # seconds of timestamp difference still counted as "same"
    excludes: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDES))
    links: str = FOLLOW              # symbolic links: follow | skip | recreate
    gitignore: bool = False          # also leave out what the local folder's .gitignore files say
    max_size: int = 0                # bytes; 0 = any
    min_size: int = 0
    newer: float = 0                 # only files changed within this many seconds; 0 = any
    older: float = 0                 # only files not changed for this many seconds
    backup: bool = False             # keep what is replaced or deleted (see rollback.py)
    backup_keep: int = 5             # how many runs' backups to keep

    @classmethod
    def from_dict(cls, d: dict) -> "SyncOptions":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class Action:
    kind: str
    rel: str                         # path relative to both roots, "/"-separated
    is_dir: bool = False
    local: Entry | None = None
    remote: Entry | None = None
    reason: str = ""
    enabled: bool = True
    keep_both: bool = False          # conflicts only: keep the local copy under another name
    propagated: bool = False         # a delete that follows one made on the other side

    @property
    def can_keep_both(self) -> bool:
        return (self.kind == CONFLICT and self.local is not None and self.remote is not None
                and not (self.local.is_dir or self.remote.is_dir
                         or self.local.is_link or self.remote.is_link))

    @property
    def size(self) -> int:
        src = self.local if self.kind in (UPLOAD, MKDIR_REMOTE) else self.remote
        return (src.size if src and not self.is_dir else 0) or 0


@dataclass
class Plan:
    local_root: str
    remote_root: str
    options: SyncOptions
    actions: list[Action] = field(default_factory=list)
    unchanged: int = 0
    to_check: list = field(default_factory=list)     # same-size pairs to hash (checksum mode)
    unverifiable: int = 0                            # the server couldn't hash these
    scanned_local: int = 0
    scanned_remote: int = 0
    note: str = ""
    filtered: set = field(default_factory=set)       # files left out by size or age
    state: State | None = None       # set for a saved profile
    run: dict | None = None          # the rollback record of this apply (see rollback.py)
    run_key: str = ""
    local_seen: dict[str, Entry] = field(default_factory=dict)
    remote_seen: dict[str, Entry] = field(default_factory=dict)
    hashes: dict[str, list] = field(default_factory=dict)      # rel -> [algo, digest] of equal content

    @property
    def history(self) -> dict[str, dict] | None:
        return self.state.items if self.state and self.options.direction == "both" else None

    def has_work(self) -> bool:
        return any(a.kind != CONFLICT or a.keep_both for a in self.actions)

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for a in self.actions:
            if a.enabled:
                out[a.kind] = out.get(a.kind, 0) + 1
        return out

    def transfer_bytes(self) -> int:
        return sum(a.size for a in self.actions if a.enabled and a.kind in (UPLOAD, DOWNLOAD))

    def summary(self) -> str:
        c = self.counts()
        parts = [f"{n} {ACTION_LABELS[k].lower()}" for k, n in c.items()]
        text = (", ".join(parts) or "Nothing to do") + f"; {self.unchanged} unchanged"
        if self.unverifiable:
            text += f" ({self.unverifiable} compared by size only: the server can't compute checksums)"
        if self.filtered:
            text += f"; {len(self.filtered)} left out by size or age"
        return text + (f". {self.note}" if self.note else "")


# ------------------------------------------------------------------ scanning
def excluded(rel: str, name: str, rules: list[str] | Filter, is_dir: bool = False) -> bool:
    """Is `rel` left out (see filters.py)?"""
    if name == rollback.BACKUP_DIR or is_part(name):   # never synced (or deleted by a sync)
        return True
    return (rules if isinstance(rules, Filter) else Filter(rules)).excludes(rel, is_dir)


def make_filter(opt: SyncOptions, local_root: str) -> Filter:
    """The options' patterns, with the local folder's .gitignore files if asked for."""
    return Filter.load(local_root, opt.excludes) if opt.gitignore else Filter(opt.excludes)


def _outside_limits(lo: Entry | None, re_: Entry | None, opt: SyncOptions, now: float) -> bool:
    """Size and age rules, judged over both sides so a file is in or out as a whole."""
    sides = [e for e in (lo, re_) if e is not None]
    if any(e.is_dir for e in sides):
        return False
    if opt.max_size and any(e.size > opt.max_size for e in sides):
        return True
    if opt.min_size and all(e.size < opt.min_size for e in sides):
        return True
    changed = max(e.mtime for e in sides)
    if changed <= 0:                                  # the server gives no time: age can't say
        return False
    return bool((opt.newer and changed < now - opt.newer) or (opt.older and changed > now - opt.older))


ProgressFn = Callable[[str], None]     # "scanning <folder>" messages; may raise Cancelled


def scan(b: Backend, root: str, excludes: list[str] | Filter, progress: ProgressFn | None = None,
         should_stop: Callable[[], bool] = lambda: False) -> dict[str, Entry]:
    """rel path -> Entry for everything under root (folders included). Symlinked
    folders are listed as entries but not followed (no loops)."""
    out: dict[str, Entry] = {}
    rules = excludes if isinstance(excludes, Filter) else Filter(excludes)
    stack = [("", root)]
    while stack:
        if should_stop():
            raise Cancelled()
        rel_dir, path = stack.pop()
        if progress:
            progress(rel_dir or ".")
        for e in b.list(path):
            rel = f"{rel_dir}/{e.name}" if rel_dir else e.name
            if excluded(rel, e.name, rules, e.is_dir):
                rules.left_out.add(rel)
                continue
            out[rel] = e
            if e.is_dir and not e.is_link and not (b.is_local and loops(e.path)):
                stack.append((rel, e.path))
    return out


# ------------------------------------------------------------------ comparing
def _changed(e: Entry, snap: list, opt: SyncOptions, local: bool) -> bool:
    """Has this side's file changed since it was recorded? `snap` is [size, mtime, is_link]."""
    size, mtime, link = snap
    if e.is_link != link or e.size != size:
        return True
    tol = min(opt.tolerance, 2.0) if local else opt.tolerance   # this computer keeps exact times
    return opt.compare != "size" and abs(e.mtime - mtime) > tol


def _hidden(rel: str, side: dict[str, Entry], local: bool) -> bool:
    """True when `rel` is missing on a side only because the scan couldn't look there: a parent
    is a link or a file on that side."""
    parts = rel.split("/")
    for i in range(1, len(parts)):
        e = side.get("/".join(parts[:i]))
        if e is not None and (not e.is_dir or e.is_link or (local and loops(e.path))):
            return True
    return False


def _with_history(rel: str, lo: Entry, re_: Entry, rec: dict | None, opt: SyncOptions) -> Action | None:
    """Two-way rules for a file present on both sides of a synced profile (None = in step)."""
    if rec is not None and not rec["dir"]:
        here = _changed(lo, rec["l"], opt, True)
        there = _changed(re_, rec["r"], opt, False)
        if not here and not there:
            return None
        if here != there:
            return Action(UPLOAD if here else DOWNLOAD, rel, False, lo, re_,
                          "changed here" if here else "changed on the server")
    if lo.size == re_.size and (opt.compare == "size" or abs(lo.mtime - re_.mtime) <= opt.tolerance):
        return None
    return Action(CONFLICT, rel, False, lo, re_,
                  "changed on both sides" if rec else "new on both sides, and different")


def compare(local: dict[str, Entry], remote: dict[str, Entry], local_root: str, remote_root: str,
            opt: SyncOptions, state: State | None = None, rules: Filter | None = None) -> Plan:
    """Rules for a file on both sides (tol = opt.tolerance):
    - size differs -> copy from the source side (two-way: from the newer side)
    - same size, source newer by more than tol -> copy (mtime mode only)
    - same size, target newer -> unchanged: that's what an earlier upload looks like on
      servers that can't keep the original time, so we don't re-send every file each run

    With the history of a two-way profile (`state`), a file changed on one side goes to the
    other, and one deleted on one side is deleted on the other if it hasn't changed since.
    `rules` is the filter the scans used: mirror mode then doesn't delete a folder as a whole
    if something in it was left out (by a pattern, or by size or age).
    """
    now = time.time()
    filtered = {r for r in set(local) | set(remote)
                if _outside_limits(local.get(r), remote.get(r), opt, now)}
    if filtered:
        local = {r: e for r, e in local.items() if r not in filtered}
        remote = {r: e for r, e in remote.items() if r not in filtered}
    holding = set()                              # folders with left-out content
    for r in filtered | (rules.left_out if rules else set()):
        parts = r.split("/")
        holding.update("/".join(parts[:i]) for i in range(1, len(parts)))
    plan = Plan(local_root, remote_root, opt, scanned_local=len(local), scanned_remote=len(remote),
                state=state, local_seen=local, remote_seen=remote, filtered=filtered)
    history = plan.history
    deletes_allowed = True
    if history and not (local and remote):
        deletes_allowed = False
        plan.note = ("One side is empty, so nothing is taken as deleted: check that the folder "
                     "is the right one")
    gone_dirs: list[tuple[str, Entry, Entry]] = []
    acts: list[Action] = []
    up = opt.direction in (UPLOAD, "both")
    down = opt.direction in (DOWNLOAD, "both")
    tol = opt.tolerance
    for rel in sorted(set(local) | set(remote), key=lambda r: (r.count("/"), r.lower())):
        lo, re_ = local.get(rel), remote.get(rel)
        linked = bool((lo and lo.is_link) or (re_ and re_.is_link))
        if linked and opt.links == SKIP:
            continue                          # left alone on both sides: not copied, not deleted
        rec = history.get(rel) if history is not None else None
        if rec is not None and deletes_allowed and not (lo and re_):
            one = lo or re_
            missing_hidden = _hidden(rel, remote if lo else local, not lo)
            if rec["dir"] == one.is_dir and not missing_hidden:
                if one.is_dir:
                    gone_dirs.append((rel, lo, re_))      # decided once its contents are
                elif _changed(one, rec["l" if lo else "r"], opt, lo is not None):
                    acts.append(Action(UPLOAD if lo else DOWNLOAD, rel, False, lo, re_,
                                       "changed here, deleted on the server" if lo else
                                       "changed on the server, deleted here"))
                else:
                    acts.append(Action(DELETE_LOCAL if lo else DELETE_REMOTE, rel, False, lo, re_,
                                       "deleted on the server" if lo else "deleted here", propagated=True))
                continue
        if linked and opt.links == RECREATE:
            if lo and re_:
                if lo.is_link and re_.is_link and portable(lo.link_target) == portable(re_.link_target):
                    plan.unchanged += 1
                elif opt.direction == "both" or (lo.is_dir != re_.is_dir) or (lo.is_dir and not (
                        lo.is_link if opt.direction == UPLOAD else re_.is_link)):
                    acts.append(Action(CONFLICT, rel, lo.is_dir, lo, re_, "a link on one side, or links that differ"))
                else:
                    kind = UPLOAD if opt.direction == UPLOAD else DOWNLOAD
                    acts.append(Action(kind, rel, False, lo, re_, "the link differs"))
                continue
            one = lo or re_
            if one.is_link and (up if lo else down):
                acts.append(Action(UPLOAD if lo else DOWNLOAD, rel, False, lo, re_,
                                   f"link → {one.link_target}"))
                continue
        if lo and re_:
            if lo.is_dir != re_.is_dir:
                acts.append(Action(CONFLICT, rel, lo.is_dir, lo, re_,
                                   "a folder on one side, a file on the other"))
                continue
            if lo.is_dir:
                continue
            if opt.compare == "checksum" and lo.size == re_.size:
                plan.unchanged += 1               # until the hashes say otherwise
                plan.to_check.append((rel, lo, re_))
                continue
            if history is not None:
                action = _with_history(rel, lo, re_, rec, opt)
                if action is None:
                    plan.unchanged += 1
                else:
                    acts.append(action)
                continue
            by_time = opt.compare == "mtime"
            local_newer = by_time and lo.mtime > re_.mtime + tol
            remote_newer = by_time and re_.mtime > lo.mtime + tol
            if lo.size == re_.size and not (local_newer and up) and not (remote_newer and down):
                plan.unchanged += 1
                continue
            if opt.direction == UPLOAD:
                why = f"size {re_.size} → {lo.size} bytes" if lo.size != re_.size else "newer here"
                acts.append(Action(UPLOAD, rel, False, lo, re_, why))
            elif opt.direction == DOWNLOAD:
                why = f"size {lo.size} → {re_.size} bytes" if lo.size != re_.size else "newer on the server"
                acts.append(Action(DOWNLOAD, rel, False, lo, re_, why))
            elif local_newer:
                acts.append(Action(UPLOAD, rel, False, lo, re_, "newer here"))
            elif remote_newer:
                acts.append(Action(DOWNLOAD, rel, False, lo, re_, "newer on the server"))
            else:
                acts.append(Action(CONFLICT, rel, False, lo, re_,
                                   "different size, same time: changed on both sides?"))
        elif lo:
            if up:
                acts.append(Action(MKDIR_REMOTE if lo.is_dir else UPLOAD, rel, lo.is_dir, lo, None,
                                   "only here"))
            elif opt.mirror and rel not in holding:
                acts.append(Action(DELETE_LOCAL, rel, lo.is_dir, lo, None, "not on the server"))
        else:
            if down:
                acts.append(Action(MKDIR_LOCAL if re_.is_dir else DOWNLOAD, rel, re_.is_dir, None, re_,
                                   "only on the server"))
            elif opt.mirror and rel not in holding:
                acts.append(Action(DELETE_REMOTE, rel, re_.is_dir, None, re_, "not here"))
    if gone_dirs:
        _settle_folders(gone_dirs, acts, local, remote)
        acts.sort(key=lambda a: (a.rel.count("/"), a.rel.lower()))
    if opt.mirror and opt.direction != "both":
        source, target = (local, remote) if opt.direction == UPLOAD else (remote, local)
        kept = sum(1 for r in holding if r in target and r not in source and target[r].is_dir)
        if kept:
            plan.note = f"{kept} folder(s) stay: they hold files that are left out"
    plan.actions = acts if opt.direction == "both" else _collapse_deletes(acts)
    return plan


def _settle_folders(gone: list, acts: list[Action], local: dict, remote: dict) -> None:
    """A folder deleted on one side goes on the other only if everything in it goes too."""
    deleted = {a.rel for a in acts if a.propagated}
    everything = set(local) | set(remote)
    for rel, lo, re_ in sorted(gone, key=lambda g: -g[0].count("/")):
        if all(r in deleted for r in everything if r.startswith(rel + "/")):
            deleted.add(rel)
            acts.append(Action(DELETE_LOCAL if lo else DELETE_REMOTE, rel, True, lo, re_,
                               "deleted on the server" if lo else "deleted here", propagated=True))
        else:
            acts.append(Action(MKDIR_REMOTE if lo else MKDIR_LOCAL, rel, True, lo, re_,
                               "still has new or changed files"))


def resolve_checksums(plan: Plan, local: Backend, remote: Backend,
                      progress: ProgressFn | None = None,
                      should_stop: Callable[[], bool] = lambda: False) -> Plan:
    """Checksum mode: hash the same-size pairs on both sides and add actions for the
    ones whose content differs."""
    from .checksum import local_hash
    opt = plan.options
    for i, (rel, lo, re_) in enumerate(plan.to_check):
        if should_stop():
            raise Cancelled()
        if progress:
            progress(f"checksums {i + 1}/{len(plan.to_check)}: {rel}")
        r = remote.checksum(re_.path)
        if r is None:
            plan.unverifiable += 1
            if plan.history is not None:          # size and time decide, as without checksums
                action = _with_history(rel, lo, re_, plan.history.get(rel), opt)
                if action is not None:
                    plan.unchanged -= 1
                    plan.actions.append(action)
            continue
        algo, rh = r
        rh = rh.lower()
        lh = local_hash(lo.path, algo, should_stop)
        if lh == rh:
            plan.hashes[rel] = [algo, rh]
            continue
        plan.unchanged -= 1
        history = plan.history
        if history is not None:
            rec = history.get(rel)
            here = there = True
            if rec is not None and not rec["dir"]:
                if rec.get("hash") and rec["hash"][0] == algo:
                    here, there = lh != rec["hash"][1], rh != rec["hash"][1]
                else:
                    here = _changed(lo, rec["l"], opt, True)
                    there = _changed(re_, rec["r"], opt, False)
            kind = UPLOAD if here and not there else DOWNLOAD if there and not here else CONFLICT
        elif opt.direction == UPLOAD:
            kind = UPLOAD
        elif opt.direction == DOWNLOAD:
            kind = DOWNLOAD
        elif lo.mtime > re_.mtime + opt.tolerance:
            kind = UPLOAD
        elif re_.mtime > lo.mtime + opt.tolerance:
            kind = DOWNLOAD
        else:
            kind = CONFLICT
        plan.actions.append(Action(kind, rel, False, lo, re_, f"content differs ({algo})"))
    plan.to_check = []
    return plan


def _collapse_deletes(acts: list[Action]) -> list[Action]:
    """A deleted folder takes its contents with it: list the folder once, not every file."""
    gone = [a.rel for a in acts if a.kind in DELETES and a.is_dir]
    if not gone:
        return acts
    out = []
    for a in acts:
        if a.kind in DELETES and any(a.rel.startswith(g + "/") for g in gone):
            continue
        out.append(a)
    return out


# ------------------------------------------------------------------ applying
def local_path(root: str, rel: str) -> str:
    return os.path.join(root, *rel.split("/"))


def remote_path(root: str, rel: str) -> str:
    return posixpath.join(root.rstrip("/") or "/", rel)


def apply(plan: Plan, site, engine: TransferEngine, remote: Backend, local: Backend) -> list[Job]:
    """Create folders and queue the transfers; returns the queued jobs. Nothing is deleted here:
    call finish() with these jobs once they have all ended. `remote`/`local` are connected
    backends used for the folders (transfers use the engine's own connections)."""
    enabled = [a for a in plan.actions if a.enabled]
    plan.run = None
    if plan.options.backup and any(a.kind != CONFLICT or a.keep_both for a in enabled):
        _begin_run(plan, site, enabled, remote)
    enabled += _split_conflicts(plan, [a for a in enabled if a.keep_both and a.can_keep_both])
    for a in enabled:                       # folders first, parents before children
        if a.kind == MKDIR_REMOTE:
            remote.makedirs(remote_path(plan.remote_root, a.rel))
        elif a.kind == MKDIR_LOCAL:
            os.makedirs(local_path(plan.local_root, a.rel), exist_ok=True)
    jobs: list[Job] = []
    for a in enabled:
        if a.kind == UPLOAD:
            jobs.append(Job(UPLOAD, site, local_path(plan.local_root, a.rel),
                            remote_path(plan.remote_root, a.rel), size=a.local.size,
                            mtime=a.local.mtime, policy="overwrite", make_parents=True,
                            links=plan.options.links, link=a.local.is_link))
        elif a.kind == DOWNLOAD:
            jobs.append(Job(DOWNLOAD, site, remote_path(plan.remote_root, a.rel),
                            local_path(plan.local_root, a.rel), size=a.remote.size,
                            mtime=a.remote.mtime, policy="overwrite", make_parents=True,
                            links=plan.options.links, link=a.remote.is_link, root=plan.local_root))
    if plan.run:
        for j in jobs:
            b, root = (remote, plan.remote_root) if j.kind == UPLOAD else (local, plan.local_root)
            rel = _rel_of(plan, j.kind, j.dst)
            j.backup = rollback.backup_path(b, root, plan.run["stamp"], rel)
    if jobs:
        engine.add(jobs)
    return jobs


def _rel_of(plan: Plan, direction: str, dst: str) -> str:
    if direction == UPLOAD:
        return dst[len(remote_path(plan.remote_root, "x")) - 1:]
    return dst[len(local_path(plan.local_root, "x")) - 1:].replace(os.sep, "/")


def _begin_run(plan: Plan, site, enabled: list[Action], remote: Backend) -> None:
    """Note what is about to happen, before any of it does."""
    if not remote.caps.rename:
        raise BackendError("This server can't move files, so a sync here can't keep a rollback folder")
    plan.run_key = rollback.key_for(site, plan.local_root, plan.remote_root)
    stamp = rollback.new_stamp({r["stamp"] for r in rollback.runs(plan.run_key)})
    ops: list[dict] = []
    made: set[tuple[str, str]] = set()

    def folders(side: str, rel: str) -> None:        # `rel` and its parents, where they are missing
        seen = plan.local_seen if side == rollback.LOCAL else plan.remote_seen
        parts = rel.split("/")
        for i in range(1, len(parts) + 1):
            sub = "/".join(parts[:i])
            if sub not in seen and (side, sub) not in made:
                made.add((side, sub))
                ops.append({"op": "mkdir", "side": side, "rel": sub})

    for a in enabled:
        if a.kind in (MKDIR_REMOTE, MKDIR_LOCAL):
            folders(rollback.REMOTE if a.kind == MKDIR_REMOTE else rollback.LOCAL, a.rel)
    for a in enabled:
        if a.kind in (UPLOAD, DOWNLOAD):
            side = rollback.REMOTE if a.kind == UPLOAD else rollback.LOCAL
            if "/" in a.rel:
                folders(side, a.rel.rsplit("/", 1)[0])
            there = a.remote if a.kind == UPLOAD else a.local
            ops.append({"op": "replaced" if there else "created", "side": side, "rel": a.rel})
    run = {"stamp": stamp, "ops": ops}
    if plan.state is not None:
        run["profile"] = plan.state.path.name
        run["history"] = plan.state.items
    plan.run = run
    rollback.save(plan.run_key, rollback.runs(plan.run_key) + [run])


def _conflict_name(rel: str, taken: set[str]) -> str:
    folder, name = posixpath.split(rel)
    stem, ext = posixpath.splitext(name)
    day = datetime.date.today().isoformat()
    n = 1
    while True:
        new = posixpath.join(folder, f"{stem} (conflict {day}{f' {n}' if n > 1 else ''}){ext}")
        if new.casefold() not in taken:
            return new
        n += 1


def _split_conflicts(plan: Plan, conflicts: list[Action]) -> list[Action]:
    """"Keep both": rename the local copy, then upload it under its new name and download the
    server's copy under the old one."""
    if not conflicts or plan.options.direction != "both":
        return []
    taken = {r.casefold() for r in (*plan.local_seen, *plan.remote_seen)}
    if plan.history is not None:
        # forget them first: if a transfer fails, the missing local name must not read as "deleted"
        dropped = {a.rel for a in conflicts}
        plan.state.save({r: v for r, v in plan.history.items() if r not in dropped})
    out = []
    for a in conflicts:
        new = _conflict_name(a.rel, taken)
        taken.add(new.casefold())
        os.replace(local_path(plan.local_root, a.rel), local_path(plan.local_root, new))
        if plan.run:
            plan.run["ops"] += [{"op": "renamed", "side": rollback.LOCAL, "rel": a.rel, "to": new},
                                {"op": "created", "side": rollback.REMOTE, "rel": new},
                                {"op": "created", "side": rollback.LOCAL, "rel": a.rel}]
        out.append(Action(UPLOAD, new, False, a.local, None, "the copy from this computer"))
        out.append(Action(DOWNLOAD, a.rel, False, None, a.remote, "the copy from the server"))
    return out


@dataclass
class Cleanup:
    """What finish() did with the plan's deletes."""
    deleted: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    skipped: str = ""                       # why nothing was deleted ("" = the deletes ran)
    history_error: str = ""                 # the profile's sync history couldn't be updated
    rollback_error: str = ""                # the run couldn't be recorded for "Undo last sync"

    def summary(self) -> str:
        if self.skipped:
            return self.skipped
        text = f"{len(self.deleted)} item(s) deleted"
        if self.errors:
            text += f", {len(self.errors)} could not be deleted: {self.errors[0]}"
        return text


def pending_deletes(plan: Plan) -> list[Action]:
    return [a for a in plan.actions if a.enabled and a.kind in DELETES]


def finish(plan: Plan, jobs: list[Job], site, connector: Callable[[object], Backend], local: Backend) -> Cleanup:
    """Run the plan's deletes, then record what is in step now (for a saved profile)."""
    out = _delete(plan, jobs, site, connector, local)
    try:
        _record_run(plan, jobs, site, connector, local)
    except Exception as e:  # noqa: BLE001
        out.rollback_error = f"Undo information is incomplete: {friendly(e)}"
    try:
        remember(plan, jobs, site, connector, local, out.deleted)
    except Exception as e:  # noqa: BLE001 (the sync itself is done)
        out.history_error = f"The sync history wasn't saved: {friendly(e)}"
    return out


def _record_run(plan: Plan, jobs: list[Job], site, connector: Callable[[object], Backend], local: Backend) -> None:
    """Complete the run's record with what the targets look like now, and drop old backups."""
    run = plan.run
    if run is None:
        return
    done = {(j.kind, _rel_of(plan, j.kind, j.dst)) for j in jobs if j.status == DONE}
    remote = connector(site)
    try:
        sides = {rollback.LOCAL: (local, plan.local_root), rollback.REMOTE: (remote, plan.remote_root)}
        cache: dict = {}
        ops = []
        for op in run["ops"]:
            if op["op"] in ("created", "replaced"):
                b, root = sides[op["side"]]
                arrived = (UPLOAD if op["side"] == rollback.REMOTE else DOWNLOAD, op["rel"]) in done
                path = rollback.join(b, root, op["rel"])
                now = _listed(b, path, cache) if b.stat(b.parent(path)) is not None else None
                if op["op"] == "created" and not (arrived and now):
                    continue
                if now:
                    op["sig"] = [now.size, now.mtime]
            ops.append(op)
        run["ops"] = ops
        others = [r for r in rollback.runs(plan.run_key) if r["stamp"] != run["stamp"]]
        if ops:
            rollback.save(plan.run_key, others + [run])
            rollback.save(plan.run_key, rollback.drop_old(others + [run], plan.options.backup_keep, sides))
        else:
            rollback.save(plan.run_key, others)
    finally:
        try:
            remote.close()
        except Exception:
            pass


def undo_last(site, local_root: str, remote_root: str, remote: Backend, local: Backend) -> rollback.Undone | None:
    """Undo the newest recorded run of these two folders (None: there is none)."""
    key = rollback.key_for(site, local_root, remote_root)
    items = rollback.runs(key)
    if not items:
        return None
    run = items[-1]
    out = rollback.undo(run, {rollback.LOCAL: (local, local_root), rollback.REMOTE: (remote, remote_root)})
    if not out.errors:                    # otherwise it stays, to be tried again
        if "profile" in run:
            _restore_history(run, site, local_root, remote_root)
        rollback.save(key, items[:-1])
    return out


def _restore_history(run: dict, site, local_root: str, remote_root: str) -> None:
    """A two-way profile must forget the undone run too, or its restored files look deleted."""
    state = State.__new__(State)
    state.path = state_dir() / run["profile"]
    state.key = state_key(site.id, local_root, remote_root)
    if run["history"] is None:
        state.path.unlink(missing_ok=True)
    else:
        state.save(run["history"])


def _listed(b: Backend, path: str, cache: dict) -> Entry | None:
    """`path` as a folder listing shows it now (the same view the scan compares)."""
    parent = b.parent(path)
    if parent not in cache:
        cache[parent] = {e.name: e for e in b.list(parent)}
    return cache[parent].get(b.basename(path))


def remember(plan: Plan, jobs: list[Job], site, connector: Callable[[object], Backend], local: Backend,
             deleted: list[str] = ()) -> None:
    """Store what both sides of a saved two-way profile look like where they are in step. Anything
    that failed, was unticked or is in conflict keeps its earlier record. A one-way sync of the
    profile drops the history instead, so it can't turn into deletes later."""
    state = plan.state
    if state is None:
        return
    if plan.options.direction != "both":
        state.path.unlink(missing_ok=True)
        state.items = None
        return
    lo_seen, re_seen = plan.local_seen, plan.remote_seen
    old = state.items or {}
    items = {r: v for r, v in old.items() if r in lo_seen or r in re_seen or r in plan.filtered}

    def snap(e: Entry) -> list:
        return [e.size, e.mtime, e.is_link]

    def record(rel: str, lo: Entry, re_: Entry) -> None:
        if lo.is_dir != re_.is_dir:
            return
        items[rel] = {"dir": lo.is_dir, "l": snap(lo), "r": snap(re_)}
        if rel in plan.hashes:
            items[rel]["hash"] = plan.hashes[rel]

    acted = {a.rel for a in plan.actions}
    for rel in lo_seen.keys() & re_seen.keys():
        if rel not in acted:
            record(rel, lo_seen[rel], re_seen[rel])

    done = {(j.kind, j.dst) for j in jobs if j.status == DONE}
    local_base = local_path(plan.local_root, "x")[:-1]          # what every job path starts with
    remote_base = remote_path(plan.remote_root, "x")[:-1]
    listed_local: dict = {}
    listed_remote: dict = {}
    remote = None
    try:
        for direction, dst in done:
            if direction == UPLOAD:
                rel = dst[len(remote_base):]
            else:
                rel = dst[len(local_base):].replace(os.sep, "/")
            remote = remote or connector(site)
            lo = lo_seen.get(rel) if direction == UPLOAD else None
            re_ = re_seen.get(rel) if direction == DOWNLOAD else None
            lo = lo or _listed(local, local_path(plan.local_root, rel), listed_local)
            re_ = re_ or _listed(remote, remote_path(plan.remote_root, rel), listed_remote)
            if lo and re_:
                record(rel, lo, re_)
    finally:
        if remote is not None:
            try:
                remote.close()
            except Exception:
                pass
    for a in plan.actions:                  # folders that now exist on both sides
        if a.enabled and a.kind in (MKDIR_REMOTE, MKDIR_LOCAL):
            e = a.local or a.remote
            items[a.rel] = {"dir": True, "l": snap(e), "r": snap(e)}
    for rel in deleted:
        items.pop(rel, None)
    state.save(items)


def _delete(plan: Plan, jobs: list[Job], site, connector: Callable[[object], Backend], local: Backend) -> Cleanup:
    """The plan's deletes, run only if every transfer of the plan succeeded: a mirror must
    not remove the old files when their replacements didn't arrive.

    Connects with `connector(site)` (the transfers may have outlived the scan's connection)."""
    out = Cleanup()
    deletes = pending_deletes(plan)
    if not deletes:
        return out
    bad = sum(j.status != DONE for j in jobs)
    if bad:
        out.skipped = (f"Nothing was deleted: {bad} of {len(jobs)} transfer(s) didn't finish. "
                       "Run the sync again once they can.")
        return out
    # names the transfers wrote, ignoring case: see _same_file
    written = set()
    for a in plan.actions:
        if a.enabled and a.kind not in DELETES and a.kind != CONFLICT:
            parts = a.rel.split("/")
            written.update("/".join(parts[:i + 1]).casefold() for i in range(len(parts)))
    remote = None
    listed: dict = {}
    try:
        for a in reversed(deletes):         # deepest first
            try:
                if a.kind == DELETE_REMOTE:
                    remote = remote or connector(site)
                    b, p, entry = remote, remote_path(plan.remote_root, a.rel), a.remote
                else:
                    b, p, entry = local, local_path(plan.local_root, a.rel), a.local
                if a.rel.casefold() in written and _same_file(b, p):
                    continue
                if a.propagated and not a.is_dir:       # it may have changed during the transfers
                    now = _listed(b, p, listed)
                    if now is not None and _changed(now, [entry.size, entry.mtime, entry.is_link],
                                                    plan.options, a.kind == DELETE_LOCAL):
                        out.errors.append(f"{a.rel}: changed since the compare, so it was kept")
                        continue
                folder = a.is_dir and not entry.is_link
                side = rollback.REMOTE if a.kind == DELETE_REMOTE else rollback.LOCAL
                op = "deleted"
                if folder and a.propagated:
                    # following a delete from the other side never takes files the sync didn't see
                    b.rmdir(p)
                    op = "rmdir"
                elif plan.run:
                    root = plan.remote_root if side == rollback.REMOTE else plan.local_root
                    rollback.move(b, p, rollback.backup_path(b, root, plan.run["stamp"], a.rel), folder)
                elif folder:
                    b.remove_tree(p)
                else:
                    b.remove(p)
                if plan.run:
                    plan.run["ops"].append({"op": op, "side": side, "rel": a.rel})
                out.deleted.append(a.rel)
            except Exception as e:  # noqa: BLE001 (reported; the other deletes still run)
                out.errors.append(f"{a.rel}: {friendly(e)}")
    finally:
        if remote is not None:
            try:
                remote.close()
            except Exception:
                pass
    return out


def _same_file(b: Backend, path: str) -> bool:
    """A delete whose name differs from a transferred one only by case ("readme.md" / "Readme.md").
    On a case-insensitive disk that is the file just written, so it must stay; it is a separate
    file only when the folder lists both names."""
    name = b.basename(path)
    names = [e.name for e in b.list(b.parent(path))]
    return not (name in names and any(n != name and n.casefold() == name.casefold() for n in names))


# ------------------------------------------------------------------ saved profiles
@dataclass
class SyncProfile:
    name: str
    site_id: str
    local_dir: str
    remote_dir: str
    options: SyncOptions = field(default_factory=SyncOptions)
    after_command: str = ""          # run after the sync (a shell command line); see run_hooks()
    webhook_url: str = ""            # POSTed a JSON summary after the sync

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "SyncProfile":
        return cls(name=d["name"], site_id=d["site_id"], local_dir=d["local_dir"],
                   remote_dir=d["remote_dir"], options=SyncOptions.from_dict(d.get("options", {})),
                   after_command=d.get("after_command", ""), webhook_url=d.get("webhook_url", ""))


# ------------------------------------------------------------------ after a sync
def run_hooks(name: str, after_command: str, webhook_url: str, result: dict, timeout: float = 600) -> list[str]:
    """Run a profile's hooks once its transfers are finished. `result` is
    {"status": "ok"|"failed", "files": n, "bytes": n, "failed": n, "site": label, "local": dir, "remote": dir}.

    The command runs through the system shell with the result in the environment
    (BLAMIXFILES_PROFILE, _STATUS, _FILES, _BYTES, _FAILED, _SITE, _LOCAL, _REMOTE), the webhook gets
    the same as JSON. Returns one line per hook, saying how it went (for the log / the status bar)."""
    import os
    import subprocess
    notes = []
    env = dict(os.environ)
    env.update({f"BLAMIXFILES_{k.upper()}": str(v) for k, v in result.items()})
    env["BLAMIXFILES_PROFILE"] = name
    if after_command.strip():
        try:
            r = subprocess.run(after_command, shell=True, env=env, capture_output=True, text=True,  # noqa: S602
                               timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            out = (r.stdout.strip() or r.stderr.strip()).splitlines()
            notes.append(f"after-sync command exited with {r.returncode}" + (f": {out[-1][:200]}" if out else ""))
        except subprocess.TimeoutExpired:
            notes.append(f"after-sync command was stopped after {int(timeout)} s")
        except OSError as e:
            notes.append(f"after-sync command could not start: {e}")
    if webhook_url.strip():
        try:
            import httpx
            r = httpx.post(webhook_url.strip(), json={"profile": name, **result}, timeout=15,
                           headers={"User-Agent": "BlamixFiles"})
            notes.append(f"webhook answered {r.status_code}")
        except Exception as e:  # noqa: BLE001
            notes.append(f"webhook failed: {e}")
    return notes
