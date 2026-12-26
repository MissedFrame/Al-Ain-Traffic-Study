"""Bounded tracking, crossing and UVH vote state for one contiguous camera interval."""

from collections import Counter
from datetime import datetime, timezone
from itertools import count
import json
from uuid import uuid4

from backend.src.traffic_api.field_movements import counting_line as counting_line
from backend.src.traffic_api.field_profile import OVERHEAD_PROFILES
from backend.src.traffic_api.passage_engine import VEHICLE_LABELS, _advance_validated
from study_classification.itc import detail
from vision import field_coverage as coverage
from vision import field_dense as dense
from vision.field_geometry import FrameGeometry
from vision import field_overhead as aerial
from vision.field_movements import MovementState
from vision.live_uvh import POLICY_ID, policy_sha256
from vision.motion_tracker import MotionTracker


# Relative camera time only. This value is internal to motion and crossing
# interpolation. It is not a claim about the date on which a vehicle passed.
ORIGIN = datetime(2000, 1, 1, tzinfo=timezone.utc)
LABELS = ("LV", "MV", "HV", "MC", "UNKNOWN")
HZ = 10


def _counts():
    return Counter({label: 0 for label in LABELS})


def sample_boxes(metadata, session):
    """Return a complete competition set, or None if this frame has no confirmed motorist."""
    boxes = {}
    eligible = False
    for obj in metadata["objects"]:
        if not obj["observed"] or not obj["confirmed"]:
            continue
        box = obj["box"]
        if box[0] >= box[2] or box[1] >= box[3]:
            continue
        key = local_id(obj["track_id"], session)
        boxes[key] = (obj["label"], tuple(box))
        eligible |= obj["label"] in VEHICLE_LABELS
    return boxes if eligible else None


def local_id(value, session):
    prefix, _, index = value.rpartition(":")
    if prefix != session or not index.isdecimal() or int(index) <= 0:
        raise ValueError("Tracker identity belongs to another camera interval")
    return int(index)


