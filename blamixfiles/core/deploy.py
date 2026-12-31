"""Release deploy over SSH: upload into releases/<time>/, link the shared folders, then point
`current` at the new release in one rename, so visitors never see a half-updated site.

    <folder>/current          -> releases/20261231-120000
    <folder>/releases/...        the last N releases
    <folder>/shared/...          what every release links to (uploads, logs)

Nothing is switched unless every file arrived and the "before" command succeeded."""
from __future__ import annotations

import datetime
import os
import posixpath
import re
import shlex
import time
from dataclasses import asdict, dataclass, field
from typing import Callable

from . import sync as S
from .backends.local import LocalBackend
from .engine import DONE, QUEUED, RUNNING, TransferEngine
from .errors import BackendError, friendly
from .filters import Filter

INCOMPLETE = ".incomplete"
_RELEASE = re.compile(r"\d{8}-\d{6}(-\d+)?")
Log = Callable[[str], None]


@dataclass
class DeployProfile:
    name: str
    site_id: str
    local_dir: str
    remote_dir: str
    shared: list[str] = field(default_factory=list)      # folders kept between releases
    keep: int = 5
    before: str = ""          # on the server, in the new release, before the switch
    after: str = ""           # on the server, in the release that is now current
    excludes: list[str] = field(default_factory=lambda: list(S.DEFAULT_EXCLUDES))
    gitignore: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "DeployProfile":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class Result:
    release: str
    previous: str = ""
    files: int = 0
    warnings: list[str] = field(default_factory=list)


def clean_shared(paths: list[str]) -> list[str]:
    out = []
    for p in paths:
        p = p.strip().replace("\\", "/").strip("/")
        if not p:
            continue
        if any(part in ("", ".", "..") for part in p.split("/")):
            raise BackendError(f"A shared folder must be a plain path inside the release, not '{p}'")
        if any(p == q or p.startswith(q + "/") or q.startswith(p + "/") for q in out):
            raise BackendError(f"Shared folders can't be inside one another ('{p}')")
        out.append(p)
    return out


def _require(b, base: str) -> None:
    if not (b.caps.extra.get("deploy") and b.caps.symlinks):
        raise BackendError("Release deploy needs an SSH (SFTP or SCP) site")
    if base.rstrip("/") == "" or not base.startswith("/"):
        raise BackendError("Give the full path of the folder to deploy into (not /)")


def current_release(b, base: str) -> str:
    """The release `current` points at ("" before the first deploy)."""
    link = b.stat(b.join(base, "current"))
    if link is None:
        return ""
    if not link.is_link:
        raise BackendError(f"{base}/current is a real file or folder. Move it away first: a release "
                           "deploy makes it a link to the newest release")
    return posixpath.basename(b.readlink(b.join(base, "current")).rstrip("/"))


def _order(name: str) -> tuple:
    day, clock, *n = name.split("-")
    return day, clock, int(n[0]) if n else 1


def releases(b, base: str) -> list[str]:
    """Complete releases, oldest first."""
    folder = b.join(base, "releases")
    if b.stat(folder) is None:
        return []
    return sorted((e.name for e in b.list(folder) if e.is_dir and not e.is_link and _RELEASE.fullmatch(e.name)),
                  key=_order)


def _new_name(taken: list[str]) -> str:
    """A time stamp that sorts after every existing release, whatever this computer's clock says."""
    name = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    if taken and _order(name) <= _order(taken[-1]):
        day, clock, *n = taken[-1].split("-")
        name = f"{day}-{clock}-{int(n[0]) + 1 if n else 2}"
    return name


def run_command(b, folder: str, command: str, timeout: float = 600) -> tuple[int, str]:
    """(exit code, output) of a shell command run in `folder` on the server."""
    chan = b.command(f"cd -- {shlex.quote(folder)} && {{ {command}\n}}")
    try:
        chan.settimeout(timeout)
        chan.set_combine_stderr(True)
        chan.shutdown_write()                 # a command that asks a question gets no answer
        out = chan.makefile("rb").read()
        return chan.recv_exit_status(), out.decode("utf-8", "replace").strip()
    finally:
        chan.close()


def _tail(text: str) -> str:
    return "\n".join(text.splitlines()[-5:])


def _switch(b, base: str, name: str) -> None:
    tmp = b.join(base, f".current-{name}")
    if b.stat(tmp) is not None:
        b.remove(tmp)
    b.symlink(f"releases/{name}", tmp)
    try:
        b.replace_link(tmp, b.join(base, "current"))
    except BaseException:
        try:
            b.remove(tmp)
        except Exception:  # noqa: BLE001
            pass
        raise


def _upload(profile: DeployProfile, site, b, engine: TransferEngine, target: str, shared: list[str],
            log: Log) -> tuple[S.Plan, list[str]]:
    local = os.path.abspath(profile.local_dir)
    if not os.path.isdir(local):
        raise BackendError(f"Local folder not found: {local}")
    patterns = profile.excludes + ["/" + re.sub(r"([*?\[\\])", r"\\\1", p) for p in shared]
    rules = Filter.load(local, patterns) if profile.gitignore else Filter(patterns)
    lb = LocalBackend()
    files = S.scan(lb, local, rules)
    if not any(not e.is_dir for e in files.values()):
        raise BackendError("There is nothing to upload")
    warnings = [f"{rel}: a linked folder, only its name was deployed" for rel, e in files.items()
                if e.is_dir and e.is_link]
    plan = S.compare(files, {}, local, target, S.SyncOptions(excludes=patterns))
    b.makedirs(target)
    log(f"Uploading {sum(not e.is_dir for e in files.values())} file(s)…")
    jobs = S.apply(plan, site, engine, b, lb)
    while any(j.status in (QUEUED, RUNNING) for j in jobs):
        time.sleep(0.1)
    bad = [j for j in jobs if j.status != DONE]
    if bad:
        raise BackendError(f"{len(bad)} of {len(jobs)} file(s) didn't upload: "
                           f"{bad[0].name}: {bad[0].error or bad[0].status}")
    return plan, warnings


