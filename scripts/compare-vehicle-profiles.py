"""Run two or three isolated live replays followed by shared sealed-recording scoring."""
from __future__ import annotations

from collections import Counter
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import time
from uuid import UUID
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'backend/src')]
from study_classification.comparison_training import comparison_training
from traffic_api.comparison_jobs import sources
from traffic_api.live_review_priority import KNOWN, read_evidence
from traffic_api.python_runtime import environment_python, python_command

LIVE = ROOT/'output/vision/live-replays'
PAIR = runpy.run_path(str(ROOT/'scripts/compare-live-profiles.py'))
REPLAY = runpy.run_path(str(ROOT/'scripts/replay-live-analysis.py'))['replay']


def publish(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=2, allow_nan=False), encoding='utf-8')
    for attempt in range(10):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(.05)


def changes(events):
    counts = Counter()
    for a, b in events:
        if not a or not b:
            counts['only_production' if not b else 'only_candidate'] += 1
            continue
        x, y = (e.get('alternative', e['last_estimate']) for e in (a, b))
        if x == y:
            counts['same'] += 1
        elif x in KNOWN and y in KNOWN:
            counts['known_switch'] += 1
        elif x in KNOWN:
            counts['lost'] += 1
        elif y in KNOWN:
            counts['gained'] += 1
        else:
            counts['unresolved_change'] += 1
    return counts


def validate_profile(summary, *, previous=False):
    from vision.live_uvh import LEGACY_POLICY_ID, POLICY_ID, policy_sha256
    expected = LEGACY_POLICY_ID if previous else POLICY_ID
    if (summary.get('policy_id') != expected or summary['metrics'].get('hz') != 10
            or summary['policy_sha256'] != policy_sha256(10, expected)):
        raise ValueError('Unexpected live matching policy')
    if summary['live_profile'] in ('standard', 'previous'):
        tracker = summary['runtime']['live_tracking_profile']['tracker']
        if ('motorcycle_roi' in tracker or 'evidence_sha256' in summary
                or tracker['bus_truck_continuity']['policy_id'] != 'bus_truck_v2'):
            raise ValueError('Production replay enabled experimental settings')


def previous_report(legs, folder, left, production, full):
    """Compare two official vote streams, allowing only the documented policy difference."""
    summary, events = PAIR['load_run'](legs['previous']['session'])
    validate_profile(summary, previous=True)
    if (summary['live_profile'] != 'previous' or 'evidence_sha256' in summary
            or any(summary[k] != left[k] for k in ('detector_sha256','line','source_sha256',
                                                    'clip_seconds','source_frames','preview_hz'))
            or any(summary['runtime'][k] != left['runtime'][k]
                   for k in ('live_tracking_profile','runtime_properties'))):
        raise ValueError('Previous replay must use the production detector, tracker and source')
    pairs = list(PAIR['match_events'](events, production))
    delta = changes(pairs)
    full_delta = changes(PAIR['match_events'](events, full))
    previous = PAIR['stats'](summary)
    previous.update(paired_changes=delta, paired=len(events)-delta['only_production'],
                    vs_full_changes=full_delta, vs_full_paired=len(events)-full_delta['only_production'],
                    detector_sha256=summary['detector_sha256'], source_frames=summary['source_frames'],
                    elapsed=summary['elapsed'], tracks=summary['tracks'], stage_p95_ms=summary['stage_p95_ms'],
                    review_suggestions={}, started_utc=legs['previous']['started_utc'],
                    wall_seconds=legs['previous']['wall_seconds'])
    dest = folder/'previous'
    dest.mkdir()
    with (dest/'paired_events.csv').open('x', newline='', encoding='utf-8-sig') as stream:
        writer = csv.writer(stream)
        fields = ('source_seconds','direction','x','track_id','last_estimate')
        writer.writerow([prefix+k for prefix in ('previous_','production_') for k in fields])
        for prior, current in pairs:
            writer.writerow([(e or {}).get(k) for e in (prior,current) for k in fields])
    publish(dest/'comparison.json', previous)
    return previous


