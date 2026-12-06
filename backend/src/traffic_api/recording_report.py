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
STUDY_CLASS_SOURCE = 'Latest operator decision per track. Unresolved and unreviewed tracks have no study class.'
AUTOMATIC_CLASS_SCOPE = ('Pilot counts apply to selected motor-vehicle tracks. '
                         'Operator assignments and detector labels are reported separately.')
AUTOMATIC_UNKNOWN = 'UNKNOWN counts tracks for which the pilot did not assign a study class.'
AUTOMATIC_UNAVAILABLE = 'No verified pilot classification is available for this selection.'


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
    return hashlib.sha256(_json(value)).hexdigest()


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
            rows.extend([('Automatic classification scope', AUTOMATIC_CLASS_SCOPE),
                         ('Automatic classification UNKNOWN meaning', AUTOMATIC_UNKNOWN)])
            rows.extend((f'Automatic pilot class {name}', automatic['counts'][name]) for name in AUTOMATIC_CLASSES)
        else:
            rows.append(('Automatic classification availability', AUTOMATIC_UNAVAILABLE))
    return rows


def _values(rows, columns):
    return [tuple(row.get(column) for column in columns) for row in rows]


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


def _tables(facts, source_label, provenance, measurement, class_rows):
    yield ('Summary', 'recording_summary.csv', ('metric', 'value'),
           _summary_rows(facts, source_label, provenance))
    yield ('Tracks', 'tracks.csv', TRACK_COLUMNS,
           _values(facts['tracks'], TRACK_COLUMNS))
    yield ('Track starts', 'track_starts.csv', INTERVAL_COLUMNS,
           _values(facts['intervals'], INTERVAL_COLUMNS))
    if measurement is not None:
        summaries = measurement['summaries']
        yield ('Measured events', 'measurement_events.csv', EVENT_COLUMNS,
               _values(measurement['events'], EVENT_COLUMNS))
        yield ('Measurement coverage', 'measurement_coverage.csv', COVERAGE_COLUMNS,
               _values(measurement['coverage'], COVERAGE_COLUMNS))
        if class_rows:
            yield ('Measurement classes', 'measurement_classes.csv', CLASS_COUNT_COLUMNS, class_rows)
        if summaries['passages']:
            columns = (*TARGET_COLUMNS, *COVERAGE_COLUMNS, 'count')
            yield ('Passage intervals', 'passage_intervals.csv', columns, list(_passage_intervals(measurement)))
            columns = (*TARGET_COLUMNS, 'count', 'status')
            yield ('Passage summary', 'passage_summary.csv', columns, _values(summaries['passages'], columns))
        if summaries['turns']:
            columns = (*TARGET_COLUMNS, 'from_approach', 'to_approach', 'count', 'status')
            yield ('Turn summary', 'turn_summary.csv', columns, _values(summaries['turns'], columns))
        if summaries['speeds']:
            columns = (*TARGET_COLUMNS, 'n', 'mean_kmh', 'p85_kmh', 'status')
            yield ('Speed summary', 'speed_summary.csv', columns, _values(summaries['speeds'], columns))


def _workbook_and_csv(destination, tables, provenance):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = Workbook(write_only=True)
    for title, filename, headers, rows in [*tables, ('Provenance', None, ('field', 'value'),
                                                    list(provenance.items()))]:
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


def _timeline_plot(intervals):
    from reportlab.graphics.shapes import Drawing, Line, Rect, String
    from reportlab.lib.colors import HexColor

    drawing = Drawing(470, 82)
    counts = [row['motor_vehicle_track_starts'] for row in intervals]
    maximum = max(1, *counts)
    step = 450 / len(counts)
    drawing.add(Line(8, 16, 460, 16, strokeColor=HexColor('#B7C8CB')))
    for index, value in enumerate(counts):
        if value:
            drawing.add(Rect(9 + index * step, 16, step * .83, 51 * value / maximum,
                             fillColor=HexColor('#117C78'), strokeColor=None))
    drawing.add(String(9, 3, _elapsed(intervals[0]['start_us']), fontName='Helvetica', fontSize=8))
    drawing.add(String(460, 3, _elapsed(intervals[-1]['end_us']), fontName='Helvetica', fontSize=8, textAnchor='end'))
    drawing.add(String(460, 72, f'Highest bin has {max(counts)} track starts',
                       fontName='Helvetica', fontSize=8, textAnchor='end'))
    return drawing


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


