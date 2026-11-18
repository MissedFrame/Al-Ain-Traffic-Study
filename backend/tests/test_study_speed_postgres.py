"""Real PostgreSQL speed-to-report acceptance; writes use owned schemas only.

These generated source-coordinate traversals establish software integration and
arithmetic, never field calibration, observation UTC, or camera accuracy. The
large fixture and root's actual cached-video demonstration are separate evidence.
"""
from collections import defaultdict
from contextlib import contextmanager
from copy import deepcopy
import csv
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import json
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from openpyxl import load_workbook
from sqlalchemy import event, func, insert, select, text

from postgres_test_helper import isolated_postgres_schema
from test_passage_engine import config as passage_config
from test_turning_engine import config as turning_config
from study_tools.acceptance import evaluate_study
from study_tools.contracts import new_study
from study_tools.reporting import build_package
from study_tools.speed_tracker import SpeedTracker
from study_tools.speed_timing import derive_observation_timing
from study_tools.spool import SpoolReader, speed_summary_rows
from traffic_api.live_speed import validate_measurement
from traffic_api.models import (
    AnalysisSession, Camera, CountingLine, ModelVersion, PassageEvent,
    PassageSession, Site, SpeedMeasurement, TurningConfiguration, TurningEvent,
    TurningSession, VehicleClass, VehicleTrack,
)
from traffic_api.passage_engine import config_sha256 as passage_hash, context_sha256
from traffic_api.study_live_speed import compute_postgresql_speed
from traffic_api.study_snapshot import snapshot_events
from traffic_api.study_speed import compute_speed
from traffic_api.turning_engine import config_sha256 as turning_hash


START = datetime(2026, 11, 10, tzinfo=timezone.utc)
END = START + timedelta(days=1)
INSIDE = START + timedelta(hours=12)
TIME_BASIS = 'declared_source_pts_completion_observation_time'
GROUP_COLUMNS = ('camera_id', 'session_id', 'calculation_sha256', 'direction')


def produced(camera, session, tracks, *, seconds=1, distance=10, reverse=False):
    """Real producer, four coordinate frames: elapsed=2*seconds, km/h=18/seconds.

    Source PTS is an archived relative timeline (0..72000*seconds), not UTC.
    Unique track IDs produce distinct immutable traversal hashes; no evidence is
    copied and reidentified or rehashed to manufacture the large population.
    """
    tracker = SpeedTracker({
        'id': 'qa-ingestion-section', 'version': 1, 'distance_m': distance,
        'gate_a': [[.1, .3], [.9, .3]],
        'gate_b': [[.1, .7], [.9, .7]],
        'max_gap_s': 10, 'max_traversal_s': 30,
    })
    tracks = list(tracks)
    points = (.8, .6, .4, .2) if reverse else (.2, .4, .6, .8)
    epoch = 'synthetic-retained-timeline-' + uuid4().hex
    records = []
    for frame, y in enumerate(points, 1):
        result = tracker.observe_frame(
            camera_id=str(camera), session_id=str(session), frame_id=frame,
            source_time={'epoch': epoch,
                         'pts': (frame - 1) * seconds * 24000,
                         'time_base_num': 1, 'time_base_den': 24000},
            boxes=[{'track_id': f'{session}:{track}', 'label': 'car',
                    'box': [.45, y - .05, .55, y],
                    'observed': True, 'confirmed': True} for track in tracks],
        )
        records.extend(result['measurements'])
    if len(records) != len(tracks):
        raise AssertionError('Producer did not complete every requested traversal')
    return [validate_measurement(row, camera_id=camera, session_id=session)
            for row in records]


