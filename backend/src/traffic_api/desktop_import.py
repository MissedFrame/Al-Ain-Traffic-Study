"""Stage a user-provided MP4 as one closed, independently owned field campaign."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from dataset_tools.paths import _absolute_path_without_reparse, _validate_relative_path
from . import field_media_archive as archive
from .field_movements import counting_line
from .field_recording import ready, scene_for
from .field_recovery import _digest
from .field_store import CameraSpec, FieldConfig, camera_identity, load_config

TOOLS = Path(__file__).resolve().parents[3] / ".toolchain/ffmpeg/bin"
FFPROBE = TOOLS / "ffprobe.exe"
FFMPEG = TOOLS / "ffmpeg.exe"
INPUT = ["-protocol_whitelist", "file,pipe", "-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0"]
DEFAULT_LINE = (0.03, 0.5, 0.97, 0.5)
MAX_SOURCE = 2 * 1024**3
MAX_FRAMES = 60_000
INVALID = "Choose an intact, unrotated H.264 MP4 with one video track and up to 60,000 frames."
_STORAGE = (OSError, sqlite3.Error, subprocess.SubprocessError)


def _valid_id(value):
    try:
        return str(UUID(value, version=4)) == value
    except ValueError:
        return False


def _options(name, line, digest):
    if (len(name) > 255 or not name.lower().endswith(".mp4") or len(_validate_relative_path(name)) != 1
            or (digest is not None and not re.fullmatch("[a-f0-9]{64}", digest))):
        raise ValueError("Invalid source name or checksum")
    points = list(line)
    if not all(type(p) in (int, float) and math.isfinite(p) and 0 <= p <= 1 for p in points):
        raise ValueError("Invalid counting line")
    counting_line(points)
    return points


def _config(identity, line, port, mode="basic"):
    # Field identities include the original source and counting line. A unique
    # non-camera loopback placeholder keeps imports separate from all RTSP sites.
    scene = None if mode == "basic" else scene_for(mode, line)
    spec = CameraSpec(camera_id="cam01", name="Imported recording",
                      main=f"rtsp://127.0.0.1:1/offline/{identity}", line=line, scene_profile=scene)
    return FieldConfig(cameras=[spec], relay_port=port, reserve_gib=2)


def _video(path):
    with path.open("rb") as stream:
        if stream.read(12)[4:8] != b"ftyp":
            raise ValueError(INVALID)
    probe = subprocess.run(
        [str(FFPROBE), "-v", "error", "-max_alloc", "67108864", *INPUT, "-show_entries",
         "stream=codec_name,codec_type,width,height,nb_frames:stream_side_data=rotation",
         "-of", "json", str(path)], stdin=subprocess.DEVNULL, capture_output=True, timeout=25,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if probe.returncode or probe.stderr or len(probe.stdout) > 65536:
        raise ValueError(INVALID)
    streams = json.loads(probe.stdout)["streams"]
    video, = [s for s in streams if s["codec_type"] == "video"]
    # Fragmented MP4s often omit nb_frames. The bounded full decode in _seal
    # checks packet count, decoded frame count, timing and damage in both cases.
    if (video["codec_name"] != "h264"
            or ("nb_frames" in video and not 1 <= int(video["nb_frames"]) <= MAX_FRAMES)
            or min(video["width"], video["height"]) < 1 or max(video["width"], video["height"]) > 4096
            or any(row.get("rotation", 0) for row in video.get("side_data_list", []))):
        raise ValueError(INVALID)
    return video, len(streams) > 1


def _seal(home, config, source, expected):
    """Index only the validated copy. Extra streams stay in the untouched source."""
    video, remux = _video(source)
    directory = home / "recordings/cam01"
    directory.mkdir(parents=True)
    with archive.Archive(directory, FFPROBE, None, identity=camera_identity(config.cameras[0])) as writer:
        folder = writer.begin(str(uuid4()))
        media = folder / archive._name(0)
        if remux:
            result = subprocess.run(
                [str(FFMPEG), "-nostdin", "-v", "error", "-n", *INPUT, "-i", str(source),
                 "-map", "0:v:0", "-map_metadata", "-1", "-map_chapters", "-1", "-c:v", "copy",
                 "-movflags", "+faststart", str(media)], timeout=180, stdin=subprocess.DEVNULL,
                capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode or result.stderr:
                raise ValueError(INVALID)
        else:
            source.rename(media)
        # Longer than a live recorder segment, so allow a bounded full decode.
        before = archive._regular(media)
        stream, seconds, pts, damage = archive.inspect_h264(str(FFPROBE), media, timeout=300)
        if (damage or len(pts) != int(video.get("nb_frames", len(pts))) or not 0 < seconds <= 86400
                or abs(pts[0]) > 0.25 or any(not 0.001 <= b-a <= 1 for a, b in zip(pts, pts[1:]))):
            raise ValueError(INVALID)
        digest = _digest(media)
        if (_digest(source) if remux else digest) != expected:
            raise ValueError("Imported bytes changed")
        after = archive._regular(media)
        if (not os.path.samestat(before, after)
                or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)):
            raise ValueError("Imported file changed")
        # Offline imports have no verified capture clock. Use the import time
        # as an explicit relative origin without making a survey claim.
        writer.anchor(writer.opened)
        with writer.db:
            writer.db.execute(
                """INSERT INTO segments(epoch,sequence,duration,started,sha256,size,modified)
                   VALUES(?,0,?,?,?,?,?)""",
                (writer.epoch, seconds, writer.opened, digest, after.st_size, after.st_mtime_ns),
            )
            writer.db.execute("UPDATE epochs SET closed=?,reason='stopped' WHERE id=?", (archive.utc(), writer.epoch))
    return dict(width=stream["width"], height=stream["height"], frames=len(pts), seconds=seconds,
                fps=round(len(pts)/seconds, 6), media_sha256=digest, created_utc=writer.opened)


@contextmanager
def _stage(library, size):
    if not 0 < size <= MAX_SOURCE:
        raise ValueError("Import size outside archive limits")
    library = Path(library).absolute()
    _absolute_path_without_reparse(library.parent)
    library.mkdir(mode=0o700, exist_ok=True)
    library = _absolute_path_without_reparse(library)
    if shutil.disk_usage(library).free < 2*size + 2*1024**3:
        raise OSError("Insufficient disk reserve")
    with TemporaryDirectory(prefix=".incoming-", dir=library) as folder:
        yield _absolute_path_without_reparse(Path(folder)) / "source.mp4"


def _publish(source, size, name, line, expected, mode="basic"):
    home = source.parent
    if archive._regular(source).st_size != size:
        raise ValueError("Truncated upload")
    identity = str(uuid4())
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        config = _config(identity, line, sock.getsockname()[1], mode)
    info = _seal(home, config, source, expected)
    metadata = dict(id=identity, name=name, bytes=size, sha256=expected, line=line, **info)
    if mode != "basic":
        metadata["analysis_mode"] = mode
    for filename, body in (("cameras.json", config.model_dump_json()), ("import.json", json.dumps(metadata))):
        with (home / filename).open("xb") as stream:
            stream.write(body.encode())
            stream.flush()
            os.fsync(stream.fileno())
    destination = home.parent / identity
    if os.path.lexists(destination):
        raise FileExistsError("Import already exists")
    home.rename(destination)
    return dict(metadata, current=False)


def import_file(library: Path, path: Path, *, line=DEFAULT_LINE, sha256=None, mode="basic"):
    """Local automation only. No HTTP endpoint accepts a filesystem path."""
    path = Path(path).absolute()
    _absolute_path_without_reparse(path.parent)
    line = _options(path.name, line, sha256)
    size = archive._regular(path).st_size
    digest = _digest(path)
    if sha256 and sha256 != digest:
        raise ValueError("Source checksum mismatch")
    with _stage(library, size) as source:
        with path.open("rb") as original, source.open("xb") as output:
            shutil.copyfileobj(original, output, length=1024**2)
            output.flush()
            os.fsync(output.fileno())
        return _publish(source, size, path.name, line, digest, mode)


def _read(target, *, verify=False):
    target = _absolute_path_without_reparse(target)
    path = target / "import.json"
    if not _valid_id(target.name) or archive._regular(path).st_size > 16384:
        raise ValueError("Invalid import metadata")
    data = json.loads(path.read_bytes())
    if (set(data) - {"analysis_mode"} != {"id", "name", "line", "sha256", "media_sha256", "bytes", "width", "height",
                      "frames", "seconds", "fps", "created_utc"}
            or data["id"] != target.name or not isinstance(data["name"], str)
            or not re.fullmatch("[0-9a-f]{64}", data["sha256"])
            or not re.fullmatch("[0-9a-f]{64}", data["media_sha256"])
            or not all(type(data[k]) in (int, float) and 0 < data[k] < 2**40
                       for k in ("width", "height", "frames", "seconds", "fps", "bytes"))
            or datetime.fromisoformat(data["created_utc"]).tzinfo != timezone.utc):
        raise ValueError("Invalid import metadata")
    line = _options(data["name"], data["line"], data["sha256"])
    archive._regular(target / "cameras.json")
    cfg = load_config(target)
    if cfg != _config(target.name, line, cfg.relay_port, data.get("analysis_mode", "basic")):
        raise ValueError("Unexpected import configuration")
    if verify:
        directory = target / "recordings/cam01"
        row, = archive.iter_segments(directory)
        if (row["sha256"] != data["media_sha256"] or _digest(Path(row["path"])) != row["sha256"]
                or (data["sha256"] != row["sha256"] and _digest(target / "source.mp4") != data["sha256"])):
            raise ValueError("Import verification failed")
    return data


_INVALID = (ValueError, KeyError, TypeError, OverflowError, RecursionError, AttributeError)


def import_router(home: Path, library: Path, control, select=None):
    router = APIRouter(prefix="/api/desktop/imports")

    @router.get("")
    def index():
        entries, skipped = [], 0
        try:
            if os.path.lexists(library):
                for child in _absolute_path_without_reparse(library).iterdir():
                    if not _valid_id(child.name):
                        continue
                    try:
                        entries.append(dict(_read(child), current=home == child))
                    except (*_STORAGE, *_INVALID):
                        skipped += 1
        except (OSError, ValueError):
            raise HTTPException(409, "Check the private recording library.") from None
        entries.sort(key=lambda item: item["created_utc"], reverse=True)
        return dict(entries=entries, skipped=skipped, can_open=select is not None,
                    automatic_available=ready(), overhead_available=ready(overhead=True))

    @router.post("", status_code=201)
    async def upload(request: Request):
        if request.headers.get("content-type", "").split(";")[0].strip().lower() not in (
            "video/mp4", "application/octet-stream"
        ):
            raise HTTPException(415, "Choose an MP4 file.")
        if request.headers.get("content-encoding", "identity") != "identity":
            raise HTTPException(415, "Send the uncompressed MP4 file.")
        try:
            size = int(request.headers["content-length"])
            if not 0 < size <= MAX_SOURCE:
                raise HTTPException(413, "Choose an MP4 up to 2 GiB.")
            name = request.query_params["name"]
            digest = request.query_params.get("sha256")
            line = _options(name, map(float, request.query_params.get("line", "0.03,0.5,0.97,0.5").split(",")), digest)
        except _INVALID:
            raise HTTPException(422, "Check the filename, counting line and file length.") from None
        mode = request.query_params.get("mode", "basic")
        if mode != "basic":
            try:
                scene = scene_for(mode, line)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            if not ready(overhead=scene == "overhead_consensus"):
                raise HTTPException(409, "Install the automatic review models or select Basic.")
        try:
            with _stage(library, size) as source:
                total, sha = 0, hashlib.sha256()
                with source.open("xb") as stream:
                    async for chunk in request.stream():
                        total += len(chunk)
                        if total > size:
                            raise HTTPException(413, "The MP4 exceeds the declared size.")
                        sha.update(chunk)
                        await run_in_threadpool(stream.write, chunk)
                    await run_in_threadpool(stream.flush)
                    await run_in_threadpool(os.fsync, stream.fileno())
                if total != size or (digest is not None and sha.hexdigest() != digest):
                    raise HTTPException(422, "The uploaded bytes do not match the expected file.")
                result = await run_in_threadpool(_publish, source, size, name, line, sha.hexdigest(), mode)
                request.scope["desktop_audit_subject"] = result["id"]
                return result
        except (ClientDisconnect, *_INVALID):
            raise HTTPException(422, INVALID) from None
        except _STORAGE:
            raise HTTPException(409, "Check FFmpeg, available disk space and recording library access.") from None

    @router.post("/{identity}/open", dependencies=[Depends(control)])
    def activate(identity: str):
        if not select or not _valid_id(identity):
            raise HTTPException(409, "Choose an available import.")
        try:
            target = _absolute_path_without_reparse(library) / identity
            if target == home:
                raise ValueError("Import already active")
            _read(target, verify=True)
            select(target)
        except (*_STORAGE, *_INVALID, RuntimeError):
            raise HTTPException(409, "Unable to open this recording. Check its files and permissions.") from None
        return {"opened": identity}

    return router
