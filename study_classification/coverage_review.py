"""Read-only, two-pass coverage comparison for verified v5 recording evidence.

The caller owns the GPU reservation. Each invocation scores exactly one plan.
Official votes, supplemental views and diagnostic rankings are kept separate.
"""

from collections import Counter, defaultdict, deque
from dataclasses import asdict
from itertools import combinations
from time import perf_counter

from . import CLASS_ORDER, uvh26_shadow as shadow, visual_pilot_crops as crops
from .recording_uvh26 import uvh26_review_flag
from .uvh26_matching import _association, _decisive, _label_key, classify_track, matching_policy


POLICY_ID = 'uvh26_coverage_review_v1'
_PRODUCTION = shadow.query_aware_policy(production=True, revised=True)
_MATCH = matching_policy()
_GAP = _MATCH['min_view_separation_us']
_SPAN = _MATCH['min_support_span_us']
_VIEWS = _MATCH['min_supporting_views']
_LIMIT = _PRODUCTION['recovery_views_per_track']


def _independent(stamps):
    selected = []
    for stamp in sorted(stamps):
        if not selected or stamp - selected[-1] >= _GAP:
            selected.append(stamp)
    return selected


def _eligible(stamps):
    return len(_independent(stamps)) >= _VIEWS and max(stamps) - min(stamps) >= _SPAN


def _invariant(key, track, first, possible):
    """Can every possible subset of the original recovery observations be omitted?"""
    if len(possible) > _LIMIT:
        raise ValueError('Recovery assignments exceed the production limit')
    winner = shadow._decision(key, track, first)['study_class']
    if winner == 'UNKNOWN':
        return False
    supplied = dict(first)
    num, den = _MATCH['min_agreement_fraction']
    # An earlier view may evict a supporting view in chronological thinning.
    # Count all present recovery votes against the winner, even unmapped ones.
    for size in range(len(possible) + 1):
        for subset in combinations(possible, size):
            selected = _independent([*supplied, *subset])
            kept = [t for t in selected if t in supplied and supplied[t].study_class == winner]
            if len(kept) < _VIEWS or kept[-1] - kept[0] < _SPAN or len(kept)*den < len(selected)*num:
                return False
    return True


def _assignments(plan):
    by_id = defaultdict(list)
    for pts, targets in sorted(plan.items()):
        for key in targets:
            by_id[key].append(pts)
    return by_id


def _allocate(evidence, tracks, windows, first_pts, first, original):
    """Choose all supplemental frames before reading a single recovery prediction."""
    targets = {}
    for key in windows:
        rows = first.get(key, ())
        if not rows or classify_track(rows)['reason'] != 'insufficient_independent_views':
            continue
        classes = {match.study_class for _, match in rows}
        if len(classes) != 1 or None in classes or uvh26_review_flag(tracks[key]['observed_label'], rows[0][1].study_class):
            continue
        stamps = [stamp for stamp, _ in rows]
        targets[key] = stamps, _independent(stamps)

    width, height = evidence.source['source_width'], evidence.source['source_height']
    times, choices = {}, []
    for pts, stamp, _, objects in crops._projection_frames(evidence.trajectory, evidence.source, None):
        times[pts] = stamp
        if pts in first_pts or not targets:
            continue
        for key, (l, t, r, b) in shadow._observed_boxes(objects).items():
            if key not in targets or key in original.get(pts, ()):
                continue
            stamps, prior = targets[key]
            selected = _independent([*stamps, stamp])
            if set(selected) != {*prior, stamp}:
                continue
            inside = min(l*width, t*height, (1-r)*width, (1-b)*height) >= 2
            side = min((r-l)*width, (b-t)*height)
            quality = inside, side, min(abs(stamp-s) for s in prior), -stamp
            choices.append((_eligible(selected), len(prior), quality, key, pts))

    stable = {key for key, frames in _assignments(original).items()
              if _invariant(key, tracks[key], first.get(key, ()), [times[p] for p in frames])}
    kept = {p: ids for p, ids in original.items() if not ids <= stable}
    used = set(kept)
    extra, assigned = defaultdict(set), defaultdict(list)
    for turn in range(_LIMIT):
        # Freeze shared-frame preference for this round. Do not let the iteration
        # order of a dict influence whether a track gets a second or third turn.
        ranked = sorted(((eligible, count, pts in used, quality, key, pts)
                         for eligible, count, quality, key, pts in choices), reverse=True)
        for _, _, _, _, key, pts in ranked:
            if len(assigned[key]) != turn or (pts not in used and len(used) >= len(original)):
                continue
            if any(abs(times[pts] - stamp) < _GAP for stamp in assigned[key]):
                continue
            extra[pts].add(key)
            used.add(pts)
            assigned[key].append(times[pts])
    return kept, dict(extra), times


