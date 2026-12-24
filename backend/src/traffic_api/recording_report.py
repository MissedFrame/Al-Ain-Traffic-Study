"""Freeze and export the evidence already saved for an imported recording."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from contextlib import closing, nullcontext
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import RLock
from uuid import UUID
from xml.sax.saxutils import escape

from sqlalchemy import func, select, text

from study_tools.prototype_reports import prototype_cell_encode
from traffic_api.models import AnalysisSession, ModelVersion, OperatorReview, VehicleTrack
from traffic_api.recording_measurements import (RecordingMeasurementCancelled, _MAX_LINE, _file_identity, _handle_signature,
    _owned_directory, _projection, _receipt, _uncancelled, _verify_closed)
from traffic_api.reporting_schemes import reporting_schemes


MOTOR_LABELS = ('car', 'motorcycle', 'bus', 'truck')
STUDY_CLASSES = ('LV', 'MV', 'HV', 'MC')
AUTOMATIC_CLASSES = (*STUDY_CLASSES, 'UNKNOWN')
MINUTE_US = 60_000_000
OBSERVED_FACTS_MODE = 'observed_v1'
TRACK_FACT_COLUMNS = ('track_id', 'source_track_id', 'observed_label', 'first_seen_us', 'last_seen_us',
                      'first_frame_id', 'last_frame_id', 'observation_count', 'carry_in')
TRACK_COLUMNS = (*TRACK_FACT_COLUMNS, 'review_status', 'study_class', 'review_revision', 'review_origin')
INTERVAL_COLUMNS = ('start_us', 'end_us', 'track_starts', 'motor_vehicle_track_starts')
EVENT_COLUMNS = ('kind', 'line_or_route', 'direction', 'elapsed_us', 'track_id', 'source_track_id', 'study_class',
                 'frame_before', 'frame_after', 'from_approach', 'to_approach', 'exit_elapsed_us',
                 'exit_frame_before', 'exit_frame_after', 'occurrence_index', 'speed_kmh', 'gate_a_us', 'gate_b_us',
                 'measurement_id', 'measurement_status', 'timing_bounds')
COVERAGE_COLUMNS = ('start_us', 'end_us', 'observed_us', 'status')
TARGET_COLUMNS = ('line_or_route', 'direction')
MEASUREMENT_GROUPS = (('passages', 'passage'), ('turns', 'turn'), ('speeds', 'speed'))
CLASS_COUNT_COLUMNS = ('kind', *TARGET_COLUMNS, 'status', *STUDY_CLASSES, 'unclassified')
MINUTE_COLUMNS = ('interval_start_us', 'interval_end_us', 'interval_start_elapsed', 'kind', *TARGET_COLUMNS,
                  'study_class', 'count', 'coverage')
TURNS = ('left', 'through', 'right')
STUDY_CLASS_SOURCE = 'Latest operator decision per track. Unresolved and unreviewed tracks have no study class.'
AUTOMATIC_CLASS_SCOPE = ('Pilot counts apply to selected motor-vehicle tracks. '
                         'Operator assignments and detector labels are reported separately.')
AUTOMATIC_UNKNOWN = 'UNKNOWN counts tracks for which the pilot did not assign a study class.'
AUTOMATIC_UNAVAILABLE = 'No verified pilot classification is available for this selection.'
REPORTING_CLASS_COLUMNS = ('scheme', 'column_kind', 'code', 'label', 'count', 'question_id')


class RecordingReportError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _utc(value):
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    # SQLite fixture columns lack timezone metadata; production columns are timestamptz.
    return stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _microseconds(delta):
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False,
                      separators=(',', ':')).encode('ascii')


def _digest(value):
    # Keep the published canonical byte stream without materializing a second
    # full copy of all observations alongside the report and workbook.
    checksum = hashlib.sha256()
    encoder = json.JSONEncoder(sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(',', ':'))
    for part in encoder.iterencode(value):
        checksum.update(part.encode('ascii'))
    return checksum.hexdigest()


def _readonly_index_uri(database):
    uri = database.as_uri()
    if database.drive and uri.startswith('file:///'):
        # The Windows Studio guard validates the drive-rooted URL path.
        uri = 'file:' + uri.removeprefix('file:///')
    return uri + '?mode=ro&immutable=1'


class ObservedRecordingFacts:
    """Sealed native-frame index for one immutable analyzed recording."""

    def __init__(self):
        self.lock = RLock()
        self.verified = None

    def select(self, directory, cache, run, reference_tracks, scope, *, cancelled=None):
        try:
            with self.lock:
                _uncancelled(cancelled)
                _owned_directory(directory)
                cache.mkdir(exist_ok=True)
                _owned_directory(cache)
                status, ready, tracks, receipts = _verify_closed(directory, run, reference_tracks)
                compact, source = _projection(directory, cache, status, ready, tracks, receipts, cancelled)
                binding = {'mode': OBSERVED_FACTS_MODE, 'projection_id': compact.stem,
                           'trajectory_sha256': source['trajectory_sha256'], **receipts}
                path = cache.parent / 'observed-facts-v1'
                if not path.exists():
                    self._publish(path, compact, source, tracks, binding, cancelled)
                _owned_directory(path)
                receipt, receipt_sha = _receipt(path / 'receipt.json')
                if receipt['binding'] != binding:
                    raise ValueError('Observed facts do not match the sealed analysis')
                database = path / 'index.sqlite3'
                signature = _file_identity(database)
                bounds = (scope['start_us'], scope['end_us'])
                with database.open('rb') as stream:
                    handle = _handle_signature(stream, signature)
                    verification = (database, signature, handle, receipt_sha)
                    if self.verified != verification:
                        hasher = hashlib.sha256()
                        while block := stream.read(1024 * 1024):
                            _uncancelled(cancelled)
                            hasher.update(block)
                        if hasher.hexdigest() != receipt['index_sha256']:
                            raise ValueError('Observed facts failed their immutable index receipt')
                    with closing(sqlite3.connect(_readonly_index_uri(database), uri=True)) as index:
                        total_tracks = index.execute('SELECT COUNT(*) FROM first_hits').fetchone()[0]
                        observed_frames = index.execute(
                            'SELECT COUNT(*) FROM frames WHERE elapsed_us >= ? AND elapsed_us < ?', bounds
                        ).fetchone()[0]
                        members = dict(index.execute(
                            'SELECT first_hits.source_id, first_hits.elapsed_us FROM first_hits JOIN '
                            '(SELECT DISTINCT source_id FROM hits WHERE elapsed_us >= ? AND elapsed_us < ?) AS selected '
                            'ON selected.source_id = first_hits.source_id ORDER BY first_hits.source_id', bounds))
                    if _handle_signature(stream, signature) != handle or _file_identity(database) != signature:
                        raise ValueError('Observed facts changed during selection')
                    self.verified = verification
                return {'observed_frames': observed_frames, 'first_hits': members, 'total_tracks': total_tracks,
                        'index_receipt_sha256': receipt_sha,
                        'classification_evidence': {'projection_id': compact.stem,
                            'trajectory_sha256': source['trajectory_sha256'], 'raw_log_sha256': source['raw_log_sha256']}}
        except RecordingMeasurementCancelled:
            raise
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as error:
            raise RecordingReportError('recording_report_observed_facts_unavailable') from error

    @staticmethod
    def _publish(path, compact, source, tracks, binding, cancelled):
        with TemporaryDirectory(dir=path.parent) as temporary:
            staging = Path(temporary) / 'facts'
            staging.mkdir()
            database = staging / 'index.sqlite3'
            with closing(sqlite3.connect(database)) as index, index:
                index.executescript("""
                    CREATE TABLE frames (frame_id INTEGER PRIMARY KEY, elapsed_us INTEGER NOT NULL);
                    CREATE TABLE hits (
                        elapsed_us INTEGER NOT NULL, source_id INTEGER NOT NULL,
                        PRIMARY KEY (elapsed_us, source_id)
                    ) WITHOUT ROWID;
                    CREATE TABLE first_hits (source_id INTEGER PRIMARY KEY, elapsed_us INTEGER NOT NULL);
                    """)
                signature = _file_identity(compact)
                if signature[2] != source['trajectory_bytes']:
                    raise ValueError('Compact trajectory size changed')
                checksum = hashlib.sha256()
                frames = 0
                last_elapsed = -1
                first_hits = {}
                rate_num = source['time_base_num'] * 1_000_000
                rate_den = source['time_base_den']
                with compact.open('rb') as stream:
                    handle = _handle_signature(stream, signature)
                    while data := stream.readline(_MAX_LINE + 1):
                        _uncancelled(cancelled)
                        if len(data) > _MAX_LINE or not data.endswith(b'\n') or frames >= source['frames']:
                            raise ValueError('Compact trajectory exceeds its sealed framing')
                        checksum.update(data)
                        pts, elapsed, _, objects = json.loads(data)
                        if type(elapsed) is not int or elapsed <= last_elapsed:
                            raise ValueError('Compact trajectory has invalid elapsed time')
                        # Integer trim bounds compare exactly to the mathematical floor of native elapsed time.
                        native_elapsed = ((pts - source['first_pts']) * rate_num) // rate_den
                        members = [source_id for source_id, _, _, confirmed, observed in objects
                                   if source_id in tracks and confirmed is True and observed is True]
                        index.execute('INSERT INTO frames VALUES (?, ?)', (frames + 1, native_elapsed))
                        index.executemany('INSERT OR IGNORE INTO hits VALUES (?, ?)',
                                          ((native_elapsed, member) for member in members))
                        for member in members:
                            first_hits.setdefault(member, native_elapsed)
                        frames += 1
                        last_elapsed = elapsed
                    if _handle_signature(stream, signature) != handle:
                        raise ValueError('Compact trajectory changed during indexing')
                if (frames != source['frames'] or last_elapsed != source['last_elapsed_us']
                        or _file_identity(compact) != signature
                        or checksum.hexdigest() != source['trajectory_sha256']):
                    raise ValueError('Observed facts do not reconcile to the sealed trajectory')
                index.executemany('INSERT INTO first_hits VALUES (?, ?)', first_hits.items())
                index.execute('CREATE INDEX frames_elapsed ON frames (elapsed_us)')
            with database.open('rb+') as stream:
                os.fsync(stream.fileno())
                index_sha = hashlib.file_digest(stream, 'sha256').hexdigest()
            with (staging / 'receipt.json').open('xb') as stream:
                stream.write(_json({'binding': binding, 'index_sha256': index_sha}))
                stream.flush()
                os.fsync(stream.fileno())
            try:
                staging.rename(path)
            except OSError:
                if not path.is_dir():
                    raise


def _elapsed(value):
    seconds, micros = divmod(value, 1_000_000)
    minutes, seconds = divmod(seconds, 60)
    return f'{minutes:02d}:{seconds:02d}.{micros // 1000:03d}'


def _report_scope(run, start_us, end_us):
    if (not str(run.get('input_id', '')).startswith('import-') or
            run.get('state') not in ('completed', 'stopped') or run.get('drain_state') != 'drained' or
            run.get('journal_pending') != 0 or not run.get('observed_start') or not run.get('observed_end') or
            type(run.get('accepted_frames')) is not int or run['accepted_frames'] <= 0 or
            run.get('processed_frames') != run['accepted_frames'] or run.get('rejected_frames') != 0):
        raise RecordingReportError('recording_report_requires_drained_import')
    first = _utc(run['observed_start'])
    last_us = _microseconds(_utc(run['observed_end']) - first)
    start_us = 0 if start_us is None else start_us
    end_us = last_us + 1 if end_us is None else end_us
    if type(start_us) is not int or type(end_us) is not int or not 0 <= start_us < end_us <= last_us + 1:
        raise RecordingReportError('recording_report_range_outside_analyzed_video')
    return first, {'start_us': start_us, 'end_us': end_us, 'observed_end_us': last_us,
                   'whole': start_us == 0 and end_us == last_us + 1, 'partial': run['state'] == 'stopped'}


def _track_view(row, first, scope, last_frame_id):
    began = _microseconds(_utc(row.started_at) - first)
    last = _microseconds(_utc(row.last_seen_at) - first)
    if not 0 <= began <= last <= scope['observed_end_us']:
        raise RecordingReportError('recording_report_track_time_conflict')
    if (type(row.first_frame_id) is not int or type(row.last_frame_id) is not int or
            not 1 <= row.first_frame_id <= row.last_frame_id <= last_frame_id):
        raise RecordingReportError('recording_report_track_frame_conflict')
    return {'track_id': str(row.id), 'source_track_id': row.source_track_id,
            'observed_label': row.observed_label, 'first_seen_us': began, 'last_seen_us': last,
            'first_frame_id': row.first_frame_id, 'last_frame_id': row.last_frame_id,
            'observation_count': row.observation_count, 'carry_in': began < scope['start_us'],
            'review_status': row.review_status or 'unreviewed', 'study_class': row.study_class,
            'review_revision': row.review_revision, 'review_origin': row.review_origin}


def recording_facts(session_factory, run: dict, *, start_us: int | None = None,
                    end_us: int | None = None, include_reference: bool = False, observe=None) -> dict:
    """Freeze a scoped track population and its latest operator decisions in one transaction."""
    first, scope = _report_scope(run, start_us, end_us)
    start_us, end_us = scope['start_us'], scope['end_us']
    camera, session, model = (UUID(run[key]) for key in ('camera_id', 'session_id', 'model_id'))
    track = VehicleTrack.__table__
    review = OperatorReview.__table__
    belongs_to_run = (track.c.camera_id == camera, track.c.session_id == session,
                      track.c.model_version_id == model, track.c.source_track_id > 0)
    last_seen = func.coalesce(track.c.last_seen_at, track.c.started_at)
    selector = belongs_to_run if include_reference or observe is not None else (*belongs_to_run,
        track.c.started_at < first + timedelta(microseconds=end_us),
        last_seen >= first + timedelta(microseconds=start_us))
    cohort = select(track.c.id).where(*selector).subquery()
    heads = (select(review.c.track_id, func.max(review.c.review_revision).label('revision'))
             .where(review.c.track_id.in_(select(cohort.c.id)), review.c.entry_origin == 'operator_entry')
             .group_by(review.c.track_id).subquery())
    latest = (select(review.c.track_id, review.c.review_revision, review.c.study_class,
                     review.c.status, review.c.entry_origin)
              .join(heads, (review.c.track_id == heads.c.track_id) &
                    (review.c.review_revision == heads.c.revision)).subquery())
    query = (select(track.c.id, track.c.source_track_id, track.c.observed_label, track.c.started_at,
                    last_seen.label('last_seen_at'), track.c.first_frame_id, track.c.last_frame_id,
                    track.c.observation_count, latest.c.status.label('review_status'),
                    latest.c.study_class, latest.c.review_revision, latest.c.entry_origin.label('review_origin'))
             .select_from(track.outerjoin(latest, track.c.id == latest.c.track_id))
             .where(*selector).order_by(track.c.source_track_id)
             .execution_options(yield_per=512))

    with session_factory() as db:
        if db.get_bind().dialect.name == 'postgresql':
            db.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
        closed = db.execute(select(AnalysisSession.camera_id, AnalysisSession.model_version_id,
                                   AnalysisSession.ended_at, AnalysisSession.last_frame_id,
                                   ModelVersion.weights_sha256)
                            .join(ModelVersion, ModelVersion.id == AnalysisSession.model_version_id)
                            .where(AnalysisSession.id == session)).one_or_none()
        if (closed is None or closed.camera_id != camera or closed.model_version_id != model or
                closed.ended_at is None or closed.last_frame_id != run['accepted_frames'] or
                closed.weights_sha256 != run['model_sha256']):
            raise RecordingReportError('recording_report_session_binding_conflict')
        total = db.scalar(select(func.count()).select_from(track).where(*belongs_to_run))
        if run.get('persisted_tracks', total) != total:
            raise RecordingReportError('recording_report_track_population_conflict')
        result = db.execute(query)
        try:
            rows = [_track_view(row, first, scope, closed.last_frame_id) for row in result]
        finally:
            result.close()

    selection = None
    if observe is not None:
        selection = observe(rows, scope, closed.last_frame_id)
        first_hits = selection['first_hits']
        tracks = [{**row, 'carry_in': first_hits[row['source_track_id']] < start_us}
                  for row in rows if row['source_track_id'] in first_hits]
        if len(rows) != total or len(tracks) != len(first_hits):
            raise RecordingReportError('recording_report_track_population_conflict')
    else:
        tracks = ([row for row in rows if row['first_seen_us'] < end_us and row['last_seen_us'] >= start_us]
                  if include_reference else rows)
        if scope['whole'] and len(tracks) != total:
            raise RecordingReportError('recording_report_track_population_conflict')
    labels = Counter(row['observed_label'] or 'unknown' for row in tracks)
    reviews = Counter(row['review_status'] for row in tracks)
    classes = Counter(row['study_class'] for row in tracks if row['review_status'] == 'assigned'
                      and row['review_origin'] == 'operator_entry')
    motor_vehicles = sum(labels[label] for label in MOTOR_LABELS)
    starts = Counter()
    motor_starts = Counter()
    for row in tracks:
        if row['carry_in']:
            continue
        started = selection['first_hits'][row['source_track_id']] if selection is not None else row['first_seen_us']
        bucket = started // MINUTE_US
        starts[bucket] += 1
        if row['observed_label'] in MOTOR_LABELS:
            motor_starts[bucket] += 1
    intervals = [{'start_us': max(start_us, minute * MINUTE_US),
                  'end_us': min(end_us, (minute + 1) * MINUTE_US),
                  'track_starts': starts[minute], 'motor_vehicle_track_starts': motor_starts[minute]}
                 for minute in range(start_us // MINUTE_US, (end_us - 1) // MINUTE_US + 1)]
    summary = {'total_tracks': total, 'selected_tracks': len(tracks),
               'motor_vehicle_tracks': motor_vehicles, 'other_tracks': len(tracks) - motor_vehicles,
               'reviewed_tracks': len(tracks) - reviews['unreviewed'], 'unreviewed_tracks': reviews['unreviewed'],
               'operator_assigned_tracks': sum(classes.values()), 'unresolved_reviews': reviews['unresolved'],
               'carry_in_tracks': sum(row['carry_in'] for row in tracks),
               'accepted_frames': run['accepted_frames'], 'rejected_frames': run['rejected_frames'],
               'last_frame_id': closed.last_frame_id, 'detector_labels': dict(labels),
               'study_classes': {name: classes[name] for name in STUDY_CLASSES}}
    facts = {'schema_version': 1, 'run_id': run['run_id'], 'scope': scope, 'summary': summary,
             'tracks': tracks, 'intervals': intervals}
    if selection is not None:
        observed_frames = selection['observed_frames']
        summary.update(total_tracks=selection['total_tracks'], observed_frames=observed_frames,
                       track_totals_availability='observed' if observed_frames else 'unavailable')
        observed_facts = {'mode': OBSERVED_FACTS_MODE, 'index_receipt_sha256': selection['index_receipt_sha256'],
                          'scope': scope, 'observed_frames': selection['observed_frames'], 'intervals': intervals,
                          'tracks': [[*(row[key] for key in TRACK_FACT_COLUMNS),
                                      selection['first_hits'][row['source_track_id']]] for row in tracks]}
        facts.update(facts_mode=OBSERVED_FACTS_MODE, observed_facts_sha256=_digest(observed_facts))
    facts['facts_sha256'] = _digest({**facts, 'run_manifest_sha256': run['run_manifest_sha256'],
                                    'final_status_sha256': run.get('final_status_sha256')})
    if selection is not None and 'classification_evidence' in selection:
        # Supplemental proof for adaptive receipts. Keep the published facts digest unchanged.
        facts['classification_evidence'] = selection['classification_evidence']
    if include_reference:
        facts['reference_tracks'] = rows
    return facts


def _summary_rows(facts, source_label, provenance):
    scope = facts['scope']
    rows = [('Recording', source_label), ('Selection start (elapsed)', _elapsed(scope['start_us'])),
            ('Selection end (elapsed, exclusive)', _elapsed(scope['end_us'])),
            ('Analyzed end (elapsed)', _elapsed(scope['observed_end_us'])),
            ('Processing state', provenance['state']), ('Capture date', 'Unverified'),
            ('Field validation', 'Pending')]
    for key, value in facts['summary'].items():
        if isinstance(value, dict):
            if key == 'study_classes':
                rows.extend((f'Operator study class {name}', value[name]) for name in STUDY_CLASSES)
            else:
                rows.extend((f'Detector label {name}', count) for name, count in sorted(value.items()))
        else:
            rows.append((key.replace('_', ' ').capitalize(), value))
    rows.append(('Study class source', STUDY_CLASS_SOURCE))
    if 'observed_facts_sha256' in facts:
        rows.append(('Observed facts SHA-256', facts['observed_facts_sha256']))
    if 'results_sha256' in provenance:
        automatic = provenance['automatic_classification']
        rows.extend([('Results SHA-256', provenance['results_sha256']),
                     ('Automatic classification status', automatic['state']),
                     ('Automatic classification field validation', 'Pending')])
        if automatic['state'] == 'exploratory':
            rows.append(('Automatic classification pilot model', automatic['model_id']))
            if 'policy_id' in automatic:
                rows.append(('Automatic classification policy', automatic['policy_id']))
            rows.extend((f'Automatic pilot class {name}', automatic['counts'][name]) for name in AUTOMATIC_CLASSES)
            schemes = _reporting_schemes(provenance)
            if schemes is not None:
                rows += [('Automatic reporting classes taxonomy', schemes['taxonomy_version']),
                         ('Automatic reporting classes taxonomy SHA-256', schemes['taxonomy_sha256'])]
                rows.extend((f"Automatic reporting class list {scheme['scheme']}", scheme['status'])
                            for scheme in schemes['schemes'])
        else:
            rows.append(('Automatic classification availability', AUTOMATIC_UNAVAILABLE))
    return rows


class _ExportRows:
    """Re-iterable row stream with a known length for workbook filters."""

    def __init__(self, length, iterate):
        self._length = length
        self._iterate = iterate

    def __len__(self):
        return self._length

    def __iter__(self):
        return self._iterate()


def _values(rows, columns):
    return _ExportRows(len(rows), lambda: (tuple(row.get(column) for column in columns) for row in rows))


def _passage_intervals(measurement):
    coverage = measurement['coverage']
    starts = [row['start_us'] for row in coverage]
    counts = Counter()
    for event in measurement['events']:
        if event['kind'] != 'passage':
            continue
        index = bisect_right(starts, event['elapsed_us']) - 1
        if index < 0 or event['elapsed_us'] >= coverage[index]['end_us']:
            raise RecordingReportError('recording_report_measurement_interval_conflict')
        counts[index, event['line_or_route'], event['direction']] += 1
    for target in measurement['summaries']['passages']:
        for index, interval in enumerate(coverage):
            line, direction = target['line_or_route'], target['direction']
            count = counts[index, line, direction]
            if not count and interval['status'] not in ('observed', 'partial'):
                count = None
            yield (line, direction, interval['start_us'], interval['end_us'], interval['observed_us'],
                   interval['status'], count)


def _measurement_class_rows(measurement):
    counts = Counter()
    for event in measurement['events']:
        study_class = event['study_class']
        if study_class not in STUDY_CLASSES:
            study_class = None
        counts[event['kind'], event['line_or_route'], event['direction'], study_class] += 1

    coverage = measurement['coverage']
    complete = bool(coverage) and all(row['status'] in ('observed', 'partial') for row in coverage)
    for group, kind in MEASUREMENT_GROUPS:
        for target in measurement['summaries'][group]:
            key = (kind, target['line_or_route'], target['direction'])
            empty = 0 if complete else None
            yield (*key, target['status'],
                   *(counts[(*key, name)] or empty for name in (*STUDY_CLASSES, None)))


def _tables(facts, source_label, provenance, measurement, class_rows, minute_rows):
    yield ('Summary', 'recording_summary.csv', ('metric', 'value'),
           _summary_rows(facts, source_label, provenance))
    yield ('Tracks', 'tracks.csv', TRACK_COLUMNS,
           _values(facts['tracks'], TRACK_COLUMNS))
    yield ('Track starts', 'track_starts.csv', INTERVAL_COLUMNS,
           _values(facts['intervals'], INTERVAL_COLUMNS))
    schemes = _reporting_schemes(provenance)
    if schemes is not None:
        yield ('Automatic reporting classes', 'automatic_reporting_classes.csv', REPORTING_CLASS_COLUMNS,
               [(scheme['scheme'], column['kind'], column['code'], column['label'], column['count'],
                 column.get('question_id')) for scheme in schemes['schemes'] for column in scheme['columns']])
    if measurement is not None:
        summaries = measurement['summaries']
        yield ('Measured events', 'measurement_events.csv', EVENT_COLUMNS,
               _values(measurement['events'], EVENT_COLUMNS))
        yield ('Measurement coverage', 'measurement_coverage.csv', COVERAGE_COLUMNS,
               _values(measurement['coverage'], COVERAGE_COLUMNS))
        if measurement.get('minute_coverage'):
            yield ('Minute coverage', 'minute_coverage.csv', COVERAGE_COLUMNS,
                   _values(measurement['minute_coverage'], COVERAGE_COLUMNS))
        if class_rows:
            yield ('Measurement classes', 'measurement_classes.csv', CLASS_COUNT_COLUMNS, class_rows)
        if minute_rows:
            yield ('Counts by minute', 'line_counts_by_minute.csv', MINUTE_COLUMNS, minute_rows)
        if summaries['passages']:
            columns = (*TARGET_COLUMNS, *COVERAGE_COLUMNS, 'count')
            size = len(summaries['passages']) * len(measurement['coverage'])
            yield ('Passage intervals', 'passage_intervals.csv', columns,
                   _ExportRows(size, lambda: _passage_intervals(measurement)))
            columns = (*TARGET_COLUMNS, 'count', 'status')
            yield ('Passage summary', 'passage_summary.csv', columns, _values(summaries['passages'], columns))
        if summaries['turns']:
            columns = (*TARGET_COLUMNS, 'from_approach', 'to_approach', 'count', 'status')
            yield ('Turn summary', 'turn_summary.csv', columns, _values(summaries['turns'], columns))
        if summaries['speeds']:
            columns = (*TARGET_COLUMNS, 'n', 'mean_kmh', 'p85_kmh', 'status')
            yield ('Speed summary', 'speed_summary.csv', columns, _values(summaries['speeds'], columns))


def _workbook_and_csv(destination, tables, provenance, report_sheets=()):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = Workbook(write_only=True)
    for position, (title, filename, headers, rows) in enumerate([*tables, ('Provenance', None, ('field', 'value'),
                                                                          list(provenance.items()))]):
        if position == 1:
            for report in report_sheets:
                _report_sheet(book, *report)
        sheet = book.create_sheet(title)
        sheet.freeze_panes = 'B2'
        sheet.auto_filter.ref = f'A1:{get_column_letter(len(headers))}{1 + len(rows)}'
        caption = []
        for index, value in enumerate(headers, start=1):
            cell = WriteOnlyCell(sheet, value=value)
            cell.fill = PatternFill('solid', fgColor='143C43')
            cell.font = Font(color='FFFFFF', bold=True)
            cell.alignment = Alignment(wrap_text=True, vertical='center')
            sheet.column_dimensions[get_column_letter(index)].width = max(17, min(38, len(value) + 9))
            caption.append(cell)
        sheet.row_dimensions[1].height = 29
        if title in ('Summary', 'Provenance'):
            sheet.column_dimensions['A'].width = 37
            sheet.column_dimensions['B'].width = 66
        if title == 'Notes':
            sheet.column_dimensions['B'].width = 120
        if title in ('Tracks', 'Measured events'):
            track_column = get_column_letter(headers.index('track_id') + 1)
            sheet.column_dimensions[track_column].width = 41
        sheet.append(caption)
        with ((destination / filename).open('w', encoding='utf-8-sig', newline='')
              if filename is not None else nullcontext()) as handle:
            writer = csv.writer(handle) if handle is not None else None
            if writer:
                writer.writerow(headers)
            for row in rows:
                values = tuple(prototype_cell_encode(value) for value in row)
                sheet.append(values)
                if writer:
                    writer.writerow(values)
    book.save(destination / 'study.xlsx')


def _turning_diagram(path, measurement):
    turns = measurement['summaries']['turns']
    if not turns:
        return
    geometry = measurement['config']['turns']
    colors = {'left': '#9B4725', 'through': '#117C78', 'right': '#264B88'}
    height = 434 + len(turns) * 23
    scheme = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 {height}" role="img">',
              '<title>Turning movements observed on the recording</title>',
              '<desc>Configured gate positions in the recording image plane, with observed route counts listed below.</desc>',
              f'<rect width="800" height="{height}" fill="#FFFFFF"/>',
              '<text x="24" y="33" font-family="sans-serif" font-size="23" fill="#143C43">Turning movements</text>',
              '<text x="24" y="58" font-family="sans-serif" font-size="13" fill="#143C43">Configured gates in the recording image plane</text>',
              '<rect x="24" y="72" width="752" height="328" fill="#F2F7F7" stroke="#B7C8CB"/>',
              '<defs>')
    svg = list(scheme)
    for turn, rgb in colors.items():
        svg.append(f'<marker id="{turn}" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">'
                   f'<path d="M0,0 L8,4 L0,8 z" fill="{rgb}"/></marker>')
    svg.append('</defs>')
    positions = {}
    for gate in geometry['approaches']:
        x1, y1 = (24 + gate['start'][0] * 752, 72 + gate['start'][1] * 328)
        x2, y2 = (24 + gate['end'][0] * 752, 72 + gate['end'][1] * 328)
        positions[gate['key']] = ((x1 + x2) / 2, (y1 + y2) / 2)
        svg.append(f'<line x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" '
                   'stroke="#143C43" stroke-width="4"/>')
    for index, row in enumerate(turns):
        x1, y1 = positions[row['from_approach']]
        x2, y2 = positions[row['to_approach']]
        turn = row['direction']
        rgb = colors[turn]
        end = 'Incomplete coverage' if row['count'] is None else str(row['count'])
        label = escape(f"{row['line_or_route']} / {turn.capitalize()} / {end}")
        svg.extend((f'<path d="M{x1:.2f},{y1:.2f} Q400,236 {x2:.2f},{y2:.2f}" stroke="{rgb}" '
                    f'fill="none" stroke-width="2" marker-end="url(#{turn})"/>',
                    f'<text x="24" y="{419 + index * 23}" font-family="sans-serif" '
                    f'font-size="14" fill="{rgb}">{label}</text>'))
    svg.append('</svg>')
    path.write_text('\n'.join(svg) + '\n', encoding='utf-8')


class _Share(float):
    """A proportion; shown as a percentage in the PDF and formatted as % in Excel."""


def _share(part, whole):
    return '' if part is None or not whole else _Share(part / whole)


def _duration(value):
    minutes, seconds = divmod(round(value / 1_000_000, 1), 60)
    return f'{int(minutes)} min {seconds:04.1f} s' if minutes else f'{seconds:.1f} s'


def _add(left, right):
    return None if left is None or right is None else left + right


def _automatic(provenance):
    return provenance['automatic_classification'] if 'results_sha256' in provenance else None


def _reporting_schemes(provenance):
    automatic = _automatic(provenance)
    if automatic is None:
        return None
    try:
        return reporting_schemes(automatic)
    except ValueError as error:
        raise RecordingReportError('recording_report_reporting_classes_conflict') from error


def _minute_counts(measurement):
    """Passages and turns per elapsed minute and study class; None where the minute was not fully observed."""
    coverage, summaries = measurement['coverage'], measurement['summaries']
    if not coverage:
        return []
    first, last = coverage[0]['start_us'], coverage[-1]['end_us']
    bins = [(max(first, minute * MINUTE_US), min(last, (minute + 1) * MINUTE_US))
            for minute in range(first // MINUTE_US, (last - 1) // MINUTE_US + 1)]
    starts = [lower for lower, _ in bins]
    minutes = measurement.get('minute_coverage')
    if minutes is not None:
        # Validate each clipped quarter independently. A session-wide sum
        # can conceal missing time transferred across a quarter boundary.
        quarter = 15 * MINUTE_US
        quarters = [(max(first, t), min(last, t + quarter))
                    for t in range(first - first % quarter, last, quarter)]
        try:
            for rows, expected in ((minutes, bins), (coverage, quarters)):
                if ([(r['start_us'], r['end_us']) for r in rows] != expected or
                        any(type(r[k]) is not int for r in rows for k in COVERAGE_COLUMNS[:3]) or
                        any(not 0 <= r['observed_us'] <= r['end_us'] - r['start_us'] for r in rows)):
                    raise ValueError
            observed = Counter()
            for row in minutes:
                observed[row['start_us'] // quarter] += row['observed_us']
            if any(observed[r['start_us'] // quarter] != r['observed_us'] for r in coverage):
                raise ValueError
        except (TypeError, KeyError, ValueError) as exc:
            raise RecordingReportError('recording_report_measurement_interval_conflict') from exc
    counts = Counter()
    for event in measurement['events']:
        if event['kind'] not in ('passage', 'turn'):
            continue
        index = bisect_right(starts, event['elapsed_us']) - 1
        if index < 0 or event['elapsed_us'] >= bins[index][1]:
            raise RecordingReportError('recording_report_measurement_interval_conflict')
        study_class = event['study_class'] if event['study_class'] in STUDY_CLASSES else 'unclassified'
        counts[index, event['kind'], event['line_or_route'], event['direction'], study_class] += 1
    targets = [('passage', row) for row in summaries['passages']] + [('turn', row) for row in summaries['turns']]
    rows = []
    for index, (lower, upper) in enumerate(bins):
        if minutes is not None:
            covered = minutes[index]['observed_us'] == upper - lower
        else:
            # Legacy packages only retained quarter coverage. Do not infer where a gap occurred.
            covered = sum(max(0, min(upper, row['end_us']) - max(lower, row['start_us']))
                          for row in coverage if row['status'] in ('observed', 'partial')) == upper - lower
        for kind, target in targets:
            for study_class in (*STUDY_CLASSES, 'unclassified'):
                count = counts[index, kind, target['line_or_route'], target['direction'], study_class]
                rows.append((lower, upper, _elapsed(lower), kind, target['line_or_route'], target['direction'],
                             study_class, count if count or covered else None,
                             'observed' if covered else 'incomplete'))
    return rows


def _notes(provenance, measurement):
    notes = ['Times are elapsed video time (mm:ss.sss) from the start of the analysed recording. '
             'The capture date is unverified.',
             'Track counts are tracker IDs, not traffic volumes. Line passages are the volume measure; '
             'they are not field validated.',
             'Detector labels (car, bus, truck, motorcycle, person, bicycle) are reported separately '
             'and are never converted into study classes.',
             f'Operator study class: {STUDY_CLASS_SOURCE}',
             'Field validation is pending for every figure in this package.']
    automatic = _automatic(provenance)
    if automatic is not None:
        notes.append(f"Model estimate: exploratory automatic classification pilot ({automatic['model_id']}). "
                     f'{AUTOMATIC_CLASS_SCOPE} {AUTOMATIC_UNKNOWN}' if automatic['state'] == 'exploratory'
                     else f'Model estimate: {AUTOMATIC_UNAVAILABLE}')
    schemes = _reporting_schemes(provenance)
    if schemes is not None:
        lists = ' and '.join(f"{scheme['scheme']} ({scheme['status']})" for scheme in schemes['schemes'])
        notes.append('Model estimate in client class lists: motor-vehicle tracks from the exploratory automatic '
                     f'classification pilot, regrouped by capture class into the draft client lists {lists}, '
                     f"using taxonomy {schemes['taxonomy_version']}. They are not operator-reviewed and not crossings. "
                     'A class the client has not defined is shown as awaiting client definition and is never '
                     'assigned by guess. Never add these to operator-reviewed counts.')
    if measurement is not None:
        notes += ['Line passages count every stable crossing of a configured line, including return crossings. '
                  'They are not unique vehicles.',
                  'Passages, turning movements and speed samples have different grains and must not be added together.',
                  'n/a means not available: the interval, or the span behind a total, was not fully observed. '
                  '0 means observed with no events. In CSV files a missing count is blank and the coverage '
                  'column says incomplete.']
        if measurement['summaries']['speeds']:
            notes.append('Speeds are exploratory: traversal time over a calibrated section. They are not validated.')
    return notes


def _header_block(facts, source_label, provenance):
    summary, scope = facts['summary'], facts['scope']
    available = summary.get('track_totals_availability') != 'unavailable'
    selected, reviewed = summary['selected_tracks'], summary['reviewed_tracks']
    frames = summary.get('observed_frames')
    review = (f'{reviewed:,} of {selected:,} ({100 * reviewed / selected:.1f}%)' if selected else 'n/a') if available \
        else 'Unavailable'
    return [('Recording', source_label),
            ('Run', provenance['run_id'][:8]),
            ('Span (elapsed)', f"{_elapsed(scope['start_us'])} to {_elapsed(scope['end_us'])}"),
            ('Duration', _duration(scope['end_us'] - scope['start_us'])),
            ('Frames analysed', f'{frames:,}' if frames is not None else 'Not recorded for this export'),
            ('Processing', 'Stopped run, partly analysed' if scope['partial'] else 'Completed'),
            ('Tracks reviewed', review),
            ('Capture date', 'Unverified'),
            ('Status', 'Draft. Field validation pending.')]


def _sections(facts, provenance, measurement, class_rows, minute_rows):
    """Report tables shared by the PDF and the workbook's report sheets."""
    summary = facts['summary']
    automatic = _automatic(provenance)
    sections = []

    def add(page, heading, columns, rows, *, bold=(), note=None, numeric_from=1, weights=None):
        sections.append({'page': page, 'heading': heading, 'columns': columns, 'rows': rows, 'bold': set(bold),
                         'notes': [note] if isinstance(note, str) else list(note or ()), 'numeric_from': numeric_from, 'weights': weights or [1] * len(columns)})

    if summary.get('track_totals_availability') != 'unavailable':
        motor, labels = summary['motor_vehicle_tracks'], summary['detector_labels']
        rows = [(name.capitalize(), labels.get(name, 0), _share(labels.get(name, 0), motor)) for name in MOTOR_LABELS]
        rows += [('Motor-vehicle tracks', motor, _share(motor, motor)),
                 ('Other tracks (person, bicycle, unlabeled)', summary['other_tracks'], '')]
        add('counts', 'Tracks by detector label', ('Detector label', 'Tracks', 'Share'), rows, bold=(len(MOTOR_LABELS),),
            note='Tracker IDs with a confirmed detection in the span. These are not traffic volumes.', weights=[3, 1, 1])

        intervals = facts['intervals']
        rows = [(_elapsed(row['start_us']), _elapsed(row['end_us']), row['track_starts'], row['motor_vehicle_track_starts'])
                for row in intervals]
        rows.append(('Total', '', sum(row['track_starts'] for row in intervals),
                     sum(row['motor_vehicle_track_starts'] for row in intervals)))
        add('counts', 'Track starts by minute', ('Interval start', 'Interval end', 'All tracks', 'Motor-vehicle tracks'),
            rows, bold=(len(rows) - 1,), numeric_from=2,
            note=f"Excludes {summary['carry_in_tracks']:,} tracks already present when the span began.")

        selected, unresolved = summary['selected_tracks'], summary['unresolved_reviews']
        operator = [summary['study_classes'][name] for name in STUDY_CLASSES] + [unresolved]
        operator.append(selected - sum(operator))
        note = ['Operator study class: latest operator decision per track. Unresolved: reviewed and left UNKNOWN. '
                'The total covers every selected track, including person and bicycle tracks.']
        if automatic is not None and automatic['state'] != 'exploratory':
            note.append(f'Automatic classification pilot: {AUTOMATIC_UNAVAILABLE}')
        add('counts', 'Study classes (operator-reviewed)', ('', *STUDY_CLASSES, 'Unresolved', 'Unreviewed', 'Total'),
            [('Operator-reviewed', *operator, selected),
             ('Share', *(_share(count, selected) for count in operator), _share(selected, selected))],
            note=note, weights=[128, 46, 46, 46, 46, 62, 64, 61])
        if automatic is not None and automatic['state'] == 'exploratory':
            model = [automatic['counts'][name] for name in AUTOMATIC_CLASSES]
            total = sum(model)
            add('counts', 'Model estimate (not validated)', ('', *AUTOMATIC_CLASSES, 'Total'),
                [('Model estimate, not validated', *model, total),
                 ('Share', *(_share(count, total) for count in model), _share(total, total))],
                note='Automatic classification pilot, exploratory: motor-vehicle tracks only. UNKNOWN: the pilot '
                     'assigned no study class. Never add these to operator-reviewed counts.',
                weights=[135, 60, 60, 60, 60, 64, 60])
            schemes = _reporting_schemes(provenance)
            if schemes is not None:
                tracks = schemes['total']
                if tracks != motor:
                    raise RecordingReportError('recording_report_reporting_classes_conflict')
                for scheme in schemes['schemes']:
                    awaiting = [column for column in scheme['columns'] if column['kind'] == 'awaiting_definition']
                    rows = [(column['code'] if column['kind'] == 'code' else '',
                             ('Awaiting client definition: ' if column['kind'] == 'awaiting_definition' else '')
                             + column['label'], column['count'], _share(column['count'], tracks))
                            for column in scheme['columns']]
                    rows.append(('Total', '', tracks, _share(tracks, tracks)))
                    add('counts', f"Model estimate, {scheme['status']} client list: {scheme['name']}",
                        ('Code', 'Client class', 'Tracks', 'Share'), rows, bold=(len(rows) - 1,), numeric_from=2,
                        weights=[1.5, 3.5, .9, .9],
                        note=['Model estimate, not validated: automatic classification pilot, exploratory. Counts are '
                              'motor-vehicle tracks, not operator-reviewed and not crossings. Never add these to '
                              'operator-reviewed counts.',
                              f"Client list {scheme['scheme']} is a draft with status {scheme['status']}: the client "
                              'has not confirmed the list or said which list applies.',
                              *(f"Awaiting client definition: {column['label']}. Open question "
                                f"{column['question_id']}: {column['question']}" for column in awaiting),
                              'No capture class: the pilot named no single vehicle type for the track '
                              '(not a vehicle, undecided or tied).'])

    if measurement is not None:
        summaries = measurement['summaries']
        order = {}
        for row in summaries['passages']:
            # A count from an incompletely observed span is a lower bound, not a total.
            order.setdefault(row['line_or_route'], {})[row['direction']] = (
                row['count'] if row['status'] == 'observed' else None)
        minutes = {}
        for start, _, _, kind, line, direction, _, count, coverage in minute_rows:
            if kind == 'passage':
                cell = minutes.setdefault(line, {}).setdefault((start, coverage), Counter())
                cell[direction] += count or 0
        for line, totals in order.items():
            directions = list(totals)
            rows = []
            for (start, coverage), counts in minutes.get(line, {}).items():
                values = [counts[direction] if coverage == 'observed' else None for direction in directions]
                total = None if None in values else sum(values)
                rows.append((_elapsed(start), *values, total))
            overall = list(totals.values())
            total = None if None in overall else sum(overall)
            rows += [('Total', *overall, total), ('Share', *(_share(value, total) for value in overall), _share(total, total))]
            add('lines', f"Line passages: {line.replace('→', 'to')}",
                ('Interval start', *(direction.replace('_', ' ') for direction in directions), 'Total'),
                rows, bold=(len(rows) - 2,), weights=[1.4] + [1] * (len(directions) + 1),
                note='n/a: not fully observed. Totals are shown only when the whole span was observed.')

        if summaries['turns']:
            grid = {}
            labels = {row['key']: row.get('label') or row['key']
                      for row in (measurement['config'].get('turns') or {}).get('approaches', ())}
            for row in summaries['turns']:
                approach = str(labels.get(row['from_approach'], row['from_approach']))
                turns = grid.setdefault(approach, {})
                count = row['count'] if row['status'] == 'observed' else None
                turns[row['direction']] = _add(turns.get(row['direction'], 0), count)
            columns, grand, rows = {turn: 0 for turn in TURNS}, 0, []
            for approach, turns in grid.items():
                approach_total = 0
                for turn, count in turns.items():
                    approach_total, columns[turn] = _add(approach_total, count), _add(columns[turn], count)
                grand = _add(grand, approach_total)
                rows.append((approach, *(turns[turn] if turn in turns else '' for turn in TURNS), approach_total))
            used = {turn for turns in grid.values() for turn in turns}
            rows += [('Total', *(columns[turn] if turn in used else '' for turn in TURNS), grand),
                     ('Share', *(_share(columns[turn], grand) if turn in used else '' for turn in TURNS), _share(grand, grand))]
            add('lines', 'Turning movements', ('From approach', 'Left', 'Through', 'Right', 'Approach total'), rows,
                bold=(len(rows) - 2,), weights=[2.2, 1, 1, 1, 1.2],
                note='Blank: movement not configured. n/a: not fully observed. Routes from one approach with the '
                     'same turn are combined. The diagram is in turning-diagram.svg.')

        if class_rows:
            complete = bool(measurement['coverage']) and all(
                row['status'] in ('observed', 'partial') for row in measurement['coverage'])
            rows = [(kind.capitalize(), name.replace('→', 'to'), direction.replace('_', ' '), *counts,
                     sum(counts) if complete and None not in counts else None)
                    for kind, name, direction, _, *counts in class_rows]
            add('lines', 'Passages and turns by operator study class',
                ('Event', 'Line or route', 'Direction', *STUDY_CLASSES, 'Unclassified', 'Total'), rows, numeric_from=3,
                weights=[50, 112, 88, 34, 34, 34, 34, 67, 46],
                note=['Unclassified: no operator study class. Speed rows count valid speed samples.',
                      'Where coverage is incomplete, a number counts the events observed so far and the total is n/a.'])

        if summaries['speeds']:
            rows = [(row['line_or_route'], row['direction'].replace('_', ' '), row['n'],
                     '' if row['mean_kmh'] is None else row['mean_kmh'], '' if row['p85_kmh'] is None else row['p85_kmh'],
                     '' if row.get('distance_m') is None else row['distance_m']) for row in summaries['speeds']]
            add('lines', 'Speed (experimental, not validated)',
                ('Section', 'Direction', 'Valid traversals', 'Mean km/h', '85th percentile km/h', 'Distance m'), rows,
                numeric_from=2, weights=[2, 1.2, 1.1, 1, 1.3, 1],
                note='Exploratory: traversal time over a calibrated section. Not validated.')
    return sections


