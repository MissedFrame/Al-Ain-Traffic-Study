"""Review a simulated replay at track closure, using the production vote stream."""
from collections import defaultdict, deque
from dataclasses import dataclass, field
import json

from study_classification.evidence_review import evaluate
from vision.live_uvh import _Votes, MAX_VIEWS, MOTOR_LABELS, POLICY_ID, policy_sha256
from vision.live_uvh_review import _summary, POLICY, MIN_MARGIN, MIN_WINNER

REVIEW_ID = 'revised_evidence_review_v2'


@dataclass
class _History:
    matches: deque = field(default_factory=lambda: deque(maxlen=2*MAX_VIEWS))
    observed_label: str = ''
    heavy: bool = True
    disagreements: int = 0
    truncated: bool = False


class EvidenceVotes(_Votes):
    """Track opinions never modify official class decisions or journal revisions."""

    def __init__(self, session_id, stream, *, hz):
        super().__init__(session_id)
        self.stream = stream
        self.digest = policy_sha256(hz, POLICY_ID)
        self.histories = defaultdict(_History)

    def clear(self):
        super().clear()
        self.histories.clear()

    def _matches(self, frame, boxes, detections):
        matches = super()._matches(frame, boxes, detections)
        for key, (label, _) in frame.objects.items():
            if label not in MOTOR_LABELS:
                continue
            data = self.histories[key]
            data.observed_label = label
            data.heavy &= label in ('truck','bus') and key not in frame.non_heavy
            data.disagreements += key in frame.disagreements
            if key in matches:
                data.truncated |= len(data.matches) == data.matches.maxlen
                data.matches.append((frame.elapsed_us, matches[key]))
        return matches

    def _finalize(self, key, track):
        data = self.histories.pop(key)
        base = _summary(track)
        method, audit, result = 'baseline', {}, base
        if not data.truncated and base['study_class'] == 'UNKNOWN':
            result = evaluate(data.matches, data.observed_label, base, consistent_heavy=data.heavy)
            method, audit = result['method'], result['audit']
        record = dict(schema_version=1, review_only=True, review_policy=POLICY,
                      min_confidence=MIN_WINNER, min_margin=MIN_MARGIN,
                      policy_sha256=self.digest, policy_id=POLICY_ID,
                      session_id=self.session_id, track_id=f'{self.session_id}:{key}', epoch=self.epoch,
                      frame_id=track.frame_id, elapsed_us=track.last_us, **base,
                      sampled_detector_disagreements=data.disagreements,
                      evidence_profile=REVIEW_ID, method=method, audit=audit,
                      truncated=data.truncated, consistent_heavy=data.heavy,
                      matched_views=len(data.matches), examples=[],
                      recovery_class=None, recovered_matches=0)
        # Keep the existing recovery_class field reserved for extra matched
        # detections. This profile only re-evaluates already available matches.
        for field in base:
            record['candidate_class' if field == 'study_class' else 'candidate_' + field] = result[field]
        self.stream.write(json.dumps(record, allow_nan=False, separators=(',', ':')) + '\n')