def _suggest(key, track, baseline, supplied):
    """Require unanimity over raw accepted views, including votes skipped by thinning."""
    if baseline['study_class'] != 'UNKNOWN' or baseline['reason'] in shadow._REVIEW_REASONS:
        return None
    labels = {m.study_class for _, m in supplied}
    if len(labels) != 1 or None in labels:
        return None
    by_stamp = dict(supplied)
    selected = _independent(by_stamp)
    raw = shadow._decision(key, track, supplied)
    if raw['study_class'] != 'UNKNOWN':
        return raw['study_class'], 'supplemental_views', selected
    if raw['reason'] != 'insufficient_support_span':
        return None
    # Only move the endpoint later. The original decision and stamps remain
    # in the evidence, and every count, spacing and family check runs again.
    extended = [*selected[:-1], max(by_stamp)]
    if _independent(extended) == extended:
        result = shadow._decision(key, track, [(s, by_stamp[s]) for s in extended])
        if result['study_class'] != 'UNKNOWN':
            return result['study_class'], 'unanimous_endpoint', extended
    return None


class _Queries:
    """Observe emitted hypotheses without altering the production inference path."""

    def __init__(self, detector):
        self.detector = detector
        self.frames = {}

    def for_pass(self, selected):
        self.pending = deque(sorted(selected))
        return self

    def predict_query_evidence(self, images):
        predictions = self.detector.predict_query_evidence(images)
        for rows in predictions:
            # Keep even low and unmapped rivals of a spatially eligible query.
            active = {q for q, (_, score, _) in rows if score >= _MATCH['min_detection_score']}
            groups = defaultdict(list)
            for query, detection in rows:
                if query in active:
                    groups[query].append(detection)
            self.frames[self.pending.popleft()] = groups
        return predictions


def _query_views(pts, stamp, boxes, groups, interested):
    """Associate geometry once per real, frame-local query in both directions."""
    choices, reverse = defaultdict(list), {}
    for q, detections in groups.items():
        box = detections[0][2]
        if any(tuple(row[2]) != tuple(box) for row in detections):
            raise ValueError('A decoder query contains inconsistent boxes')
        bike = all(_label_key(name) == 'twowheeler' for name, score, _ in detections
                   if score >= _MATCH['min_detection_score'])
        scores = [(_association(other, box, two_wheeler=bike)[0], k) for k, other in boxes.items()]
        reverse[q] = _decisive(scores)
        for score, key in scores:
            if key in interested:
                choices[key].append((score, q))
    for key, candidates in choices.items():
        q = _decisive(candidates)
        if q is None or reverse[q] != key:
            continue
        ordered = sorted(groups[q], key=lambda d: d[1], reverse=True)
        labels = [{'raw': label, 'score': score, 'mapped': _MATCH['class_map'].get(_label_key(label))}
                  for label, score, _ in ordered]
        winner = labels[0]['mapped']
        rival = max((r['score'] for r in labels if r['mapped'] != winner), default=0.)
        lead = labels[0]['score'] - rival
        yield key, dict(pts=pts, stamp_us=stamp, query_id=q, hypotheses=labels,
                        leader=winner if lead > 0 else None, margin=lead)


def _temporal(row, views):
    # Count one leader per independent time band. Retain all observations for
    # audit and veto even a non-independent disagreement or unmapped leader.
    labels = Counter(v['leader'] or 'unmapped' for v in views)
    selected = _independent(v['stamp_us'] for v in views)
    kept = set(selected)
    independent = Counter(v['leader'] or 'unmapped' for v in views if v['stamp_us'] in kept)
    row['temporal'] = dict(leaders=dict(labels), independent_leaders=dict(independent), views=views)
    if (len(labels) == 1 and 'unmapped' not in labels and _eligible(selected)
            and not row['review_only'] and not uvh26_review_flag(row['observed_label'], views[0]['leader'])):
        row['temporal_leader'] = views[0]['leader']
        return len(selected), min(v['margin'] for v in views), selected[-1] - selected[0]
    return None


