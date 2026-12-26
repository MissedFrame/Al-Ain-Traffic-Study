"""Read-only companion to field_export. The desktop ingress authenticates every route.

The existing field decision endpoint remains the only writer. A snapshot is
scoped to one completed shift and detached before returning any HTTP response.
"""
from datetime import datetime
import hashlib
import json
from pathlib import Path
import subprocess
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Path as RoutePath, Query, Response
from fastapi.responses import FileResponse, JSONResponse

from . import field_export as evidence
from . import field_media_archive as archive
from .field_api import Scope, _prepared
from .field_store import CameraID, FieldStore, load_config


Filter = Literal["all", "crossings", "unclassified_crossings", "repeats", "unknown", "conflict",
                 "movements", "reviewed", "itc_pending"]
Sequence = Annotated[int, RoutePath(ge=0, le=2**31 - 1)]
Digest = Annotated[str, Query(pattern="^[a-f0-9]{64}$", min_length=64, max_length=64)]

# Restrict edits to the same queue that field_export.save_label accepts.
_TRACKS = f"""
    SELECT t.session AS session_id,t.tid AS track_id,t.reason,t.support,t.auto AS automatic,
        t.itc_auto,t.native_label,t.itc_reason,t.native_votes,t.reviewer_evidence,{evidence.ITC_EFFECTIVE} AS itc_class,
        t.revision,t.manual,t.reviewer,t.conflict,t.movements,t.frame,t.first_frame,t.last_frame,
        t.epoch,t.seq,m.started,m.sha,m.origin,m.offset_frames,m.frames,m.duration,
        (SELECT count(*) FROM events e WHERE e.session=t.session AND e.tid=t.tid) AS crossings,
        t.repeat_crossing,{evidence.REVIEW_ELIGIBLE} AS eligible
    FROM tracks t JOIN media m ON m.epoch=t.epoch AND m.seq=t.seq
"""
_FILTERS = {
    "all": "1",
    "crossings": "crossings>0",
    "unclassified_crossings": "crossings>0 AND coalesce(manual,automatic)='UNKNOWN'",
    "repeats": "repeat_crossing=1",
    "unknown": "coalesce(manual,automatic)='UNKNOWN'",
    "conflict": "conflict=1",
    "movements": "movements>0",
    "reviewed": "revision>0",
    "itc_pending": "eligible AND (itc_class='UNKNOWN' OR (conflict=1 AND revision=0))",
}


