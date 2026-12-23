"""Verify selected sealed MP4s without putting the originals into the survey ZIP."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from uuid import UUID

from dataset_tools.paths import _absolute_path_without_reparse
from .field_export import NotReady
from .field_media_archive import _folder, _name, _regular
from .field_profile import CAMERA_IDS


INDEX_MEMBER = "handover/segments.ndjson"
MAX_ROW = 64 * 1024


def _stamp(info):
    # On Windows st_ctime_ns may mean birth time on lstat and change time on
    # fstat. Use the explicit birth time when present so both handles agree.
    changed = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed


def _source(root, name):
    # Never accept a directory supplied by a manifest. The canonical name is
    # recomputed from independently validated camera, epoch and sequence.
    camera, epoch, filename = name.split("/")
    return _folder(root / camera, epoch) / filename


def recheck(root, stamps):
    for name, expected in stamps.items():
        if _stamp(_regular(_source(root, name))) != expected:
            raise NotReady("A recording changed during verification. Rebuild the video index.")


def scan(stream, recordings=None):
    """Validate index structure. If given a local root, hash each original once."""
    root = None
    if recordings is not None:
        root = Path(recordings)
        if not root.is_absolute() or root == Path(root.anchor) or ".." in root.parts or str(root).startswith("\\\\"):
            raise ValueError("Choose an absolute local recordings folder.")
        root = _absolute_path_without_reparse(root)
    stamps = {}
    total = 0
    started = time.monotonic()
    while line := stream.readline(MAX_ROW + 1):
        if len(line) > MAX_ROW:
            raise ValueError("Oversized video index row")
        row = json.loads(line)
        camera, epoch, seq = row["camera_id"], row["epoch"], row["sequence"]
        size, expected = row["size_bytes"], row["sha256"]
        if (camera not in CAMERA_IDS
                or not isinstance(epoch, str) or str(UUID(epoch)) != epoch
                or type(seq) is not int or not 0 <= seq <= 2**63 - 1
                or type(size) is not int or size < 1 or not re.fullmatch("[a-f0-9]{64}", expected)):
            raise ValueError("Invalid video index metadata")
        name = f"{camera}/{epoch}/{_name(seq)}"
        if row["file"] != name or name in stamps:
            raise ValueError("Unexpected or repeated video index entry")
        total += size
        if root is None:
            stamps[name] = None
            continue
        path = _source(root, name)
        before = _regular(path)
        stamp = _stamp(before)
        if before.st_size != size:
            raise NotReady("A recording size differs from the video index.")
        with path.open("rb") as source:
            if _stamp(os.fstat(source.fileno())) != stamp:
                raise NotReady("A recording changed before verification.")
            actual = hashlib.file_digest(source, "sha256").hexdigest()
            if actual != expected or _stamp(os.fstat(source.fileno())) != stamp:
                raise NotReady("A recording failed its source checksum.")
        stamps[name] = stamp
    if not stamps:
        raise NotReady("No analyzed recordings in these survey windows. Choose reports only.")
    result = dict(member=INDEX_MEMBER, files=len(stamps), size_bytes=total, includes_video=False)
    if root is not None:
        result.update(verified_utc=datetime.now(timezone.utc).isoformat(),
                      verification_seconds=round(time.monotonic() - started, 3))
    return result, stamps


def verify_index(z, manifest, recordings=None):
    """Use only after the ZIP inventory has been checked on the same handle."""
    index = manifest["video_index"]
    if (not isinstance(index, dict) or manifest["raw_video_files"] or manifest["raw_video_bytes"]
            or any(name.startswith("raw/video/") for name in z.namelist())):
        raise ValueError("Conflicting video delivery modes")
    with z.open(INDEX_MEMBER) as stream:
        result, stamps = scan(stream, recordings)
    if any(index.get(k) != result[k] for k in ("member", "files", "size_bytes", "includes_video")):
        raise ValueError("Inconsistent video index totals")
    if recordings is not None:
        recheck(recordings, stamps)
    return result