def _diagnostics(evidence, rows, first_pts, plan, queries):
    from vision.fragment_review import _COMPETING, _MAX_GAP_US, _Point, _geometry, _iou

    short = {k for k, r in rows.items() if r['timing_group'] != 'eligible'}
    focus = {k for k, r in rows.items() if k not in short and
             r['reason'] in ('no_matched_views', 'insufficient_independent_views')}
    tentative, heads, tails = defaultdict(list), defaultdict(list), defaultdict(lambda: deque(maxlen=3))
    observations = defaultdict(list)
    for pts, stamp, _, objects in crops._projection_frames(evidence.trajectory, evidence.source, None):
        if pts in queries:
            interested = focus if pts in first_pts else focus.intersection(plan[pts])
            boxes = shadow._observed_boxes(objects)
            if interested.intersection(boxes):
                for key, view in _query_views(pts, stamp, boxes, queries[pts], interested):
                    observations[key].append(view)
        # Tentative boxes are usable only for diagnostics, never for voting.
        detected = {k: tuple(box) for k, _, box, _, seen in objects if seen and shadow._has_area(box)}
        for key in rows.keys() & detected.keys():
            if key in short:
                tentative[key].append(stamp)
            point = _Point(stamp, detected[key], detected)
            if len(heads[key]) < 3:
                heads[key].append(point)
            tails[key].append(point)
    ranked = []
    for key in short:
        rows[key]['tentative_would_qualify'] = _eligible(tentative[key])
    for key in focus:
        priority = _temporal(rows[key], observations[key])
        if priority:
            ranked.append((priority, key))
    for rank, (_, key) in enumerate(sorted(ranked, reverse=True), 1):
        rows[key]['temporal_rank'] = rank

    # Reuse the existing bidirectional motion check. Require a unique pairing
    # and no nearby competitor. No track, count, or class is transferred.
    links, incoming = defaultdict(list), Counter()
    for left, tail in tails.items():
        if len(tail) < 3:
            continue
        for right, head in heads.items():
            if len(head) < 3 or not 0 < head[0].us - tail[-1].us <= _MAX_GAP_US:
                continue
            if rows[left]['observed_label'] != rows[right]['observed_label']:
                continue
            audit = _geometry(tail, head)
            if audit is None:
                continue
            peak = max((_iou(p.box, box) for p in (*tail, *head) for other, box in p.neighbors.items()
                        if other not in (left, right)), default=0.)
            if peak < _COMPETING:
                links[left].append((right, dict(audit, competitor_iou=peak)))
                incoming[right] += 1
    for key, pairs in links.items():
        if len(pairs) == 1:
            other, audit = pairs[0]
            if incoming[other] == 1 and (key in short or other in short):
                rows[key].update(fragment_to=other, fragment=audit)


def _timing(key, windows, opportunities):
    count, start, end = opportunities.get(key, (0, 0, 0))
    if key in windows:
        group = 'eligible'
    elif count < _VIEWS:
        group = 'too_few_observations'
    elif end - start < _SPAN:
        group = 'too_short'
    else:
        group = 'insufficient_spacing'
    return dict(timing_group=group, observed_frames=count, observed_span_us=end-start)


