"""Verified, clip-local Review Studio annotations. No inference runs on the playback path."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from functools import lru_cache
import json
import os
from pathlib import Path
import subprocess

from dataset_tools.paths import _absolute_path_without_reparse
from .field_export import ITC_EFFECTIVE, NotReady, frozen
from .field_media_archive import _regular


def _replay(home, identity):
    # The archive is independent of the review library. Never use a client-supplied file path.
    path = home / "overlays" / identity["camera"] / identity["epoch"] / f"{identity['seq']}.json"
    if not os.path.lexists(path):
        return None
    _absolute_path_without_reparse(path.parent)
    if _regular(path).st_size > 12 * 1024**2:
        raise NotReady("Overlay data exceeds the clip limit.")
    packet = json.loads(path.read_bytes())
    if (not isinstance(packet, dict) or packet.get("version") != 1
            or any(packet.get(k) != v for k, v in identity.items())
            or not isinstance(packet.get("frame_geometry"), dict)):
        raise NotReady("Stored overlay does not match the selected recording.")
    return packet["frame_geometry"]


def _packet_times(path, frames):
    # The session clock resets to zero on its first image. MP4 edit lists can put
    # that image later in the browser timeline. Read the original media clock.
    # Sort by PTS rather than decode order for B-frames. Uncertain timing is still-only.
    probe = Path(__file__).resolve().parents[3] / ".toolchain/ffmpeg/bin/ffprobe.exe"
    try:
        result = subprocess.run([
            str(probe), "-v", "error", "-protocol_whitelist", "file,pipe", "-f", "mov",
            "-enable_drefs", "0", "-use_absolute_path", "0", "-select_streams", "v:0",
            "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", str(path),
        ], stdin=subprocess.DEVNULL, capture_output=True, timeout=18,
           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode or result.stderr:
            return []
        times = sorted(int(Decimal(pts) * 1000000)
                       for pts, flags in (s.split(",") for s in result.stdout.decode("ascii").splitlines())
                       if "D" not in flags)
        if len(times) == frames and times and times[0] >= 0 and len(set(times)) == frames:
            return times
    except (OSError, ValueError, InvalidOperation, OverflowError, subprocess.SubprocessError):
        pass
    return []


@lru_cache(maxsize=32)
def _timeline(media, sha, count):
    # All calls follow a fresh digest check. Include the digest in the cache key
    # so replacing a file or switching projects never reuses an unrelated clock.
    return _packet_times(media, count)


def _sparse(result, offset, rows):
    # Show only explicitly saved samples, never extend a last box over a track's lifetime.
    observations = defaultdict(dict)

    def add(tid, fid, box):
        if type(fid) is not int or not offset < fid <= result["session_frames"]:
            return
        if (tid not in rows or not isinstance(box, list) or len(box) != 4
                or not all(type(v) in (int, float) and 0 <= v <= 1 for v in box)
                or box[0] >= box[2] or box[1] >= box[3]
                or not rows[tid]["first_frame"] <= fid <= rows[tid]["last_frame"]):
            raise ValueError("Invalid evidence box")
        observations[fid - offset - 1][tid] = [tid, *box]

    for entry in result.get("review_candidates", ()):
        for observation in entry.get("frames", ()):
            add(entry["track_id"], observation["frame_id"], observation["box"])
    for tid, row in rows.items():
        if row.get("last_box"):
            add(tid, row["last_frame"], row["last_box"])
    return [dict(index=index, boxes=list(boxes.values())) for index, boxes in sorted(observations.items())]


def _validate_boxes(geometry, offset, rows, count):
    from vision.field_geometry import iter_geometry

    times, frames = [], []
    first, last = {}, {}
    for fid, time_us, boxes in iter_geometry(geometry):
        if fid != offset + len(times) + 1 or len(times) >= count:
            raise NotReady("Overlay frame sequence differs from the recording.")
        if not times:
            origin = time_us
        times.append(time_us - origin)
        for box in boxes:
            tid = box[0]
            row = rows.get(tid)
            if row is None or not row["first_frame"] <= fid <= row["last_frame"]:
                raise NotReady("Overlay track does not belong to this frame.")
            first.setdefault(tid, fid)
            last[tid] = fid, list(box[1:])
        if boxes:
            frames.append(dict(index=fid - offset - 1, boxes=boxes))
    if len(times) != count or rows.keys() != last.keys():
        raise NotReady("Overlay is incomplete for this recording.")
    for tid, row in rows.items():
        end, box = last[tid]
        if (row["last_frame"] != end or (row["first_frame"] > offset and row["first_frame"] != first[tid])
                or (row.get("last_box") and row["last_box"] != box)):
            raise NotReady("Overlay differs from the archived tracking evidence.")
    return frames, times


def overlay(home, camera_id, shift_id, epoch, seq, sha, media, result):
    sid = result["session_id"]
    count = result["frames"]
    offset = result["session_frames"] - count
    identity = dict(camera=camera_id, epoch=epoch, seq=seq, sha=sha, session_id=sid)
    if (result["camera_id"], result["epoch"], result["sequence"]) != (camera_id, epoch, seq):
        raise ValueError("Mismatched clip identity")
    rows = {t["track_id"]: t for t in result["tracks_detail"]}
    if len(rows) != len(result["tracks_detail"]) or any(type(k) is not int or k <= 0 for k in rows):
        raise ValueError("Invalid clip track IDs")
    # The same vehicle can gain a decision later in the shift. Read the final automatic
    # label and the latest human revision from the same snapshot as the track list.
    with frozen(home, camera_id, shift_id) as (db, _):
        if not db.execute(
            "SELECT 1 FROM media WHERE session=? AND epoch=? AND seq=? AND sha=? AND offset_frames=? AND frames=?",
            (sid, epoch, seq, sha, offset, count),
        ).fetchone():
            raise NotReady("The recording changed. Refresh this shift.")
        tracks = [dict(r) for r in db.execute(
            f"SELECT tid AS track_id,auto AS automatic,manual,{ITC_EFFECTIVE} AS itc_class "
            "FROM tracks WHERE session=? ORDER BY tid", (sid,)) if r["track_id"] in rows]
    if len(tracks) != len(rows):
        raise NotReady("The selected session is missing track decisions.")
    geometry = result.get("frame_geometry")
    source = "recorded"
    if geometry is None:
        geometry = _replay(home, identity)
        source = "replayed"
    if geometry is None:
        frames = _sparse(result, offset, rows)
        pts = _timeline(media, sha, count) if frames else []
        mode, source = "sparse", "evidence"
    else:
        frames, relative = _validate_boxes(geometry, offset, rows, count)
        pts = _timeline(media, sha, count)
        # Rounding presentation times to microseconds before or after subtracting
        # the first timestamp can differ by 1 µs. Never match a different frame.
        if pts and any(abs(t - pts[0] - dt) > 1 for t, dt in zip(pts, relative, strict=True)):
            pts = []
        mode = "full"
    return dict(**identity, mode=mode, source=source, pts_us=pts, timing_verified=bool(pts),
                tracks=tracks, frames=frames)
