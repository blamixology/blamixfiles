"""Saving a stored version of a file to this computer."""
from __future__ import annotations

import os


def save_version(backend, path: str, version_id: str, target: str) -> None:
    """Download to a part file first: a broken download must not spoil an existing file."""
    part = target + ".blamixfiles-part"
    try:
        with open(part, "wb") as fp:
            backend.download_version(path, version_id, fp)
        os.replace(part, target)
    finally:
        if os.path.exists(part):
            os.remove(part)
