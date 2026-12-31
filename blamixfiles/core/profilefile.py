"""Sync and deploy profiles as YAML files, to keep in a repository and run in CI.

A file names its site (never its address or password). It also carries no webhook (the address is
often a secret) and no command for this computer, so running a file that came with a repository
only does what the file visibly says on the two folders and the server.

A file is read strictly: a misspelled key is an error, not a setting silently left at its default.
"""
from __future__ import annotations

import codecs
import os
from dataclasses import dataclass, fields
from pathlib import Path

import yaml

from . import sync as S
from .deploy import DeployProfile

VERSION = 1
SYNC, DEPLOY = "sync", "deploy"
_COMMON = ("blamixfiles", "type", "name", "site", "local", "remote")
_DEPLOY_KEYS = ("shared", "keep", "before", "after", "excludes", "gitignore")
_CHOICES = {"direction": (S.UPLOAD, "download", "both"), "compare": ("mtime", "size", "checksum"),
            "links": ("follow", "skip", "recreate")}


class ProfileFileError(ValueError):
    pass


@dataclass
class Loaded:
    kind: str                       # "sync" | "deploy"
    site: str                       # the saved site's name
    profile: object                 # SyncProfile or DeployProfile (site_id is empty)


def dump(kind: str, profile, site: str, folder: str | None = None) -> str:
    """The profile as YAML. With `folder` (where the file will be), a local folder inside it is
    written relative to it, so the file works in any copy of the repository."""
    local = os.path.abspath(os.path.expanduser(profile.local_dir))
    notes = []
    if folder is not None and Path(local).is_relative_to(os.path.abspath(folder)):
        local = Path(os.path.relpath(local, folder)).as_posix()
    else:
        local = Path(local).as_posix()
        notes.append("`local` is a folder of this computer: a path relative to this file works everywhere.")
    doc: dict = {"blamixfiles": VERSION, "type": kind, "name": profile.name, "site": site,
                 "local": local, "remote": profile.remote_dir}
    if kind == SYNC:
        default = S.SyncOptions()
        options = {f.name: getattr(profile.options, f.name) for f in fields(S.SyncOptions)
                   if f.name == "direction" or getattr(profile.options, f.name) != getattr(default, f.name)}
        doc["options"] = options
        if profile.after_command or profile.webhook_url:
            notes.append("The profile's command and webhook after a sync are not in this file.")
    else:
        default = DeployProfile("", "", "", "")
        doc.update({k: getattr(profile, k) for k in _DEPLOY_KEYS if getattr(profile, k) != getattr(default, k)})
    head = "".join(f"# {n}\n" for n in notes)
    return head + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, default_flow_style=False)


def _check(key: str, value, default):
    """The value, if it is of the same kind as the setting's default."""
    if isinstance(default, bool):
        ok = isinstance(value, bool)
    elif isinstance(default, int | float):
        ok = isinstance(value, int | float) and not isinstance(value, bool) and value >= 0
    elif isinstance(default, list):
        ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
    else:
        ok = isinstance(value, str) and (key not in _CHOICES or value in _CHOICES[key])
    if not ok:
        hint = f" (one of: {', '.join(_CHOICES[key])})" if key in _CHOICES else ""
        raise ProfileFileError(f"Bad value for '{key}': {value!r}{hint}")
    return value


def _unknown(found, known, where: str) -> None:
    extra = [str(k) for k in found if k not in known]
    if extra:
        raise ProfileFileError(f"Unknown setting{where}: {', '.join(extra)}")


def load(path: str) -> Loaded:
    try:
        raw = Path(path).read_bytes()
        # Windows PowerShell's `>` writes UTF-16
        encoding = "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
        doc = yaml.safe_load(raw.decode(encoding))
    except OSError as e:
        raise ProfileFileError(f"Can't read {path}: {e.strerror}") from None
    except (UnicodeError, yaml.YAMLError) as e:
        raise ProfileFileError(f"{path} isn't a YAML file: {e}") from None
    if not isinstance(doc, dict) or doc.get("blamixfiles") != VERSION:
        raise ProfileFileError(f"{path} isn't a BlamixFiles profile (it starts with `blamixfiles: {VERSION}`)")
    kind = doc.get("type")
    if kind not in (SYNC, DEPLOY):
        raise ProfileFileError("`type` is sync or deploy")
    _unknown(doc, _COMMON + (("options",) if kind == SYNC else _DEPLOY_KEYS), "")
    for key in ("name", "site", "local", "remote"):
        if not isinstance(doc.get(key), str) or not doc[key].strip():
            raise ProfileFileError(f"`{key}` is missing")
    local = os.path.expanduser(doc["local"])
    local = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(path)), local))
    if kind == SYNC:
        options = doc.get("options") or {}
        if not isinstance(options, dict):
            raise ProfileFileError("`options` is a list of settings, like `mirror: true`")
        default = S.SyncOptions()
        _unknown(options, [f.name for f in fields(S.SyncOptions)], " in options")
        opt = S.SyncOptions.from_dict({k: _check(k, v, getattr(default, k)) for k, v in options.items()})
        profile = S.SyncProfile(doc["name"], "", local, doc["remote"], opt)
    else:
        default = DeployProfile("", "", "", "")
        extra = {k: _check(k, doc[k], getattr(default, k)) for k in _DEPLOY_KEYS if k in doc}
        profile = DeployProfile(doc["name"], "", local, doc["remote"], **extra)
    return Loaded(kind, doc["site"], profile)