def _pdf(destination, facts, source_label, provenance, measurement, header, sections, notes):
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Table, TableStyle

    ink, muted, rule, fill, amber = (colors.HexColor(value) for value in
                                     ('#1B2631', '#56636F', '#C9D2DA', '#EDF1F4', '#8A4B00'))

    def style(name, **values):
        return ParagraphStyle(name, **{'fontName': 'Helvetica', 'fontSize': 9, 'leading': 12, 'textColor': ink, **values})

    body, small = style('body', spaceAfter=6), style('small', fontSize=8, leading=10.5, textColor=muted, spaceBefore=3)
    title = style('title', fontName='Helvetica-Bold', fontSize=19, leading=23, spaceAfter=3)
    subtitle = style('subtitle', fontSize=10.5, leading=14, textColor=muted, spaceAfter=10)
    heading = style('heading', fontName='Helvetica-Bold', fontSize=11, leading=14, spaceBefore=14, spaceAfter=5)
    cell, number = style('cell'), style('number', alignment=TA_RIGHT)
    strong, strong_number = style('strong', fontName='Helvetica-Bold'), style('strong_number', fontName='Helvetica-Bold',
                                                                              alignment=TA_RIGHT)
    mono = style('mono', fontName='Courier', fontSize=7.5, leading=10)
    width = A4[0] - 96

    def show(value):
        if value is None:
            return 'n/a'
        if isinstance(value, _Share):
            return f'{100 * value:.1f}%'
        if isinstance(value, bool):
            return str(value)
        if isinstance(value, int):
            return f'{value:,}'
        if isinstance(value, float):
            return f'{value:.1f}'
        return str(value)

    def text(value, kind=body):
        return Paragraph(escape(str(value)), kind)

    def grid(columns, rows, weights, numeric_from=1, bold=()):
        data = []
        for index, row in enumerate((columns, *rows)):
            heavy = index == 0 or index - 1 in bold
            data.append([text(show(value), (strong_number if column >= numeric_from else strong) if heavy else
                              (number if column >= numeric_from else cell)) for column, value in enumerate(row)])
        unit = width / sum(weights)
        table = Table(data, colWidths=[unit * weight for weight in weights], hAlign='LEFT', repeatRows=1)
        commands = [('BACKGROUND', (0, 0), (-1, 0), fill), ('LINEBELOW', (0, 0), (-1, 0), .8, ink),
                    ('LINEBELOW', (0, 1), (-1, -1), .3, rule), ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                    ('TOPPADDING', (0, 0), (-1, -1), 2.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5)]
        commands += [('LINEABOVE', (0, index + 1), (-1, index + 1), .8, ink) for index in bold]
        table.setStyle(TableStyle(commands))
        return table

    def render(page):
        for section in (row for row in sections if row['page'] == page):
            parts = [text(section['heading'], heading),
                     grid(section['columns'], section['rows'], section['weights'], section['numeric_from'], section['bold'])]
            parts += [text(note, small) for note in section['notes']]
            story.append(KeepTogether(parts))

    summary = facts['summary']
    available = summary.get('track_totals_availability') != 'unavailable'
    story = [text('Traffic count (draft)', title), text(source_label, subtitle)]
    pairs = [pair for pair in header if pair[0] != 'Recording']
    pairs += [('', '')] * (len(pairs) % 2)
    block = Table([[text(left[0], small), text(left[1], cell), text(right[0], small), text(right[1], cell)]
                   for left, right in zip(pairs[::2], pairs[1::2])], colWidths=[96, 150, 96, width - 342], hAlign='LEFT')
    block.setStyle(TableStyle([('LINEABOVE', (0, 0), (-1, 0), .8, ink), ('LINEBELOW', (0, -1), (-1, -1), .8, ink),
                               ('LINEBELOW', (0, 0), (-1, -2), .3, rule), ('VALIGN', (0, 0), (-1, -1), 'TOP')]))
    story.append(block)
    if not available:
        story.append(text('Track totals are unavailable because this selection contains no analyzed frames.', heading))
        automatic = _automatic(provenance)
        if automatic is not None:
            story.append(text('Automatic classification pilot: no counts are shown for a span without analysed frames.', small))
    render('counts')
    if measurement is None:
        story.append(text('Line passages, turning movements and speeds need a counting setup for this recording.', small))
    else:
        coverage = measurement['coverage']
        observed = sum(row['status'] in ('observed', 'partial') for row in coverage)
        story += [PageBreak(), text('Line and turning counts', title),
                  text(f'Exploratory results in 1-minute intervals of elapsed video time. {observed} of {len(coverage)} '
                       '15-minute coverage periods fully observed.', subtitle)]
        render('lines')

    story += [PageBreak(), text('Data quality and provenance', title)]
    frames = summary.get('observed_frames')
    quality = [('Frames analysed in span', f'{frames:,}' if frames is not None else 'Not recorded for this export'),
               ('Accepted frames in run', f"{summary['accepted_frames']:,}"),
               ('Rejected frames', f"{summary['rejected_frames']:,}"),
               ('Track totals', 'Based on analysed frames in the span' if available else
                'Unavailable: no analysed frames in the span'),
               ('Tracks present before the span', f"{summary['carry_in_tracks']:,}")]
    if measurement is not None:
        statuses = Counter(row['status'] for row in measurement['coverage'])
        quality.append(('15-minute coverage periods', ', '.join(f'{count} {status}' for status, count in sorted(statuses.items()))
                        or 'None'))
    quality += [('Capture date', 'Unverified'), ('Field validation', 'Pending')]
    story += [text('Data quality', heading), grid(('Item', 'Value'), quality, [1.3, 2.3], numeric_from=2),
              text('Notes', heading), *(text(f'{index}. {note}', style(f'note{index}', fontSize=8.5, leading=11.5,
                                                                         spaceAfter=3))
                                        for index, note in enumerate(notes, start=1))]
    automatic = _automatic(provenance)
    entries = [('Run ID', provenance['run_id']), ('Recording input SHA-256', provenance.get('input_sha256')),
               ('Detector model SHA-256', provenance.get('model_sha256')),
               ('Configuration SHA-256', provenance.get('config_sha256')),
               ('Run manifest SHA-256', provenance.get('run_manifest_sha256')),
               ('Report facts SHA-256', facts['facts_sha256']),
               ('Observed facts SHA-256', provenance.get('observed_facts_sha256')),
               ('Results SHA-256', provenance.get('results_sha256')),
               ('Classification receipt SHA-256', provenance.get('automatic_classification_receipt_sha256'))]
    if automatic is not None and automatic['state'] == 'exploratory':
        entries += [('Pilot model', automatic['model_id']), ('Pilot policy', automatic.get('policy_id'))]
        schemes = _reporting_schemes(provenance)
        if schemes is not None:
            entries += [('Reporting classes taxonomy', schemes['taxonomy_version']),
                        ('Reporting classes taxonomy SHA-256', schemes['taxonomy_sha256'])]
    if measurement is not None:
        entries.append(('Measurement SHA-256', provenance['measurement_sha256']))
    if isinstance(provenance.get('refresh_source'), dict):
        entries.append(('Regenerated from job', provenance['refresh_source'].get('job_id')))
    table = Table([[text(name, small), text(value, mono)] for name, value in entries if value],
                  colWidths=[150, width - 150], hAlign='LEFT')
    table.setStyle(TableStyle([('LINEBELOW', (0, 0), (-1, -1), .3, rule), ('VALIGN', (0, 0), (-1, -1), 'TOP')]))
    story.append(KeepTogether([text('Provenance', heading), table,
                               text('manifest.json lists the SHA-256 of every file in this package.', small)]))

    def decorate(canvas, document):
        canvas.saveState()
        canvas.setFont('Helvetica', 7.5)
        canvas.setFillColor(muted)
        canvas.drawString(48, A4[1] - 30, 'Al Ain Traffic Study  /  Traffic count')
        canvas.setFillColor(amber)
        canvas.drawRightString(A4[0] - 48, A4[1] - 30, 'DRAFT  /  NOT FIELD VALIDATED')
        canvas.setStrokeColor(rule)
        canvas.line(48, 40, A4[0] - 48, 40)
        canvas.setFillColor(muted)
        canvas.drawString(48, 28, f"Run {provenance['run_id'][:8]}  /  report facts {facts['facts_sha256'][:12]}")
        canvas.drawRightString(A4[0] - 48, 28, f'Page {document.page}')
        canvas.restoreState()

    SimpleDocTemplate(str(destination / 'report.pdf'), pagesize=A4, leftMargin=48, rightMargin=48, topMargin=52,
                      bottomMargin=56, title='Al Ain Traffic Study - Traffic count (draft)').build(
                          story, onFirstPage=decorate, onLaterPages=decorate)


