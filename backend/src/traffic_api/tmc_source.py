"""Read a closed shift without taking a write lock on the recorder or changing its results."""

from __future__ import annotations

from array import array
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import timedelta
from hashlib import sha256
from itertools import groupby
import json

from study_classification.tmc_vehicle import TrackEvidence, apply_route_evidence, apply_vehicle_evidence

from . import desktop_overlay, desktop_review, field_export as field
from .field_export import NotReady
from .field_store import FieldStore


def encode(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


def check(condition, message):
    if not condition:
        raise NotReady(message)


def stamp(origin, us):
    if us is None:
        return None
    return (field._utc(origin) + timedelta(microseconds=us)).astimezone(field.DUBAI).isoformat()


def _geometry(home, camera, clip, result):
    data = result.get("frame_geometry")
    if data is None:
        data = desktop_overlay._replay(
            home, dict(camera=camera, **{k: clip[k] for k in ("epoch", "seq", "sha", "session_id")})
        )
    check(data is not None, "Complete frame geometry is missing. Reanalyse the original video first.")
    return data


class Source:
    """Digest the archive manifest, analysis, saved overlays and effective class revisions."""

    def __init__(self, home, camera, shift, expected=None):
        self.home, self.camera, self.shift = home, camera, shift
        self.original = None
        self.capture_settings = set()
        self.scheduled_clock = None
        with field.frozen(home, camera, shift) as (table, scope):
            self.scope = scope
            self.clips = [
                dict(r) for r in table.execute("SELECT *,session AS session_id FROM media ORDER BY rowid")
            ]
            self.classes = {
                (r[0], r[1]): dict(
                    vehicle_class=r[2] or "UNKNOWN",
                    class_revision=r[3],
                    broad_class=r[4],
                    class_conflict=bool(r[5]),
                )
                for r in table.execute(
                    f"SELECT session,tid,{field.ITC_EFFECTIVE},revision,"
                    "auto,conflict FROM tracks ORDER BY session,tid"
                )
            }
        self.continuous = scope["sessions"] == 1
        # Keep the field decisions and source fingerprint unchanged. The
        # recount policy can propose a separate, reviewable movement class.
        self.vehicle_evidence = {
            key: TrackEvidence()
            for key, vehicle in self.classes.items()
            if vehicle["vehicle_class"] == "UNKNOWN"
            and vehicle["class_revision"] == 0
            and vehicle["class_conflict"]
            and vehicle["broad_class"] == "LV"
        }
        self.vehicle_peers = {
            key
            for key, vehicle in self.classes.items()
            if vehicle["vehicle_class"] == "CAR"
            and vehicle["class_revision"] == 0
            and not vehicle["class_conflict"]
            and vehicle["broad_class"] == "LV"
        }
        self.origins = {}
        self.durations = {}
        self.by_session = {}
        with FieldStore(home).db() as db:
            db.execute("BEGIN")
            if "clock" in {r[1] for r in db.execute("PRAGMA table_info(hsr_runs)")}:
                saved = [
                    r[0]
                    for r in db.execute(
                        "SELECT clock FROM hsr_runs WHERE camera=? AND shift=? AND clock IS NOT NULL",
                        (camera, shift),
                    )
                ]
                if saved:
                    try:
                        self.scheduled_clock = json.loads(saved[0]) if len(saved) == 1 else False
                    except (TypeError, ValueError):
                        self.scheduled_clock = False
            columns = {r[1] for r in db.execute("PRAGMA table_info(segments)")}
            pts_flag = "source_pts_discontinuity" if "source_pts_discontinuity" in columns else "0"
            previous = None
            for clip in self.clips:
                sid = clip.pop("session")
                row = db.execute(
                    f"SELECT result,{pts_flag} FROM segments WHERE camera=? AND epoch=? AND seq=? "
                    "AND sha=? AND state='done'",
                    (camera, clip["epoch"], clip["seq"], clip["sha"]),
                ).fetchone()
                check(row, "Recording changed. Refresh the shift.")
                check(not row[1], "Source presentation timestamps have a discontinuity.")
                result = json.loads(row[0])
                if self.vehicle_evidence:
                    flagged = {
                        r["track_id"] for r in result.get("review_candidates", ()) if r.get("conflict")
                    }
                    for track in result["tracks_detail"]:
                        tid = track["track_id"]
                        if evidence := self.vehicle_evidence.get((sid, tid)):
                            evidence.observe(track, review_conflict=tid in flagged)
                        if (sid, tid) in self.vehicle_peers and (
                            tid in flagged
                            or track.get("label") != "car"
                            or track.get("label_consistent") is not True
                            or track.get("itc_auto") != "CAR"
                            or track.get("itc_reason") != "independent_views"
                            or track.get("reason") != "consistent_track_votes"
                            or track.get("supporting_views", 0) < 3
                        ):
                            self.vehicle_peers.discard((sid, tid))
                settings = {
                    k: result[k]
                    for k in ("calibration_id", "sync_checked_at", "clock_offset_ms", "sync_uncertainty_ms")
                    if result.get(k) is not None
                }
                if result.get("movement_config") is not None:
                    settings["movement"] = result["movement_config"]
                self.capture_settings.add(digest(settings))
                check(
                    sid == result["session_id"]
                    and clip["frames"] == result["frames"]
                    and clip["offset_frames"] + clip["frames"] == result["session_frames"],
                    "The session no longer matches its frame inventory.",
                )
                data = _geometry(home, camera, clip, result)
                clip["evidence_id"] = digest([result, data if not result.get("frame_geometry") else None])
                if not self.origins:
                    self.original = result.get("movement_config")
                offset = clip["offset_frames"]
                if not offset:
                    check(sid not in self.origins, "The session identity was reused.")
                    self.origins[sid] = clip["started"]
                    self.by_session[sid] = []
                else:
                    check(
                        previous is not None
                        and sid == previous["session_id"]
                        and previous["seq"] + 1 == clip["seq"]
                        and previous["epoch"] == clip["epoch"]
                        and previous["offset_frames"] + previous["frames"] == offset
                        and clip["discontinuity"] in (None, "0", 0)
                        and not clip["session_break"],
                        "Unexpected break in the tracking session.",
                    )
                elapsed = field._utc(clip["started"]) - field._utc(self.origins[sid])
                clip["start_us"] = elapsed // timedelta(microseconds=1)
                check(clip["duration"] > 0 and clip["start_us"] >= 0, "Invalid recording time range.")
                if offset:
                    check(
                        abs(clip["start_us"] - self.durations[sid]) <= 2000,
                        "Clip boundaries do not agree with the recording clock.",
                    )
                self.durations[sid] = clip["start_us"] + round(clip["duration"] * 1_000_000)
                self.by_session[sid].append(clip)
                previous = clip
        self.source_id = digest([scope, self.clips, [(a, b, v) for (a, b), v in self.classes.items()]])
        check(
            not expected or self.source_id == expected,
            "Source or class decisions changed. Refresh the shift.",
        )

    def part(self, clip):
        """Check both the sealed media and the actual analysis used by this pass."""
        from vision.field_geometry import iter_geometry

        path, result = desktop_review._verified(
            self.home, self.camera, self.shift, clip["epoch"], clip["seq"], clip["sha"], with_result=True
        )
        data = _geometry(self.home, self.camera, clip, result)
        check(
            digest([result, data if not result.get("frame_geometry") else None]) == clip["evidence_id"],
            "Tracking evidence changed. Refresh this job.",
        )
        tracks = {row["track_id"]: row for row in result["tracks_detail"]}
        check(len(tracks) == len(result["tracks_detail"]), "Duplicate track evidence.")
        _, times = desktop_overlay._validate_boxes(data, clip["offset_frames"], tracks, clip["frames"])
        pts = desktop_overlay._timeline(path, clip["sha"], clip["frames"])
        check(
            pts and len(pts) == len(times) and all(abs(t - pts[0] - u) <= 1 for t, u in zip(pts, times)),
            "Video presentation times do not match the saved track geometry.",
        )
        return pts, iter_geometry(data)

    def recheck(self, media=False):
        fresh = Source(self.home, self.camera, self.shift, self.source_id)
        if media:
            for c in fresh.clips:
                desktop_review._verified(self.home, self.camera, self.shift, c["epoch"], c["seq"], c["sha"])
            Source(self.home, self.camera, self.shift, self.source_id)

    def context(self, job_id, plan):
        offset = plan.get("clock_offset_ms", 0) * 1000
        return dict(
            camera_id=self.camera,
            shift_id=self.shift,
            source_id=self.source_id,
            job_id=job_id,
            camera_name=self.scope["camera_name"],
            site=self.scope.get("site"),
            start=stamp(self.scope["start_utc"], offset),
            end=stamp(self.scope["end_utc"], offset),
            classes=list(field.DETAILED_CLASSES),
            clock_verified=plan.get("clock_verified", False),
            continuous=self.continuous,
            revision=0,
            frozen=False,
            duration_us=sum(self.durations.values()),
            sessions=list(self.origins),
            session_durations_us=self.durations,
            session_starts={k: stamp(v, offset) for k, v in self.origins.items()},
        )

    def observations(self, clips, clock, progress):
        prev_us = None
        for clip in clips:
            pts, frames = self.part(clip)
            clock.add(clip, pts)
            for fid, us, boxes in frames:
                if fid == clip["offset_frames"] + 1:
                    check(
                        abs(us - clip["start_us"]) <= 2000,
                        "Session and recorded clip clocks disagree. Check timing before recounting.",
                    )
                if prev_us is not None:
                    check(us > prev_us, "The recording clock moved backwards.")
                    if us - prev_us > 500_000:
                        self.continuous = False
                prev_us = us
                for tid, *box in boxes:
                    yield fid, us, tid, box, True
            tail = clip["start_us"] + round(clip["duration"] * 1_000_000) - prev_us
            check(tail >= -2000, "Observation extends beyond the recording.")
            if tail > 500_000:
                self.continuous = False
            progress()

    def manual_anchors(self, sid, us):
        clips = self.by_session[sid]
        i = bisect_right([c["start_us"] for c in clips], us) - 1
        check(i >= 0, "Observation precedes this session.")
        # Include both neighbours when an interpolated crossing straddles a part.
        brackets = []
        for c in clips[max(i - 1, 0) : i + 2]:
            pts, frames = self.part(c)
            for fid, t, _ in frames:
                anchor = _anchor(c, fid, pts[fid - c["offset_frames"] - 1])
                if t <= us:
                    brackets = [(fid, t, anchor)]
                if t >= us:
                    check(
                        brackets and t - brackets[0][1] <= 500_000,
                        "No continuous frame evidence at this time.",
                    )
                    return brackets[0], (fid, t, anchor)
        raise NotReady("Observation follows the last recorded frame.")


def _anchor(clip, fid, pts):
    return dict(
        epoch=clip["epoch"],
        seq=clip["seq"],
        sha=clip["sha"],
        index=fid - clip["offset_frames"] - 1,
        seek=pts / 1e6,
    )


class Clock:
    def __init__(self, sid):
        self.sid = sid
        self.parts = []
        self.ends = []

    def add(self, clip, pts):
        self.parts.append((clip, array("q", pts)))
        self.ends.append(clip["offset_frames"] + clip["frames"])

    def anchor(self, fid):
        if fid is None:
            return None
        check(self.ends and 1 <= fid <= self.ends[-1], "Missing event evidence.")
        clip, pts = self.parts[bisect_left(self.ends, fid)]
        return _anchor(clip, fid, pts[fid - clip["offset_frames"] - 1])


def _recovery_classes(event, classes):
    """Keep both readings. A new link is not authority to transfer a class."""
    link = event.get("recovery")
    if not link or link["entry_track_id"] == link["exit_track_id"]:
        return
    other = classes[event["session_id"], link["exit_track_id"]]
    link.update(entry_class=event["vehicle_class"], exit_class=other["vehicle_class"])
    if link["entry_class"] != link["exit_class"]:
        event.update(field_vehicle_class=link["entry_class"], vehicle_class="UNKNOWN", class_conflict=True)


def recount(source, plan, job_id, sensitivity=False, progress=lambda: None):
    from . import tmc_engine

    events, quality = [], Counter()
    context = source.context(job_id, plan)
    # Ordinary file boundaries do not end an entry. Separate identities always start clean.
    for sid, group in groupby(source.clips, key=lambda c: c["session_id"]):
        clock = Clock(sid)
        result = tmc_engine.recount(
            plan, source.observations(group, clock, progress), sensitivity=sensitivity
        )
        quality.update(result["quality"])
        for event in result["events"]:
            tid = event["track_id"]
            identity = digest([job_id, sid, tid, event["ordinal"]])
            event.update(
                id=identity,
                session_id=sid,
                decision="pending",
                note="",
                reviewer=None,
                **source.classes[sid, tid],
            )
            _recovery_classes(event, source.classes)
            apply_vehicle_evidence(event, source.vehicle_evidence.get((sid, tid)))
            for side in ("entry", "exit"):
                event[side + "_time"] = stamp(context["session_starts"][sid], event.get(side + "_us"))
                event[side + "_clip"] = clock.anchor(event.get(side + "_frame"))
                event[side + "_before_clip"] = clock.anchor(event.get(side + "_before"))
            events.append(event)
        if source.vehicle_evidence:
            apply_route_evidence(result["events"], source.vehicle_evidence, source.vehicle_peers)
        for event in result["events"]:
            if event.get("class_proposal"):
                quality["class_proposals"] += 1
            if event.get("class_method") == "uvh_route_consensus_v2":
                quality["route_class_proposals"] += 1
    context["continuous"] = source.continuous
    return events, dict(quality), context