def apply_evidence(replay, events, tracks, production, folder):
    """Add review opinions only to the comparison copy of the crossing list."""
    from vision.evidence_votes import REVIEW_ID
    from vision.fragment_review import link_fragments

    started = time.perf_counter()
    for record in tracks.values():
        method = record.get('method')
        if (record.get('evidence_profile') != REVIEW_ID or 'adaptive' in record
                or method not in ('baseline', 'truck_consensus', 'span_extension')):
            raise ValueError('Unexpected evidence profile')
        if method == 'baseline':
            if record['candidate_class'] != record['study_class']:
                raise ValueError('Unexpected baseline change')
            continue
        if (record['study_class'] != 'UNKNOWN' or record['candidate_class'] not in KNOWN
                or record['candidate_reason'] != 'consistent_track_votes'
                or record['candidate_supporting_views'] < 3
                or record['candidate_support_span_us'] < 500000
                or record['candidate_supporting_views'] * 3 < record['candidate_independent_views'] * 2
                or record['candidate_supporting_views'] > record['candidate_independent_views']
                or record['truncated']):
            raise ValueError('Invalid review evidence')
        if method == 'truck_consensus':
            if (record['candidate_class'] != 'HV' or not record['consistent_heavy']
                    or record['reason'] != 'conflicting_study_classes'):
                raise ValueError('Invalid truck review')
        elif record['reason'] != 'insufficient_support_span':
            raise ValueError('Invalid timing review')

    links = link_fragments(replay, events, tracks)
    paired = {id(b): a for a,b in PAIR['match_events'](production,events) if b}
    methods = Counter()
    opinions = []
    support = []
    for event in events:
        key = event['track_id']
        record = tracks.get((event['epoch'],key.split(':')[1]))
        method = record['method'] if record else 'unsampled'
        link = links.get(key) if method == 'baseline' else None
        if link:
            if (event['last_estimate'] != 'UNKNOWN' or record['reason'] != 'conflicting_study_classes'
                    or link['study_class'] != 'HV' or link['method'] != 'fragment_link'
                    or link['supporting_views'] < 3 or link['support_span_us'] < 500000
                    or not link['review_only']):
                raise ValueError('Invalid continuation opinion')
            method = 'fragment_link'
            event['alternative'] = link['study_class']
        record = record or {}
        before = event['last_estimate']
        after = event.get('alternative',before)
        prior = paired[id(event)]
        row = dict(seconds=event['source_seconds'], direction=event['direction'], x=event['x'],
                   track_id=key, production_track_id=prior['track_id'] if prior else None,
                   production=prior['last_estimate'] if prior else None, baseline=before, alternative=after,
                   reason=record.get('reason'), method=method, votes=record.get('votes',{}),
                   raw_labels=record.get('raw_labels',{}), successor=link['successor'] if link else None,
                   supporting_views=link['supporting_views'] if link else record.get('candidate_supporting_views'),
                   support_span_us=link['support_span_us'] if link else record.get('candidate_support_span_us'),
                   score=link['score'] if link else record.get('candidate_score'),
                   audit=link['audit'] if link else record.get('audit',{}))
        if after != before:
            if before != 'UNKNOWN' or after not in KNOWN:
                raise ValueError('Review cannot override a known class')
            event['recovery'] = after
            opinions.append({k:v for k,v in row.items() if k not in ('audit','raw_labels','votes')})
            methods[method] += 1
        support.append(row)
    folder.mkdir()
    with (folder/'crossing_support.csv').open('x',newline='',encoding='utf-8-sig') as stream:
        fields = list(support[0]) if support else ['seconds','track_id','baseline','alternative','method']
        writer = csv.DictWriter(stream,fieldnames=fields)
        writer.writeheader()
        for row in support:
            writer.writerow({k:json.dumps(v,sort_keys=True) if isinstance(v,dict) else v for k,v in row.items()})
    publish(folder/'review.json',dict(profile=REVIEW_ID,review_only=True,crossings=support))
    return dict(profile=REVIEW_ID, methods=methods, opinions=opinions,
                postprocess_seconds=round(time.perf_counter()-started,3))


