"""Lossless, data-only snapshots of a field camera between two sealed segments.

No executable serialization, frame pixels, device handles or source credentials.
Only explicit tracker fields are restored. Ordered lists preserve association ties.
"""

from collections import Counter
from datetime import datetime
from itertools import count
from uuid import UUID

import numpy as np

from backend.src.traffic_api.field_checkpoint import VERSION, encode
from study_classification.uvh26_matching import TrackMatch, classify_track
from vision.field_coverage import EXTRA_HZ, OBSERVATIONS, QUALITY, VETOES, strong
from vision.field_state import CameraState, LABELS
from vision.field_overhead import CONSENSUS_REASON, validate_category
from vision.live_uvh import MAX_VIEWS, _Track as VoteTrack
from vision.motion_tracker import CLASSES, MAX_TRACKS, _Track as MotionTrack, _box_measurement


_DATES = ("first_seen_time", "last_seen_time", "last_primary_seen_time", "state_time")


def _time(value):
    if value is None:
        return None
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Checkpoint timestamps require an offset")
    return stamp


def _integer(value, minimum=0):
    if type(value) is not int or value < minimum or value > 2**63 - 1:
        raise ValueError("Invalid checkpoint counter")
    return value


def _counts(value, fields=LABELS):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ValueError("Invalid checkpoint counts")
    return Counter({k: _integer(v) for k, v in value.items()})


def _indexed(pairs, maximum):
    if not isinstance(pairs, list) or len(pairs) > MAX_TRACKS:
        raise ValueError("Invalid checkpoint track collection")
    result = {}
    for key, value in pairs:
        if _integer(key, 1) > maximum or key in result:
            raise ValueError("Invalid checkpoint track key")
        result[key] = value
    return result


def _motion(track):
    data = vars(track).copy()
    for key in _DATES:
        data[key] = data[key].isoformat()
    for key in ("state", "covariance"):
        data[key] = data[key].tolist()
    return data


def _restore_motion(values, last_id):
    track = MotionTrack(**values)
    if _integer(track.track_id, 1) > last_id or track.label not in CLASSES:
        raise ValueError("Invalid checkpoint motion track")
    for key in _DATES:
        setattr(track, key, _time(values[key]))
    # Restored boxes enter the same validated hot path as fresh detections.
    _, track.box = _box_measurement(track.box)
    track.state = np.asarray(track.state, dtype=np.float64)
    track.covariance = np.asarray(track.covariance, dtype=np.float64)
    if (
        track.state.shape != (8,)
        or track.covariance.shape != (8, 8)
        or not np.isfinite(track.state).all()
        or not np.isfinite(track.covariance).all()
    ):
        raise ValueError("Invalid checkpoint Kalman state")
    return track


def _view(pair):
    return None if pair is None else [pair[0], vars(pair[1])]


def _restore_view(pair):
    return _integer(pair[0]), TrackMatch(**pair[1])


def _vote(track):
    return dict(
        first_us=track.first_us, last_us=track.last_us, frame_id=track.frame_id,
        views=[_view(pair) for pair in track.views], decision=track.decision,
        support=track.support, endpoint=_view(track.endpoint),
    )


def _restore_vote(value):
    if len(value["views"]) > MAX_VIEWS:
        raise ValueError("Checkpoint exceeds vote history")
    track = VoteTrack(_integer(value["first_us"]), _integer(value["last_us"]), _integer(value["frame_id"], 1))
    track.views.extend(_restore_view(pair) for pair in value["views"])
    track.support = _integer(value["support"])
    track.decision = tuple(value["decision"]) if value["decision"] is not None else None
    track.endpoint = _restore_view(value["endpoint"]) if value["endpoint"] is not None else None
    return track