def _pdf(destination, facts, source_label, provenance, measurement, class_rows):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.platypus import KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    default = getSampleStyleSheet()
    ink, teal = colors.HexColor('#143C43'), colors.HexColor('#117C78')
    title = ParagraphStyle('Recording title', parent=default['Heading1'], fontSize=26, leading=30,
                           textColor=ink, spaceAfter=12)
    head = ParagraphStyle('Recording heading', parent=default['Heading3'], fontSize=13, leading=17,
                          textColor=ink, spaceBefore=11, spaceAfter=5)
    body = ParagraphStyle('Recording body', parent=default['BodyText'], fontSize=10, leading=14,
                          textColor=ink, spaceAfter=7)
    label = ParagraphStyle('Recording label', parent=body, textColor=teal, fontSize=9, leading=13)
    story = []

    def paragraph(value, style=body):
        return Paragraph(escape(str(value)), style)

    def grid(rows, widths):
        table = Table([[paragraph(value) for value in row] for row in rows], colWidths=widths,
                      hAlign='LEFT', repeatRows=1)
        table.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#E5F3F1')),
                                   ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                                   ('LINEBELOW', (0, 0), (-1, -1), .35, colors.HexColor('#B7C8CB'))]))
        return table

    summary, scope = facts['summary'], facts['scope']
    tracks_available = summary.get('track_totals_availability') != 'unavailable'
    story.extend([paragraph('AL AIN TRAFFIC STUDY  /  RECORDED VIDEO', label),
                  paragraph('Recording analysis', title), paragraph(source_label),
                  paragraph(f"Selection {_elapsed(scope['start_us'])} to {_elapsed(scope['end_us'])} elapsed. "
                            f"{'Stopped run / partially analyzed video.' if scope['partial'] else 'Completed analysis.'} "
                            'Capture date unverified and field validation pending.'),
                  grid([('Selected tracks', 'Motor-vehicle-labeled tracks', 'Accepted frames in run'),
                        (f"{summary['selected_tracks']:,} of {summary['total_tracks']:,}" if tracks_available else 'Unavailable',
                         f"{summary['motor_vehicle_tracks']:,}" if tracks_available else 'Unavailable',
                         f"{summary['accepted_frames']:,}")], [145, 174, 153])])
    if tracks_available:
        story.extend([paragraph('Motor-vehicle detector labels', head),
                      grid([('Last saved model label', 'Selected tracks'),
                            *((name.capitalize(), f"{summary['detector_labels'].get(name, 0):,}")
                              for name in MOTOR_LABELS)], [311, 161]),
                      paragraph(f"Other detector tracks in the selected total: {summary['other_tracks']:,}. "
                                'Track counts describe tracker IDs. Traffic volumes use validated line crossings.'),
                      paragraph('Motor-vehicle track starts by elapsed minute', head),
                      _timeline_plot(facts['intervals']),
                      paragraph(f"Tracks beginning before and overlapping the selection: {summary['carry_in_tracks']:,}."),
                      paragraph('Classification review', head),
                      paragraph(f"Operator study-class assignments: {summary['operator_assigned_tracks']:,}. "
                                f"Unresolved reviews: {summary['unresolved_reviews']:,}. "
                                f"Unreviewed tracks: {summary['unreviewed_tracks']:,}."),
                      grid([('Operator study class', *STUDY_CLASSES),
                            ('Selected tracks', *(f"{summary['study_classes'][name]:,}" for name in STUDY_CLASSES))],
                           [224, 62, 62, 62, 62]),
                      paragraph(STUDY_CLASS_SOURCE, label)])
    if 'observed_facts_sha256' in facts:
        observed = summary['observed_frames']
        story.extend([paragraph(f'{observed:,} analyzed frames in the selection. '
                                'Track membership requires a confirmed observed detection in the selection.'),
                      paragraph(f"Observed facts SHA-256 {facts['observed_facts_sha256']}", label)])
        availability = ('Track totals are based on the analyzed frames in this selection.' if tracks_available else
                        'Track totals are unavailable because this selection contains no analyzed frames.')
        story.append(paragraph(availability, label))
    if 'results_sha256' in provenance:
        automatic = provenance['automatic_classification']
        pilot_section = [paragraph('Automatic classification pilot', head),
                         paragraph(f"Results SHA-256 {provenance['results_sha256']}", label)]
        if automatic['state'] == 'exploratory':
            pilot_section.append(paragraph(f"Exploratory pilot. Field validation pending. Model {automatic['model_id']}"))
            if 'policy_id' in automatic:
                pilot_section.append(paragraph(f"Automatic classification policy {automatic['policy_id']}", label))
            pilot_section.extend([
                paragraph(AUTOMATIC_CLASS_SCOPE),
                grid([('Pilot class', *AUTOMATIC_CLASSES),
                      ('Selected motor-vehicle tracks',
                       *(f"{automatic['counts'][name]:,}" for name in AUTOMATIC_CLASSES))],
                     [192, 53, 53, 53, 53, 68]),
                paragraph(AUTOMATIC_UNKNOWN, label),
            ])
        else:
            pilot_section.append(paragraph(f'Unavailable. {AUTOMATIC_UNAVAILABLE} Field validation pending.'))
        story.append(KeepTogether(pilot_section))
    if measurement is None:
        story.append(paragraph('Passage counts, turns, and speeds require a completed measurement setup.', label))
    else:
        story.extend([PageBreak(), paragraph('Observed measurements', title),
                      paragraph('Exploratory results for the configured view, using elapsed video time. '
                                'Consult the coverage table for incomplete intervals.'),
                      paragraph('Measured events', head)])
        totals = Counter(row['kind'] for row in measurement['events'])
        if totals:
            story.append(grid([('Event type', 'Recorded rows'), *sorted(totals.items())], [256, 216]))
        else:
            story.append(paragraph('No qualifying events were recorded. See measurement coverage.'))
        summaries = measurement['summaries']
        metrics = []
        for key, _ in MEASUREMENT_GROUPS:
            for row in summaries[key][:3]:
                direction = row['direction'].replace('_', ' ')
                name = f"{row['line_or_route'].replace('→', 'to')} / {direction}"
                if key == 'speeds':
                    mean, p85 = row['mean_kmh'], row['p85_kmh']
                    value = f"n={row['n']}, mean {mean:.1f}, P85 {p85:.1f} km/h" if mean is not None else f"n={row['n']}"
                else:
                    value = row['count'] if row['count'] is not None else 'Insufficient coverage'
                metrics.append((key.capitalize(), name, value))
        if metrics:
            story.extend([Spacer(1, 8), grid([('Measurement', 'Line or route', 'Result'), *metrics], [87, 207, 178])])
        coverage = Counter(row['status'] for row in measurement['coverage'])
        if coverage:
            story.append(paragraph('Elapsed intervals by coverage: ' +
                                   ', '.join(f'{count} {key}' for key, count in sorted(coverage.items())) + '.'))
        if class_rows:
            class_table = [('Event', 'Line or route', 'Direction', *STUDY_CLASSES, 'Unclassified')]
            for kind, name, direction, _, *counts in class_rows:
                class_table.append((kind.capitalize(), name.replace('→', 'to'), direction.replace('_', ' '),
                                    *('--' if count is None else f'{count:,}' for count in counts)))
            story.extend([paragraph('Measured events by operator study class', head),
                          paragraph('Each row counts events or valid speed samples for one configured direction. '
                                    'Unclassified events have no operator study class. '
                                    'A dash marks a class with no retained events and incomplete coverage.'),
                          grid(class_table, [58, 128, 97, 30, 30, 30, 30, 69])])
        story.append(paragraph('See the workbook and CSVs for all measurement rows, event timestamps, track IDs, and coverage.'))

    def footer(canvas, document):
        canvas.setStrokeColor(colors.HexColor('#B7C8CB'))
        canvas.line(52, 42, 542, 42)
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(ink)
        canvas.drawString(52, 29, f"Recording {provenance['run_id'][:8]}  /  {facts['facts_sha256'][:12]}")
        canvas.drawRightString(542, 29, str(document.page))

    SimpleDocTemplate(str(destination / 'report.pdf'), pagesize=A4, leftMargin=52, rightMargin=52,
                      topMargin=47, bottomMargin=55, title='Al Ain Traffic Study - Recording analysis').build(
                          story, onFirstPage=footer, onLaterPages=footer)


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
    _pdf(destination, facts, source_label, provenance, measurement, class_rows)
    _workbook_and_csv(destination, list(_tables(facts, source_label, provenance, measurement, class_rows)), provenance)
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
