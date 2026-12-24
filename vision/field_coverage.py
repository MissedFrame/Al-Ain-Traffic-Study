"""Bounded extra observations for confirmed field tracks and unresolved gate approaches."""

from hashlib import sha256
import json

from study_classification.recording_uvh26 import uvh26_review_flag
from study_classification.uvh26_matching import classify_track, match_frame
from vision.live_uvh import MATCHING, MOTOR_LABELS, _Votes, policy_sha256
from vision.field_overhead import CONSENSUS_REASON, review_hint


POLICY = "uvh26_field_coverage_v1"
EXTRA_HZ = 4
YOUNG_HITS = 25
GATE_HITS = 2 * YOUNG_HITS
GATE_BAND = 0.10
MIN_CONFIDENCE = 0.60
MIN_OVERLAP = 0.50


def digest(hz, *, reserve_gate=False):
    spec = dict(
        policy=POLICY, primary=policy_sha256(hz), extra_hz=EXTRA_HZ, young_hits=YOUNG_HITS,
        min_confidence=MIN_CONFIDENCE, min_overlap=MIN_OVERLAP, unanimous=True,
        weak_initial_supplement="veto_only", extra_only_trio="replace_last_by_later_strong_primary",
        full_frame_extension="unresolved_near_gate_with_strong_primary_and_open_slot",
        gate_hits=GATE_HITS, gate_band=GATE_BAND,
    )
    if reserve_gate:
        spec["gate_reservation"] = "crowded_gate_stagger_aligned_slots_half_primary_period_keep_ready_and_veto_checks"
        spec["support_selection"] = "retain_earliest_opposite_source_middle_view_v1"
    return sha256(json.dumps(spec, sort_keys=True).encode("ascii")).hexdigest()


def extra_due(metadata, elapsed, previous):
    """Independent of asynchronous job completion and segment boundaries."""
    return elapsed * EXTRA_HZ // 1_000_000 > previous and any(
        obj["observed"] and obj["confirmed"] and obj["label"] in MOTOR_LABELS
        and 0 < obj.get("track_hits", 0) <= YOUNG_HITS
        for obj in metadata["objects"]
    )


def strong(match):
    return (match.study_class is not None and match.confidence >= MIN_CONFIDENCE
            and match.overlap >= MIN_OVERLAP and not match.rider_containment)


def _outcome(match):
    if match is None:
        return "unmatched"
    if not match.study_class:
        return "unmapped"
    return "strong" if strong(match) else "weak"


QUALITY = ("unmatched", "unmapped", "weak", "strong")
OBSERVATIONS = ("primary", "extra", *QUALITY, "family_conflicts", "supplemental_conflicts")
VETOES = ("motorcycle_family_conflict", "car_to_heavy_vehicle", "supplemental_conflict",
          "unmapped_vehicle_type", "conflicting_study_classes")


class FieldVotes(_Votes):
    """Capture the already matched observations for review, independently of scoring."""

    def __init__(self, session_id):
        super().__init__(session_id)
        self.last_matches = {}
        self.last_veto = {}

    def _matches(self, frame, boxes, detections):
        self.last_matches = super()._matches(frame, boxes, detections)
        return self.last_matches

    def describe(self, key, row, detector_label, reason, *, extra):
        # Replace the small counter record rather than mutating a prior segment's copy.
        evidence = row.get("uvh_evidence")
        evidence = evidence.copy() if evidence else dict.fromkeys(OBSERVATIONS, 0)
        evidence["base_reason"] = reason
        evidence["extra" if extra else "primary"] += 1
        match = self.last_matches.get(key)
        evidence[_outcome(match)] += 1
        conflict = match and match.study_class and uvh26_review_flag(detector_label, match.study_class)
        if conflict:
            evidence["family_conflicts"] += 1
        veto = self.last_veto.get(key)
        if veto:
            evidence["veto"] = veto
        if (extra and conflict) or veto == "supplemental_conflict":
            evidence["supplemental_conflicts"] += 1
        row["uvh_evidence"] = evidence