def _validate_observations(row, frame_id):
    evidence = row.get("uvh_evidence")
    if evidence is None:
        return
    if (not isinstance(evidence, dict)
            or evidence.keys() - {*OBSERVATIONS, "base_reason", "veto"}
            or not isinstance(evidence.get("base_reason"), str)
            or evidence["base_reason"] != ("no_matched_views" if row.get("reason") == CONSENSUS_REASON else row.get("reason"))
            or ("veto" in evidence and evidence["veto"] not in VETOES)):
        raise ValueError("Invalid review evidence")
    for key in OBSERVATIONS:
        _integer(evidence.get(key))
    total = evidence["primary"] + evidence["extra"]
    if (not 0 < total <= frame_id
            or total != sum(evidence[k] for k in QUALITY)
            or evidence["family_conflicts"] > evidence["strong"] + evidence["weak"]
            or evidence["supplemental_conflicts"] > evidence["extra"]):
        raise ValueError("Invalid review observation counts")


def _restore_support(raw, last_us):
    if raw is None:
        return None  # Permanent veto for an already classified or conflicting track.
    if not isinstance(raw, list) or len(raw) > 3:
        raise ValueError("Invalid field coverage history")
    views = []
    for stamp, match, extra in raw:
        stamp, match = _restore_view((stamp, match))
        if (type(extra) is not bool or stamp > last_us or not strong(match)
                or (views and (stamp <= views[-1][0] or match.study_class != views[0][1].study_class))):
            raise ValueError("Invalid field coverage observation")
        views.append((stamp, match, extra))
    outcome = classify_track((stamp, match) for stamp, match, _ in views)
    if outcome["independent_views"] != len(views) or (len(views) == 3 and outcome["study_class"] == "UNKNOWN"):
        raise ValueError("Invalid field coverage separation")
    return views


def camera_snapshot(state, provenance):
    tracker, votes, movement = state.tracker, state.votes, state.movement
    document = dict(
        version=VERSION, camera=state.camera_id, epoch=state.epoch, seq=state.sequence,
        provenance=provenance, policy=state.policy, line=state.line, survey=state.survey,
        session=state.session, frame_id=state.frame_id, next_us=state.next_us,
        last_us=state.last_us, last_bucket=state.last_bucket,
        started_at=state.started_at.isoformat() if state.started_at else None,
        expected_start=state.expected_start.isoformat() if state.expected_start else None,
        last_id=tracker._last_allocated_id, last_frame=tracker._last_frame_id,
        last_timestamp=tracker._last_timestamp.isoformat() if tracker._last_timestamp else None,
        motion=[_motion(track) for track in tracker._tracks.values()],
        active=list(state.active.items()), sides=list(state.sides.items()),
        counts=dict(state.counts), crossings=dict(state.crossings),
        vote_revision=votes.revision, vote_epoch=votes.epoch,
        votes=[[key, _vote(track)] for key, track in votes.tracks.items()],
        movement=None if movement is None else dict(
            sides=list(movement.sides.items()), last=list(movement.last.items()),
            entries=list(movement.entries.items()), counts=dict(movement.counts), quality=dict(movement.quality),
        ),
    )
    if state.coverage:
        document["coverage_bucket"] = votes.extra_bucket
        document["coverage_pending_extra"] = [[k, value] for k, value in votes.pending_extra.items()]
        if votes.mixed_middle:
            document["coverage_middle"] = [[k, [t, vars(v), extra]] for k, (t, v, extra) in votes.middle.items()]
        document["coverage_support"] = [
            [key, None if views is None else [[t, vars(v), extra] for t, v, extra in views]]
            for key, views in votes.support.items()
        ]
    return document