def _permissions(b, plan: S.Plan, previous: str, target: str) -> None:
    """New files arrive with the server's default permissions: give them those of the release
    before (scripts stay executable, secrets stay private)."""
    modes = {}
    if os.name != "nt":
        modes = {rel: e.mode & 0o777 for rel, e in plan.local_seen.items()
                 if not e.is_dir and e.mode is not None and e.mode & 0o111}
    if previous:
        for rel, e in S.scan(b, previous, []).items():
            if not e.is_dir and not e.is_link and e.mode is not None and e.mode & 0o777 != 0o644:
                modes[rel] = e.mode & 0o777
    for rel, mode in modes.items():
        e = plan.local_seen.get(rel)
        if e is not None and not e.is_dir:
            b.chmod(S.remote_path(target, rel), mode)


def deploy(profile: DeployProfile, site, b, engine: TransferEngine, log: Log = lambda s: None) -> Result:
    """Deploy the profile's folder. `b` is a connected backend of `site`; files go through
    `engine`. Raises BackendError when the site was not switched to the new release."""
    base = profile.remote_dir.rstrip("/") or "/"
    _require(b, base)
    shared = clean_shared(profile.shared)
    before_that = current_release(b, base)         # also refuses a real "current" folder, before uploading
    existing = releases(b, base)
    name = _new_name(existing)
    folder = b.join(base, "releases")
    building = b.join(folder, name + INCOMPLETE)
    final = b.join(folder, name)
    made = building
    try:
        previous = b.join(folder, before_that) if before_that in existing else ""
        plan, warnings = _upload(profile, site, b, engine, building, shared, log)
        _permissions(b, plan, previous, building)
        for p in shared:
            kept = b.join(base, "shared", p)
            if b.stat(kept) is None:
                b.makedirs(kept)
                warnings.append(f"shared/{p} was new: created it empty")
            link = b.join(building, p)
            b.makedirs(b.parent(link))
            b.symlink("../" * (p.count("/") + 2) + "shared/" + p, link)
        b.rename(building, final)          # renamed before the command: it may record full paths
        made = final
        if profile.before.strip():
            log("Running the command before the switch…")
            code, out = run_command(b, final, profile.before)
            if code != 0:
                raise BackendError(f"The command before the switch failed ({code}): {_tail(out)}")
        log("Switching to the new release…")
        _switch(b, base, name)
    except BaseException:
        _discard(b, made, building, log)
        raise
    result = Result(name, before_that, sum(not e.is_dir for e in plan.local_seen.values()), warnings)
    _after(b, base, profile, result, log)
    try:
        _prune(b, base, profile.keep, name)
    except Exception as e:  # noqa: BLE001 (the deploy itself is done)
        result.warnings.append(f"Old releases weren't removed: {friendly(e)}")
    return result


def _discard(b, made: str, building: str, log: Log) -> None:
    """Remove a release that was never switched to."""
    try:
        if made != building:
            b.rename(made, building)       # first out of the list of complete releases
        if b.stat(building) is not None:
            b.remove_tree(building)
    except Exception as e:  # noqa: BLE001
        log(f"The unused release {building} couldn't be removed: {friendly(e)}")


def _after(b, base: str, profile: DeployProfile, result: Result, log: Log) -> None:
    if not profile.after.strip():
        return
    log("Running the command after the switch…")
    try:
        code, out = run_command(b, b.join(base, "current"), profile.after)
    except Exception as e:  # noqa: BLE001
        result.warnings.append(f"The command after the switch didn't run: {friendly(e)}")
        return
    if code != 0:
        result.warnings.append(f"The command after the switch failed ({code}): {_tail(out)}")


def _prune(b, base: str, keep: int, current: str) -> None:
    items = releases(b, base)
    wanted = set(items[-max(1, keep):]) | {current}
    folder = b.join(base, "releases")
    old = [n for n in items if n not in wanted]
    # half uploads of a deploy that was cut off; recent ones may still be running
    day_ago = time.time() - 86400
    old += [e.name for e in b.list(folder) if e.name.endswith(INCOMPLETE) and 0 < e.mtime < day_ago]
    for n in old:
        b.remove_tree(b.join(folder, n))      # links into shared/ are removed, not followed


def rollback(profile: DeployProfile, b, log: Log = lambda s: None) -> Result:
    """Point `current` back at the release before the current one."""
    base = profile.remote_dir.rstrip("/") or "/"
    _require(b, base)
    current = current_release(b, base)
    older = [n for n in releases(b, base) if _RELEASE.fullmatch(current) and _order(n) < _order(current)]
    if not current or not older:
        raise BackendError("There is no earlier release to go back to")
    _switch(b, base, older[-1])
    result = Result(older[-1], current)
    _after(b, base, profile, result, log)
    return result
