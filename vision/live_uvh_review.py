"""Opt-in, review-only same-query comparison. Never emits an official class."""

from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
import json
from pathlib import Path

from study_classification.uvh26_detector import _duplicate_query_indices
from study_classification.uvh26_matching import _label_key, match_frame
from vision.live_uvh import MATCHING, MOTOR_LABELS, _Track, _Votes, policy_sha256


POLICY = 'uvh26_same_query_review_v1'
MIN_WINNER = .65
MIN_MARGIN = .20
MAX_EXAMPLES = 5
FAMILY_FLAGS = frozenset({'car_to_heavy_vehicle', 'motorcycle_family_conflict'})


def open_review(root, destination):
    """Write only to fresh local files in the existing output tree."""
    base = (Path(root) / 'output/vision').resolve()
    path = Path(destination)
    if (not path.is_absolute() or path.suffix != '.ndjson'
            or not path.resolve().is_relative_to(base) or path.is_symlink()):
        raise ValueError('Expected a new absolute .ndjson path under output/vision')
    return path.open('x', encoding='utf-8', newline='\n', buffering=1)


def compare_queries(rows):
    """Return production and review inputs from one decoder output.

    Query IDs are local to a frame. Equal box coordinates alone must never
    identify a shared query. Ignore below-threshold rows in both paths.
    """
    groups = defaultdict(list)
    detections, queries = [], []
    for query, (name, score, box) in rows:
        if type(query) is not int or query < 0 or not 0 <= score <= 1:
            raise ValueError('Invalid UVH query evidence')
        if score < MATCHING['min_detection_score']:
            continue
        if groups[query] and tuple(detections[groups[query][0]][2]) != tuple(box):
            raise ValueError('Inconsistent geometry within a UVH query')
        groups[query].append(len(detections))
        detections.append((name, score, box))
        queries.append(query)

    mapping = MATCHING['class_map']
    duplicates = _duplicate_query_indices(queries, detections, MATCHING['min_detection_score'], mapping)
    baseline = [row for index, row in enumerate(detections) if index not in duplicates]
    changes = {}
    for query, indices in groups.items():
        if len(indices) < 2:
            continue
        strongest = max(indices, key=lambda i: detections[i][1])
        leader = detections[strongest]
        winner = mapping.get(_label_key(leader[0]))
        if winner is None or leader[1] < MIN_WINNER:
            continue
        group = [detections[i] for i in indices]
        other = max((s for name, s, _ in group if mapping.get(_label_key(name)) != winner), default=None)
        # Single-class duplicate queries have already been handled in production.
        if other is not None and leader[1] - other >= MIN_MARGIN - 1e-12:
            changes[query] = strongest, dict(
                query_id=query, winner=leader[0], confidence=leader[1], margin=leader[1] - other,
                hypotheses=[[name, score] for name, score, _ in group])
    if not changes:
        return baseline, baseline, {}
    # Use original indices to distinguish equal coordinates from different queries.
    revised, evidence = [], {}
    for index, (query, row) in enumerate(zip(queries, detections, strict=True)):
        if index in duplicates:
            continue
        if query in changes:
            strongest, detail = changes[query]
            if strongest != index:
                continue
            evidence[len(revised)] = detail
        revised.append(row)
    return baseline, revised, evidence


@dataclass
class _Comparison:
    track: _Track
    recovered: int = 0
    examples: deque = field(default_factory=lambda: deque(maxlen=MAX_EXAMPLES))


def _summary(track):
    outcome, views = track.evidence()
    category, reason = track.decision
    if category == 'PENDING':
        category = 'UNKNOWN'
    scores = [view.confidence for _, view in views if view.study_class == category]
    return dict(study_class=category, reason=reason, supporting_views=outcome['supporting_views'],
                independent_views=outcome['independent_views'], votes=outcome['votes'],
                raw_labels=outcome['raw_labels'], support_span_us=outcome['support_span_us'],
                score=sum(scores) / len(scores) if scores else None)


class ReviewVotes(_Votes):
    """Fork a bounded track history only at the first altered spatial match."""

    def __init__(self, session_id, stream, *, hz):
        super().__init__(session_id)
        self.stream = stream
        self.policy_digest = policy_sha256(hz)
        self.alternates = {}
        self.disagreements = defaultdict(int)

    def clear(self):
        # Mirror production when the source timeline is discontinuous.
        super().clear()
        self.alternates.clear()
        self.disagreements.clear()

    def _matches(self, frame, boxes, detections):
        for key in frame.disagreements:
            if key in frame.objects and frame.objects[key][0] in MOTOR_LABELS:
                self.disagreements[key] += 1
        primary, alternate, evidence = compare_queries(detections)
        matches = match_frame(boxes, primary)
        if not evidence and not self.alternates:
            return matches
        indices = {}
        revised = match_frame(boxes, alternate, matched_indices=indices) if evidence else matches
        for key, (label, _) in frame.objects.items():
            if label not in MOTOR_LABELS:
                continue
            candidate = revised.get(key)
            if key not in self.alternates:
                if candidate == matches.get(key):
                    continue
                original = self.tracks.get(key)
                track = (replace(original, views=original.views.copy()) if original else
                         _Track(frame.elapsed_us, frame.elapsed_us, frame.frame_id))
                self.alternates[key] = _Comparison(track)
            comparison = self.alternates[key]
            comparison.track.advance(frame, label, candidate)
            if candidate is not None and key not in matches:
                comparison.recovered += 1
                detail = evidence.get(indices.get(key))
                if detail:
                    comparison.examples.append(dict(frame_id=frame.frame_id, elapsed_us=frame.elapsed_us,
                                                    overlap=candidate.overlap, **detail))
        return matches

    def _finalize(self, key, track):
        comparison = self.alternates.pop(key, None)
        base = _summary(track)
        opinion = _summary(comparison.track) if comparison else base
        proposed = opinion['study_class']
        recovery = (base['study_class'] == 'UNKNOWN' and base['reason'] not in FAMILY_FLAGS
                    and proposed != 'UNKNOWN' and comparison is not None and comparison.recovered > 0)
        record = dict(schema_version=1, review_only=True, review_policy=POLICY,
                      min_confidence=MIN_WINNER, min_margin=MIN_MARGIN, policy_sha256=self.policy_digest,
                      session_id=self.session_id, track_id=f'{self.session_id}:{key}', epoch=self.epoch,
                      frame_id=track.frame_id, elapsed_us=track.last_us, **base,
                      recovery_class=proposed if recovery else None,
                      sampled_detector_disagreements=self.disagreements.pop(key, 0),
                      recovered_matches=comparison.recovered if comparison else 0,
                      examples=list(comparison.examples) if comparison else [])
        for name, value in opinion.items():
            record['candidate_class' if name == 'study_class' else 'candidate_' + name] = value
        self.stream.write(json.dumps(record, allow_nan=False, separators=(',', ':')) + '\n')