def restore_camera(doc, camera, epoch, line, survey, provenance):
    """Rebuild a fresh state using the worker's own trusted policy and geometry."""
    encode(doc)  # Enforce a bounded JSON contract and reject non-finite numbers.
    state = CameraState(camera, epoch, line, survey)
    if (
        not isinstance(doc, dict)
        or doc.get("version") != VERSION
        or doc.get("camera") != camera
        or doc.get("epoch") != epoch
        or doc.get("line") != line
        or doc.get("survey") != survey
        or doc.get("provenance") != provenance
        or doc.get("policy") != state.policy
        or str(UUID(doc["session"])) != doc["session"]
    ):
        raise ValueError("Checkpoint camera, geometry or model identity mismatch")
    state.session = doc["session"]
    state.sequence = _integer(doc["seq"])
    state.started_at, state.expected_start = _time(doc["started_at"]), _time(doc["expected_start"])
    state.frame_id, state.last_us = _integer(doc["frame_id"], 1), _integer(doc["last_us"])
    state.next_us = _integer(doc["next_us"], state.last_us + 1)
    state.last_bucket = _integer(doc["last_bucket"], -1)
    tracker = state.tracker
    last_id = tracker._last_allocated_id = _integer(doc["last_id"])
    state.ids = count(last_id + 1)
    tracker._last_frame_id = doc["last_frame"]
    tracker._last_timestamp = _time(doc["last_timestamp"])
    if tracker._last_frame_id != state.frame_id or tracker._last_timestamp is None or len(doc["motion"]) > MAX_TRACKS:
        raise ValueError("Checkpoint tracker cursor mismatch")
    for raw in doc["motion"]:
        track = _restore_motion(raw, last_id)
        if track.track_id in tracker._tracks:
            raise ValueError("Duplicate motion identity")
        tracker._tracks[track.track_id] = track
    state.active = _indexed(doc["active"], last_id)
    for row in state.active.values():
        if "observed_frames" in row or "label_consistent" in row:
            if (type(row.get("label_consistent")) is not bool or type(row.get("observed_frames")) is not int
                    or not 1 <= row["observed_frames"] <= row["last_frame"] - row["first_frame"] + 1
                    or row["last_frame"] > state.frame_id):
                raise ValueError("Invalid confirmed observation history")
        _validate_observations(row, state.frame_id)
        validate_category(row, state)
    state.sides = _indexed(doc["sides"], last_id)
    state.counts, state.crossings = _counts(doc["counts"]), _counts(doc["crossings"])
    state.votes.session_id = state.session
    state.votes.revision = _integer(doc["vote_revision"])
    state.votes.epoch = doc["vote_epoch"]
    if state.votes.epoch not in (None, state.session):
        raise ValueError("Checkpoint vote epoch mismatch")
    state.votes.tracks = {k: _restore_vote(v) for k, v in _indexed(doc["votes"], last_id).items()}
    if state.coverage:
        bucket = _integer(doc.get("coverage_bucket"), -1)
        pairs = _indexed(doc.get("coverage_support"), last_id)
        if bucket > state.last_us * EXTRA_HZ // 1_000_000 or not pairs.keys() <= state.active.keys():
            raise ValueError("Invalid field coverage state")
        pending = _indexed(doc.get("coverage_pending_extra"), last_id)
        if any(pairs.get(k) != [] or label not in LABELS or label == "UNKNOWN" for k, label in pending.items()):
            raise ValueError("Invalid pending supplemental class")
        state.votes.pending_extra = pending
        state.votes.extra_bucket = bucket
        state.votes.support = {k: _restore_support(v, state.last_us) for k, v in pairs.items()}
        if state.votes.mixed_middle:
            for key, data in _indexed(doc.get("coverage_middle"), last_id).items():
                views = state.votes.support.get(key)
                if (not views or len(views) < 2 or len({v[2] for v in views}) != 1
                        or not isinstance(data, list) or len(data) != 3):
                    raise ValueError("Unexpected alternate field observation")
                stamp, raw, extra = data
                alternate = _restore_support([[stamp, raw, extra]], state.last_us)[0]
                if (stamp <= views[1][0] or extra == views[0][2] or alternate[1].study_class != views[0][1].study_class
                        or (len(views) == 3 and stamp >= views[2][0])):
                    raise ValueError("Invalid alternate field observation")
                state.votes.middle[key] = alternate
        elif "coverage_middle" in doc:
            raise ValueError("Unexpected alternate field observations")
    movement = state.movement
    saved = doc["movement"]
    if (movement is None) != (saved is None):
        raise ValueError("Checkpoint gate state mismatch")
    if movement:
        movement.sides = _indexed(saved["sides"], last_id)
        movement.last = _indexed(saved["last"], last_id)
        movement.entries = _indexed(saved["entries"], last_id)
        movement.counts = _counts(saved["counts"])
        movement.quality = _counts(saved["quality"], movement.quality)
    return state