def _page(home, camera_id, shift_id, mode, cursor):
    with evidence.frozen(home, camera_id, shift_id) as (table, scope):
        # Only the constant fragments above enter SQL. Resolve final classes
        # before prioritising, including revisions saved from the field UI.
        select = f" FROM ({_TRACKS}) WHERE {_FILTERS[mode]}"
        total = table.execute("SELECT count(*)" + select).fetchone()[0]
        cursor = min(cursor, max(0, (total - 1) // evidence.PAGE) * evidence.PAGE)
        rows = table.execute(
            "SELECT *" + select + """
            ORDER BY (crossings>0) DESC,(coalesce(manual,automatic)='UNKNOWN') DESC,
                     eligible DESC,(revision=0) DESC,conflict DESC,started,session_id,track_id
            LIMIT ? OFFSET ?""", (evidence.PAGE, cursor)
        ).fetchall()
        items = []
        for row in rows:
            item = evidence._candidate(row)
            key = (item["session_id"], item["track_id"])
            detail = table.execute("SELECT detail,hint,kind,observations FROM vote_detail WHERE session=? AND tid=?", key).fetchone()
            if detail and detail[0]:
                item["uvh_evidence"] = json.loads(detail[0])
            if detail and detail[1] and not item["manual"] and not item["conflict"]:
                item["review_hint"] = json.loads(detail[1])
            if detail and detail[2] and not item["manual"]:
                item["tracking_type"] = detail[2]
                item["observed_frames"] = detail[3]
            item["revisions"] = [dict(r) for r in table.execute(
                "SELECT revision,label,reviewer,saved,reviewer_evidence FROM revisions "
                "WHERE session=? AND tid=? ORDER BY revision DESC",
                key,
            )]
            events = []
            for event in table.execute(
                """SELECT e.ordinal,e.utc,e.direction,m.epoch,m.seq,m.sha,m.origin,m.started,m.frames,m.duration
                FROM events e JOIN media m ON m.epoch=e.epoch AND m.seq=e.seq AND m.session=e.session
                WHERE e.session=? AND e.tid=? ORDER BY e.ordinal""", key,
            ):
                entry = dict(event)
                # UTC at the interpolated crossing can precede this segment by
                # part of a frame. Keep the original UTC, clamp only playback.
                delta = datetime.fromisoformat(entry["utc"]) - datetime.fromisoformat(entry["started"])
                entry["seek"] = min(max(0, delta.total_seconds()), entry["duration"])
                events.append(entry)
            item["events"] = events
            wanted = {item["seq"], *(entry["seq"] for entry in events)}
            neighbours = set()
            for seq in wanted:
                neighbours.update([seq - 1, seq, seq + 1])
            item["clips"] = [dict(r) for seq in sorted(neighbours) for r in table.execute(
                """SELECT epoch,seq,sha,started,frames,duration,origin,discontinuity
                   FROM media WHERE session=? AND epoch=? AND seq=?""",
                (item["session_id"], item["epoch"], seq),
            )]
            items.append(item)
        counts = table.execute("""SELECT count(*) FILTER(WHERE revision>0),
            count(*) FILTER(WHERE coalesce(manual,auto)='UNKNOWN') FROM tracks""").fetchone()
        unresolved = table.execute("""SELECT count(*) FROM events JOIN tracks USING(session,tid)
            WHERE coalesce(manual,auto)='UNKNOWN'""").fetchone()[0]
        types = dict(table.execute("""SELECT v.kind,count(*) FROM events e
            JOIN tracks t USING(session,tid) JOIN vote_detail v USING(session,tid)
            WHERE coalesce(t.manual,t.auto)='UNKNOWN' AND v.kind IS NOT NULL GROUP BY v.kind ORDER BY v.kind"""))
        pending = table.execute(f"SELECT count(*) FROM tracks t WHERE {evidence.REVIEW_ELIGIBLE} "
                                f"AND ({evidence.ITC_EFFECTIVE}='UNKNOWN' OR (conflict=1 AND revision=0))").fetchone()[0]
        return dict(scope=scope, total=total, cursor=cursor, items=items, reviewed=counts[0], unknown=counts[1],
                    unknown_crossings_by_tracker=types, itc_pending=pending,
                    unknown_crossings=unresolved, next_cursor=cursor + evidence.PAGE if cursor + evidence.PAGE < total else None)


def _verified(home, camera_id, shift_id, epoch, seq, sha, *, with_result=False):
    # Do not serve arbitrary file paths or trust a cached browser selection.
    config = load_config(home)
    if not any(c.camera_id == camera_id for c in config.cameras):
        raise evidence.NotReady("The selected camera is unavailable.")
    with FieldStore(home).db() as db:
        db.execute("BEGIN")
        evidence._check_idle(db, camera_id)
        service = db.execute("SELECT config,updated FROM service WHERE id=1").fetchone()
        if not service or not config.matches_catalog(service["config"], offline=service["updated"] == 0):
            raise evidence.NotReady("The field configuration changed. Reload the campaign.")
        scope = "coalesce(shift_id,'legacy')" if any(
            r[1] == "shift_id" for r in db.execute("PRAGMA table_info(segments)")
        ) else "'legacy'"
        columns = "json_extract(result,'$.frames'),result" if with_result else "json_extract(result,'$.frames')"
        row = db.execute(
            f"""SELECT {columns} FROM segments
            WHERE camera=? AND {scope}=? AND epoch=? AND seq=? AND sha=? AND state='done'""",
            (camera_id, shift_id, str(epoch), seq, sha),
        ).fetchone()
        unfinished = db.execute(
            f"SELECT 1 FROM segments WHERE camera=? AND {scope}=? AND state!='done' LIMIT 1",
            (camera_id, shift_id),
        ).fetchone()
    if not row or not row[0] or unfinished:
        raise evidence.NotReady("Review requires completed analysis of this shift. Reload the evidence.")
    directory = config.archive_root(home) / camera_id
    path = Path(archive.sealed_preview(directory, str(epoch), seq, sha))
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != sha:
            raise evidence.NotReady("Recording integrity check failed. Verify the original archive.")
    return (path, json.loads(row[1])) if with_result else (path, row[0])


def _overlay(home, camera_id, shift_id, epoch, seq, sha):
    from .desktop_overlay import overlay
    media, result = _verified(home, camera_id, shift_id, epoch, seq, sha, with_result=True)
    return overlay(home, camera_id, shift_id, str(epoch), seq, sha, media, result)


def _frame(selected, index):
    path, frames = selected
    if not 0 <= index < frames:
        raise evidence.NotReady("Frame unavailable.")
    ffmpeg = Path(__file__).resolve().parents[3] / ".toolchain/ffmpeg/bin/ffmpeg.exe"
    result = subprocess.run([
        str(ffmpeg), "-v", "error", "-nostdin", "-protocol_whitelist", "file,pipe",
        "-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0", "-threads", "1",
        "-i", str(path), "-an", "-frames:v", "1", "-vf", f"select=eq(n\\,{index})",
        "-threads", "1", "-c:v", "mjpeg", "-f", "image2pipe", "-",
    ], stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if (result.returncode or not result.stdout.startswith(b"\xff\xd8")
            or not result.stdout.endswith(b"\xff\xd9") or len(result.stdout) > 12_000_000):
        raise evidence.NotReady("Frame could not be decoded.")
    return result.stdout


def review_router(home):
    router = APIRouter(prefix="/api/field/{camera_id}/studio")
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}

    @router.get("")
    def page(camera_id: CameraID, shift_id: Scope, response: Response,
             mode: Filter = Query("all", alias="filter"), cursor: int = Query(0, ge=0, le=2**31 - 1)):
        response.headers.update(headers)
        return _prepared(_page, home, camera_id, shift_id, mode, cursor)

    @router.get("/{epoch}/{seq}")
    def clip(camera_id: CameraID, shift_id: Scope, epoch: UUID, seq: Sequence, sha: Digest):
        path, _ = _prepared(_verified, home, camera_id, shift_id, epoch, seq, sha)
        return FileResponse(path, media_type="video/mp4", headers=headers)

    @router.get("/{epoch}/{seq}/overlay")
    def boxes(camera_id: CameraID, shift_id: Scope, epoch: UUID, seq: Sequence, sha: Digest):
        payload = _prepared(_overlay, home, camera_id, shift_id, epoch, seq, sha)
        return JSONResponse(payload, headers=headers)

    @router.get("/{epoch}/{seq}/frame")
    def frame(camera_id: CameraID, shift_id: Scope, epoch: UUID, seq: Sequence, sha: Digest,
              index: int = Query(ge=0, le=2**31 - 1)):
        selected = _prepared(_verified, home, camera_id, shift_id, epoch, seq, sha)
        return Response(_prepared(_frame, selected, index), media_type="image/jpeg", headers=headers)

    return router