class CameraState:
    """Each segment owns an independent result. Only active tracks survive it."""

    def __init__(self, camera_id, epoch, line, survey=None):
        self.camera_id, self.epoch, self.line = camera_id, epoch, line
        self.survey = survey or {}
        config = self.survey.get("movement")
        self.movement = MovementState(config, ORIGIN, LABELS) if config else None
        self.session = str(uuid4())
        scene = self.survey.get("scene_profile", "standard")
        self.parallel_precision = scene == "parallel_precision"
        self.dense_precision = scene == "dense_precision"
        self.tracker = MotionTracker(
            live_continuity=True,
            dense_traffic=scene == "dense",
            protect_recent=self.dense_precision,
            recovery_min_confidence=dense.RECOVERY_FLOOR if self.dense_precision else None,
        )
        self.precision = self.dense_precision or scene == "hsr_precision"
        self.consensus = scene == "overhead_consensus"
        self.dense_recovery = self.precision or scene == "dense_recovery" or self.consensus
        self.coverage = self.dense_recovery or scene in ("dense", "coverage", *OVERHEAD_PROFILES)
        # Extra full frames have little value for tiny top-down vehicles.
        # Keep primary UVH unchanged and spend the extra slots on native crops.
        gate_slots = scene in ("coverage", "dense")
        self.votes = (coverage.CoverageVotes(self.session, reserve_primary=self.precision,
                                             dense_precision=self.dense_precision, mixed_middle=gate_slots or self.consensus)
                      if self.coverage else coverage.FieldVotes(self.session))
        selector = dense if self.dense_recovery else coverage
        self.policy_id = selector.POLICY if self.coverage else POLICY_ID
        self.policy = selector.digest(HZ) if self.coverage else policy_sha256(HZ)
        if gate_slots:
            self.policy = coverage.digest(HZ, reserve_gate=True)
        elif self.consensus:
            self.policy_id = aerial.CONSENSUS_POLICY
            self.policy = aerial.consensus_digest(dense.digest(HZ, mixed_middle=True))
        elif self.dense_precision:
            self.policy_id = dense.DENSE_PRECISION_POLICY
            self.policy = dense.dense_precision_digest(HZ)
        elif self.precision:
            self.policy_id = dense.PRECISION_POLICY
            self.policy = dense.precision_digest(HZ)
        self.ids = count(1)
        self.sequence = None
        self.started_at = self.expected_start = None
        self.frame_id = 0
        self.next_us, self.last_us, self.last_bucket = 0, -1, -1
        self.active, self.sides = {}, {}
        self.counts, self.crossings = _counts(), _counts()

    def extra_due(self, metadata, elapsed, previous, *, drain=None):
        if self.dense_recovery:
            return dense.extra_due(metadata, elapsed, previous)
        if coverage.extra_due(metadata, elapsed, previous):
            if self.survey.get("scene_profile") not in ("coverage", "dense") or not (self.line or self.movement):
                return True
            # At most the first primary sampling period of this quarter-second
            # slot. A deferred image consumes no slot, including across restart.
            start = (elapsed * coverage.EXTRA_HZ // 1_000_000) * 1_000_000 // coverage.EXTRA_HZ
            period = 1_000_000 // HZ
            deadline = start + period
            if elapsed >= deadline:
                return True
            observed = sample_boxes(metadata, self.session)
            if not observed:
                return False
            near = {k for k, (label, box) in observed.items()
                    if label in VEHICLE_LABELS and dense.near_gate(self, box)}
            if not near:
                return True
            if drain:
                drain()
            # In crowded scenes a supplemental slot can land almost on top
            # of the primary sample. Stagger aligned slots into the second
            # half of the first period. A ready vote or dissent check always
            # takes priority, and the four-slot budget is unchanged.
            stagger = len(near) >= 2 and start % period == 0 and elapsed - start < period // 2
            return not self.votes.defer_gate_slot(observed, near, elapsed, deadline, stagger=stagger)
        if elapsed * coverage.EXTRA_HZ // 1_000_000 <= previous:
            return False
        # Only use an otherwise empty slot for an older vehicle close to a
        # configured gate. Require a strong primary and time for independent
        # evidence. Read ordered votes before checking both conditions.
        candidates = [
            local_id(obj["track_id"], self.session) for obj in metadata["objects"]
            if obj["observed"] and obj["confirmed"] and obj["label"] in VEHICLE_LABELS
            and coverage.YOUNG_HITS < obj.get("track_hits", 0) <= coverage.GATE_HITS
            and dense.near_gate(self, obj["box"])
        ]
        if candidates and drain:
            drain()
        return any(self.votes.can_extend(key, elapsed) for key in candidates)

    def segment(self):
        return SegmentResult(self)


class SegmentResult:
    def __init__(self, state):
        self.state = state
        self.rows, self.events = {}, []
        self.gate_events, self.movements = [], []
        self.samples = self.frames = 0
        self.geometry = FrameGeometry(state.frame_id + 1)

    def _id(self, value):
        return local_id(value, self.state.session)

    def observe(self, metadata, timestamp, elapsed):
        """Consume every frame in media order. Return all boxes for the next eligible sample."""
        state = self.state
        fid = metadata["frame_id"]
        if fid != state.frame_id + 1 or elapsed <= state.last_us or metadata["session_id"] != state.session:
            raise ValueError("Out-of-order field observation")
        state.frame_id, state.last_us = fid, elapsed
        self.frames += 1
        observed = []
        for ended in metadata["tracking"]["ended_ids"]:
            key = self._id(ended)
            state.active.pop(key, None)
            state.sides.pop(key, None)
            if state.movement:
                state.movement.end(key)
            state.votes.tracks.pop(key, None)
            if state.coverage:
                state.votes.support.pop(key, None)
                state.votes.pending_extra.pop(key, None)
                state.votes.middle.pop(key, None)

        for obj in metadata["objects"]:
            if not obj["observed"]:
                continue
            key, label, box = self._id(obj["track_id"]), obj["label"], obj["box"]
            if box[0] >= box[2] or box[1] >= box[3]:
                continue
            if label not in VEHICLE_LABELS:
                continue
            events = []
            if state.line is not None:
                state.sides[key], events = _advance_validated(
                    state.line,
                    state.sides.get(key),
                    box=box,
                    frame_id=fid,
                    timestamp=timestamp,
                    confirmed=obj["confirmed"],
                    copy_state=False,
                )
            if state.movement:
                hits = state.movement.observe(key, box, fid, timestamp, elapsed, obj["confirmed"])
            if not obj["confirmed"]:
                continue
            observed.append((key, box))
            if key not in state.active:
                state.counts["UNKNOWN"] += 1
                state.active[key] = dict(
                    track_id=key,
                    observed_frames=0,
                    label_consistent=True,
                    first_frame=fid,
                    study_class="UNKNOWN",
                    reason="unsampled",
                    supporting_views=0,
                    crossings=0,
                    **detail("UNKNOWN", 0, {}),
                )
            row = self.rows[key] = state.active[key]
            # Count real, confirmed observations only. Never synthesize the
            # missing prefix for a legacy checkpoint restored mid-track.
            if "observed_frames" in row:
                row["observed_frames"] += 1
                row["label_consistent"] &= row.get("label", label) == label == obj.get("detector_label", label)
            row.update(label=label, last_frame=fid, last_box=list(box))
            if "_visdrone" in obj and state.survey.get("scene_profile") in OVERHEAD_PROFILES:
                aerial.observe_category(row, obj, fid, elapsed, consensus=state.consensus)
            if state.consensus and row["reason"] == aerial.CONSENSUS_REASON:
                # A high-confidence contradiction can arrive between UVH samples.
                decision = aerial.consensus_decision(row)
                self._assign(row, *(decision or ("UNKNOWN", "no_matched_views", 0)))
            if state.movement:
                row.setdefault("movements", 0)
                row["gate_events"] = row.get("gate_events", 0) + len(hits)
                self.gate_events.extend(hits)
                state.movement.pair(row, hits, self.movements)
            for event in events:
                at = datetime.fromisoformat(event.pop("crossed_at"))
                event.update(track_id=key, elapsed_us=round((at - ORIGIN).total_seconds() * 1_000_000))
                self.events.append(event)
                row["crossings"] += 1
                state.crossings[row["study_class"]] += 1

        self.geometry.append(elapsed, observed)
        bucket = elapsed * HZ // 1_000_000
        if bucket != state.last_bucket and (boxes := sample_boxes(metadata, state.session)):
            state.last_bucket = bucket
            return boxes
        if (state.coverage and state.extra_due(metadata, elapsed, state.votes.extra_bucket)
                and (boxes := sample_boxes(metadata, state.session))):
            if state.precision:
                candidates, state.votes.extra_bucket = dense.precision_slot(
                    boxes, state, elapsed, state.votes.extra_bucket
                )
                if not candidates:
                    return None
            else:
                state.votes.extra_bucket = elapsed * coverage.EXTRA_HZ // 1_000_000
            return boxes
        return None

    def score(self, frame, detections, *, extra=False, crop=None):
        state = self.state
        if frame.epoch != state.session or frame.frame_id > state.frame_id:
            raise ValueError("UVH response belongs to another camera interval")
        if (crop is not None) != (extra and state.dense_recovery):
            raise ValueError("Unexpected field crop evidence")
        if extra:
            state.votes.supplement(frame, detections, crop=crop)
        else:
            state.votes.score(frame, detections)
        self.samples += 1
        for key in (crop.targets if crop is not None else frame.objects):
            if key not in state.active:
                continue
            track = state.votes.tracks.get(key) if extra else state.votes.tracks[key]
            label, reason = track.decision if track else ("UNKNOWN", "supplement_only")
            support = track.support if track else 0
            # Reuse the classifier's own independent views. An endpoint can
            # replace the final view, never add another vote at the same time.
            views = (track.evidence()[1] if track.endpoint else track.views) if track else ()
            native = {t: v.raw_label for t, v in views}
            if state.coverage:
                recovered = state.votes.recovery(key, frame.objects[key][0])
                if recovered:
                    label, reason, support = recovered
                    for stamp, view, _ in state.votes.support[key]:
                        native[stamp] = view.raw_label
            # PENDING remains unresolved in counts until there is enough evidence.
            label = "UNKNOWN" if label == "PENDING" else label
            row = self.rows[key] = state.active[key]
            state.votes.describe(key, row, frame.objects[key][0], reason, extra=extra)
            if state.consensus and label == "UNKNOWN":
                decision = aerial.consensus_decision(row)
                if decision:
                    label, reason, support = decision
            self._assign(row, label, reason, support, native=Counter(native.values()))

    def _assign(self, row, label, reason, support, *, native=None):
        state = self.state
        previous = row["study_class"]
        if label != previous:
            state.counts[previous] -= 1
            state.counts[label] += 1
            # A later vote can revise a prior segment's crossing class.
            state.crossings[previous] -= row["crossings"]
            state.crossings[label] += row["crossings"]
            if state.movement:
                state.movement.counts[previous] -= row["movements"]
                state.movement.counts[label] += row["movements"]
        # Overhead consensus can change between UVH frames. Preserve the last
        # actual native votes and recompute detail against the current broad label.
        if native is None:
            native = json.loads(row.get("native_votes", "{}"))
        row.update(study_class=label, reason=reason, supporting_views=support,
                   **detail(label, support, native))

    def result(self):
        state = self.state
        for group in (self.events, self.movements, self.gate_events):
            for event in group:
                # The final detailed class joins by track at handover, after
                # subsequent segments and human decisions can revise it.
                event["study_class"] = self.rows[event["track_id"]]["study_class"]
        extra = {k: v for k, v in state.survey.items() if k != "movement"}
        if state.precision:
            # Keep legitimate return trips countable. Repeated crossings are
            # candidates for manual inspection, never automatic deletions.
            extra["crossing_review_flags"] = [
                {name: event[name] for name in ("track_id", "crossing_index", "elapsed_us")}
                for event in self.events if event["crossing_index"] > 1
            ]
        if state.movement:
            extra.update(state.movement.snapshot(self))
        return dict(
            **extra,
            **self.geometry.export(),
            camera_id=state.camera_id,
            epoch=state.epoch,
            session_id=state.session,
            sequence=state.sequence,
            frames=self.frames,
            session_frames=state.frame_id,
            tracks=sum(state.counts.values()),
            counts=dict(state.counts),
            crossings=sum(state.crossings.values()) if state.line else None,
            crossing_counts=dict(state.crossings) if state.line else None,
            uvh_samples=self.samples,
            tracks_detail=[coverage.review_row(row) for row in self.rows.values()],
            events=self.events,
            policy_id=state.policy_id,
            policy_sha256=state.policy,
        )