def _report_sheet(book, title, heading, header, sections, empty_note=None):
    """A human-readable sheet: header block, then each report table with totals and shares."""
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    sheet = book.create_sheet(title)
    for index, value in enumerate((40, 16, 16, 15, 15, 15, 15, 15, 15, 15), start=1):
        sheet.column_dimensions[get_column_letter(index)].width = value

    def cell(value, *, bold=False, size=10, color='1B2631', fill=None, right=False, italic=False):
        number_format = ('0.0%' if isinstance(value, _Share) else '#,##0' if type(value) is int else
                         '0.0' if isinstance(value, float) else None)
        if value is None:
            value = 'n/a'
        elif isinstance(value, str):
            value = prototype_cell_encode(value) or None
        result = WriteOnlyCell(sheet, value=float(value) if isinstance(value, float) else value)
        result.font = Font(bold=bold, size=size, color=color, italic=italic)
        if fill:
            result.fill = PatternFill('solid', fgColor=fill)
        if right:
            result.alignment = Alignment(horizontal='right')
        if number_format:
            result.number_format = number_format
        return result

    sheet.append([cell(heading, bold=True, size=14)])
    for label, value in header:
        sheet.append([cell(label, color='56636F'), cell(value)])
    if not sections and empty_note:
        sheet.append([])
        sheet.append([cell(empty_note, bold=True)])
    for section in sections:
        sheet.append([])
        sheet.append([cell(section['heading'], bold=True, size=11)])
        start = section['numeric_from']
        sheet.append([cell(value, bold=True, fill='EDF1F4', right=index >= start)
                      for index, value in enumerate(section['columns'])])
        for index, row in enumerate(section['rows']):
            sheet.append([cell(value, bold=index in section['bold'], right=column >= start)
                          for column, value in enumerate(row)])
        for note in section['notes']:
            sheet.append([cell(note, color='56636F', italic=True)])