def review_row(row):
    """Surface a specific abstention where primary votes alone lack a decision."""
    result = row.copy()
    history = result.pop("_visdrone", None)
    if row["study_class"] != "UNKNOWN":
        evidence = result.pop("uvh_evidence", None)
        if row["reason"] == CONSENSUS_REASON:
            result["class_evidence"] = review_hint(history, evidence)
        return result
    evidence = result.get("uvh_evidence")
    if hint := review_hint(history, evidence):
        result["review_hint"] = hint
    if not evidence:
        return result
    if row["reason"] in ("insufficient_independent_views", "no_matched_views", "supplement_only",
                         "insufficient_support_span", "insufficient_agreeing_views"):
        result["reason"] = evidence.get("veto", row["reason"])
    return result


class CoverageVotes(FieldVotes):
    """Never inject extra votes into the production stream.

    Each decision uses at most three real observations. Gate coverage may retain
    one alternative middle view. A veto is sticky until retirement. All
    associations see the complete same-frame competition set.
    """

    def __init__(self, session_id, *, reserve_primary=False, dense_precision=False, mixed_middle=False):
        super().__init__(session_id)
        self.extra_bucket = -1
        self.support = {}
        self.pending_extra = {}
        self.mixed_middle = mixed_middle
        self.middle = {}
        self.reset_metrics()
        self.reserve_primary = reserve_primary or dense_precision
        self.dense_precision = dense_precision

    def reset_metrics(self):
        # Each entry is a confirmed motorist opportunity in one real UVH image.
        # Family conflicts overlap strong and weak quality counts and always veto recovery.
        self.metrics = dict.fromkeys(
            (f"uvh_{source}_{outcome}" for source in ("primary", "extra")
             for outcome in (*QUALITY, "family_conflict")), 0
        )

    def can_extend(self, key, elapsed_us):
        views = self.support.get(key)
        return bool(views and any(not extra for _, _, extra in views)
                    and self.can_supplement(key, elapsed_us))

    def defer_gate_slot(self, observed, near, elapsed_us, deadline, *, stagger=False):
        """Wait briefly for eligible gate evidence without losing a ready final vote."""
        defer = stagger
        for key in observed:
            views = self.support.get(key)
            if not views:
                continue
            # Do not postpone scrutiny of a recovered decision, or another
            # vehicle's opportunity to finish a valid mixed-source trio.
            if len(views) == 3 or (len(views) == 2 and self.can_extend(key, elapsed_us)):
                return False
            if key not in near or len(views) != 2 or any(extra for _, _, extra in views):
                continue
            ready = max(views[0][0] + MATCHING["min_support_span_us"],
                        views[1][0] + MATCHING["min_view_separation_us"])
            if elapsed_us < ready <= deadline:
                defer = True
        return defer

    def can_supplement(self, key, elapsed_us):
        """Whether a strong, agreeing crop could enter the bounded evidence set."""
        views = self.support.get(key, ())
        if views is None or len(views) == 3:
            return False
        if views and elapsed_us - views[-1][0] < MATCHING["min_view_separation_us"]:
            return False
        if len(views) == 2:
            if self.reserve_primary and all(v[2] for v in views):
                return False
            if elapsed_us - views[0][0] < MATCHING["min_support_span_us"]:
                return False
        return True

    def _matches(self, frame, boxes, detections):
        matches = super()._matches(frame, boxes, detections)
        self._record(frame, matches, extra=False)
        return matches

    def supplement(self, frame, detections, *, crop=None):
        boxes = {key: box for key, (_, box) in frame.objects.items()}
        if crop is None:
            self._record(frame, match_frame(boxes, detections), extra=True)
        else:
            # Keep the complete competition set until after one-to-one matching.
            self._record(frame, crop.matches(boxes, detections), extra=True, targets=crop.targets)

    def _mixed_trio(self, key, views, observation):
        """Keep a later middle view only if it can supply a missing source.

        With extras at 40, 280 and 560 ms and a primary at 320 ms, greedy
        selection would keep an unusable all-extra trio. The first and last
        observations also bracket the 320 ms primary with independent gaps.
        Never postpone an already usable pair or count two views of one frame.
        """
        if len(views) < 2 or views[0][2] != views[1][2] or (len(views) == 3 and views[2][2] != views[0][2]):
            return False
        now, _, extra = observation
        enough_span = now - views[0][0] >= MATCHING["min_support_span_us"]
        separation = MATCHING["min_view_separation_us"]
        if extra != views[0][2]:
            if enough_span and now - views[1][0] >= separation:
                self.middle.pop(key, None)
                views[:] = [views[0], views[1], observation]
                return True
            if now > views[1][0]:
                self.middle.setdefault(key, observation)
        else:
            middle = self.middle.get(key)
            if middle and enough_span and now - middle[0] >= separation:
                del self.middle[key]
                views[:] = [views[0], middle, observation]
                return True
        return False

    def _record(self, frame, matches, *, extra, targets=None):
        self.last_matches = matches
        self.last_veto.clear()
        source = "uvh_extra_" if extra else "uvh_primary_"
        for key, (label, _) in frame.objects.items():
            if label not in MOTOR_LABELS or (targets is not None and key not in targets):
                continue
            match = matches.get(key)
            outcome = _outcome(match)
            self.metrics[source + outcome] += 1
            conflict = match and match.study_class and uvh26_review_flag(label, match.study_class)
            if conflict:
                self.metrics[source + "family_conflict"] += 1
            views = self.support.setdefault(key, [])
            if views is None:
                continue
            previous = views[0][1].study_class if views else self.pending_extra.get(key)
            dissent = previous and match and match.study_class != previous
            family = conflict or (previous and uvh26_review_flag(label, previous))
            if family or dissent or outcome == "unmapped":
                if family:
                    self.last_veto[key] = family
                elif outcome == "unmapped":
                    self.last_veto[key] = "unmapped_vehicle_type"
                elif extra or key in self.pending_extra or any(v[2] for v in views):
                    self.last_veto[key] = "supplemental_conflict"
                else:
                    self.last_veto[key] = "conflicting_study_classes"
                self.support[key] = None
                self.middle.pop(key, None)
                self.pending_extra.pop(key, None)
                continue
            if match is None:
                continue
            if outcome == "weak":
                # Supplemental matches do not enter the primary vote history.
                # Keep their early dissent as a veto only, never as support.
                if extra and not views:
                    self.pending_extra[key] = match.study_class
                continue
            self.pending_extra.pop(key, None)
            if self.mixed_middle and self._mixed_trio(key, views, (frame.elapsed_us, match, extra)):
                continue
            if len(views) == 3:
                # An all-extra trio cannot classify. Substituting a later
                # primary for its last member increases the final gap and span.
                if not extra and all(v[2] for v in views) and frame.elapsed_us > views[-1][0]:
                    views[-1] = (frame.elapsed_us, match, False)
                continue
            # Precision mode keeps the last slot for independent full-frame
            # evidence. A crop-only trio could never corroborate a class.
            if self.reserve_primary and extra and len(views) == 2 and all(v[2] for v in views):
                continue
            now = frame.elapsed_us
            if (self.dense_precision and not extra and len(views) == 2
                    and all(v[2] for v in views) and now > views[-1][0]
                    and (now - views[-1][0] < MATCHING["min_view_separation_us"]
                         or now - views[0][0] < MATCHING["min_support_span_us"])):
                # No room for an independent third vote yet. An agreeing
                # full-frame match can replace the second crop, never count
                # twice. The first-to-second separation can only increase.
                views[-1] = (now, match, False)
                continue
            if views and now - views[-1][0] < MATCHING["min_view_separation_us"]:
                continue
            if len(views) == 2 and now - views[0][0] < MATCHING["min_support_span_us"]:
                continue
            views.append((now, match, extra))

    def recovery(self, key, label):
        track = self.tracks.get(key)
        if track and track.decision[0] not in ("PENDING", "UNKNOWN"):
            # Once production classified this identity, respect any later
            # withdrawal. Never use a previous short-track opinion to revive it.
            self.support[key] = None
            self.middle.pop(key, None)
            self.pending_extra.pop(key, None)
            return None
        views = self.support.get(key)
        if not views or len(views) != 3 or len({extra for _, _, extra in views}) != 2:
            return None
        # A lower-confidence primary observation may predate our first strong
        # view. Its dissent still precludes a unanimous recovery.
        if not track or any(v.study_class != views[0][1].study_class for _, v in track.views):
            return None
        result = classify_track((t, view) for t, view, _ in views)
        candidate = result["study_class"]
        if candidate != "UNKNOWN" and not uvh26_review_flag(label, candidate):
            return candidate, "corroborated_field_views", result["supporting_views"]
        return None
