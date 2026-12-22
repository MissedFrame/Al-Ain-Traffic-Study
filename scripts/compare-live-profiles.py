"""Compare independent production and candidate replays without assuming shared track IDs."""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from hashlib import file_digest
import json
from pathlib import Path
import runpy
import sys
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'backend/src')]
from traffic_api.live_review_priority import KNOWN, read_evidence


def load_run(session):
    folder = ROOT / 'output/vision/live-replays' / str(UUID(str(session)))
    summary = json.loads((folder/'summary.json').read_bytes())
    if (summary['session'] != folder.name or not summary['test_only'] or summary['limited']
            or summary['mode'] != 'gpu' or summary['final_state'] != 'stopped'
            or summary['storage']['error'] or summary['metrics']['errors']
            or summary['processed'] + summary['replaced'] != summary['source_frames']):
        raise ValueError('Require a complete GPU simulation with a reconciled frame ledger')
    for field, filename in [('events','events.json'), ('observations','observations.ndjson')]:
        with (folder/filename).open('rb') as stream:
            if file_digest(stream, 'sha256').hexdigest() != summary[field+'_sha256']:
                raise ValueError('Replay checksum mismatch for ' + field)
    events = json.loads((folder/'events.json').read_bytes())
    if (Counter(e['last_estimate'] for e in events) != summary['final_event_classes']
            or Counter(e['direction'] for e in events) != summary['passages']):
        raise ValueError('Events differ from summary')
    if 'evidence_sha256' in summary:
        tracks, _ = read_evidence(folder/'uvh-review.ndjson', folder.name, summary['policy_sha256'],
                                  expected_hash=summary['evidence_sha256'])
        for e in events:
            prefix, key = e['track_id'].split(':')
            record = tracks.get((e['epoch'], key))
            if prefix != folder.name or (record or {}).get('study_class', 'UNSAMPLED') != e['last_estimate']:
                raise ValueError('A review track disagrees with the replay')
            if record:
                e['recovery'] = record['recovery_class']
                e['alternative'] = record['candidate_class']
    return summary, events


def match_events(reference, candidate):
    # Never use class or ID to decide which crossings correspond. Reject ambiguous ties.
    options = [[i for i, b in enumerate(candidate) if b['direction'] == a['direction']
                and abs(a['source_seconds']-b['source_seconds']) <= .05
                and abs(a['x']-b['x']) <= .01] for a in reference]
    frequency = Counter(i for indices in options for i in indices)
    paired = set()
    for a, indices in zip(reference, options, strict=True):
        if len(indices) == 1 and frequency[indices[0]] == 1:
            paired.add(indices[0])
            yield a, candidate[indices[0]]
        else:
            yield a, None
    for i, b in enumerate(candidate):
        if i not in paired:
            yield None, b


def stats(summary):
    return dict(session=summary['session'], policy_id=summary.get('policy_id'),
                policy_sha256=summary['policy_sha256'], tracking=summary['tracking'],
                runtime=summary['runtime']['runtime_properties'],
                profile=summary.get('live_profile','standard'), fps=summary['fps'],
                processed=summary['processed'], replaced=summary['replaced'],
                p95_host_ms=summary['p95_decode_to_host_ms'], max_gap_ms=summary['max_gap_ms'],
                coverage_gaps=len(summary['coverage_gaps']), sampled=summary['metrics']['sampled'],
                scored=summary['metrics']['scored'], dropped=summary['metrics']['dropped'],
                p95_decision_ms=summary['class_latency_p95_ms'],
                directions=summary['passages'], classes=summary['final_event_classes'])

def compare(production, candidate, dest):
    left, a = load_run(production)
    right, b = load_run(candidate)
    return summarize_pair(left, a, right, b, dest)


def summarize_pair(left, a, right, b, dest):
    if (left.get('live_profile','standard') != 'standard' or 'evidence_sha256' in left
            or 'evidence_sha256' not in right or any(left[k] != right[k] for k in
                ('line','policy_sha256','source_sha256','clip_seconds','source_frames','preview_hz'))
            or any(left['tracking'][k] != right['tracking'][k] for k in ('divider','continuity','input_size'))):
        raise ValueError('Expected production and candidate on the same feed and counting settings')
    paired = list(match_events(a,b))
    changes = Counter()
    for start, end in paired:
        if start is None or end is None:
            changes['only_production' if end is None else 'only_candidate'] += 1
            continue
        x, y = start['last_estimate'], end['last_estimate']
        if x == y:
            changes['same'] += 1
        elif x in KNOWN and y in KNOWN:
            changes['known_switch'] += 1
        elif y in KNOWN:
            changes['gained'] += 1
        elif x in KNOWN:
            changes['lost'] += 1
        else:
            changes['unresolved_change'] += 1

    result = dict(test_only=True, human_reference=False, clip_seconds=left['clip_seconds'],
                  source_sha256=left['source_sha256'], production=stats(left), candidate=stats(right),
                  paired_changes=changes, review_suggestions=Counter(e['recovery'] for e in b if e.get('recovery')),
                  full_alternative=Counter(e.get('alternative',e['last_estimate']) for e in b),
                  if_all_suggestions_accepted=Counter(e.get('recovery') or e['last_estimate'] for e in b))
    dest.mkdir(parents=True, exist_ok=False)
    with (dest/'paired_events.csv').open('x', newline='', encoding='utf-8-sig') as stream:
        writer = csv.writer(stream)
        fields = ('source_seconds','direction','x','track_id','last_estimate')
        writer.writerow([prefix+k for prefix in ('production_','candidate_') for k in fields]
                        + ['review_only_suggestion','full_alternative'])
        for start, end in paired:
            writer.writerow([(e or {}).get(k) for e in (start,end) for k in fields]
                            + [(end or {}).get('recovery'), (end or {}).get('alternative')])
    (dest/'comparison.json').write_text(json.dumps(result,indent=2), encoding='utf8')
    return result


def run_pair(profile):
    """Run each clip serially in alternating order with its own test store."""
    replay = runpy.run_path(str(ROOT / 'scripts/replay-live-analysis.py'))['replay']
    dest = ROOT / 'output/vision/comparisons' / str(uuid4())
    for seconds, sequence in ((90, ('standard', profile)), (180, (profile, 'standard'))):
        ids = {}
        for name in sequence:
            result = replay(seconds, 'gpu', 10, divider=[.5,.38,.5,1.], continuity=True,
                            preview_hz=10, profile=name)
            ids[name] = result['session']
        summary = compare(ids['standard'], ids[profile], dest / str(seconds))
        print(json.dumps(summary, indent=2), flush=True)
    print(f'Comparison files saved in {dest}', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('production', type=UUID, nargs='?')
    parser.add_argument('candidate', type=UUID, nargs='?')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--run', choices=['review','performance','rectangular'])
    args = parser.parse_args()
    if args.run and not any((args.production, args.candidate, args.output)):
        run_pair(args.run)
    elif not args.run and all((args.production, args.candidate, args.output)):
        print(json.dumps(compare(args.production, args.candidate, args.output),indent=2))
    else:
        parser.error('Use --run PROFILE or PRODUCTION_ID CANDIDATE_ID --output NEW_FOLDER')