def write_recording_package(destination: Path, facts: dict, *, source_label: str,
                            run: dict, measurement: dict | None = None,
                            refresh_source: dict | None = None) -> dict:
    """Fill an empty staging directory; the importer publishes the complete package atomically."""
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    if any(destination.iterdir()):
        raise RecordingReportError('recording_report_destination_exists')
    if facts['run_id'] != run['run_id']:
        raise RecordingReportError('recording_report_session_binding_conflict')
    keys = ('run_id', 'run_manifest_sha256', 'final_status_sha256', 'session_id', 'input_sha256',
            'model_id', 'model_sha256', 'config_sha256', 'state', 'drain_state')
    provenance = {key: run[key] for key in keys if key in run}
    provenance['facts_sha256'] = facts['facts_sha256']
    if 'observed_facts_sha256' in facts:
        provenance.update(facts_mode=facts['facts_mode'], observed_facts_sha256=facts['observed_facts_sha256'])
    if 'results_sha256' in facts:
        provenance.update(results_sha256=facts['results_sha256'],
                          automatic_classification=facts['automatic_classification'],
                          automatic_classification_receipt_sha256=facts['automatic_classification_receipt_sha256'])
    provenance['time_basis'] = 'elapsed_observation_microseconds'
    if refresh_source is not None:
        provenance['refresh_source'] = refresh_source
    if measurement is not None:
        provenance['measurement_source'] = measurement['source']
        provenance['measurement_config'] = measurement['config']
        provenance['measurement_sha256'] = _digest(measurement)

    class_rows = list(_measurement_class_rows(measurement)) if measurement is not None else []
    minute_rows = _minute_counts(measurement) if measurement is not None else []
    header = _header_block(facts, source_label, provenance)
    sections = _sections(facts, provenance, measurement, class_rows, minute_rows)
    notes = _notes(provenance, measurement)
    _pdf(destination, facts, source_label, provenance, measurement, header, sections, notes)
    report_sheets = [('Counts', 'Traffic count (draft)', header, [row for row in sections if row['page'] == 'counts'],
                      'Track totals are unavailable because this selection contains no analyzed frames.')]
    if measurement is not None:
        report_sheets.append(('Line counts', 'Line and turning counts (exploratory)', header,
                              [row for row in sections if row['page'] == 'lines'],
                              'No counting lines, turns or speed sections are configured for this recording.'))
    tables = list(_tables(facts, source_label, provenance, measurement, class_rows, minute_rows))
    tables.append(('Notes', 'notes.csv', ('number', 'note'), list(enumerate(notes, start=1))))
    _workbook_and_csv(destination, tables, provenance, report_sheets)
    if measurement is not None:
        _turning_diagram(destination / 'turning-diagram.svg', measurement)
    files = []
    for path in sorted(destination.iterdir()):
        with path.open('rb') as handle:
            files.append({'name': path.name, 'bytes': path.stat().st_size,
                          'sha256': hashlib.file_digest(handle, 'sha256').hexdigest()})
    manifest = {'schema_version': 1, 'report_type': 'recording_analysis', 'source_label': source_label,
                'field_accepted': False, 'scope': facts['scope'], 'summary': facts['summary'],
                'provenance': provenance, 'files': files}
    if measurement is not None:
        manifest['measurement_summary'] = measurement['summaries']
    (destination / 'manifest.json').write_bytes(_json(manifest) + b'\n')
    return manifest
