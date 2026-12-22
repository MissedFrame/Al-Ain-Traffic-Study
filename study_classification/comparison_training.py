"""Offline handoff for comparison replays. No training or production writes here."""
from __future__ import annotations

from collections import Counter
import csv
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from dataset_tools.lifecycle import strict_json_object
from dataset_tools.paths import safe_file
from dataset_tools.validation import file_sha256
from training_tools import CLASS_ORDER
from training_tools.review import REVIEW_COLUMNS, select_views


ROOT = Path(__file__).resolve().parents[1]
WORKSHEET = 'blind_review.csv'
OPINIONS = 'local_opinions.csv'
_FAILURES = (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError,
             RuntimeError, RecursionError, csv.Error, subprocess.SubprocessError)


def _selection(replay, clip):
    """Keep the blind sample broad. Only unresolved crossings need local inference."""
    summary_path = safe_file(replay, 'summary.json')
    digest = file_sha256(summary_path)
    summary = strict_json_object(summary_path)
    if (summary['mode'] != 'gpu' or summary['test_only'] is not True
            or summary['limited'] is not False or summary['metrics']['errors']
            or summary['processed'] + summary['replaced'] != summary['source_frames']):
        raise ValueError('Incomplete replay')
    session, ids, views = select_views(replay, clip)
    events_path = safe_file(replay, 'events.json')
    events = json.loads(events_path.read_bytes())
    if (session != summary['session'] or file_sha256(summary_path) != digest
            or file_sha256(events_path) != summary['events_sha256']
            or Counter(e['last_estimate'] for e in events) != summary['final_event_classes']):
        raise ValueError('Crossing ledger changed')
    labels = {}
    for event in events:
        track = int(event['track_id'].split(':')[-1])
        label = event['last_estimate']
        if (track not in ids or label not in (*CLASS_ORDER, 'UNKNOWN', 'UNSAMPLED')
                or labels.setdefault(track, label) != label):
            raise ValueError('Inconsistent crossing labels')
    unresolved = {key for key, label in labels.items() if label not in CLASS_ORDER}
    return session, ids, views, unresolved


def _score(replay, clip, output, run, session, eligible):
    """Use the existing gated CPU scorer in its own environment, never the live worker."""
    model_report = safe_file(run, 'run-report.json')
    model_hash = file_sha256(model_report)
    with TemporaryDirectory(dir=output) as directory:
        queue = Path(directory) / 'queue.csv'
        scored = Path(directory) / 'scored'
        with queue.open('x', newline='', encoding='utf-8') as stream:
            writer = csv.writer(stream)
            writer.writerow(('session_id', 'source_track_id'))
            writer.writerows((session, key) for key in sorted(eligible))
        # The scorer rechecks the source hash, frozen dataset, permissions, held-out
        # calibration and checkpoint. Its diagnostics may include private filenames.
        subprocess.run([
            sys.executable, '-I', '-S', str(ROOT / 'scripts/run-python.py'),
            '--venv', str(ROOT / 'vision-training/.venv'), '--',
            str(ROOT / 'scripts/review-local-classifier.py'),
            '--replay', str(replay.absolute()), '--clip', str(clip.absolute()),
            '--queue', str(queue.absolute()), '--run', str(run.absolute()),
            '--output', str(scored.absolute()),
        ], cwd=ROOT, check=True, timeout=600, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        report = strict_json_object(safe_file(scored, 'local_review.json'))
        if (report['session_id'] != session or report['review_only'] is not True
                or report['run_report_sha256'] != model_hash or file_sha256(model_report) != model_hash
                or report['tracks_scored'] != len(eligible)
                or not 0 <= report['accepted_opinions'] <= len(eligible)):
            raise ValueError('Local review mismatch')
        safe_file(scored, OPINIONS).rename(output / OPINIONS)
        return report['accepted_opinions']


def comparison_training(replay, clip, output, *, run=None):
    """Prepare an owner-only worksheet and optional, separate local opinions.

    The caller supplies a fresh output directory and, optionally, a trusted
    operator-configured run. The returned summary is safe for the dashboard.
    Model outputs never become labels or change a replay.
    """
    result = dict(status='blocked', reason='calibrated_run_required', review_only=True,
                  tracks=0, views=0, unresolved_tracks=0, missing_tracks=0,
                  tracks_scored=0, accepted_opinions=0, worksheet=None, opinions=None)
    try:
        replay, clip, output = map(Path, (replay, clip, output))
        session, ids, views, unresolved = _selection(replay, clip)
        available = {row['source_track_id'] for row in views}
        eligible = available & unresolved
        output.mkdir(parents=True, exist_ok=False)
        with (output / WORKSHEET).open('x', newline='', encoding='utf-8') as stream:
            writer = csv.DictWriter(stream, fieldnames=REVIEW_COLUMNS, extrasaction='ignore')
            writer.writeheader()
            writer.writerows(views)
        result.update(tracks=len(ids), views=len(views), unresolved_tracks=len(unresolved),
                      missing_tracks=len(ids - available), worksheet=WORKSHEET)
    except _FAILURES:
        return dict(result, status='error', reason='worksheet_unavailable')
    if not eligible:
        return dict(result, reason='no_unresolved_views')
    if run is None:
        return result
    if not (ROOT / 'vision-training/.venv/pyvenv.cfg').is_file():
        return dict(result, reason='training_environment_unavailable')
    try:
        accepted = _score(replay, clip, output, Path(run), session, eligible)
    except _FAILURES:
        return dict(result, reason='local_review_unavailable')
    return dict(result, status='scored', reason='review_only', opinions=OPINIONS,
                tracks_scored=len(eligible), accepted_opinions=accepted)