def stored(row, created_at):
    """Positive synthetic fixture mapping; no immutable speed payload is edited.

    This established synthetic boundary matrix deliberately makes completion and
    ingestion coincide. New timing integration tests independently delay native
    FIRST ingestion. Each producer call has its own declared source epoch.
    """
    from uuid import UUID
    clock = row['crossings'][0]['before']['source_time']
    completion = Fraction(row['crossings'][1]['source_seconds_rational'])
    mapping = {'schema_version': 1, 'epoch': row['source_epoch'], 'anchor_pts': 0,
        'time_base_num': clock['time_base_num'], 'time_base_den': clock['time_base_den'],
        'anchor_utc': (created_at-timedelta(seconds=float(completion))).astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z'),
        'origin_kind': 'test', 'mapping_method': 'declared_offline_first_pts'}
    projection = derive_observation_timing(row, mapping)
    result = {
        'id': row['measurement_id'], 'camera_id': UUID(row['camera_id']),
        'session_id': UUID(row['session_id']),
        'source_track_id': int(row['track_id'].rsplit(':', 1)[1]),
        'source_epoch': row['source_epoch'], 'calibration_id': row['calibration_id'],
        'calculation_sha256': row['calibration']['calculation_sha256'],
        'direction': row['direction'], 'observed_label': row['label'],
        'speed_kmh': row['speed_kmh'], 'elapsed_seconds': row['elapsed_seconds'],
        'payload_sha256': row['payload_sha256'], 'evidence': row,
        'created_at': created_at,
    }
    result.update(projection)
    result['observed_at'] = datetime.fromisoformat(projection['observed_at'].replace('Z', '+00:00'))
    return result


def expected_group(row):
    return (row['camera_id'], row['session_id'],
            row['calibration']['calculation_sha256'], row['direction'])


def table_rows(directory, manifest, name):
    table = next(table for table in manifest['tables'] if table['name'] == name)
    for part in table['parts']:
        with (directory / part['name']).open(encoding='utf-8-sig', newline='') as handle:
            yield from csv.DictReader(handle)


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'),
                     'explicit isolated PostgreSQL required')
