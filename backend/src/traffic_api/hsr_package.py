"""Checksummed, streamed HSR ZIP output for selected closed, local evidence files."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import tempfile
import zipfile

from dataset_tools.paths import _absolute_path_without_reparse
from .field_media_archive import _regular
from .hsr_atc import project_directory
from .field_workload import protected_export
from .field_export import NotReady
from .hsr_storage import INDEX_ZIP_LIMIT

BLOCK = 1024**2


def _member(name: str):
    if (
        not isinstance(name, str)
        or len(name) > 500
        or not name.isprintable()
        or any(c in name for c in '\\:<>|*?"')
        or any(not s or s.endswith((" ", ".")) or PureWindowsPath(s).is_reserved() for s in name.split("/"))
    ):
        raise ValueError("Unsafe HSR archive name")
    return name


def _fingerprint(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _videos(raw_files):
    planned = []
    names = set()
    for name, source in raw_files.items():
        name = "raw/video/" + _member(name)
        path = Path(source)
        if (
            name.casefold() in names
            or not name.lower().endswith(".mp4")
            or path.suffix.lower() != ".mp4"
            or ":" in path.name
        ):
            raise ValueError("Supply distinct MP4 entries in the video inventory")
        path = _absolute_path_without_reparse(path.parent) / path.name
        info = _regular(path)
        if not info.st_size:
            raise ValueError("Empty field recording")
        names.add(name.casefold())
        planned.append((name, path, _fingerprint(info)))
    return planned


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2).encode("utf-8")


class _Writer:
    """Sink for both csv.writer text and raw binary blocks."""

    def __init__(self, out):
        self.out = out
        self.sha = hashlib.sha256()
        self.size = 0

    def write(self, data):
        chunk = data.encode("utf-8") if isinstance(data, str) else data
        self.out.write(chunk)
        self.sha.update(chunk)
        self.size += len(chunk)
        return len(data)


class Delivery:
    def __init__(self, home, zip_file, reserve):
        self.home, self.zip, self.reserve = home, zip_file, reserve
        self.files = []
        self.names = set()

    def space(self, required=0):
        if shutil.disk_usage(self.home).free < self.reserve + required:
            raise ValueError("Insufficient local disk space after the HSR recording reserve")

    @contextmanager
    def member(self, name, *, compressed=True):
        key = _member(name).casefold()
        if key in self.names:
            raise ValueError("Duplicate HSR archive name")
        self.names.add(key)
        info = zipfile.ZipInfo(name)
        info.compress_type = zipfile.ZIP_DEFLATED if compressed else zipfile.ZIP_STORED
        with self.zip.open(info, "w", force_zip64=True) as stream:
            target = _Writer(stream)
            yield target
            self.files.append(dict(path=name, size_bytes=target.size, sha256=target.sha.hexdigest()))

    def add(self, name, data):
        with self.member(name) as target:
            target.write(data)

    def copy(self, name, source, *, compressed=False, expected_size=None):
        with self.member(name, compressed=compressed) as target:
            while chunk := source.read(BLOCK):
                if expected_size is not None and target.size + len(chunk) > expected_size:
                    raise ValueError("Survey evidence changed during packaging")
                if target.size % (64 * BLOCK) == 0:
                    self.space(len(chunk))
                target.write(chunk)
            return target.size

    def add_video(self, name, path, stamp):
        with path.open("rb") as source:
            if _fingerprint(os.fstat(source.fileno())) != stamp:
                raise ValueError("Field recording changed before packaging")
            size = self.copy(name, source, expected_size=stamp[2])
            if size != stamp[2] or _fingerprint(_regular(path)) != stamp:
                raise ValueError("Field recording changed during packaging")


class _LimitedZip:
    """Bound the actual ZIP including directory entries and seek/backpatch writes."""

    def __init__(self, stream):
        self.stream = stream

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def write(self, data):
        if self.stream.tell() + len(data) > INDEX_ZIP_LIMIT:
            raise NotReady("The indexed ZIP exceeds its storage allowance. Reduce the survey scope.")
        return self.stream.write(data)


@protected_export
def package(home, *, raw_files, extras, reserve_gib, metadata, report):
    home = project_directory(home)
    if type(reserve_gib) is not int or reserve_gib < 1:
        raise ValueError("Invalid recording reserve")
    inventory = _videos(raw_files)
    sizes = {}
    for name, content in extras.items():
        _member(name)
        if isinstance(content, bytes):
            sizes[name] = len(content)
        else:
            sizes[name] = content.seek(0, os.SEEK_END)
            content.seek(0)
    output = tempfile.TemporaryFile(mode="w+b", dir=home)
    try:
        sink = _LimitedZip(output) if "video_index" in metadata else output
        with zipfile.ZipFile(sink, "w", allowZip64=True) as z:
            archive = Delivery(home, z, reserve_gib * 1024**3)
            total = sum(info[2] for _, _, info in inventory)
            archive.space(total + sum(sizes.values()) + 64 * BLOCK)
            for name, content in extras.items():
                if isinstance(content, bytes):
                    archive.add("handover/" + name, content)
                else:
                    content.seek(0)
                    if (
                        archive.copy("handover/" + name, content, compressed=True, expected_size=sizes[name])
                        != sizes[name]
                    ):
                        raise ValueError("Survey evidence changed during packaging")
            quality = report(archive)
            archive.space(total + BLOCK)
            for item in inventory:
                archive.add_video(*item)
            archive.add(
                "manifest.json",
                json_bytes(
                    {
                        **metadata,
                        "files": archive.files,
                        "quality": quality,
                        "raw_video_files": len(inventory),
                        "raw_video_bytes": total,
                    }
                ),
            )
        archive.space()
        output.seek(0)
        return output
    except BaseException:
        output.close()
        raise