def report(item, legs, folder, *, evidence_review=False):
    dest = folder/'live'
    left, a = PAIR['load_run'](legs['production']['session'])
    right, b = PAIR['load_run'](legs['candidate']['session'])
    validate_profile(left)
    validate_profile(right)
    tracker = right['runtime']['live_tracking_profile']['tracker']
    if left['detector_sha256'] != right['detector_sha256']:
        raise ValueError('Wrong replay detector')
    replay = LIVE/right['session']
    tracks, _ = read_evidence(replay/'uvh-review.ndjson', right['session'], right['policy_sha256'],
                              expected_hash=right['evidence_sha256'])
    if evidence_review:
        if (right['live_profile'] != 'evidence_review' or 'motorcycle_roi' in tracker
                or any(left['runtime'][k] != right['runtime'][k]
                       for k in ('live_tracking_profile','runtime_properties'))):
            raise ValueError('Evidence review requires the production tracker and detector settings')
        review = apply_evidence(replay,b,tracks,a,folder/'review')
    elif (right['live_profile'] != 'comparison' or 'motorcycle_roi' not in tracker
            or tracker['bus_truck_continuity']['policy_id'] != 'experimental_heavy_v3'):
        raise ValueError('Wrong replay profile')
    stats = PAIR['summarize_pair'](left,a,right,b,dest)
    for key, summary in [('production', left), ('candidate', right)]:
        stats[key].update({k:summary[k] for k in ('tracks','source_frames','class_counts','elapsed',
                           'stage_p95_ms','first_class_p95_ms','detector_sha256')})
        stats[key].update(nearby_pairs=len(summary['nearby_pairs']),
                          direction_reversals=len(summary['opposite_direction_ids']),
                          wall_seconds=legs[key]['wall_seconds'])
    stats['tracker_changes'] = stats.pop('paired_changes')
    stats['paired_changes'] = delta = changes(PAIR['match_events'](a,b))
    stats['paired'] = len(a) - delta['only_production']
    stats['label'] = item['label']
    stats['execution_order'] = list(legs)
    for name in ('production', 'candidate'):
        if 'started_utc' in legs[name]:
            stats[name]['started_utc'] = legs[name]['started_utc']
    if 'previous' in legs:
        stats['previous'] = previous_report(legs, folder, left, a, b)
    stats['tracker_profile'] = right['runtime']['live_tracking_profile']
    if evidence_review:
        from vision.frame_comparison import frame_comparison
        review['frame_comparison'] = frame_comparison(left, right, LIVE)
        review['selection'] = right['review_selection']
        stats.update(evidence_review=review,roi={})
    else:
        adaptive_report(dest, replay, b, tracks, stats)
    publish(dest/'comparison.json', stats)
    run = os.environ.get('ALAIN_COMPARISON_TRAINING_RUN')
    stats['training'] = comparison_training(replay, item['path'], folder/'training', run=run or None)
    return stats


def adaptive_report(dest, replay, b, tracks, stats):
    view_fields = ('matched_views','selected_views','changed_views','near_line_views',
                   'disagreement_views','supporting_changes','query_recovered_matches')
    totals, query = Counter(), Counter()
    fields = ('track_id','decision_frame_id','decision_supporting_views','decision_score',
              'study_class','reason','independent_views','supporting_views','support_span_us','score','candidate_class',
              'candidate_reason','candidate_independent_views','candidate_supporting_views',
              'candidate_support_span_us','candidate_score','recovery_class')
    with (dest/'crossing_support.csv').open('x', newline='', encoding='utf-8-sig') as stream:
        writer = csv.writer(stream)
        writer.writerow(['source_seconds','direction','class_at_confirmation',*fields,'query_only_class',*view_fields])
        for event in b:
            record = tracks.get((event['epoch'],event['track_id'].split(':')[1]))
            if record:
                adaptive = record['adaptive']
                totals.update({k:adaptive[k] for k in view_fields})
                label = adaptive['query_only_class']
            else:
                record = dict(track_id=event['track_id'], study_class='UNSAMPLED', candidate_class='UNSAMPLED')
                adaptive, label = {}, 'UNSAMPLED'
            query[label] += 1
            writer.writerow([event['source_seconds'],event['direction'],event['class_at_confirmation'],
                             *[record.get(k) for k in fields],
                             label,*[adaptive.get(k) for k in view_fields]])
    stats.update(views=totals, query_only=query)
    roi = Counter()
    with (replay/'observations.ndjson').open(encoding='utf-8') as stream:
        for line in stream:
            frame = json.loads(line)
            if frame['type'] == 'frame':
                roi.update(frame['motorcycle_roi'])
    stats['roi'] = roi


def recorded(folder, source, digest, *, evidence_review=False):
    out = folder/'recording'
    cmd = python_command(environment_python(ROOT/'.toolchain/uvh26/.venv'),
                         [str(ROOT/'scripts/compare-recording-uvh.py'), '--run-id', source['run'],
                          '--output', str(out)] + (['--evidence-review'] if evidence_review else []))
    subprocess.run(cmd, cwd=ROOT, check=True, timeout=1800)
    data = json.loads((out/'summary.json').read_bytes())
    if (bool(data.get('evidence_review')) != evidence_review or data['source_sha256'] != digest or data['run_id'] != source['run']
            or not data['review_only'] or any(sum(data[k].values()) != data['tracks']
                                             for k in ('baseline','previous','alternative','saved'))):
        raise ValueError('Saved comparison does not match the replay')
    return data


