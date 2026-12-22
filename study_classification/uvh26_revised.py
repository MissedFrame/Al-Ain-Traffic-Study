"""Resolve strongly separated classes within a single UVH decoder query."""

from collections import defaultdict

from .uvh26_detector import _duplicate_query_indices
from .uvh26_matching import _label_key, matching_policy


MATCHING = matching_policy()
MIN_WINNER = .65
MIN_MARGIN = .20
REVISED_POLICY = {'min_confidence': MIN_WINNER, 'min_margin': MIN_MARGIN}


def compare_queries(rows):
    """Return v4 and revised inputs from one decoder output.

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
        # Single-class duplicate queries have already been handled by the v4 policy.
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