class StudySpeedPostgresTests(unittest.TestCase):
    def setUp(self):
        self.scope = isolated_postgres_schema()
        self.schema, self.engine, self.sessions = self.scope.__enter__()
        self.addCleanup(self.scope.__exit__, None, None, None)
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.study = new_study('Generated speed PostgreSQL acceptance',
                               'Owned schema; no field evidence')
        self.study['data_kind'] = 'synthetic'
        self.study['readiness_request'] = None
        with self.sessions() as db:
            site = Site(name='QA generated only', timezone_name='Asia/Dubai')
            model = ModelVersion(version=uuid4().hex, weights_ref='generated-no-inference',
                                 license_id='test', settings={})
            db.add_all([site, model, VehicleClass(code='CAR', label='Generated car')])
            db.flush()
            cameras = [Camera(site_id=site.id, name=f'QA camera {i}',
                              media_path=f'qa-no-camera-{uuid4()}') for i in range(3)]
            db.add_all(cameras)
            db.flush()
            self.camera, self.second_camera, self.excluded_camera = [c.id for c in cameras]
            self.model = model.id
            db.commit()
        self.study['source_selection'] = {
            'camera_ids': [str(self.camera)],
            'start': START.isoformat(), 'end': END.isoformat(),
        }

    def session(self, camera=None, *, closed=False):
        with self.sessions() as db:
            row = AnalysisSession(
                camera_id=camera or self.camera, model_version_id=self.model,
                started_at=START - timedelta(days=30) if closed else START,
                ended_at=START - timedelta(days=29) if closed else None,
            )
            db.add(row)
            db.commit()
            return row.id

    def save(self, rows, created_at=INSIDE):
        with self.sessions() as db:
            db.execute(insert(SpeedMeasurement), [stored(row, created_at) for row in rows])
            db.commit()

    def capture(self, *, document=None, factory=None):
        document = self.study if document is None else document
        result = snapshot_events(document, factory or self.sessions, project_root=self.root)
        self.assertEqual(result['storage'], 'jsonl_spool', result)
        self.assertEqual(result['schema_version'], 4)
        self.assertEqual(result['counts']['speed_timing_diagnostics'], 0)
        self.assertEqual(result['provenance']['transaction'], 'repeatable_read_read_only')
        return result

    def evaluation(self, snapshot):
        legacy = compute_speed(self.study, self.root)
        legacy['postgresql'] = compute_postgresql_speed(self.study, snapshot, self.root)
        return evaluate_study(self.study, self.root, {'snapshot': snapshot, 'speed': legacy})

    def assert_statistics(self, summaries, expected):
        self.assertEqual({tuple(row[key] for key in GROUP_COLUMNS) for row in summaries},
                         set(expected))
        self.assertEqual(len(summaries), len(expected))
        for row in summaries:
            values = sorted(expected[tuple(row[key] for key in GROUP_COLUMNS)])
            rank = (len(values) - 1) * .85
            lo, hi = math.floor(rank), math.ceil(rank)
            expected_p85 = values[lo] + (values[hi] - values[lo]) * (rank - lo)
            self.assertEqual(int(row['sample_count']), len(values))
            self.assertAlmostEqual(float(row['mean_kmh']), math.fsum(values) / len(values), places=11)
            self.assertAlmostEqual(float(row['p85_kmh']), expected_p85, places=11)
            self.assertEqual(row['time_basis'], TIME_BASIS)
            self.assertEqual(row['percentile_convention'], 'linear_interpolation_(n-1)*0.85')
            self.assertNotIn('overall', row)

    def test_created_at_half_open_camera_scope_and_closed_session_old_pts_replay(self):
        sid = self.session(closed=True)
        other_sid = self.session(self.excluded_camera, closed=True)
        included = []
        cases = [
            (START - timedelta(microseconds=1), 1, 1, False),
            (START, 2, 1, True),
            (INSIDE, 3, 2, True),
            (END - timedelta(microseconds=1), 4, 3, True),
            (END, 5, 1, False),
            (END + timedelta(microseconds=1), 6, 1, False),
        ]
        for created_at, track, seconds, selected in cases:
            row = produced(self.camera, sid, [track], seconds=seconds)[0]
            self.save([row], created_at)
            if selected:
                included.append(row)
        self.save(produced(self.excluded_camera, other_sid, [1]), START)
        with self.sessions() as db:
            self.assertLess(db.get(AnalysisSession, sid).ended_at, START)
            self.assertEqual(db.scalar(select(func.count()).select_from(SpeedMeasurement)), 7)
        snapshot = self.capture()
        reader = SpoolReader(self.root, self.study, snapshot)
        rows = list(reader.rows('speed_measurements'))
        self.assertEqual([row['id'] for row in rows],
                         sorted(row['measurement_id'] for row in included))
        self.assertEqual(snapshot['counts']['speed_measurements'], 3)
        sessions = list(reader.rows('sessions'))
        self.assertEqual([row['id'] for row in sessions], [str(sid)])
        self.assertEqual([row['id'] for row in reader.rows('models')], [str(self.model)])
        expected = {row['measurement_id']: row for row in included}
        for row in rows:
            self.assertEqual(row['evidence'], expected[row['id']])
            self.assertEqual(row['evidence']['crossings'][0]['before']['source_time']['pts'], 0)
            self.assertEqual(row['source_epoch'], expected[row['id']]['source_epoch'])
            self.assertTrue(row['source_epoch'].startswith('synthetic-retained-timeline-'))
            self.assertEqual(row['time_basis'], TIME_BASIS)
            self.assertTrue(row['test_only'])
            self.assertFalse(row['field_accepted'])
        summaries = list(speed_summary_rows(reader))
        self.assert_statistics(summaries, {expected_group(included[0]): [18, 9, 6]})
        self.assertAlmostEqual(summaries[0]['mean_kmh'], 11)
        self.assertAlmostEqual(summaries[0]['p85_kmh'], 15.3)
        offset_document = deepcopy(self.study)
        plus_four = timezone(timedelta(hours=4))
        offset_document['source_selection']['start'] = START.astimezone(plus_four).isoformat()
        offset_document['source_selection']['end'] = END.astimezone(plus_four).isoformat()
        offset_snapshot = self.capture(document=offset_document)
        offset_reader = SpoolReader(self.root, offset_document, offset_snapshot)
        self.assertEqual([row['id'] for row in offset_reader.rows('speed_measurements')],
                         [row['id'] for row in rows])
        pg = self.evaluation(snapshot)['speed']['postgresql']
        self.assertEqual((pg['sample_count'], pg['population_count']), (3, 1))
        self.assertEqual(pg['time_basis'], TIME_BASIS)

    def test_over_10000_valid_traversals_over_100_groups_and_all_csv_xlsx_parts(self):
        sid = self.session(closed=True)
        expected_ids = {}
        expected_groups = defaultdict(list)

        def retain(rows, known_speed):
            self.save(rows)
            for row in rows:
                identity = row['measurement_id']
                self.assertNotIn(identity, expected_ids)
                expected_ids[identity] = (expected_group(row), known_speed, row['payload_sha256'])
                expected_groups[expected_group(row)].append(known_speed)

        # 10001 distinct valid IDs in one group; batches stay below producer envelope bounds.
        for seconds in (1, 2, 3):
            tracks = list(range(seconds, 10002, 3))
            for first in range(0, len(tracks), 128):
                retain(produced(self.camera, sid, tracks[first:first + 128], seconds=seconds),
                       18 / seconds)
        # Same camera: independent session populations, including asymmetric singletons.
        for i in range(101):
            other_sid = self.session(closed=True)
            seconds = (i % 3) + 1
            retain(produced(self.camera, other_sid, [1], seconds=seconds), 18 / seconds)
        # Same camera+session with changed calculation, then changed direction.
        retain(produced(self.camera, sid, [20001], distance=20), 36)
        retain(produced(self.camera, sid, [20002], reverse=True, seconds=2), 9)
        second_sid = self.session(self.second_camera, closed=True)
        retain(produced(self.second_camera, second_sid, [1], seconds=3), 6)
        self.study['source_selection']['camera_ids'].append(str(self.second_camera))
        snapshot = self.capture()
        self.assertEqual(len(expected_ids), 10105)
        self.assertEqual(len(expected_groups), 105)
        self.assertEqual(snapshot['counts']['speed_measurements'], 10105)
        reader = SpoolReader(self.root, self.study, snapshot)
        retained_ids = [row['id'] for row in reader.rows('speed_measurements')]
        self.assertEqual(retained_ids, sorted(expected_ids))
        self.assertEqual(retained_ids[10000:], sorted(expected_ids)[10000:])
        self.assert_statistics(list(speed_summary_rows(reader)), expected_groups)
        evaluation = self.evaluation(snapshot)
        pg = evaluation['speed']['postgresql']
        self.assertEqual((pg['sample_count'], pg['population_count']), (10105, 105))
        self.assertNotIn('mean_kmh', pg)
        self.assertNotIn('p85_kmh', pg)
        destination = self.root / 'large-report'
        manifest = build_package(self.study, evaluation, destination,
                                 project_root=self.root, sheet_row_limit=5000)
        raw_table = next(row for row in manifest['tables'] if row['name'] == 'raw_speed_measurements')
        self.assertEqual([part['rows'] for part in raw_table['parts']], [5000, 5000, 105])
        self.assertEqual(raw_table['source_sha256'], reader.entries['speed_measurements']['sha256'])
        raw_csv = list(table_rows(destination, manifest, 'raw_speed_measurements'))
        self.assertEqual([row['id'] for row in raw_csv], sorted(expected_ids))
        for row in raw_csv:
            group, speed, payload_sha = expected_ids[row['id']]
            self.assertEqual(tuple(row[key] for key in GROUP_COLUMNS), group)
            self.assertAlmostEqual(float(row['speed_kmh']), speed, places=11)
            self.assertEqual(row['payload_sha256'], payload_sha)
            self.assertEqual(json.loads(row['evidence'])['measurement_id'], row['id'])
            self.assertEqual(row['time_basis'], TIME_BASIS)
            self.assertEqual((row['test_only'], row['field_accepted']), ('True', 'False'))
        summary_csv = list(table_rows(destination, manifest, 'speed_summary'))
        self.assert_statistics(summary_csv, expected_groups)
        workbook = load_workbook(destination / 'study.xlsx', read_only=True, data_only=True)
        try:
            for name, csv_rows in (('raw_speed_measurements', raw_csv), ('speed_summary', summary_csv)):
                table = next(row for row in manifest['tables'] if row['name'] == name)
                offset = 0
                for part in table['parts']:
                    sheet = iter(workbook[part['sheet']].values)
                    columns = next(sheet)
                    count = 0
                    for values in sheet:
                        xlsx = dict(zip(columns, values))
                        row = csv_rows[offset]
                        for key in (*GROUP_COLUMNS, 'time_basis', 'snapshot_id', 'snapshot_sha256'):
                            self.assertEqual(xlsx[key], row[key])
                        self.assertIs(xlsx['test_only'], True)
                        self.assertIs(xlsx['field_accepted'], False)
                        if name == 'raw_speed_measurements':
                            self.assertEqual(xlsx['id'], row['id'])
                            self.assertEqual(xlsx['payload_sha256'], row['payload_sha256'])
                            self.assertEqual(xlsx['evidence'], row['evidence'])
                            self.assertAlmostEqual(xlsx['speed_kmh'], float(row['speed_kmh']), places=11)
                        else:
                            self.assertEqual(xlsx['sample_count'], int(row['sample_count']))
                            for key in ('mean_kmh', 'p85_kmh'):
                                self.assertAlmostEqual(xlsx[key], float(row[key]), places=11)
                        offset += 1
                        count += 1
                    self.assertEqual(count, part['rows'])
                    self.assertEqual(count, part['xlsx_data_rows'])
                self.assertEqual(offset, len(csv_rows))
        finally:
            workbook.close()
        status = list(table_rows(destination, manifest, 'speed_status'))[0]
        self.assertEqual((int(status['sample_count']), int(status['population_count'])), (10105, 105))
        self.assertEqual(status['time_basis'], TIME_BASIS)
        self.assertEqual(manifest['reconciliation']['postgresql_speed']['sample_count'], 10105)
        # Actual rendered PDF readability belongs to the independent report/demo review.
        with (destination / 'report.pdf').open('rb') as handle:
            self.assertEqual(handle.read(5), b'%PDF-')

    def traffic_context(self, sid):
        """Coherent non-speed evidence so the transaction assertion spans populations."""
        with self.sessions() as db:
            pc, tc = passage_config(), turning_config()
            line = CountingLine(camera_id=self.camera, name='Generated line', version=1,
                                config=pc, config_sha256=passage_hash(pc))
            turning = TurningConfiguration(camera_id=self.camera, name='Generated turns',
                                           version=1, config=tc, config_sha256=turning_hash(tc))
            db.add_all([line, turning])
            db.flush()
            context = {'version': 1, 'lines': [{'id': str(line.id), 'config': pc,
                                               'config_sha256': line.config_sha256}]}
            db.add_all([
                PassageSession(session_id=sid, context=context, context_sha256=context_sha256(context)),
                TurningSession(session_id=sid, camera_id=self.camera, configuration_id=turning.id,
                               config=tc, config_sha256=turning.config_sha256, timezone_name='Asia/Dubai'),
            ])
            db.flush()
            track = VehicleTrack(camera_id=self.camera, session_id=sid, source_track_id=1,
                                 model_version_id=self.model, vehicle_class_code='CAR',
                                 observed_label='car', started_at=START)
            db.add(track)
            db.commit()
            return line.id, turning.id, track.id, context_sha256(context), turning.config_sha256

    def traffic_rows(self, sid, context, index):
        line, config, track, passage_sha, turn_sha = context
        at = INSIDE + timedelta(seconds=index)
        passage = dict(id=uuid4(), camera_id=self.camera, session_id=sid,
                       line_id=line, track_id=track, source_track_id=1,
                       crossing_index=index, direction='negative_to_positive', crossed_at=at,
                       frame_before=index * 10, frame_after=index * 10 + 1,
                       observed_label='car', context_sha256=passage_sha)
        turn = dict(id=uuid4(), camera_id=self.camera, session_id=sid,
                    configuration_id=config, track_id=track, source_track_id=1,
                    occurrence_index=index, from_approach='north', to_approach='south',
                    turn='through', observed_label='car', entered_at=at,
                    exited_at=at + timedelta(seconds=.5), entry_frame_before=index * 10,
                    entry_frame_after=index * 10 + 1, exit_frame_before=index * 10 + 2,
                    exit_frame_after=index * 10 + 3, config_sha256=turn_sha)
        return passage, turn

    def test_repeatable_read_committed_insert_and_saved_export_after_later_writes(self):
        sid = self.session()
        context = self.traffic_context(sid)
        first = produced(self.camera, sid, [1])[0]
        later = produced(self.camera, sid, [2], seconds=2)[0]
        self.save([first])
        passage, turn = self.traffic_rows(sid, context, 1)
        with self.sessions() as db:
            db.execute(insert(PassageEvent), [passage])
            db.execute(insert(TurningEvent), [turn])
            db.commit()
        statements, rollbacks, observed = [], [], {}

        @contextmanager
        def snapshot_factory():
            with self.sessions() as db:
                class Proxy:
                    def scalar(inner, statement, *args, **kwargs):
                        statements.append(str(statement))
                        return db.scalar(statement, *args, **kwargs)

                    def execute(inner, statement, *args, **kwargs):
                        sql = str(statement)
                        statements.append(sql)
                        result = db.execute(statement, *args, **kwargs)
                        if not observed and sql.startswith('SELECT cameras.id, cameras.site_id'):
                            observed['isolation'] = db.scalar(text('SHOW transaction_isolation'))
                            observed['readonly'] = db.scalar(text('SHOW transaction_read_only'))
                            observed['reader_pid'] = db.scalar(text('SELECT pg_backend_pid()'))
                            with self.sessions() as writer:
                                observed['writer_pid'] = writer.scalar(text('SELECT pg_backend_pid()'))
                                new_passage, new_turn = self.traffic_rows(sid, context, 2)
                                writer.execute(insert(SpeedMeasurement), [stored(later, INSIDE)])
                                writer.execute(insert(PassageEvent), [new_passage])
                                writer.execute(insert(TurningEvent), [new_turn])
                                writer.commit()
                                observed['committed'] = True
                        return result

                    def rollback(inner):
                        rollbacks.append(True)
                        db.rollback()
                yield Proxy()

        snapshot = self.capture(factory=snapshot_factory)
        self.assertTrue(observed['committed'])
        self.assertEqual(observed['isolation'], 'repeatable read')
        self.assertEqual(observed['readonly'], 'on')
        self.assertNotEqual(observed['reader_pid'], observed['writer_pid'])
        self.assertTrue(statements[0].startswith('SET TRANSACTION'))
        self.assertEqual(rollbacks, [True])
        self.assertFalse(any('LIMIT' in sql.upper() for sql in statements
                             if 'speed_measurements' in sql))
        self.assertFalse(any(sql.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))
                             for sql in statements))
        self.assertEqual([snapshot['counts'][name] for name in ('events', 'turning_events', 'speed_measurements')],
                         [1, 1, 1])
        reader = SpoolReader(self.root, self.study, snapshot)
        self.assertEqual([row['id'] for row in reader.rows('speed_measurements')], [first['measurement_id']])
        with self.sessions() as db:
            self.assertEqual([db.scalar(select(func.count()).select_from(model))
                              for model in (PassageEvent, TurningEvent, SpeedMeasurement)], [2, 2, 2])
        fresh = self.capture()
        self.assertEqual([fresh['counts'][name] for name in ('events', 'turning_events', 'speed_measurements')],
                         [2, 2, 2])
        evaluation = self.evaluation(snapshot)
        saved_evaluation = deepcopy(evaluation)
        before = self.root / 'before-later-write'
        before_manifest = build_package(self.study, evaluation, before, project_root=self.root)
        third = produced(self.camera, sid, [3], seconds=3)[0]
        self.save([third])

        def forbid_database_access(*args, **kwargs):
            raise AssertionError('Retained export must not access PostgreSQL')

        after = self.root / 'retained-reexport'
        event.listen(self.engine, 'before_cursor_execute', forbid_database_access)
        try:
            after_manifest = build_package(self.study, evaluation, after, project_root=self.root)
        finally:
            event.remove(self.engine, 'before_cursor_execute', forbid_database_access)
        self.assertEqual(evaluation, saved_evaluation)
        for name in ('raw_speed_measurements', 'speed_summary', 'speed_status'):
            self.assertEqual(list(table_rows(before, before_manifest, name)),
                             list(table_rows(after, after_manifest, name)))
        self.assertEqual(before_manifest['snapshot_sha256'], after_manifest['snapshot_sha256'])
        self.assertEqual(before_manifest['reconciliation'], after_manifest['reconciliation'])
        self.assertEqual([row['id'] for row in table_rows(after, after_manifest, 'raw_speed_measurements')],
                         [first['measurement_id']])
        fresh = self.capture()
        fresh_reader = SpoolReader(self.root, self.study, fresh)
        self.assertEqual([row['id'] for row in fresh_reader.rows('speed_measurements')],
                         sorted(row['measurement_id'] for row in (first, later, third)))
        self.assert_statistics(list(speed_summary_rows(fresh_reader)),
                               {expected_group(first): [18, 9, 6]})


if __name__ == '__main__':
    unittest.main()