def run(directory, source, *, include_previous=False, evidence_review=False):
    available = sources(ROOT)
    keys = ['90','180'] if source == 'both' else [source]
    clips = []
    results = dict(source=source, test_only=True, human_reference=False, clips=clips,
                   include_previous=include_previous, evidence_review=evidence_review)
    profiles = ['previous','production','candidate'] if include_previous else ['production','candidate']
    total = len(profiles)*sum(available[k]['seconds'] for k in keys)
    completed = 0
    def update(stage, position=0):
        publish(directory/'progress.json', dict(results, stage=stage,
                progress=round(90*(completed + position)/total, 1)))

    sessions = {}
    for i, key in enumerate(keys):
        item = available[key]
        folder = directory/key
        folder.mkdir()
        sessions[key] = legs = {}
        order = profiles[::-1] if i % 2 else profiles
        for name in order:
            comparison = name == 'candidate'
            label = {'production':'revised production','previous':'previous production','candidate':'evidence review' if evidence_review else 'full comparison'}
            stage = item['label'] + ' · ' + label[name]
            update(stage + ' · starting workers')
            started_utc = datetime.now(timezone.utc).isoformat()
            started = time.perf_counter()
            summary = REPLAY(item['seconds'], 'gpu', 10, continuity=True, preview_hz=10,
                             divider=[.5,.38,.5,1.] if item['demo'] else None,
                             profile='review' if comparison else 'standard', comparison=comparison and not evidence_review,
                             evidence_review=comparison and evidence_review,
                             previous=name == 'previous',
                             source_file=item['path'], source_frames=item['frames'],
                             progress=lambda pts,n: update(f'{stage} · {pts:.0f} s · {n} processed', pts))
            if not item['demo'] and summary['source_sha256'] != item['digest']:
                raise ValueError('Saved source checksum mismatch')
            completed += item['seconds']
            legs[name] = dict(session=summary['session'], started_utc=started_utc,
                              wall_seconds=round(time.perf_counter()-started, 3))
            publish(directory/'sessions.json', sessions)
        update(item['label'] + ' · reconciling evidence')
        clips.append(report(item, legs, folder, evidence_review=evidence_review))
    for key, clip in zip(keys, clips, strict=True):
        matched = [v for v in available.values() if v.get('digest') == clip['source_sha256']]
        if not matched:
            continue
        target = available[key] if not available[key]['demo'] else max(matched, key=lambda m:m['version'])
        update(clip['label'] + ' · scoring saved tracks')
        try:
            clip['recording'] = recorded(directory/key, target, clip['source_sha256'], evidence_review=evidence_review)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
            print('Recording review failed', repr(exc), flush=True)
            clip['recording'] = dict(error='Saved-track review unavailable. Inspect the local job log.')
    results.update(complete=True, progress=100)
    with ZipFile(directory/'evidence.zip','x',compression=ZIP_DEFLATED) as archive:
        archive.writestr('result.json', json.dumps(results,indent=2,allow_nan=False))
        for key, clip in zip(keys,clips,strict=True):
            for rel in ('live/paired_events.csv','live/crossing_support.csv','previous/paired_events.csv',
                        'previous/comparison.json','review/review.json','review/crossing_support.csv',
                        'training/blind_review.csv',
                        'training/local_opinions.csv','recording/tracks.csv','recording/summary.json'):
                if rel.startswith('recording/') and 'tracks' not in clip.get('recording',{}):
                    continue
                path = directory/key/rel
                if path.is_file() and path.resolve() == path:
                    archive.write(path, f'{key}/{rel}')
    publish(directory/'result.json', results)


if __name__ == '__main__':
    job = ROOT/'output/vision/profile-comparisons'/str(UUID(sys.argv[1]))
    if job.resolve() != job or not job.is_dir() or (job/'result.json').exists():
        raise ValueError('Expected a new dashboard job')
    try:
        if sys.argv[3:] not in ([], ['--include-previous'], ['--evidence-review'],
                               ['--include-previous','--evidence-review']):
            raise ValueError('Unexpected comparison options')
        run(job, sys.argv[2], include_previous='--include-previous' in sys.argv[3:],
            evidence_review='--evidence-review' in sys.argv[3:])
    except Exception:
        publish(job/'progress.json', dict(message='Comparison incomplete. Check GPU availability, clip integrity and the local run.log.'))
        raise