def score_coverage(evidence, detector, *, candidate: bool):
    """Run one independent, timed pass over the v5 SavedEvidence recording."""
    started = perf_counter()
    if (evidence.baseline_metadata['policy'] != _PRODUCTION or
            detector.provenance['checkpoint_sha256'] != evidence.baseline_metadata['model']['checkpoint_sha256']):
        raise ValueError('Coverage comparison requires the same v5 model and policy')
    tracks = {t['source_track_id']: t for t in evidence.baseline}
    if not tracks or len(tracks) != len(evidence.baseline):
        raise ValueError('Expected unique saved motor tracks')
    opportunities = {}
    clocks, pts, windows, _ = shadow._first_plan(evidence.trajectory, evidence.source, tracks, _MATCH,
                                                None, opportunities=opportunities)
    if clocks != evidence.clocks:
        raise ValueError('Recording timeline changed')
    first_pts = set(pts)
    queries = _Queries(detector) if candidate else None

    def score(plan, phase, planning=None):
        return shadow._score(media=evidence.media, trajectory=evidence.trajectory, source=evidence.source,
                             run=evidence.run, fingerprint=evidence.fingerprint, clocks=clocks,
                             detector=queries.for_pass(plan) if candidate else detector,
                             selected=plan, targets=plan, phase=phase, progress=None, cancelled=None,
                             revised=True, planning=planning)

    # The v5 policy deliberately plans recovery from v4 observations.
    planning = defaultdict(list)
    first = score(dict.fromkeys(pts, tracks), 'first', planning)
    first_done = perf_counter()
    targets = {}
    for key in windows:
        decision = shadow._decision(key, tracks[key], planning[key])
        if decision['study_class'] == 'UNKNOWN' and decision['reason'] not in shadow._REVIEW_REASONS:
            targets[key] = windows[key]
    original = shadow._recovery_plan(evidence.trajectory, evidence.source, targets, first_pts, planning,
                                     _MATCH, _PRODUCTION['recovery_frame_limit'], None)
    kept, extra, times = original, {}, {}
    if candidate:
        kept, extra, times = _allocate(evidence, tracks, windows, first_pts, first, original)
    plan = {p: kept.get(p, set()) | extra.get(p, set()) for p in sorted(kept.keys() | extra.keys())}
    if len(plan) > len(original) or first_pts.intersection(plan):
        raise ValueError('Coverage plan exceeds the independent recovery budget')
    planned = perf_counter()
    recovery = score(plan, 'recovery') if plan else {}
    scored = perf_counter()

    rows, suggestions = {}, []
    before, after, supplemental = map(_assignments, (original, kept, extra))
    for key, track in sorted(tracks.items()):
        added = {times[p] for p in supplemental[key]}
        supplied = sorted([*first.get(key, ()), *recovery.get(key, ())], key=lambda item: item[0])
        retained = [(stamp, match) for stamp, match in supplied if stamp not in added]
        row = shadow._decision(key, track, retained)
        if any(row[k] != track[k] for k in ('study_class', 'reason')):
            raise ValueError(f'Recomputed v5 decision differs from the receipt on track {key}')
        selected = _independent(stamp for stamp, _ in retained)
        row.update(observed_label=track['observed_label'], proposed_class=row['study_class'], review_only='',
                   method='baseline', baseline_stamps_us=selected, selected_stamps_us=selected,
                   production_recovery_pts=before[key], recovery_pts=after[key], supplemental_pts=supplemental[key],
                   accepted_views=[dict(stamp_us=t, supplemental=t in added, **asdict(m)) for t, m in supplied],
                   temporal={}, temporal_rank=0, temporal_leader='', fragment={}, fragment_to=None,
                   tentative_would_qualify=False, **_timing(key, windows, opportunities))
        if candidate and (offer := _suggest(key, track, row, supplied)):
            label, method, stamps = offer
            row.update(proposed_class=label, review_only=label, method=method, selected_stamps_us=stamps)
            suggestions.append(dict(source_track_id=key, study_class=label, method=method,
                                    supporting_views=len(stamps), support_span_us=stamps[-1]-stamps[0]))
        rows[key] = row
    if candidate:
        if queries.frames.keys() != first_pts | plan.keys():
            raise ValueError('Incomplete decoder evidence')
        _diagnostics(evidence, rows, first_pts, plan, queries.frames)

    def counts(field):
        labels = Counter(r[field] for r in rows.values())
        return {label: labels[label] for label in (*CLASS_ORDER, 'UNKNOWN')}

    summary = dict(policy=POLICY_ID if candidate else _PRODUCTION['policy_id'], review_only=True,
                   tracks=len(tracks), eligible_tracks=len(windows), first_frames=len(first_pts),
                   production_recovery_frames=len(original), recovery_frames=len(plan),
                   released_frames=len(original)-len(kept), added_frames=len(plan)-len(kept),
                   counts=counts('study_class'), proposed_counts=counts('proposed_class'), suggestions=suggestions,
                   timing_groups=dict(Counter(r['timing_group'] for r in rows.values())),
                   temporal_candidates=sum(bool(r['temporal_rank']) for r in rows.values()),
                   fragment_candidates=sum(r['fragment_to'] is not None for r in rows.values()),
                   tentative_timing_candidates=sum(r['tentative_would_qualify'] for r in rows.values()),
                   first_seconds=first_done-started, plan_seconds=planned-first_done,
                   recovery_seconds=scored-planned, decision_seconds=perf_counter()-scored,
                   seconds=perf_counter()-started)
    return list(rows.values()), summary
