"""Google Cloud Storage through its S3-compatible (XML) endpoint, signed with HMAC keys
(Cloud console → Cloud Storage → Settings → Interoperability).

Site fields: username = HMAC access ID, password = HMAC secret. The endpoint may stay empty.
"""
from __future__ import annotations

from ..vfs import Backend, Capabilities
from .s3 import S3Backend

ENDPOINT = "storage.googleapis.com"


class GCSBackend(S3Backend):
    name = "gcs"
    default_host = ENDPOINT
    part_copy = False       # not offered here: one CopyObject whatever the size
    # versions are numbered by "generation", which the S3 calls don't carry: not offered
    caps = Capabilities(copy=True, copy_overwrites=True, resume=False, rename=True, chmod=False, set_mtime=False,
                        symlinks=False, atomic_replace=True, extra={"share": "required"})

    versions = Backend.versions
    restore_version = Backend.restore_version
    download_version = Backend.download_version
    deleted_files = Backend.deleted_files

    def _config_extra(self) -> dict:
        # newer boto3 adds CRC checksums to every request by default, which Google rejects
        return {"request_checksum_calculation": "when_required", "response_checksum_validation": "when_required"}
