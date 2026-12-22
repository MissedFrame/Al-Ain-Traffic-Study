"""Keep historical matching and optional adaptive opinions separate from official votes."""

from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
import json
from pathlib import Path

from study_classification.uvh26_matching import match_frame
from study_classification.uvh26_revised import MIN_MARGIN, MIN_WINNER, compare_queries
from vision.live_uvh import LEGACY_POLICY_ID, MAX_VIEWS, MOTOR_LABELS, POLICY_ID, _Track, _Votes, policy_sha256
from vision.uvh_view_selection import LINE_Y, SELECTION_POLICY, select_views, summarize, view


POLICY = 'uvh26_same_query_review_v1'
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


@dataclass
class _Comparison:
    track: _Track
    recovered: int = 0
    examples: deque = field(default_factory=lambda: deque(maxlen=MAX_EXAMPLES))


@dataclass
class _Adaptive:
    # One bounded window of light metadata only. Never retain frame pixels.
    matches: deque = field(default_factory=lambda: deque(maxlen=2*MAX_VIEWS))
    observed_label: str = ''
    matched_views: int = 0
    decision: dict = field(default_factory=dict)

    def sample(self, frame, key, candidate):
        self.observed_label, box = frame.objects[key]
        if candidate is not None:
            self.matched_views += 1
            self.matches.append(view(frame.elapsed_us, candidate, box, frame.width, frame.height,
                                     key in frame.disagreements, line_y=LINE_Y))

    def evaluate(self, track, query_only, query_recovered):
        selected = select_views(list(self.matches))[-MAX_VIEWS:]
        opinion = summarize([(v.stamp, v.match) for v in selected], self.observed_label)
        baseline = dict(track.evidence()[1])
        new = [s for s in selected if baseline.get(s.stamp) != s.match]
        recovered = sum(s.match.study_class == opinion['study_class'] for s in new)
        details = dict(policy=SELECTION_POLICY, line_y=LINE_Y, matched_views=self.matched_views,
                       truncated_views=self.matched_views-len(self.matches), selected_views=len(selected),
                       changed_views=len(new), supporting_changes=recovered,
                       near_line_views=sum(s.near_line for s in selected),
                       disagreement_views=sum(s.disagreement for s in selected),
                       query_only_class=query_only['study_class'], query_only_reason=query_only['reason'],
                       query_recovered_matches=query_recovered)
        return opinion, details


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

    def __init__(self, session_id, stream, *, hz, adaptive=False, legacy=False):
        super().__init__(session_id)
        self.stream = stream
        self.legacy = legacy
        self.policy_id = LEGACY_POLICY_ID if legacy else POLICY_ID
        self.policy_digest = policy_sha256(hz, self.policy_id)
        self.alternates = {}
        self.disagreements = defaultdict(int)
        self.adaptive = defaultdict(_Adaptive) if adaptive else None

    def clear(self):
        # Mirror production when the source timeline is discontinuous.
        super().clear()
        self.alternates.clear()
        self.disagreements.clear()
        if self.adaptive is not None:
            self.adaptive.clear()

    def _row(self, key, track):
        row = super()._row(key, track)
        if self.adaptive is not None:
            self.adaptive[key].decision = dict(
                decision_frame_id=row['frame_id'], decision_supporting_views=row['supporting_views'],
                decision_score=_summary(track)['score'])
        return row

    def _matches(self, frame, boxes, detections):
        for key in frame.disagreements:
            if key in frame.objects and frame.objects[key][0] in MOTOR_LABELS:
                self.disagreements[key] += 1
        primary, alternate, evidence = compare_queries(detections)
        matches = match_frame(boxes, primary)
        if not evidence and not self.alternates and self.adaptive is None:
            return matches
        indices = {}
        revised = match_frame(boxes, alternate, matched_indices=indices) if evidence else matches
        for key, (label, _) in frame.objects.items():
            if label not in MOTOR_LABELS:
                continue
            candidate = revised.get(key)
            if self.adaptive is not None:
                self.adaptive[key].sample(frame, key, candidate)
            if key not in self.alternates:
                if candidate == matches.get(key):
                    continue
                original = self.tracks.get(key)
                track = (replace(original, views=original.views.copy()) if original else
                         _Track(frame.elapsed_us, frame.elapsed_us, frame.frame_id))
                self.alternates[key] = _Comparison(track)
            comparison = self.alternates[key]
            # The alternate is always the opposite matcher. Both paths use
            # the same bounded, chronological evidence and family vetoes.
            comparison.track.advance(frame, label, candidate if self.legacy else matches.get(key))
            if candidate is not None and key not in matches:
                comparison.recovered += 1
                detail = evidence.get(indices.get(key))
                if detail:
                    comparison.examples.append(dict(frame_id=frame.frame_id, elapsed_us=frame.elapsed_us,
                                                    overlap=candidate.overlap, **detail))
        return matches if self.legacy else revised

    def _finalize(self, key, track):
        comparison = self.alternates.pop(key, None)
        base = _summary(track)
        opposite = _summary(comparison.track) if comparison else base
        opinion = opposite if self.legacy else base
        recovered = comparison.recovered if comparison else 0
        additional = dict(policy_id=self.policy_id)
        if not self.legacy:
            additional['legacy'] = opposite
        eligible = self.legacy and recovered > 0
        if self.adaptive is not None:
            samples = self.adaptive.pop(key)
            opinion, details = samples.evaluate(track, opinion, recovered)
            additional.update(adaptive=details, **samples.decision)
            # In comparison mode only count selected, genuinely new matches
            # supporting the proposed class. Retain raw query counts separately.
            recovered = details['supporting_changes']
            eligible = (recovered > 0 and details['query_only_reason'] not in FAMILY_FLAGS
                        and details['query_only_class'] in ('UNKNOWN', opinion['study_class']))
        proposed = opinion['study_class']
        recovery = (base['study_class'] == 'UNKNOWN' and base['reason'] not in FAMILY_FLAGS
                    and proposed != 'UNKNOWN' and eligible)
        record = dict(schema_version=1, review_only=True, review_policy=POLICY,
                      min_confidence=MIN_WINNER, min_margin=MIN_MARGIN, policy_sha256=self.policy_digest,
                      session_id=self.session_id, track_id=f'{self.session_id}:{key}', epoch=self.epoch,
                      frame_id=track.frame_id, elapsed_us=track.last_us, **base,
                      recovery_class=proposed if recovery else None,
                      sampled_detector_disagreements=self.disagreements.pop(key, 0),
                      recovered_matches=recovered, **additional,
                      examples=list(comparison.examples) if comparison else [])
        for name, value in opinion.items():
            record['candidate_class' if name == 'study_class' else 'candidate_' + name] = value
        self.stream.write(json.dumps(record, allow_nan=False, separators=(',', ':')) + '\n')
