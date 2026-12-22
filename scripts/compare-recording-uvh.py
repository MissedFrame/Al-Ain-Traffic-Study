"""Replay a sealed UVH recording with review-only query and temporal alternatives."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import json
import os
from pathlib import Path
import runpy
import sys
from time import perf_counter
from uuid import UUID


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from study_classification import CLASS_ORDER, recording_visual_classification as pilot
from study_classification import uvh26_shadow as shadow, visual_pilot_crops as crops
from study_classification.live_uvh_lock import gpu_reservation
from study_classification.recording_uvh26 import UVH26_MODEL, _detector
from study_classification.uvh26_matching import match_frame, matching_policy
from vision.live_uvh_review import FAMILY_FLAGS, MIN_MARGIN, MIN_WINNER, compare_queries
from vision.uvh_view_selection import SELECTION_POLICY, SEPARATION, select_views, summarize, view


BENCHMARK = runpy.run_path(str(ROOT / 'scripts/benchmark-uvh26.py'))
CLASSES = (*CLASS_ORDER, 'UNKNOWN')


def load_recording(root, run_id):
    if str(UUID(run_id)) != run_id:
        raise ValueError('Expected a canonical run UUID')
    report = root / 'data/studio/data/recording-reports' / run_id
    run = root / 'data/studio/runs' / run_id
    receipts = [name for name in (pilot.UVH26_RECEIPT_NAME, pilot.UVH26_QUERY_RECEIPT_NAME,
                                  pilot.UVH26_REVISED_RECEIPT_NAME)
                if os.path.lexists(report / name)]
    if len(receipts) != 1:
        raise ValueError('Expected exactly one saved v3, v4 or v5 UVH-26 receipt')
    return BENCHMARK['load_evidence'](run, report, shadow=True,
                                      query_aware=receipts[0] != pilot.UVH26_RECEIPT_NAME,
                                      revised=receipts[0] == pilot.UVH26_REVISED_RECEIPT_NAME)


def _score(evidence, detector, plan, tracks, baseline, revised, *,
           candidate_plan=None, candidate=None, heavy=None):
    """Score the union once. Keep votes strictly within each plan's track assignments."""
    import numpy as np

    selected = set(plan).union(candidate_plan or {})
    if not selected:
        return 0.
    source = evidence.source
    width, height = source['source_width'], source['source_height']
    batch = max(1, min(8, pilot.SCORE_BATCH_PIXELS // (width * height)))
    pending, images = [], []
    detector_seconds = 0.

    def flush():
        nonlocal detector_seconds
        if not images:
            return
        started = perf_counter()
        predictions = detector.predict_query_evidence(images)
        detector_seconds += perf_counter() - started
        for (pts, stamp, objects), queries in zip(pending, predictions, strict=True):
            boxes = shadow._observed_boxes(objects)
            original, alternate, changes = compare_queries(queries)
            matched = match_frame(boxes, original)
            trial = match_frame(boxes, alternate) if changes else matched
            for key, label, box, confirmed, detected in objects:
                production = key in plan.get(pts, ())
                review = candidate_plan is not None and key in candidate_plan.get(pts, ())
                if not confirmed or not detected or not (production or review):
                    continue
                if heavy is not None and (candidate_plan is None or review) and label not in ('truck', 'bus'):
                    heavy.discard(key)
                if production and key in matched:
                    baseline[key].append((stamp, matched[key]))
                if key in trial:
                    sample = view(stamp, trial[key], box, width, height, label != tracks[key]['observed_label'])
                    if production:
                        revised[key].append(sample)
                    if review:
                        candidate[key].append(sample)
        pending.clear()
        images.clear()

    with closing(crops._projection_frames(evidence.trajectory, source, None)) as frames:
        def visit(pts, image):
            selected.remove(pts)
            for current, stamp, _, objects in frames:
                if current == pts:
                    pending.append((pts, stamp, objects))
                    images.append(np.asarray(image))
                    if len(images) >= batch:
                        flush()
                    return
                if current > pts:
                    break
            raise ValueError('Decoded native PTS missing from sealed trajectory')

        wanted = {pts: (pts,) for pts in sorted(selected)}
        crops._visit_native_crops(evidence.media, wanted, evidence.clocks, evidence.run, source,
                                  evidence.fingerprint, visit)
        for _ in frames:
            pass  # Complete verification of trajectory bytes even on a sparse plan.
    flush()
    if selected:
        raise ValueError('Native decoder did not visit every planned comparison frame')
    return detector_seconds


def _independent(observations):
    selected = []
    for stamp, match in sorted(observations, key=lambda pair: pair[0]):
        if not selected or stamp - selected[-1][0] >= SEPARATION:
            selected.append((stamp, match))
    return selected


def _row(track, observations, revised, eligible, *, review=None, candidate=None):
    label = track['observed_label']
    previous = summarize(_independent(observations), label)
    views = sorted(revised, key=lambda v: v.stamp)
    original = _independent((v.stamp, v.match) for v in views)
    baseline = summarize(original, label)
    if review is None:
        selected = select_views(views)
        alternative = summarize([(v.stamp, v.match) for v in selected], label)
    else:
        chosen = set(review['selected_stamps'])
        selected = [v for v in candidate if v.stamp in chosen]
        alternative = review
    before, after = baseline['study_class'], alternative['study_class']
    existing = dict(original)
    changed = sum(v.match.study_class == after and existing.get(v.stamp) != v.match
                  for v in selected)
    # The saved classification can be from an older policy. Never suggest
    # replacing a known class or bypass a family disagreement in either path.
    if review is not None:
        from study_classification.recording_evidence_review import proposal_guard
        guard = proposal_guard(track, baseline, previous, review, changed, family_flags=FAMILY_FLAGS)
        if guard:
            alternative = baseline
        offer = not guard and before != after
    else:
        offer = (before == track['study_class'] == 'UNKNOWN' and after != 'UNKNOWN' and changed > 0
                 and previous['study_class'] in ('UNKNOWN', after)
                 and all(row['reason'] not in FAMILY_FLAGS for row in (track, baseline, previous)))
    row = dict(source_track_id=track['source_track_id'], track_id=track['track_id'],
               observed_label=label, eligible=eligible, saved=track['study_class'],
               saved_reason=track['reason'], baseline=before, alternative=alternative['study_class'],
               previous=previous['study_class'], supporting_changes=changed,
               review_only=after if offer else '')
    results = [('previous', previous), ('baseline', baseline), ('alternative', alternative)]
    if review is not None:
        row.update(standalone=after, guard=guard, standalone_supporting_changes=changed)
        if guard:
            row['supporting_changes'] = 0
        results.append(('standalone', review))
    for name, result in results:
        for key in ('reason', 'independent_views', 'supporting_views', 'support_span_us', 'score'):
            row[f'{name}_{key}'] = result[key]
    return row


def _assignments(plan):
    assigned = defaultdict(list)
    for pts, keys in sorted(plan.items()):
        for key in keys:
            assigned[key].append(pts)
    return assigned


def _review_rows(tracks, windows, observations, revised, candidate, first_results, heavy, recovery, extra):
    from study_classification.recording_evidence_review import opinion

    old, new = _assignments(recovery), _assignments(extra)
    rows = []
    for key, track in sorted(tracks.items()):
        first = first_results[key]
        result = opinion(candidate[key], track['observed_label'], key in heavy) if key in new else first
        row = _row(track, observations[key], revised[key], key in windows, review=result, candidate=candidate[key])
        method = result['method']
        if method == 'baseline' and first['study_class'] == 'UNKNOWN' and result['study_class'] != 'UNKNOWN':
            method = 'revised_recovery'
        row.update(method='baseline' if row['guard'] else method, standalone_method=method,
                   first_class=first['study_class'], first_reason=first['reason'],
                   first_method=first['method'], consistent_heavy=key in heavy,
                   production_recovery_frames=len(old[key]), candidate_recovery_frames=len(new[key]),
                   production_recovery_pts=json.dumps(old[key]), candidate_recovery_pts=json.dumps(new[key]),
                   audit=json.dumps(result['audit'], sort_keys=True))
        rows.append(row)
    return rows


def compare(evidence, detector, *, evidence_review=False):
    tracks = {t['source_track_id']: t for t in evidence.baseline}
    matching = matching_policy()
    trajectory, source = evidence.trajectory, evidence.source
    opportunities = {} if evidence_review else None
    clocks, first, windows, _ = shadow._first_plan(trajectory, source, tracks, matching, None,
                                                  opportunities=opportunities)
    if clocks != evidence.clocks:
        raise ValueError('Recording timeline changed')
    observations, revised = defaultdict(list), defaultdict(list)
    heavy = {k for k, t in tracks.items() if t['observed_label'] in ('truck', 'bus')} if evidence_review else None
    print(f'Scoring {len(first)} frames for {len(tracks)} saved tracks', flush=True)
    start = perf_counter()
    first_detector = _score(evidence, detector, dict.fromkeys(first, tracks), tracks, observations, revised,
                            heavy=heavy)
    first_done = perf_counter()
    targets = {}
    for key, track in tracks.items():
        first_pass = shadow._decision(key, track, observations[key])
        if (key in windows and first_pass['study_class'] == 'UNKNOWN'
                and first_pass['reason'] not in FAMILY_FLAGS):
            targets[key] = windows[key]
    policy = shadow.query_aware_policy(production=True, revised=True)
    recovery = shadow._recovery_plan(trajectory, source, targets, set(first), observations,
                                     matching, policy['recovery_frame_limit'], None)
    production_planned = perf_counter()
    extra, candidate = {}, None
    if evidence_review:
        from study_classification import recording_evidence_review as review

        candidate = {k: list(revised[k]) for k in tracks}
        first_results = {k: review.opinion(candidate[k], t['observed_label'], k in heavy)
                         for k, t in tracks.items()}
        unresolved = {k: r for k, r in first_results.items()
                      if k in windows and r['study_class'] == 'UNKNOWN' and r['reason'] not in FAMILY_FLAGS}
        extra = review.recovery_plan(evidence, windows, set(first), unresolved, candidate, len(recovery))
    planned = perf_counter()
    union = recovery.keys() | extra.keys()
    print(f'Scoring {len(union)} shared recovery frames', flush=True)
    recovery_detector = _score(evidence, detector, recovery, tracks, observations, revised,
                               candidate_plan=extra, candidate=candidate, heavy=heavy)
    scored = perf_counter()
    if evidence_review:
        rows = _review_rows(tracks, windows, observations, revised, candidate, first_results, heavy, recovery, extra)
        for row in rows:
            count, start_us, end_us = opportunities.get(row['source_track_id'], (0, 0, 0))
            if row['eligible']:
                group = 'eligible'
            elif count < matching['min_supporting_views']:
                group = 'too_few_observations'
            elif end_us - start_us < matching['min_support_span_us']:
                group = 'too_short'
            else:
                group = 'insufficient_spacing'
            row.update(timing_group=group, observed_frames=count, observed_span_us=end_us-start_us)
    else:
        rows = [_row(track, observations[key], revised[key], key in windows)
                for key, track in sorted(tracks.items())]

    def counts(field):
        result = Counter(row[field] for row in rows)
        return {k: result[k] for k in CLASSES}

    summary = dict(schema_version=2, review_only=True, run_id=evidence.run['run_id'],
                   source_sha256=evidence.run['input_sha256'], saved_receipt_sha256=evidence.baseline_digest,
                   saved_policy=evidence.baseline_metadata['policy']['policy_id'],
                   baseline_policy=policy, selection_policy=SELECTION_POLICY, model=UVH26_MODEL,
                   min_winner=MIN_WINNER, min_margin=MIN_MARGIN,
                   tracks=len(rows), eligible_tracks=len(windows), first_frames=len(first),
                   recovery_frames=len(recovery), saved=counts('saved'), baseline=counts('baseline'),
                   alternative=counts('alternative'), previous=counts('previous'),
                   previous_policy=shadow.query_aware_policy(production=True),
                   suggestions={k: v for k, v in counts('review_only').items() if k != 'UNKNOWN'},
                   baseline_differences=sum(r['saved'] != r['baseline'] for r in rows),
                   withdrawals=sum(r['baseline'] != 'UNKNOWN' and r['alternative'] == 'UNKNOWN' for r in rows),
                   switched=sum('UNKNOWN' not in (r['baseline'], r['alternative'])
                                and r['baseline'] != r['alternative'] for r in rows))
    if evidence_review:
        shared = len(recovery.keys() & extra.keys())
        gains = [r for r in rows if r['baseline'] == 'UNKNOWN' and r['alternative'] != 'UNKNOWN']
        guards = Counter(r['guard'] for r in rows if r['guard'])
        summary.update(schema_version=3, evidence_review=True, selection_policy=review.POLICY_ID,
                       standalone=counts('standalone'), guarded=sum(guards.values()), guards=dict(guards),
                       standalone_gained=sum(r['baseline'] == 'UNKNOWN' and r['standalone'] != 'UNKNOWN'
                                             for r in rows),
                       standalone_withdrawals=guards['withdrawal'], standalone_switched=guards['class_switch'],
                       timing_groups=dict(Counter(r['timing_group'] for r in rows)),
                       eligible_unknowns={field: sum(r['eligible'] and r[field] == 'UNKNOWN' for r in rows)
                                          for field in ('baseline', 'alternative')},
                       methods=dict(Counter(r['method'] for r in rows)),
                       gains_by_method=dict(Counter(r['method'] for r in gains)), gained=len(gains),
                       production_targets=len(targets), candidate_targets=len(unresolved),
                       production_recovery_tracks=len(_assignments(recovery)),
                       candidate_recovery_tracks=len(_assignments(extra)), candidate_recovery_frames=len(extra),
                       shared_recovery_frames=shared, production_only_frames=len(recovery)-shared,
                       candidate_only_frames=len(extra)-shared, scored_frames=len(first)+len(union),
                       production_frames=len(first)+len(recovery), candidate_frames=len(first)+len(extra),
                       shared_frames=len(first)+shared, timing_scope='shared_comparison_seconds',
                       detector_seconds=round(first_detector+recovery_detector, 6),
                       timing={k: round(v, 6) for k, v in dict(
                           first_pass=first_done-start, production_plan=production_planned-first_done,
                           candidate_plan=planned-production_planned, recovery_union=scored-planned,
                           decisions=perf_counter()-scored).items()})
    return rows, summary


def destination(root, output):
    base = root / 'output/vision'
    path = output.absolute()
    if path.resolve() != path or not path.is_relative_to(base) or path == base or os.path.lexists(path):
        raise ValueError('Expected a new local output directory below output/vision')
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--evidence-review', action='store_true',
                        help='Review revised recovery, endpoint support and truck consensus on frozen tracks')
    args = parser.parse_args()
    target = destination(ROOT, args.output)
    start = perf_counter()
    evidence = load_recording(ROOT, args.run_id)
    with gpu_reservation(ROOT):
        rows, summary = compare(evidence, _detector(ROOT, 'cuda', None), evidence_review=args.evidence_review)
    summary['seconds'] = round(perf_counter()-start, 3)
    BENCHMARK['_publish_results'](target, tuple(rows[0]), rows, summary)
    print(json.dumps(summary['suggestions']), flush=True)


if __name__ == '__main__':
    main()
